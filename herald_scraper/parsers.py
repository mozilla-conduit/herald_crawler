"""HTML parsers for Herald rules pages."""
from __future__ import annotations

import logging
import re
from typing import Any, Literal, NamedTuple

from bs4 import BeautifulSoup, Tag

from herald_scraper.exceptions import RuleParseError
from herald_scraper.models import Action, Condition, Reviewer, Rule


class HandleInfo(NamedTuple):
    """Information extracted from a phui-handle link."""

    name: str
    is_group: bool | None  # True for /tag/, False for /p/, None if unknown


class ConditionsExtraction(NamedTuple):
    """Result of parsing the conditions section: its ALL/ANY mode and items."""

    mode: Literal["all", "any"]
    conditions: list[Condition]


logger = logging.getLogger(__name__)

# Phabricator prefixes a handle with a coloured bullet when the person has
# limited availability (on leave, disabled account, ...), e.g.
# ``<a class="phui-handle handle-availability-partial">
#   <span class="perfect-circle">•</span> alice</a>``.
AVAILABILITY_INDICATOR_CLASS = "perfect-circle"

# Matches a Herald rule id at the start of a string, e.g. the "H452" in
# "/H452" (an href) or "H452 Blocked by ..." (link text).
HERALD_RULE_ID_PATTERN = re.compile(r"H\d+")

# Herald renders one of two sentences above the conditions list, identical
# in every other respect: "When all of these conditions are met:" (AND
# semantics) or "When any of these conditions are met:" (OR semantics). A
# tolerant search (rather than two literal strings) absorbs trailing
# punctuation/whitespace variation; the captured group is the mode itself.
CONDITIONS_HEADER_PATTERN = re.compile(r"When (all|any) of these conditions are met")


def handle_text(link: Tag) -> str:
    """Return the text of a handle link without its availability indicator.

    The availability bullet is pure decoration and must not leak into scraped
    usernames (``•alice`` instead of ``alice``).
    """
    return "".join(
        text.strip()
        for text in link.strings
        if not text.find_parent(class_=AVAILABILITY_INDICATOR_CLASS)
    )


class ListingPageParser:
    """Parser for Herald rules listing page."""

    def __init__(self, html: str) -> None:
        """Initialize with HTML content."""
        self.html: str = html
        self.soup: BeautifulSoup = BeautifulSoup(html, "lxml")

    def extract_rule_ids(self) -> list[str]:
        """
        Extract all Herald rule IDs from the listing page.

        Returns:
            List of rule IDs (e.g., ['H417', 'H418', ...])
        """
        rule_ids = set()

        for link in self.soup.find_all("a", href=True):
            href: str = link["href"]  # type: ignore[assignment]
            if href.startswith("/H") and len(href) > 2:
                rule_id = href[1:]
                if rule_id[0] == "H" and rule_id[1:].isdigit():
                    rule_ids.add(rule_id)

        return sorted(rule_ids, key=lambda x: int(x[1:]))

    def filter_global_rules(self, rule_ids: list[str]) -> list[str]:
        """
        Filter rule IDs to only include global rules.

        Parses the listing page HTML to identify which rules are global
        by looking for "Global Rule" text in each rule's row.

        Args:
            rule_ids: List of rule IDs to filter

        Returns:
            Filtered list of global rule IDs
        """
        global_rules = []

        for rule_id in rule_ids:
            # Find the link for this rule
            for link in self.soup.find_all("a", href=f"/{rule_id}"):
                # Find the parent frame element
                frame = link.find_parent("div", class_="phui-oi-frame")
                if frame:
                    text = frame.get_text(" ", strip=True)
                    if "Global Rule" in text:
                        global_rules.append(rule_id)
                        break

        return global_rules

    def has_next_page(self) -> bool:
        """
        Check if there is a next page of results.

        Phabricator uses cursor-based pagination with a pager containing
        a "Next" link when more results are available.

        Returns:
            True if a next page exists, False otherwise
        """
        pager = self.soup.find("div", class_="phui-pager-view")
        if not pager:
            return False

        # Look for a link with "Next" text or after= parameter
        for link in pager.find_all("a", href=True):
            href: str = link.get("href", "")  # type: ignore[assignment]
            if "after=" in href:
                return True

        return False

    def get_next_page_url(self) -> str | None:
        """
        Extract the URL for the next page of results.

        Returns:
            The URL for the next page, or None if no next page exists
        """
        pager = self.soup.find("div", class_="phui-pager-view")
        if not pager:
            return None

        # Look for a link with after= parameter (Phabricator's cursor pagination)
        for link in pager.find_all("a", href=True):
            href: str = link.get("href", "")  # type: ignore[assignment]
            if "after=" in href:
                return href

        return None


class RuleDetailPageParser:
    """Parser for individual Herald rule detail page."""

    def __init__(self, html: str) -> None:
        """Initialize with HTML content."""
        self.html: str = html
        self.soup: BeautifulSoup = BeautifulSoup(html, "lxml")

    def parse_rule(self) -> Rule | None:
        """
        Parse the rule detail page and extract all information.

        Returns:
            Rule object with all extracted information, or None if parsing fails

        Raises:
            RuleParseError: if the conditions section cannot be understood (no
                recognised ALL/ANY header, or a recognised header followed by
                zero condition items). This propagates rather than being
                swallowed here so callers (see ``HeraldCrawler.extract_rules_with_failures``)
                can route it through the existing failed-id reporting instead
                of silently exporting the rule with ``conditions: []``.
        """
        try:
            rule_id = self._extract_rule_id()
            name = self._extract_rule_name()
            author = self._extract_author()
            status = self._extract_status()
            rule_type = self._extract_rule_type()
            conditions_result = self._extract_conditions(rule_id)
            actions = self._extract_actions()

            return Rule(
                id=rule_id,
                name=name,
                author=author,
                status=status,
                type=rule_type,
                condition_mode=conditions_result.mode,
                conditions=conditions_result.conditions,
                actions=actions,
            )
        except RuleParseError:
            # Let this propagate: it is a distinct, actionable failure mode
            # (see _extract_conditions) that callers must be able to tell
            # apart from the generic "something about this page was
            # unexpected" case handled below.
            raise
        except Exception as e:  # noqa: BLE001 - unexpected page shape; log and skip this rule
            logger.error(f"Error parsing rule: {e}")
            return None

    def is_global_rule(self) -> bool:
        """
        Determine if this rule is a global rule.

        Looks for the 'Rule Type' property in the property list and checks
        if its value is 'Global'. Returns False if the property is not found
        or has a different value (e.g., 'Personal', 'Object').

        Returns:
            True if the rule is global, False otherwise
        """
        # Look for "Rule Type" property key and check if value is "Global"
        for dt in self.soup.find_all("dt", class_="phui-property-list-key"):
            if "Rule Type" in dt.get_text(strip=True):
                # Find the corresponding dd value
                dd = dt.find_next_sibling("dd", class_="phui-property-list-value")
                if dd:
                    value: str = dd.get_text(strip=True)
                    return value == "Global"

        # If we can't find the Rule Type property, log a warning and return False
        logger.warning("Could not find 'Rule Type' property in page")
        return False

    def _extract_rule_id(self) -> str:
        """Extract rule ID from the page."""
        # Rule ID appears in the last breadcrumb
        # Look for the last crumb with class containing "last-crumb"
        last_crumb = self.soup.find("span", class_="phabricator-last-crumb")
        if last_crumb:
            crumb_name = last_crumb.find("span", class_="phui-crumb-name")
            if crumb_name:
                text: str = crumb_name.get_text(strip=True)
                # Should be in format "H###"
                if text.startswith("H") and text[1:].isdigit():
                    return text

        # Fallback: look for links to the rule itself
        for link in self.soup.find_all("a", href=True):
            href: str = link.get("href", "")  # type: ignore[assignment]
            if href.startswith("/H") and len(href) > 2:
                rule_id = href[1:]
                if rule_id[0] == "H" and rule_id[1:].isdigit():
                    return rule_id

        raise ValueError("Could not extract rule ID")

    def _extract_rule_name(self) -> str:
        """Extract rule name from the page."""
        # Rule name is typically in the page title or a header
        title = self.soup.find("title")
        if title:
            title_text: str = title.get_text(strip=True)
            # Remove "☿ " prefix if present
            if title_text.startswith("☿ "):
                return title_text[2:]
            return title_text

        raise ValueError("Could not extract rule name")

    def _extract_author(self) -> str:
        """Extract rule author from the page."""
        # Look for "created this object" in the timeline
        # The author is typically the first person who created the rule
        timeline = self.soup.find("div", class_="phui-timeline-view")
        if timeline:
            # Find the text that says "created this object"
            for title_div in timeline.find_all("div", class_="phui-timeline-title"):
                text = title_div.get_text(strip=True)
                if "created this object" in text:
                    # Find the person link in this div
                    person_link = title_div.find("a", class_="phui-link-person")
                    if person_link:
                        author: str = handle_text(person_link)
                        return author

        # Fallback: look for any user link that created the object
        for link in self.soup.find_all("a", class_="phui-link-person"):
            parent_text = ""
            parent = link.find_parent("div", class_="phui-timeline-title")
            if parent:
                parent_text = parent.get_text(strip=True)
            if "created" in parent_text:
                name: str = handle_text(link)
                return name

        return "unknown"

    def _extract_status(self) -> str:
        """Extract rule status (active/disabled).

        Looks for the status tag in the page header subheader section,
        which contains a phui-tag-view span with the status text.
        """
        # Look for status in the header subheader section
        subheader = self.soup.find("div", class_="phui-header-subheader")
        if subheader:
            # Status is in a span with phui-tag-view class
            status_tag = subheader.find("span", class_="phui-tag-view")
            if status_tag:
                status_text = status_tag.get_text(strip=True).lower()
                if "disabled" in status_text:
                    return "disabled"
                if "active" in status_text:
                    return "active"

        # Fallback: assume active if no explicit disabled indicator found
        return "active"

    def _extract_rule_type(self) -> str:
        """Extract rule type (differential-revision, commit, etc.).

        Looks for the 'Applies To' property in the property list, which
        indicates what type of objects this rule applies to.
        """
        # Look for "Applies To" property key and check the value
        for dt in self.soup.find_all("dt", class_="phui-property-list-key"):
            if "Applies To" in dt.get_text(strip=True):
                dd = dt.find_next_sibling("dd", class_="phui-property-list-value")
                if dd:
                    value = dd.get_text(strip=True).lower()
                    if "differential" in value:
                        return "differential-revision"
                    elif "commit" in value:
                        return "commit"
                    elif "task" in value:
                        return "task"

        return "unknown"

    def _extract_conditions(self, rule_id: str | None = None) -> ConditionsExtraction:
        """Extract all conditions from the rule, along with their ALL/ANY mode.

        Herald renders one of two header sentences above the conditions list:
        "When all of these conditions are met:" (AND semantics) or "When any
        of these conditions are met:" (OR semantics). The markup that follows
        is byte-identical between the two forms — a run of
        ``div.herald-list-item`` siblings — so only the header differs and the
        per-item parsing below is unchanged by which one matched.

        Args:
            rule_id: Rule id to attribute in log messages and in any
                ``RuleParseError`` raised. Callers that already know it
                (``parse_rule``) should pass it; when omitted, best-effort
                extraction is attempted from the page itself, falling back to
                a placeholder (this keeps direct unit tests against synthetic
                markup, which has no rule id to extract, working unchanged).

        Returns:
            A ``ConditionsExtraction`` with the resolved mode (``"all"`` or
            ``"any"``) and the parsed, non-empty list of conditions.

        Raises:
            RuleParseError: if no recognised conditions header is found, or
                if a recognised header is followed by zero condition items.
                After this fix there is no known legitimate rule shape that
                yields an empty conditions list, so either case means the
                page was not understood and must not be exported looking
                like an unconditional (AND-of-nothing) match.
        """
        if rule_id is None:
            try:
                rule_id = self._extract_rule_id()
            except Exception:  # noqa: BLE001 - best-effort id for a diagnostic message only
                rule_id = "<unknown>"

        # Find the conditions header, tolerant of which of the two sentences
        # is present; remember the others seen for the failure diagnostic.
        conditions_header: Tag | None = None
        condition_mode: str | None = None
        headers_seen: list[str] = []
        for p in self.soup.find_all("p", class_="herald-list-description"):
            text = p.get_text(strip=True)
            match = CONDITIONS_HEADER_PATTERN.search(text)
            if match:
                conditions_header = p
                condition_mode = match.group(1)
                break
            headers_seen.append(text)

        if conditions_header is None or condition_mode is None:
            logger.warning(
                "Rule %s: no recognised conditions header (expected 'When all/any "
                "of these conditions are met'); herald-list-description text(s) "
                "found: %r",
                rule_id,
                headers_seen,
            )
            raise RuleParseError(
                rule_id,
                f"no recognised conditions header; herald-list-description text(s) found: {headers_seen!r}",
            )

        header_text = conditions_header.get_text(strip=True)
        conditions: list[Condition] = []

        # Iterate through siblings until we hit the actions header
        for sibling in conditions_header.find_next_siblings():
            # Stop if we reach the actions section
            if sibling.name == "p" and "herald-list-description" in (sibling.get("class") or []):
                break

            # Process herald-list-item divs
            if sibling.name == "div" and "herald-list-item" in (sibling.get("class") or []):
                condition = self._parse_condition_item(sibling)
                if condition:
                    conditions.append(condition)

        if not conditions:
            logger.warning(
                "Rule %s: conditions header recognised (%r, mode=%s) but zero "
                "condition items were found",
                rule_id,
                header_text,
                condition_mode,
            )
            raise RuleParseError(
                rule_id,
                f"conditions header recognised (mode={condition_mode}) but zero condition items found",
            )

        mode: Literal["all", "any"] = "any" if condition_mode == "any" else "all"
        return ConditionsExtraction(mode=mode, conditions=conditions)

    def _parse_condition_item(self, item: Tag) -> Condition | None:
        """Parse a single condition item div."""
        text = item.get_text(strip=True)

        # Repository conditions
        if text.startswith("Repository is any of"):
            repos = self._extract_handle_names(item)
            return Condition(type="repository", operator="is-any-of", value=repos)

        if text.startswith("Repository is not any of"):
            repos = self._extract_handle_names(item)
            return Condition(type="repository", operator="is-not-any-of", value=repos)

        if text.startswith("Repository projects include all of"):
            projects = self._extract_handle_names(item)
            return Condition(type="repository-projects", operator="include-all-of", value=projects)

        # Revision status conditions
        if "Revision status is not any of" in text:
            match = re.search(r"is not any of\s+(.+)$", text)
            if match:
                statuses = [s.strip() for s in match.group(1).split(",")]
                return Condition(
                    type="differential-revision-status", operator="is-not-any-of", value=statuses
                )

        if "Revision status is any of" in text:
            match = re.search(r"is any of\s+(.+)$", text)
            if match:
                statuses = [s.strip() for s in match.group(1).split(",")]
                return Condition(
                    type="differential-revision-status", operator="is-any-of", value=statuses
                )

        # Affected files conditions
        if "Affected files matches regexp" in text or "Affected files match regexp" in text:
            pattern = self._extract_regexp_pattern(text)
            if pattern:
                return Condition(
                    type="differential-affected-files", operator="matches-regexp", value=pattern
                )

        if "Affected files does not match regexp" in text:
            pattern = self._extract_regexp_pattern(text)
            if pattern:
                return Condition(
                    type="differential-affected-files",
                    operator="does-not-match-regexp",
                    value=pattern,
                )

        if text.startswith("Affected files contains "):
            value = text.replace("Affected files contains ", "", 1)
            return Condition(type="differential-affected-files", operator="contains", value=value)

        if text.startswith("Affected files does not contain "):
            value = text.replace("Affected files does not contain ", "", 1)
            return Condition(
                type="differential-affected-files", operator="does-not-contain", value=value
            )

        # Changed file content conditions
        if text.startswith("Changed file content does not contain "):
            value = text.replace("Changed file content does not contain ", "", 1)
            return Condition(
                type="differential-file-content", operator="does-not-contain", value=value
            )

        if text.startswith("Changed file content contains "):
            value = text.replace("Changed file content contains ", "", 1)
            return Condition(type="differential-file-content", operator="contains", value=value)

        # Reviewers conditions
        if "Reviewers exists" in text:
            return Condition(type="differential-reviewers", operator="exists", value=True)

        if "Reviewers does not exist" in text:
            return Condition(type="differential-reviewers", operator="not-exists", value=True)

        if text.startswith("Reviewers include none of"):
            reviewers = self._extract_handle_names(item)
            return Condition(
                type="differential-reviewers", operator="include-none-of", value=reviewers
            )

        if text.startswith("Reviewers include any of"):
            reviewers = self._extract_handle_names(item)
            return Condition(
                type="differential-reviewers", operator="include-any-of", value=reviewers
            )

        if text.startswith("Reviewers include all of"):
            reviewers = self._extract_handle_names(item)
            return Condition(
                type="differential-reviewers", operator="include-all-of", value=reviewers
            )

        # Author conditions
        if text.startswith("Author is any of"):
            authors = self._extract_handle_names(item)
            return Condition(type="differential-author", operator="is-any-of", value=authors)

        if text.startswith("Author is not any of"):
            authors = self._extract_handle_names(item)
            return Condition(type="differential-author", operator="is-not-any-of", value=authors)

        if text.startswith("Author's projects include none of"):
            projects = self._extract_handle_names(item)
            return Condition(
                type="differential-author-projects", operator="include-none-of", value=projects
            )

        # Project tags conditions
        if text.startswith("Project tags include any of"):
            tags = self._extract_handle_names(item)
            return Condition(
                type="differential-project-tags", operator="include-any-of", value=tags
            )

        if text.startswith("Project tags include none of"):
            tags = self._extract_handle_names(item)
            return Condition(
                type="differential-project-tags", operator="include-none-of", value=tags
            )

        if text.startswith("Project tags include all of"):
            tags = self._extract_handle_names(item)
            return Condition(
                type="differential-project-tags", operator="include-all-of", value=tags
            )

        if text.startswith("Project tags added include any of"):
            tags = self._extract_handle_names(item)
            return Condition(
                type="differential-project-tags-added", operator="include-any-of", value=tags
            )

        if text.startswith("Project tags added include all of"):
            tags = self._extract_handle_names(item)
            return Condition(
                type="differential-project-tags-added", operator="include-all-of", value=tags
            )

        # Revision title condition
        if text.startswith("Revision title contains"):
            # Value is in the text after "contains"
            value = text.replace("Revision title contains", "", 1).strip()
            return Condition(type="differential-title", operator="contains", value=value)

        # Is newly created condition
        if text.startswith("Is newly created is"):
            is_new = "true" in text.lower()
            return Condition(type="differential-is-new", operator="is", value=is_new)

        # Another Herald rule matches
        if text.startswith("Another Herald rule matches:"):
            rule_refs = self._extract_herald_rule_targets(item)
            return Condition(type="herald-rule", operator="matches", value=rule_refs)

        # Generic fallback - log unknown condition types
        return Condition(type="unknown", operator="unknown", value=text)

    def _extract_reviewers(
        self, item: Tag, text: str, prefix: str, blocking: bool
    ) -> list[Reviewer]:
        """Extract reviewers from an "Add reviewers" action item.

        Reviewers are normally rendered as ``phui-handle`` links. When the
        scraping session lacks permission to view a reviewer (e.g. a
        policy-restricted project), Phabricator renders it as plain text such
        as "Restricted Project" with no link. In that case we fall back to the
        action's text value so the reviewer — and the rule — is still retained
        (with an unresolvable target) rather than silently dropped.
        """
        handle_info = self._extract_handle_info(item)
        if handle_info:
            return [
                Reviewer(target=info.name, blocking=blocking, is_group=info.is_group)
                for info in handle_info
            ]

        # No links: recover the plain-text reviewer name(s) after the prefix.
        value = text.split(prefix, 1)[1].strip().rstrip(".").strip()
        if not value:
            return []
        return [
            Reviewer(target=name.strip(), blocking=blocking, is_group=None)
            for name in value.split(",")
            if name.strip()
        ]

    def _extract_handle_names(self, element: Tag) -> list[str]:
        """Extract names from phui-handle links within an element."""
        return [info.name for info in self._extract_handle_info(element)]

    def _extract_herald_rule_targets(self, element: Tag) -> list[str]:
        """Extract target rule ids from an "Another Herald rule matches" condition.

        The markup links to the target rule twice: once in the anchor's
        ``href`` (``/H452``) and once as the leading token of the link text
        (``H452 Blocked by ...``). The id, not the free-text name, is what
        bug 2104334 needs to resolve the reference against ``rules[]``, so it
        is preferred in that order. If neither yields an ``H\\d+`` id (e.g. the
        link is rendered without a usable href on some Phabricator versions),
        fall back to the name so the condition — and the rule — is still
        exported, and log a warning since the value is then not a stable key.
        """
        targets: list[str] = []
        for link in element.find_all("a", class_="phui-handle"):
            href: str = link.get("href", "")  # type: ignore[assignment]
            href_match = HERALD_RULE_ID_PATTERN.match(href.lstrip("/"))
            if href_match:
                targets.append(href_match.group(0))
                continue

            link_text = handle_text(link)
            text_match = HERALD_RULE_ID_PATTERN.match(link_text)
            if text_match:
                targets.append(text_match.group(0))
                continue

            name = link_text.split(" ", 1)[1] if " " in link_text else link_text
            logger.warning(
                f"Could not find a rule id in herald-rule condition link "
                f"(href={href!r}, text={link_text!r}); falling back to the "
                f"name {name!r}"
            )
            targets.append(name)
        return targets

    def _extract_handle_info(self, element: Tag) -> list[HandleInfo]:
        """Extract names and type info from phui-handle links within an element.

        Determines if target is a group (project) or user based on the href:
        - /tag/{slug}/ = group/project (is_group=True)
        - /p/{username}/ = user (is_group=False)
        """
        handles: list[HandleInfo] = []
        for link in element.find_all("a", class_="phui-handle"):
            # Get the text of the link (e.g., "rMOZILLACENTRAL mozilla-central")
            link_text = handle_text(link)
            # For repository links, extract just the readable name
            # Format is "rSHORTNAME readable-name"
            if " " in link_text:
                name = link_text.split(" ", 1)[1]
            else:
                name = link_text

            # Determine if it's a group or user from the href
            href: str = link.get("href", "")  # type: ignore[assignment]
            if href.startswith("/tag/"):
                is_group = True
            elif href.startswith("/p/"):
                is_group = False
            else:
                # Unknown type - fall back to heuristic (contains @ = user)
                is_group = None

            handles.append(HandleInfo(name=name, is_group=is_group))
        return handles

    def _extract_regexp_pattern(self, text: str) -> str | None:
        """Extract regexp pattern from condition text.

        Patterns can be delimited by:
        - @ symbols: @pattern@
        - / symbols: /pattern/
        """
        # Try @ delimiters first
        match = re.search(r"@(.+)@", text)
        if match:
            return match.group(1)
        # Try / delimiters (common in Phabricator)
        match = re.search(r"regexp\s+/(.+)/\s*$", text)
        if match:
            return match.group(1)
        return None

    def _extract_actions(self) -> list[Action]:
        """Extract all actions from the rule."""
        actions: list[Action] = []

        # Find the actions header
        actions_header = None
        for p in self.soup.find_all("p", class_="herald-list-description"):
            text = p.get_text(strip=True)
            if "Take these actions" in text:
                actions_header = p
                break

        if not actions_header:
            return actions

        # Iterate through siblings after the actions header
        for sibling in actions_header.find_next_siblings():
            # Stop if we reach another section (unlikely, but defensive)
            if sibling.name == "p" and "herald-list-description" in (sibling.get("class") or []):
                break

            # Process herald-list-item divs
            if sibling.name == "div" and "herald-list-item" in (sibling.get("class") or []):
                action = self._parse_action_item(sibling)
                if action:
                    actions.append(action)

        return actions

    def _parse_action_item(self, item: Tag) -> Action | None:
        """Parse a single action item div."""
        text = item.get_text(strip=True)

        # Add blocking reviewers
        if "Add blocking reviewers:" in text:
            reviewers = self._extract_reviewers(
                item, text, "Add blocking reviewers:", blocking=True
            )
            return Action(type="add-reviewers", reviewers=reviewers)

        # Add (non-blocking) reviewers
        if text.startswith("Add reviewers:") and "blocking" not in text.lower():
            reviewers = self._extract_reviewers(item, text, "Add reviewers:", blocking=False)
            return Action(type="add-reviewers", reviewers=reviewers)

        # Add subscribers
        if "Add subscribers:" in text:
            subscriber_names = self._extract_handle_names(item)
            return Action(type="add-subscribers", targets=subscriber_names)

        # Add rule author as subscriber
        if "Add rule author as subscriber" in text:
            return Action(type="add-rule-author-subscriber", targets=[])

        # Send email to rule author
        if "Send an email to rule author" in text:
            return Action(type="email-rule-author", targets=[])

        # Do nothing: this is an explicit Herald action, but it has no
        # observable effect, so we don't export it as an Action. We still
        # match the text here (rather than letting it fall through) so it
        # doesn't get mis-reported as an "unknown" action below. A rule
        # whose only action is "Do nothing." is exported with an empty
        # "actions": [] list.
        if text == "Do nothing." or text.startswith("Do nothing"):
            return None

        # Require secure mail
        if "Require mail content" in text and "secure" in text.lower():
            return Action(type="require-secure-mail", targets=[])

        # Add projects
        if text.startswith("Add projects:"):
            project_names = self._extract_handle_names(item)
            return Action(type="add-projects", targets=project_names)

        # Remove projects
        if text.startswith("Remove projects:"):
            project_names = self._extract_handle_names(item)
            return Action(type="remove-projects", targets=project_names)

        # Run build plans
        if text.startswith("Run build plans:"):
            plan_names = self._extract_handle_names(item)
            return Action(type="run-build-plan", targets=plan_names)

        # Add comment
        if text.startswith("Add comment:"):
            comment_text = text.replace("Add comment:", "", 1).strip()
            return Action(type="add-comment", targets=[comment_text])

        # Generic fallback
        return Action(type="unknown", targets=[text])


class ProjectPageParser:
    """Parser for project/group pages to extract membership."""

    def __init__(self, html: str) -> None:
        """Initialize with HTML content."""
        self.html: str = html
        self.soup: BeautifulSoup = BeautifulSoup(html, "lxml")

    def extract_project_info(self) -> dict[str, Any]:
        """
        Extract project information including members.

        Returns:
            Dictionary with project info: {
                'id': 'project-slug',
                'project_id': '171',  # Numeric ID for API/URL use
                'display_name': 'Project Display Name',
                'members': ['user1', 'user2']
            }
        """
        return {
            "id": self._extract_project_slug(),
            "project_id": self._extract_project_id(),
            "display_name": self._extract_project_name(),
            "members": self._extract_members(),
        }

    def _extract_project_id(self) -> str | None:
        """Extract numeric project ID from various page elements.

        Tries multiple approaches to find the project ID:
        1. Members link in sidebar: /project/members/{id}/
        2. Manage link: /project/manage/{id}/
        3. Profile link: /project/profile/{id}/
        4. Subprojects link: /project/subprojects/{id}/
        """
        # Patterns to try, in order of preference
        patterns = [
            r"/project/members/(\d+)/?",
            r"/project/manage/(\d+)/?",
            r"/project/profile/(\d+)/?",
            r"/project/subprojects/(\d+)/?",
        ]

        # Find all links that might contain project ID
        for pattern in patterns:
            for link in self.soup.find_all("a", href=True):
                href: str = link.get("href", "")  # type: ignore[assignment]
                match = re.search(pattern, href)
                if match:
                    project_id = match.group(1)
                    logger.debug(f"Found project ID {project_id} via pattern {pattern}")
                    return project_id

        # Log what links we did find for debugging
        project_links: list = [
            a.get("href")
            for a in self.soup.find_all("a", href=True)
            if str(a.get("href", "")).startswith("/project/")
        ]
        if project_links:
            logger.debug(f"Found project links but no ID: {project_links[:5]}")
        else:
            logger.debug("No /project/ links found on page")

        return None

    def _extract_project_slug(self) -> str:
        """Extract project slug from various page elements.

        Tries multiple approaches:
        1. 'Looks Like' property with tag link
        2. Tag link in breadcrumbs or sidebar
        3. Page title (format: "project-name · Manage")
        """
        # Try to find slug from tag link in "Looks Like" property
        for dt in self.soup.find_all("dt", class_="phui-property-list-key"):
            if "Looks Like" in dt.get_text(strip=True):
                dd = dt.find_next_sibling("dd", class_="phui-property-list-value")
                if dd:
                    tag_link = dd.find("a", href=True)
                    if tag_link:
                        href: str = tag_link.get("href", "")  # type: ignore[assignment]
                        # Extract slug from /tag/{slug}/ pattern
                        if href.startswith("/tag/") and href.endswith("/"):
                            slug = href[5:-1]
                            logger.debug(f"Found slug '{slug}' from 'Looks Like' property")
                            return slug

        # Try to find tag link anywhere on the page
        for link in self.soup.find_all("a", href=True):
            link_href: str = link.get("href", "")  # type: ignore[assignment]
            if link_href.startswith("/tag/") and link_href.endswith("/"):
                slug = link_href[5:-1]
                # Skip generic tags that aren't project names
                if slug and not slug.startswith("_"):
                    logger.debug(f"Found slug '{slug}' from tag link")
                    return slug

        # Fallback: extract from page title (format: "project-name · Manage")
        logger.debug("No tag link found, falling back to title")
        title = self.soup.find("title")
        if title:
            title_text: str = title.get_text(strip=True)
            if " · " in title_text:
                slug = title_text.split(" · ")[0]
                logger.debug(f"Extracted slug '{slug}' from title")
                return slug

        logger.debug("Could not extract project slug, returning default")
        return "unknown-project"

    def _extract_project_name(self) -> str:
        """Extract project display name from page title."""
        title = self.soup.find("title")
        if title:
            title_text: str = title.get_text(strip=True)
            # Title format: "project-name · Manage" or similar
            if " · " in title_text:
                return title_text.split(" · ")[0]
            return title_text

        # Fallback: try breadcrumbs
        logger.debug("No title found, falling back to breadcrumbs")
        breadcrumbs = self.soup.find_all("span", class_="phui-crumb-name")
        if len(breadcrumbs) >= 2:
            crumb_text: str = breadcrumbs[-2].get_text(strip=True)
            return crumb_text.strip()

        logger.debug("Could not extract project name, returning default")
        return "Unknown Project"

    def _extract_members(self) -> list[str]:
        """Extract list of project members by parsing timeline events.

        Processes "added a member" and "removed a member" events chronologically
        to compute the current membership list.
        """
        members: set[str] = set()

        timeline = self.soup.find("div", class_="phui-timeline-view")
        if not timeline:
            logger.debug("No timeline found, returning empty members list")
            return []

        for title_div in timeline.find_all("div", class_="phui-timeline-title"):
            text = title_div.get_text(" ", strip=True)

            if "added a member:" in text:
                member = self._extract_member_from_event(title_div)
                if member:
                    members.add(member)
                    logger.debug(f"Added member: {member}")
            elif "removed a member:" in text:
                member = self._extract_member_from_event(title_div)
                if member:
                    members.discard(member)
                    logger.debug(f"Removed member: {member}")

        logger.debug(f"Extracted {len(members)} members from timeline")
        return sorted(members)

    def _extract_member_from_event(self, element: Tag) -> str | None:
        """Extract the member username from an add/remove event.

        The event contains two person links: the actor and the target.
        The target (member being added/removed) is the second link.
        """
        person_links = element.find_all("a", class_="phui-link-person")
        if len(person_links) >= 2:
            member: str = handle_text(person_links[1])
            return member
        return None


class ProjectMembersPageParser:
    """Parser for project members list page (/project/members/{id}/).

    This parser extracts the authoritative list of current project members
    from the dedicated members page, rather than computing membership from
    timeline events.
    """

    def __init__(self, html: str) -> None:
        """Initialize with HTML content."""
        self.html: str = html
        self.soup: BeautifulSoup = BeautifulSoup(html, "lxml")

    def extract_members(self) -> list[str]:
        """Extract list of current project members.

        Returns:
            List of usernames who are currently members of the project.
        """
        members: list[str] = []

        # Look for member cards with profile links: <a href="/p/{username}/" class="phui-oi-link">
        # The members page shows a list of user cards in a phui-oi-list-view
        member_links = self.soup.find_all("a", class_="phui-oi-link", href=re.compile(r"^/p/"))
        for link in member_links:
            href: str = link.get("href", "")  # type: ignore[assignment]
            # Extract username from /p/{username}/
            if href.startswith("/p/") and href.endswith("/"):
                username = href[3:-1]  # Remove "/p/" prefix and "/" suffix
                if username and username not in members:
                    members.append(username)

        logger.debug(f"Extracted {len(members)} members from members page")
        return sorted(members)

    def has_pagination(self) -> bool:
        """Check if the members list has pagination.

        Returns:
            True if there are more pages of members.
        """
        pager = self.soup.find("div", class_="phui-pager-view")
        if not pager:
            return False
        # Check for "Next" link
        for link in pager.find_all("a"):
            if link.string and "Next" in link.string:
                return True
        return False

    def get_next_page_url(self) -> str | None:
        """Get URL for the next page of members if pagination exists.

        Returns:
            URL for the next page, or None if no next page.
        """
        pager = self.soup.find("div", class_="phui-pager-view")
        if not pager:
            return None
        for link in pager.find_all("a"):
            if link.string and "Next" in link.string:
                href: str = link.get("href", "")  # type: ignore[assignment]
                return href
        return None
