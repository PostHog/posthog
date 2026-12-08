import os
import re
import sys
import json
import shlex
import base64
import shutil
import signal
import string
import hashlib
import tempfile
import subprocess
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse, urlsplit, urlunsplit

DOCS_SOURCE_EXTENSIONS = (".md", ".mdx")
MIN_QUOTE_CHARACTERS = 12
DIFF_LINE_MARKER_PATTERN = re.compile(r"^[+\- ]", re.MULTILINE)
CODE_FENCE = "`" * 3
FRONTMATTER_FENCE = "---"
IMPORT_PREFIX = "import "
ESM_IMPORT_SOURCE_PATTERN = re.compile(r"""\sfrom\s+["'][^"']+["'];?$""")
HEADING_PATTERN = re.compile(r"#{1,6}\s")
HEADING_CLAIM_PATTERN = re.compile(r"\]\(|\]\[|<a\s|<code>|`|\d")
SELF_CLOSING_COMPONENT_PATTERN = re.compile(r"<[A-Z][\w.]*\s*/>")
MAX_BLOCK_WORDS = 80
MAX_BLOCK_VERSIONS = 2
VERSION_PATTERN = re.compile(r"\bv?\d+\.\d+\.\d+\b")
LIST_ITEM_PATTERN = re.compile(r"\s*(?:\d+[.)]|[-*+])\s")
NON_PROSE_LINE_PREFIXES = ("|", "<", "{", "export ")
BLOCKQUOTE_MARKER_PATTERN = re.compile(r"^\s*(?:>\s?)+")
LINK_TARGET_PATTERN = re.compile(r"\]\([^)]*\)|https?://\S+")
CODE_FENCE_PATTERN = re.compile(r"^\s*(?P<marker>`{3,}|~{3,})(?P<info>.*)$")
SOURCE_DIFF_ATTACHMENT_NAME = "knowledge-writer-source.diff"
SOURCE_FILE_HEADER = "==> {path} <=="
SOURCE_FILE_HEADER_PATTERN = re.compile(r"^==> [^\n]+ <==$", re.MULTILINE)
PRERELEASE_SUFFIX = r"[._~-]?(?i:alpha|beta|rc|dev|pre|preview|next|canary|nightly|snapshot|[abc])(?![A-Za-z])"
PRERELEASE_TAIL_PART = r"[.+_~-]?[0-9A-Za-z]+"
OPTIONAL_PRERELEASE_TAIL = rf"(?:{PRERELEASE_SUFFIX}(?:{PRERELEASE_TAIL_PART})*+)?"
MAGNITUDE_LETTER = r"[A-Za-z](?![A-Za-z]|[._~-]?\d)"
MAX_TAIL_PARTS_FOR_A_LINEAR_SCAN = 8
BOUNDED_PRERELEASE_TAIL = (
    rf"(?:(?!{MAGNITUDE_LETTER}){PRERELEASE_SUFFIX}"
    rf"(?:{PRERELEASE_TAIL_PART}){{0,{MAX_TAIL_PARTS_FOR_A_LINEAR_SCAN}}}+)?"
)
STATED_VERSION_PATTERN = re.compile(rf"\bv?(\d+\.\d+\.\d+(?:\.\d+)*+{OPTIONAL_PRERELEASE_TAIL})")
BARE_TWO_PART_NUMBER = r"(?<![\d.])\d+\.\d+(?!\.?\d)"
TWO_PART_NUMBER = rf"{BARE_TWO_PART_NUMBER}{OPTIONAL_PRERELEASE_TAIL}"
TWO_PART_NUMBER_PATTERN = re.compile(TWO_PART_NUMBER)
LISTED_TWO_PART_NUMBERS = rf"{TWO_PART_NUMBER}(?:\s*(?:,\s*)?(?:(?:and|or)\s+)?{TWO_PART_NUMBER})*+"
MARKED_TWO_PART_VERSION_PATTERN = re.compile(
    r"(?:(?<![A-Za-z0-9])[vV]|\b(?i:versions?|releases?)\s+|(?:[<>=~!]=|~>|\^)\s*"
    r"|(?<![A-Za-z0-9+#.])(?=[a-z0-9+#.]*[A-Z])[A-Za-z0-9+#.]++\s+|`\s+)"
    rf"({LISTED_TWO_PART_NUMBERS})"
    rf"|({BARE_TWO_PART_NUMBER}{BOUNDED_PRERELEASE_TAIL})(?=\+(?!\d)|\s+(?:or|and)\s+(?:later|newer)\b)"
)
STATED_TWO_PART_NUMBER_PATTERN = re.compile(
    rf"({TWO_PART_NUMBER}|(?<![\d.])\d++\.\d++(?=(?:\.\d+)++(?!{PRERELEASE_SUFFIX})))"
)
HARNESS_FOLDER = ".posthog"
START_ARGUMENT = "start"
WRITER_QUOTES_PATH = ".git/writer-quotes.json"
COMPANION_PATHS = frozenset({"vercel.json", "src/navs/index.js"})
RULES_FILE_NAMES = frozenset({"AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md"})
ENFORCER_TIMEOUT_SECONDS = 300
ENFORCER_OUTPUT_TAIL_LINES = 20
ENFORCER_INSTALL_MARKER_PREFIX = ".git/writer-enforcer-install-"
PRE_COMMIT_VERSION = "4.7.0"
PRE_COMMIT_CONFIG_PATH = ".pre-commit-config.yaml"
COREPACK_VERSION = "0.36.0"
LINT_STAGED_RUN = ("node_modules/.bin/lint-staged", "--no-stash")
MISSING_TOOL_PATTERN = re.compile(r"Executable `[^`]+` not found|\bENOENT\b|command not found")
ENFORCER_SECRET_NAME_PATTERN = re.compile(r"TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY|CREDENTIAL", re.IGNORECASE)
ENFORCER_INHERITED_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "TZ",
        "TMPDIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "REQUESTS_CA_BUNDLE",
    }
)
ENFORCER_INHERITED_PREFIXES = ("LC_", "XDG_", "npm_config_", "NPM_CONFIG_", "COREPACK_", "PNPM_", "UV_", "PIP_")
LOCKFILE_BY_PACKAGE_MANAGER = {"pnpm": "pnpm-lock.yaml", "yarn": "yarn.lock", "npm": "package-lock.json"}
MAX_COMPANION_PATCH_CHARACTERS = 16_384
PAGE_CHANGING_STATUSES = frozenset({"added", "removed"})
SITE_PATH_PATTERN = re.compile(r"/(?![/\\])[^\s\\\x00-\x1f\x7f]*")
INDEX_FILE_STEMS = frozenset({"index", "readme"})
ROUTE_GROUP_SEGMENT_PATTERN = re.compile(r"^\(.*\)$")
NAV_LINE_TOKEN_PATTERN = re.compile(
    r"""\s*(?:(?P<punctuation>[\[\]{},])|(?P<key_quote>["']?)(?P<key>[A-Za-z_]\w*)(?P=key_quote)\s*:|'(?P<single>[^'\\]*)'|"(?P<double>[^"\\]*)"|(?P<scalar>true|false|-?\d+)(?![\w.]))"""
)
NAV_LINK_KEYS = frozenset({"url", "to", "href", "link"})
NAV_VALUE_OPENERS = frozenset({"[", "{"})
NAV_LINK_PAIR_PATTERN = re.compile(
    rf"""(?<![\w$])(?P<key_quote>["']?)(?:{"|".join(map(re.escape, sorted(NAV_LINK_KEYS)))})(?P=key_quote)\s*:\s*(?:'(?P<single>[^'\\]*)'|"(?P<double>[^"\\]*)")"""
)
HUNK_HEADER_PATTERN = re.compile(
    r"@@ -(?P<base_start>\d{1,9})(?:,(?P<base_length>\d{1,9}))? \+(?P<head_start>\d{1,9})(?:,(?P<head_length>\d{1,9}))? @@"
)
NO_FINAL_NEWLINE_MARKER = "\\ No newline at end of file"
OPENING_BRACKETS = frozenset("{[(")
OPENING_BRACKET_BY_CLOSING = {"}": "{", "]": "[", ")": "("}
STRING_QUOTES = frozenset("'\"`")
REDIRECT_KEYS = frozenset({"source", "destination", "permanent", "statusCode"})
LITERAL_PATH_PATTERN = re.compile(r"[A-Za-z0-9_\-./]*(?::ext\(\\\.md\)\?)?")
PAGE_PATH_CONTINUATION_CHARACTERS = frozenset(f"{string.ascii_letters}{string.digits}_-/")


def page_segments(source_path: str) -> list[str]:
    return route_segments(source_path.rsplit(".", 1)[0])


def route_segments(page_path: str) -> list[str]:
    segments = [
        segment for segment in page_path.split("/") if segment and not ROUTE_GROUP_SEGMENT_PATTERN.match(segment)
    ]
    if segments and segments[-1].lower() in INDEX_FILE_STEMS:
        return segments[:-1]
    return segments


def docs_page_key(path: str, docs_folder: str) -> str | None:
    if not path.endswith(DOCS_SOURCE_EXTENSIONS) or not path.startswith(f"{docs_folder}/"):
        return None
    page_key = "/".join(route_segments(without_docs_extension(path.removeprefix(f"{docs_folder}/"))))
    return page_key or None


def without_docs_extension(token: str) -> str:
    for extension in DOCS_SOURCE_EXTENSIONS:
        token = token.removesuffix(extension)
    return token


def nav_line_links(line: str) -> tuple[str, ...] | None:
    code, position, previous_kind, pending_key = line.rstrip(), 0, "start", None
    links: list[str] = []
    while position < len(code):
        token = NAV_LINE_TOKEN_PATTERN.match(code, position)
        if token is None or token.end() == position:
            return None
        position = token.end()
        current_kind = nav_token_kind(token)
        if not can_follow(previous_kind, current_kind):
            return None
        link = string_literal(token)
        if pending_key in NAV_LINK_KEYS and link is None:
            return None
        if pending_key in NAV_LINK_KEYS and link is not None:
            links.append(link)
        previous_kind, pending_key = current_kind, token.group("key")
    if pending_key in NAV_LINK_KEYS:
        return None
    return tuple(links)


@dataclass(frozen=True, slots=True, kw_only=True)
class PatchHunk:
    tag: str
    base_start: int
    base_end: int
    head_start: int
    head_end: int


EQUAL_START_HUNK = PatchHunk(tag="equal", base_start=0, base_end=0, head_start=0, head_end=0)


@dataclass(frozen=True, slots=True, kw_only=True)
class NavEntryEdit:
    line_number: int
    line: str
    is_base_line: bool


def nav_entry_edits_outside_pages(
    base_text: str | None, head_text: str | None, patch: str, page_paths: frozenset[str]
) -> tuple[NavEntryEdit, ...] | None:
    if base_text is None or head_text is None:
        return None
    base_nav, head_nav = read_nav_text(base_text, page_paths), read_nav_text(head_text, page_paths)
    hunks = patch_hunks(patch, base_nav.lines, head_nav.lines)
    if hunks is None:
        return None
    edits = (
        hunk_edit_outside_page_entries(hunks, hunk_index, base_nav, head_nav)
        for hunk_index, hunk in enumerate(hunks)
        if hunk.tag != "equal"
    )
    return tuple(dict.fromkeys(edit for edit in edits if edit is not None))


@dataclass(frozen=True, slots=True, kw_only=True)
class NavText:
    text: str
    lines: list[str]
    line_starts: list[int]
    object_by_position: list[int | None]
    array_separator_positions: frozenset[int]
    parent_by_object: dict[int, int | None]
    end_by_object: dict[int, int]
    linked_entry_by_object: dict[int, int | None]
    objects_linking_pages: frozenset[int]


@dataclass(frozen=True, slots=True, kw_only=True)
class NavObjects:
    object_by_position: list[int | None]
    array_separator_positions: frozenset[int]
    parent_by_object: dict[int, int | None]
    end_by_object: dict[int, int]


def read_nav_text(text: str, page_paths: frozenset[str]) -> NavText:
    objects = nav_objects(text)
    object_by_position, parent_by_object = objects.object_by_position, objects.parent_by_object
    links = list(NAV_LINK_PAIR_PATTERN.finditer(text))
    objects_with_links = frozenset(owner for link in links if (owner := object_by_position[link.start()]) is not None)
    return NavText(
        text=text,
        lines=text.split("\n"),
        line_starts=[0, *(newline.end() for newline in re.finditer("\n", text)), len(text)],
        object_by_position=object_by_position,
        array_separator_positions=objects.array_separator_positions,
        parent_by_object=parent_by_object,
        end_by_object=objects.end_by_object,
        linked_entry_by_object=linked_entries(parent_by_object, objects_with_links),
        objects_linking_pages=frozenset(
            owner
            for link in links
            if links_page(string_literal(link), page_paths) and (owner := object_by_position[link.start()]) is not None
        ),
    )


def patch_hunks(patch: str, base_lines: list[str], head_lines: list[str]) -> list[PatchHunk] | None:
    hunks: list[PatchHunk] = []
    base_cursor, head_cursor = 0, 0
    base_end, head_end = content_line_count(base_lines), content_line_count(head_lines)
    previous_marker = ""
    is_base_marked, is_head_marked = False, False
    for patch_line in patch.removesuffix("\n").split("\n") if patch else []:
        if patch_line == NO_FINAL_NEWLINE_MARKER:
            marks_base, marks_head = previous_marker in (" ", "-"), previous_marker in (" ", "+")
            if not (marks_base or marks_head):
                return None
            if marks_base and (is_base_marked or base_cursor != base_end):
                return None
            if marks_head and (is_head_marked or head_cursor != head_end):
                return None
            is_base_marked, is_head_marked = is_base_marked or marks_base, is_head_marked or marks_head
            previous_marker = NO_FINAL_NEWLINE_MARKER
            continue
        header = HUNK_HEADER_PATTERN.match(patch_line)
        marker, content = patch_line[:1], patch_line[1:]
        previous_marker = "@" if header is not None else marker
        if header is not None:
            base_start = hunk_start(header["base_start"], header["base_length"])
            head_start = hunk_start(header["head_start"], header["head_length"])
            if not is_unchanged_run(base_lines, base_cursor, base_start, head_lines, head_cursor, head_start):
                return None
            base_cursor, head_cursor = base_start, head_start
            extend_hunks(hunks, is_change=False, base_end=base_cursor, head_end=head_cursor)
            continue
        is_base_line = marker in (" ", "-")
        is_head_line = marker in (" ", "+")
        if not (is_base_line or is_head_line):
            return None
        if is_base_line and (base_cursor >= len(base_lines) or base_lines[base_cursor] != content):
            return None
        if is_head_line and (head_cursor >= len(head_lines) or head_lines[head_cursor] != content):
            return None
        base_cursor, head_cursor = base_cursor + is_base_line, head_cursor + is_head_line
        extend_hunks(hunks, is_change=marker != " ", base_end=base_cursor, head_end=head_cursor)
    if not is_unchanged_run(base_lines, base_cursor, base_end, head_lines, head_cursor, head_end):
        return None
    if not are_final_newlines_described(
        base_lines,
        head_lines,
        is_tail_unchanged=base_cursor < base_end,
        is_base_marked=is_base_marked,
        is_head_marked=is_head_marked,
    ):
        return None
    extend_hunks(hunks, is_change=False, base_end=base_end, head_end=head_end)
    return hunks


def are_final_newlines_described(
    base_lines: list[str], head_lines: list[str], *, is_tail_unchanged: bool, is_base_marked: bool, is_head_marked: bool
) -> bool:
    if is_tail_unchanged:
        return lacks_final_newline(base_lines) == lacks_final_newline(head_lines)
    return (is_base_marked, is_head_marked) == (lacks_final_newline(base_lines), lacks_final_newline(head_lines))


def lacks_final_newline(lines: list[str]) -> bool:
    return lines[-1] != "" if lines else False


def hunk_start(start: str, length: str | None) -> int:
    return int(start) if length == "0" else int(start) - 1


def content_line_count(lines: list[str]) -> int:
    return len(lines) - 1 if lines and lines[-1] == "" else len(lines)


def is_unchanged_run(
    base_lines: list[str], base_start: int, base_end: int, head_lines: list[str], head_start: int, head_end: int
) -> bool:
    if base_start > base_end or base_end - base_start != head_end - head_start:
        return False
    return base_lines[base_start:base_end] == head_lines[head_start:head_end]


def extend_hunks(hunks: list[PatchHunk], *, is_change: bool, base_end: int, head_end: int) -> None:
    previous = hunks[-1] if hunks else EQUAL_START_HUNK
    base_start, head_start = previous.base_end, previous.head_end
    if hunks and (previous.tag != "equal") == is_change:
        hunks.pop()
        base_start, head_start = previous.base_start, previous.head_start
    if base_end == base_start and head_end == head_start:
        return
    tag = hunk_tag(is_change, base_end - base_start, head_end - head_start)
    hunks.append(PatchHunk(tag=tag, base_start=base_start, base_end=base_end, head_start=head_start, head_end=head_end))


def hunk_tag(is_change: bool, base_line_count: int, head_line_count: int) -> str:
    if not is_change:
        return "equal"
    if base_line_count and head_line_count:
        return "replace"
    return "delete" if base_line_count else "insert"


def linked_entries(
    parent_by_object: dict[int, int | None], objects_with_links: frozenset[int]
) -> dict[int, int | None]:
    linked_entry_by_object: dict[int, int | None] = {}
    for nav_object, parent in parent_by_object.items():
        inherited = linked_entry_by_object[parent] if parent is not None else None
        linked_entry_by_object[nav_object] = nav_object if nav_object in objects_with_links else inherited
    return linked_entry_by_object


def hunk_edit_outside_page_entries(
    hunks: Sequence[PatchHunk], hunk_index: int, base_nav: NavText, head_nav: NavText
) -> NavEntryEdit | None:
    hunk = hunks[hunk_index]
    base_start, base_end, head_start, head_end = hunk.base_start, hunk.base_end, hunk.head_start, hunk.head_end
    if hunk.tag == "replace":
        return first_edit_outside_page_entries(
            head_nav, head_start, head_end, is_replacement=True, is_base=False
        ) or first_edit_outside_page_entries(base_nav, base_start, base_end, is_replacement=True, is_base=True)
    is_deletion = hunk.tag == "delete"
    nav, start, end = (base_nav, base_start, base_end) if is_deletion else (head_nav, head_start, head_end)
    previous_hunk = hunks[hunk_index - 1] if hunk_index > 0 else EQUAL_START_HUNK
    next_hunk = (
        hunks[hunk_index + 1]
        if hunk_index + 1 < len(hunks)
        else PatchHunk(tag="equal", base_start=0, base_end=len(nav.lines), head_start=0, head_end=len(nav.lines))
    )
    lowest_start = previous_hunk.base_start if is_deletion else previous_hunk.head_start
    highest_end = next_hunk.base_end if is_deletion else next_hunk.head_end
    slid_starts = slid_line_starts(nav.lines, start, end, lowest_start, highest_end)
    if is_any_window_inside_page_entries(nav, slid_starts, end - start):
        return None
    return first_edit_outside_page_entries(nav, start, end, is_replacement=False, is_base=is_deletion)


def slid_line_starts(lines: list[str], start: int, end: int, lowest_start: int, highest_end: int) -> range:
    upper_start, upper_end = start, end
    while upper_start > lowest_start and lines[upper_start - 1] == lines[upper_end - 1]:
        upper_start, upper_end = upper_start - 1, upper_end - 1
    lower_start, lower_end = start, end
    while lower_end < highest_end and lines[lower_start] == lines[lower_end]:
        lower_start, lower_end = lower_start + 1, lower_end + 1
    return range(upper_start, lower_start + 1)


@dataclass(frozen=False, slots=True, kw_only=True)
class EntryWindow:
    nav: NavText
    is_replacement: bool
    start: int
    end: int
    edited_count_by_object: Counter[int | None]
    outside_object_count: int = 0

    def include_next_line(self) -> None:
        self.move(edited_object_counts(self.nav, self.end), start=self.start, end=self.end + 1, sign=1)

    def drop_first_line(self) -> None:
        self.move(edited_object_counts(self.nav, self.start), start=self.start + 1, end=self.end, sign=-1)

    def move(self, touched: Counter[int | None], *, start: int, end: int, sign: int) -> None:
        outside_before = sum(self.is_outside(edited_object) for edited_object in touched)
        self.start, self.end = start, end
        for edited_object, count in touched.items():
            self.edited_count_by_object[edited_object] += sign * count
        outside_after = sum(self.is_outside(edited_object) for edited_object in touched)
        self.outside_object_count += outside_after - outside_before

    def is_outside(self, edited_object: int | None) -> bool:
        if self.edited_count_by_object[edited_object] <= 0:
            return False
        return not is_page_entry_edit(self.nav, edited_object, self.start, self.end, is_replacement=self.is_replacement)


def is_any_window_inside_page_entries(nav: NavText, slid_starts: range, line_count: int) -> bool:
    window = EntryWindow(
        nav=nav, is_replacement=False, start=slid_starts.start, end=slid_starts.start, edited_count_by_object=Counter()
    )
    for _ in range(line_count):
        window.include_next_line()
    if window.outside_object_count == 0:
        return True
    for _ in slid_starts[1:]:
        window.include_next_line()
        window.drop_first_line()
        if window.outside_object_count == 0:
            return True
    return False


def edited_object_counts(nav: NavText, line_index: int) -> Counter[int | None]:
    return Counter(
        nav.object_by_position[position]
        for position in range(nav.line_starts[line_index], nav.line_starts[line_index + 1])
        if is_edited_position(nav, position)
    )


def is_edited_position(nav: NavText, position: int) -> bool:
    return not nav.text[position].isspace() and position not in nav.array_separator_positions


def first_edit_outside_page_entries(
    nav: NavText, start: int, end: int, *, is_replacement: bool, is_base: bool
) -> NavEntryEdit | None:
    outside_position = next(
        (
            position
            for position in range(nav.line_starts[start], nav.line_starts[end])
            if is_edited_position(nav, position)
            and not is_page_entry_edit(nav, nav.object_by_position[position], start, end, is_replacement=is_replacement)
        ),
        None,
    )
    if outside_position is None:
        return None
    line_index = bisect_right(nav.line_starts, outside_position) - 1
    return NavEntryEdit(line_number=line_index + 1, line=nav.lines[line_index].strip(), is_base_line=is_base)


def is_page_entry_edit(nav: NavText, edited_object: int | None, start: int, end: int, *, is_replacement: bool) -> bool:
    if edited_object is None:
        return False
    linked_entry = nav.linked_entry_by_object[edited_object]
    if linked_entry in nav.objects_linking_pages:
        return True
    if linked_entry == edited_object or (linked_entry is not None and is_replacement):
        return False
    return nav.line_starts[start] <= edited_object and nav.end_by_object[edited_object] < nav.line_starts[end]


def nav_objects(text: str) -> NavObjects:
    object_by_position: list[int | None] = []
    array_separator_positions: set[int] = set()
    parent_by_object: dict[int, int | None] = {}
    end_by_object: dict[int, int] = {}
    open_brackets: list[tuple[str, int]] = []
    open_objects: list[int] = []
    position = 0
    while position < len(text):
        character = text[position]
        if character == "{":
            parent_by_object[position] = open_objects[-1] if open_objects else None
            end_by_object[position] = len(text)
            open_objects.append(position)
        if character in OPENING_BRACKETS:
            open_brackets.append((character, position))
        innermost = open_brackets[-1] if open_brackets else None
        if character == "," and innermost is not None and innermost[0] != "{":
            array_separator_positions.add(position)
        span_end = literal_end(text, position)
        object_by_position.extend([open_objects[-1] if open_objects else None] * (span_end - position))
        if innermost is not None and innermost[0] == OPENING_BRACKET_BY_CLOSING.get(character):
            close_bracket(innermost, open_brackets, open_objects, end_by_object, position)
        position = span_end
    return NavObjects(
        object_by_position=object_by_position,
        array_separator_positions=frozenset(array_separator_positions),
        parent_by_object=parent_by_object,
        end_by_object=end_by_object,
    )


def close_bracket(
    innermost: tuple[str, int],
    open_brackets: list[tuple[str, int]],
    open_objects: list[int],
    end_by_object: dict[int, int],
    position: int,
) -> None:
    open_brackets.pop()
    if innermost[0] != "{":
        return
    end_by_object[innermost[1]] = position
    open_objects.pop()


def literal_end(text: str, position: int) -> int:
    character = text[position]
    if character in STRING_QUOTES:
        return string_end(text, position)
    if text.startswith("//", position):
        line_end = text.find("\n", position)
        return len(text) if line_end == -1 else line_end
    if text.startswith("/*", position):
        comment_end = text.find("*/", position + 2)
        return len(text) if comment_end == -1 else comment_end + 2
    return position + 1


def string_end(text: str, position: int) -> int:
    quote, cursor = text[position], position + 1
    while cursor < len(text) and text[cursor] != quote:
        cursor += 2 if text[cursor] == "\\" else 1
    return min(cursor + 1, len(text))


def nav_token_kind(token: re.Match) -> str:
    if token.group("punctuation") is not None:
        return token.group("punctuation")
    if token.group("key") is not None:
        return "key"
    return "value"


def can_follow(previous: str, current: str) -> bool:
    if previous in ("value", "]", "}"):
        return current in (",", "]", "}")
    if previous == "key":
        return current == "value" or current in NAV_VALUE_OPENERS
    return current != ","


def string_literal(token: re.Match) -> str | None:
    return token.group("single") if token.group("single") is not None else token.group("double")


def links_page(literal: str | None, page_paths: frozenset[str]) -> bool:
    return literal is not None and literal.split("#", 1)[0] in page_paths


def names_page(path: object, page_paths: frozenset[str], longest_page_path_length: int) -> bool:
    if not isinstance(path, str):
        return False
    prefix_ends = range(min(len(path), longest_page_path_length) + 1)
    return any(
        path[:prefix_end] in page_paths
        for prefix_end in prefix_ends
        if prefix_end == len(path) or path[prefix_end] not in PAGE_PATH_CONTINUATION_CHARACTERS
    )


def is_literal_site_redirect(redirect: object, docs_url_path: str) -> bool:
    if not isinstance(redirect, dict) or not set(redirect) <= REDIRECT_KEYS:
        return False
    source, destination = redirect.get("source"), redirect.get("destination")
    if not isinstance(source, str) or not isinstance(destination, str):
        return False
    if not source.startswith(docs_url_path) or not destination.startswith(docs_url_path) or "\\" in destination:
        return False
    return LITERAL_PATH_PATTERN.fullmatch(source) is not None


def removed_redirects_naming_no_page(
    base_text: str | None,
    head_text: str | None,
    page_paths: frozenset[str],
    removed_page_paths: frozenset[str],
    docs_url_path: str,
) -> tuple[dict, ...] | None:
    base, head = parsed_json_object(base_text), parsed_json_object(head_text)
    if base is None or head is None:
        return None
    if {key: value for key, value in base.items() if key != "redirects"} != {
        key: value for key, value in head.items() if key != "redirects"
    }:
        return None
    base_redirects, head_redirects = base.get("redirects", []), head.get("redirects", [])
    if not isinstance(base_redirects, list) or not isinstance(head_redirects, list):
        return None
    base_rules, head_rules = canonical_rules(base_redirects), canonical_rules(head_redirects)
    removed, added = Counter(base_rules) - Counter(head_rules), Counter(head_rules) - Counter(base_rules)
    if without_rules(base_rules, removed) != without_rules(head_rules, added):
        return None
    removed_redirects = [json.loads(rule) for rule in removed.elements()]
    added_redirects = [json.loads(rule) for rule in added.elements()]
    if not all(
        is_literal_site_redirect(redirect, docs_url_path) for redirect in [*removed_redirects, *added_redirects]
    ):
        return None
    longest_page_path_length = max(map(len, page_paths), default=0)
    if not all(
        names_page(redirect["source"], removed_page_paths, longest_page_path_length) for redirect in added_redirects
    ):
        return None
    return tuple(
        redirect
        for redirect in removed_redirects
        if not names_page(redirect["source"], page_paths, longest_page_path_length)
        and not names_page(redirect["destination"], page_paths, longest_page_path_length)
    )


def canonical_rules(redirects: list) -> list[str]:
    return [json.dumps(redirect, sort_keys=True) for redirect in redirects]


def without_rules(rules: list[str], dropped: Counter[str]) -> list[str]:
    left_to_drop, kept = Counter(dropped), []
    for rule in rules:
        if left_to_drop[rule] > 0:
            left_to_drop[rule] -= 1
            continue
        kept.append(rule)
    return kept


def parsed_json_object(text: str | None) -> dict | None:
    if text is None:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass(frozen=True, slots=True, kw_only=True)
class CompanionCheck:
    refusal: str | None
    flags: tuple[str, ...]
    rules_flags: tuple[str, ...] = ()
    refused_path: str | None = None

    @property
    def all_flags(self) -> tuple[str, ...]:
        return (*self.rules_flags, *self.flags)


def companion_refused(refused_path: str) -> CompanionCheck:
    return CompanionCheck(refusal="changed_paths_outside_docs", flags=(), refused_path=refused_path)


def companion_check(
    changed_files: list[dict],
    docs_folders: tuple[str, ...],
    docs_url_path: str,
    base_texts: Mapping[str, str | None],
    head_texts: Mapping[str, str | None],
) -> CompanionCheck:
    companion_files = [
        changed_file for changed_file in changed_files if not is_docs_path(changed_file["filename"], docs_folders)
    ]
    rules_flags = [
        f"{changed_file['filename']}: edits a rules file that agents follow"
        for changed_file in changed_files
        if is_rules_file(changed_file["filename"])
    ]
    if not companion_files:
        return CompanionCheck(refusal=None, flags=(), rules_flags=tuple(rules_flags))
    folders_with_rules = rules_folders(changed_files, docs_folders)
    unlisted_companion = next(
        (changed_file for changed_file in companion_files if not is_listed_companion(changed_file, folders_with_rules)),
        None,
    )
    if unlisted_companion is not None:
        return companion_refused(unlisted_companion["filename"])
    page_paths = frozenset(f"{docs_url_path}{page_key}" for page_key in changed_page_keys(changed_files, docs_folders))
    removed_page_paths = frozenset(
        f"{docs_url_path}{page_key}"
        for page_key in changed_page_keys(changed_files, docs_folders, statuses=frozenset({"removed"}))
    )
    flags = (
        []
        if page_paths
        else [
            f"{changed_file['filename']}: edited, but this change adds or removes no page"
            for changed_file in companion_files
            if not is_rules_file(changed_file["filename"])
        ]
    )
    for changed_file in companion_files:
        filename = changed_file["filename"]
        base_text, head_text = base_texts.get(filename), head_texts.get(filename)
        if is_companion_edit_too_large(changed_file, base_text, head_text):
            return companion_refused(filename)
        if is_rules_file(filename):
            continue
        file_flags = (
            redirect_flags(filename, base_text, head_text, page_paths, removed_page_paths, docs_url_path)
            if filename.endswith(".json")
            else nav_flags(filename, base_text, head_text, changed_file["patch"], page_paths)
        )
        if file_flags is None:
            return companion_refused(filename)
        flags.extend(file_flags)
    return CompanionCheck(refusal=None, flags=tuple(dict.fromkeys(flags)), rules_flags=tuple(rules_flags))


def is_companion_edit_too_large(changed_file: dict, base_text: str | None, head_text: str | None) -> bool:
    return (
        len(changed_file.get("patch") or "") > MAX_COMPANION_PATCH_CHARACTERS
        or len(head_text or "") > len(base_text or "") + MAX_COMPANION_PATCH_CHARACTERS
    )


def nav_flags(
    filename: str, base_text: str | None, head_text: str | None, patch: str, page_paths: frozenset[str]
) -> list[str] | None:
    links_by_line = [nav_line_links(line) for line in changed_lines(patch)]
    if any(links is None for links in links_by_line):
        return None
    if not all(is_site_path(link) for links in links_by_line for link in links or ()):
        return None
    edits = nav_entry_edits_outside_pages(base_text, head_text, patch, page_paths)
    if edits is None:
        return None
    unchanged_page_links = dict.fromkeys(
        link for links in links_by_line for link in links or () if not links_page(link, page_paths)
    )
    return [
        *(
            f"{filename}: changes a link to {link}, which is not a page this change adds or removes"
            for link in unchanged_page_links
        ),
        *(nav_entry_flag(filename, edit) for edit in edits),
    ]


def is_site_path(link: str) -> bool:
    return SITE_PATH_PATTERN.fullmatch(link) is not None


def nav_entry_flag(filename: str, edit: NavEntryEdit) -> str:
    when = " before this change" if edit.is_base_line else ""
    return f"{filename} line {edit.line_number}{when}: edits a nav entry that links no page this change adds or removes: {edit.line}"


def redirect_flags(
    filename: str,
    base_text: str | None,
    head_text: str | None,
    page_paths: frozenset[str],
    removed_page_paths: frozenset[str],
    docs_url_path: str,
) -> list[str] | None:
    removed_redirects = removed_redirects_naming_no_page(
        base_text, head_text, page_paths, removed_page_paths, docs_url_path
    )
    if removed_redirects is None:
        return None
    return [
        f"{filename}: removes the redirect from {redirect['source']} to {redirect['destination']}, which names no page this change adds or removes"
        for redirect in removed_redirects
    ]


def is_docs_path(path: str, docs_paths: tuple[str, ...]) -> bool:
    return any(path == docs_path or path.startswith(f"{docs_path}/") for docs_path in docs_paths)


def is_docs_page_or_companion(path: str, docs_folders: tuple[str, ...]) -> bool:
    if is_rules_file(path) or any(segment.startswith(".") for segment in path.split("/")):
        return False
    return path in COMPANION_PATHS or (path.endswith(DOCS_SOURCE_EXTENSIONS) and is_docs_path(path, docs_folders))


def changed_page_keys(
    changed_files: list[dict], docs_paths: tuple[str, ...], *, statuses: frozenset[str] = PAGE_CHANGING_STATUSES
) -> frozenset[str]:
    return frozenset(
        page_key
        for changed_file in changed_files
        if changed_file.get("status") in statuses
        for docs_path in docs_paths
        if (page_key := docs_page_key(changed_file["filename"], docs_path)) is not None
    )


def is_listed_companion(changed_file: dict, folders_with_rules: frozenset[str]) -> bool:
    filename = changed_file["filename"]
    return (
        (filename in COMPANION_PATHS or is_nearby_rules_file(filename, folders_with_rules))
        and changed_file.get("status") == "modified"
        and isinstance(changed_file.get("patch"), str)
    )


def is_companion_path(path: str) -> bool:
    return path in COMPANION_PATHS or is_rules_file(path)


def is_rules_file(path: str) -> bool:
    return path.rpartition("/")[2] in RULES_FILE_NAMES


def rules_folders(changed_files: list[dict], docs_folders: tuple[str, ...]) -> frozenset[str]:
    return frozenset(
        folder
        for changed_file in changed_files
        if is_docs_path(changed_file["filename"], docs_folders)
        for folder in ancestor_directories(changed_file["filename"])
    )


def is_nearby_rules_file(path: str, folders_with_rules: frozenset[str]) -> bool:
    return is_rules_file(path) and path.rpartition("/")[0] in folders_with_rules


def changed_lines(patch: str) -> list[str]:
    return [line[1:] for line in patch.split("\n") if line[:1] in ("+", "-")]


REGULAR_FILE_MODE = 0o100644
SYMLINK_MODE = 0o120000
SUBMODULE_MODE = 0o160000


class PatchMismatch(ValueError):
    pass


def is_editable_base_mode(base_mode: int | None) -> bool:
    return base_mode is None or base_mode == REGULAR_FILE_MODE


def changed_file_status(*, is_in_base: bool, is_deleted: bool) -> str:
    if is_deleted:
        return "removed"
    return "modified" if is_in_base else "added"


def changed_file_entry(
    filename: str, status: str, base_text: str | None, head_text: str | None, shipped_patch: str | None
) -> dict:
    return {"filename": filename, "status": status, "patch": file_patch(status, base_text, head_text, shipped_patch)}


def file_patch(status: str, base_text: str | None, head_text: str | None, shipped_patch: str | None) -> str | None:
    if base_text is None or head_text is None:
        return None
    if status == "added":
        return whole_file_patch(head_text, marker="+")
    if status == "removed":
        return whole_file_patch(base_text, marker="-")
    if shipped_patch is None or patch_hunks(shipped_patch, base_text.split("\n"), head_text.split("\n")) is None:
        raise PatchMismatch(status)
    return shipped_patch.removesuffix("\n")


def whole_file_patch(text: str, *, marker: str) -> str:
    if not text:
        return ""
    lines = text.removesuffix("\n").split("\n")
    line_span = "1" if len(lines) == 1 else f"1,{len(lines)}"
    header = f"@@ -0,0 +{line_span} @@" if marker == "+" else f"@@ -{line_span} +0,0 @@"
    body = "\n".join(f"{marker}{line}" for line in lines)
    if text.endswith("\n"):
        return f"{header}\n{body}"
    return f"{header}\n{body}\n{NO_FINAL_NEWLINE_MARKER}"


def decoded_text(content: bytes) -> str | None:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return None


def normalized(text: str) -> str:
    return " ".join(text.split()).lower()


def quotable_source(source_text: str) -> str:
    diff_lines = source_text.splitlines()
    return normalized(
        "\n".join(
            [
                source_text,
                DIFF_LINE_MARKER_PATTERN.sub("", source_text),
                diff_side_text(diff_lines, dropped_marker="-"),
                diff_side_text(diff_lines, dropped_marker="+"),
            ]
        )
    )


def diff_side_text(diff_lines: list[str], *, dropped_marker: str) -> str:
    return "\n".join(
        DIFF_LINE_MARKER_PATTERN.sub("", line) for line in diff_lines if not line.startswith(dropped_marker)
    )


def is_quoted(quote: str, normalized_text: str) -> bool:
    normalized_quote = normalized(quote)
    return len(normalized_quote) >= MIN_QUOTE_CHARACTERS and normalized_quote in normalized_text


def page_patches(changed_files: list[dict]) -> list[str]:
    return [
        changed_file["patch"]
        for changed_file in changed_files
        if changed_file["filename"].endswith(DOCS_SOURCE_EXTENSIONS) and isinstance(changed_file.get("patch"), str)
    ]


def added_page_lines(changed_files: list[dict]) -> list[str]:
    added_lines = (line for patch in page_patches(changed_files) for line in added_body_lines(patch))
    return list(dict.fromkeys(line for line in added_lines if is_groundable_line(line)))


def version_numbers(text: str) -> set[str]:
    return {match.group(1) for match in STATED_VERSION_PATTERN.finditer(text)}


def marked_two_part_versions(line: str) -> set[str]:
    return {
        number.group()
        for marked in MARKED_TWO_PART_VERSION_PATTERN.finditer(line)
        for number in TWO_PART_NUMBER_PATTERN.finditer(marked.group(1) or marked.group(2))
    }


def two_part_numbers(text: str) -> set[str]:
    return {match.group(1) for match in STATED_TWO_PART_NUMBER_PATTERN.finditer(text)}


def source_diff_part(source_text: str) -> str:
    first_file_header = SOURCE_FILE_HEADER_PATTERN.search(source_text)
    if first_file_header is None:
        return source_text
    return source_text[: first_file_header.start()]


def diffs_before_file_texts(source_texts: list[str]) -> str:
    diffs = [source_diff_part(source_text) for source_text in source_texts]
    file_texts = [source_text.removeprefix(diff) for source_text, diff in zip(source_texts, diffs, strict=True)]
    return "\n".join([*diffs, *(file_text for file_text in file_texts if file_text)])


def version_line_counts(changed_files: list[dict], *, marker: str) -> Counter[str]:
    marked_lines = (
        line[1:].strip()
        for patch in page_patches(changed_files)
        for line in patch.split("\n")
        if line.startswith(marker)
    )
    return Counter(line for line in marked_lines if version_numbers(line) or marked_two_part_versions(line))


def added_version_lines(changed_files: list[dict]) -> list[str]:
    return list(version_line_counts(changed_files, marker="+"))


def unstated_version_lines(changed_files: list[dict], source_text: str) -> list[str]:
    removed_counts = version_line_counts(changed_files, marker="-")
    added_counts = version_line_counts(changed_files, marker="+")
    source_diff = source_diff_part(source_text)
    dropped_text = "\n".join(removed_counts - added_counts)
    stated_versions = version_numbers(source_diff) | version_numbers(dropped_text)
    stated_two_part_numbers = two_part_numbers(source_diff) | two_part_numbers(dropped_text)
    return [
        line
        for line in added_counts - removed_counts
        if not stated_versions.issuperset(version_numbers(line))
        or not stated_two_part_numbers.issuperset(marked_two_part_versions(line))
    ]


def added_body_lines(patch: str) -> list[str]:
    patch_lines = patch.split("\n")
    body_start = frontmatter_line_count(patch_lines)
    return [line[1:].strip() for line in patch_lines[body_start:] if line.startswith("+")]


def frontmatter_line_count(patch_lines: list[str]) -> int:
    header = HUNK_HEADER_PATTERN.match(patch_lines[0])
    if header is None or int(header["head_start"]) > 1:
        return 0
    hunk_end = next(
        (index for index, line in enumerate(patch_lines[1:], start=1) if HUNK_HEADER_PATTERN.match(line)),
        len(patch_lines),
    )
    head_side_indexes = [index for index in range(1, hunk_end) if patch_lines[index].startswith(("+", " "))]
    if not head_side_indexes or patch_lines[head_side_indexes[0]][1:].strip() != FRONTMATTER_FENCE:
        return 0
    closing_fence_index = next(
        (index for index in head_side_indexes[1:] if patch_lines[index][1:].strip() == FRONTMATTER_FENCE),
        None,
    )
    if closing_fence_index is not None:
        return closing_fence_index + 1
    is_whole_file_hunk = int(header["base_start"]) == 0
    return 0 if is_whole_file_hunk else hunk_end


def is_groundable_line(line: str) -> bool:
    return (
        not line.startswith(CODE_FENCE)
        and not is_page_structure(line)
        and any(character.isalnum() for character in line)
    )


def is_page_structure(line: str) -> bool:
    return (
        (line.startswith(IMPORT_PREFIX) and ESM_IMPORT_SOURCE_PATTERN.search(line) is not None)
        or (HEADING_PATTERN.match(line) is not None and HEADING_CLAIM_PATTERN.search(line) is None)
        or SELF_CLOSING_COMPONENT_PATTERN.fullmatch(line) is not None
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ProseBlock:
    first_line: int
    text: str
    word_counter: Counter[str]
    word_count: int
    version_count: int


def dense_block_problems(
    changed_files: list[dict], base_texts: Mapping[str, str | None], head_texts: Mapping[str, str | None]
) -> list[str]:
    docs_pages = [
        changed_file
        for changed_file in changed_files
        if changed_file["filename"].endswith(DOCS_SOURCE_EXTENSIONS) and not is_rules_file(changed_file["filename"])
    ]
    base_blocks_by_page = {
        changed_file["filename"]: prose_blocks(base_texts.get(changed_file["filename"]) or "")
        for changed_file in docs_pages
    }
    head_blocks_by_page = {
        changed_file["filename"]: prose_blocks(head_texts.get(changed_file["filename"]) or "")
        for changed_file in docs_pages
    }
    base_block_texts_by_page = {path: {block.text for block in blocks} for path, blocks in base_blocks_by_page.items()}
    changed_blocks = [
        (changed_file["filename"], head_block)
        for changed_file in docs_pages
        if changed_file["status"] != "removed"
        for head_block in head_blocks_by_page[changed_file["filename"]]
        if head_block.text not in base_block_texts_by_page[changed_file["filename"]]
    ]
    if not changed_blocks:
        return []
    base_candidates = [(path, block) for path, base_blocks in base_blocks_by_page.items() for block in base_blocks]
    dense_candidates = [
        (path, block) for path, block in base_candidates if dense_block_problem(path, block, None) is not None
    ]
    sources = [
        best_source(path, changed_block, base_candidates, dense_candidates) for path, changed_block in changed_blocks
    ]
    departed_copy_count_by_source = Counter(
        {
            (path, text): departed_copy_count
            for path, base_blocks in base_blocks_by_page.items()
            for text, departed_copy_count in (
                Counter(block.text for block in base_blocks)
                - Counter(block.text for block in head_blocks_by_page[path])
            ).items()
        }
    )
    claim_count_by_source = Counter(
        (source_path, source_block.text) for source_path, source_block in filter(None, sources)
    )
    own_page_claim_count_by_source = Counter(
        (path, source[1].text)
        for (path, _), source in zip(changed_blocks, sources)
        if source is not None and source[0] == path
    )
    problems = []
    for (path, changed_block), source in zip(changed_blocks, sources):
        source_block = allowed_source_block(
            path, source, own_page_claim_count_by_source, claim_count_by_source, departed_copy_count_by_source
        )
        problem = dense_block_problem(path, changed_block, source_block)
        if problem is not None:
            problems.append(problem)
    return problems


def best_source(
    path: str,
    changed_block: ProseBlock,
    base_candidates: list[tuple[str, ProseBlock]],
    dense_candidates: list[tuple[str, ProseBlock]],
) -> tuple[str, ProseBlock] | None:
    dense_shared_word_count = max(shared_word_counts(changed_block, dense_candidates, 0).values(), default=None)
    if dense_shared_word_count is None:
        return None
    shared_word_count_by_index = shared_word_counts(changed_block, base_candidates, dense_shared_word_count)
    return base_candidates[
        max(
            shared_word_count_by_index,
            key=lambda index: (shared_word_count_by_index[index], base_candidates[index][0] == path),
        )
    ]


def allowed_source_block(
    path: str,
    source: tuple[str, ProseBlock] | None,
    own_page_claim_count_by_source: Counter[tuple[str, str]],
    claim_count_by_source: Counter[tuple[str, str]],
    departed_copy_count_by_source: Counter[tuple[str, str]],
) -> ProseBlock | None:
    if source is None:
        return None
    source_path, source_block = source
    source_key = (source_path, source_block.text)
    claim_count_by_key = own_page_claim_count_by_source if source_path == path else claim_count_by_source
    return source_block if claim_count_by_key[source_key] <= departed_copy_count_by_source[source_key] else None


def shared_word_counts(
    changed_block: ProseBlock, base_candidates: list[tuple[str, ProseBlock]], min_word_count: int
) -> dict[int, int]:
    return {
        index: shared_word_count
        for index, (_, base_block) in enumerate(base_candidates)
        if min_word_count <= base_block.word_count < 2 * changed_block.word_count
        and (shared_word_count := sum((changed_block.word_counter & base_block.word_counter).values())) * 2
        > base_block.word_count
    }


def dense_block_problem(path: str, block: ProseBlock, edited_base_block: ProseBlock | None) -> str | None:
    base_version_count = edited_base_block.version_count if edited_base_block else 0
    base_word_count = edited_base_block.word_count if edited_base_block else 0
    if block.version_count > max(MAX_BLOCK_VERSIONS, base_version_count):
        return (
            f"{path} line {block.first_line + 1}: this block names {block.version_count} version numbers, "
            f"over the limit of {MAX_BLOCK_VERSIONS}. Put the items and their versions in a table, "
            "keep every fact, and run the check again."
        )
    if block.word_count > max(MAX_BLOCK_WORDS, base_word_count):
        return (
            f"{path} line {block.first_line + 1}: this block is {block.word_count} words, "
            f"over the limit of {MAX_BLOCK_WORDS}. Split it: steps into a numbered list, separate cases into "
            "bullets, items that share the same details into a table, or shorter paragraphs. "
            "Keep every fact and run the check again."
        )
    return None


def prose_blocks(text: str) -> list[ProseBlock]:
    lines = [BLOCKQUOTE_MARKER_PATTERN.sub("", line, count=1) for line in text.split("\n")]
    blocks: list[ProseBlock] = []
    block_start: int | None = None
    open_fence: str | None = None
    for line_index in range(body_start_line(lines), len(lines)):
        line = lines[line_index]
        open_fence_after_line = open_fence_after(line, open_fence)
        is_code_line = open_fence is not None or open_fence_after_line is not None
        open_fence = open_fence_after_line
        is_block_line = not is_code_line and is_prose_line(line)
        starts_list_item = LIST_ITEM_PATTERN.match(line) is not None
        if block_start is not None and (not is_block_line or starts_list_item):
            blocks.append(prose_block(lines, block_start, line_index))
            block_start = None
        if block_start is None and is_block_line:
            block_start = line_index
    if block_start is not None:
        blocks.append(prose_block(lines, block_start, len(lines)))
    return blocks


def open_fence_after(line: str, open_fence: str | None) -> str | None:
    fence = CODE_FENCE_PATTERN.match(line)
    if fence is None:
        return open_fence
    if open_fence is None:
        return fence["marker"]
    is_closing_fence = (
        fence["marker"][0] == open_fence[0] and len(fence["marker"]) >= len(open_fence) and not fence["info"].strip()
    )
    return None if is_closing_fence else open_fence


def body_start_line(lines: list[str]) -> int:
    if not lines or lines[0].strip() != FRONTMATTER_FENCE:
        return 0
    closing_fence = next((index for index in range(1, len(lines)) if lines[index].strip() == FRONTMATTER_FENCE), None)
    return 0 if closing_fence is None else closing_fence + 1


def is_prose_line(line: str) -> bool:
    stripped = line.strip()
    return (
        bool(stripped)
        and not stripped.startswith(NON_PROSE_LINE_PREFIXES)
        and HEADING_PATTERN.match(stripped) is None
        and not is_page_structure(stripped)
    )


def prose_block(lines: list[str], first_line: int, end_line: int) -> ProseBlock:
    words = LINK_TARGET_PATTERN.sub(" ", " ".join(lines[first_line:end_line])).split()
    text = " ".join(words)
    return ProseBlock(
        first_line=first_line,
        text=text,
        word_counter=Counter(words),
        word_count=len(words),
        version_count=len(VERSION_PATTERN.findall(text)),
    )


def ancestor_directories(path: str) -> list[str]:
    segments = path.split("/")[:-1]
    return ["/".join(segments[:depth]) for depth in range(len(segments) + 1)]


def base_tree_lookup_count(paths: list[str]) -> int:
    return len(paths) + len({directory for path in paths for directory in ancestor_directories(path)})


def routed_page_key(page_url: str, docs_url_path: str) -> str | None:
    page_path = urlparse(page_url).path
    if not page_path.startswith(docs_url_path):
        return None
    return "/".join(route_segments(page_path.removeprefix(docs_url_path))) or None


def extra_pages(
    changed_files: list[dict], docs_folders: tuple[str, ...], routed_keys: frozenset[str]
) -> tuple[str, ...]:
    if not routed_keys:
        return ()
    return tuple(
        changed_file["filename"]
        for changed_file in changed_files
        if changed_file.get("status") == "modified"
        and (page_key := docs_folder_page_key(changed_file["filename"], docs_folders)) is not None
        and page_key not in routed_keys
    )


def docs_folder_page_key(path: str, docs_folders: tuple[str, ...]) -> str | None:
    page_keys = (docs_page_key(path, docs_folder) for docs_folder in docs_folders)
    return next((page_key for page_key in page_keys if page_key is not None), None)


@dataclass(frozen=True, slots=True, kw_only=True)
class SandboxChangeSettings:
    start_sha: str
    default_sha: str
    docs_folders: tuple[str, ...]
    docs_url_path: str
    max_path_bytes: int
    max_change_bytes: int
    max_changed_files: int
    max_base_tree_lookups: int
    manifest_path: str
    routed_page_keys: frozenset[str]


@dataclass(frozen=False, slots=True, kw_only=True)
class SandboxChange:
    base_tree: str
    problems: list[str]
    written: dict[str, str]
    deleted: list[str]
    patches: dict[str, str]
    changed_files: list[dict]
    base_texts: dict[str, str | None]
    head_texts: dict[str, str | None]


def run_sandbox_script(settings: SandboxChangeSettings) -> int:
    if sys.argv[1:] == [START_ARGUMENT]:
        return sandbox_start(settings)
    return sandbox_change_check(settings)


def sandbox_start(settings: SandboxChangeSettings) -> int:
    shas = dict.fromkeys((settings.start_sha, settings.default_sha))
    subprocess.run(["git", "fetch", "-q", "origin", *shas], check=True)
    subprocess.run(["git", "checkout", "-q", "--detach", start_commit(settings)], check=True)
    show_agent("Checked out the docs to edit")
    return 0


def start_commit(settings: SandboxChangeSettings) -> str:
    if settings.start_sha == settings.default_sha:
        return settings.default_sha
    tree = start_tree(settings)
    identity = ("-c", "user.name=knowledge-writer", "-c", "user.email=knowledge-writer@localhost")
    return (
        git_output(*identity, "commit-tree", tree, "-p", settings.start_sha, "-m", "Docs writer start").decode().strip()
    )


def start_tree(settings: SandboxChangeSettings) -> str:
    default_pages = page_entries(settings.default_sha, settings.docs_folders)
    start_pages = page_entries(settings.start_sha, settings.docs_folders)
    removals = [b"0 " + b"0" * len(settings.default_sha) + b"\t" + path for path in default_pages]
    additions = [entry + b"\t" + path for path, entry in start_pages.items()]
    index_info = b"".join(line + b"\0" for line in [*removals, *additions])
    with tempfile.TemporaryDirectory(prefix="writer-start-index-") as folder:
        environment = {**os.environ, "GIT_INDEX_FILE": os.path.join(folder, "index")}
        git_output("read-tree", settings.default_sha, environment=environment)
        git_output("update-index", "-z", "--index-info", environment=environment, stdin=index_info)
        return git_output("write-tree", environment=environment).decode().strip()


def page_entries(commit_sha: str, docs_folders: tuple[str, ...]) -> dict[bytes, bytes]:
    listed = (
        entry.split(b"\t", 1)
        for entry in git_output("ls-tree", "-r", "-z", "--full-tree", commit_sha).split(b"\0")
        if entry
    )
    return {
        path: entry
        for entry, path in listed
        if is_docs_page_or_companion(path.decode("utf-8", "replace"), docs_folders)
    }


def started_tree(settings: SandboxChangeSettings) -> str | None:
    if not all(is_commit_present(sha) for sha in (settings.start_sha, settings.default_sha)):
        return None
    tree = start_tree(settings)
    if git_output("rev-parse", "HEAD^{tree}").decode().strip() != tree:
        return None
    return tree


def is_commit_present(sha: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0


def outside_pages_problem(edited_paths: frozenset[str], docs_folders: tuple[str, ...]) -> str | None:
    outside_paths = sorted(
        path for path in edited_paths if not is_docs_page_or_companion(path, docs_folders) and not is_rules_file(path)
    )
    if not outside_paths:
        return None
    return (
        f"{len(outside_paths)} files that are not docs pages, navs, redirects or rules files differ from the files "
        "you start from, so the repository's checks did not run. Undo your edits to them:\n"
        + "\n".join(outside_paths[:ENFORCER_OUTPUT_TAIL_LINES])
    )


def sandbox_change_check(settings: SandboxChangeSettings) -> int:
    if os.path.lexists(settings.manifest_path):
        os.remove(settings.manifest_path)
    base_tree = started_tree(settings)
    if base_tree is None:
        show_agent(
            "The last commit does not hold the files you start from, so the checks did not run. "
            f"Keep a copy of your edits outside the repository, undo them, run this script with `{START_ARGUMENT}`, "
            "redo your edits and do not commit them."
        )
        return 1
    edited_paths = paths_changed_since(base_tree)
    outside_problem = outside_pages_problem(edited_paths, settings.docs_folders)
    if outside_problem is not None:
        show_agent(outside_problem)
        return 1
    stage_change()
    enforcer_entries, enforcer_problems = run_enforcers(base_tree, edited_paths)
    listed = git_output("diff", "--cached", "--raw", "-z", "--no-renames", base_tree).split(b"\0")
    change = SandboxChange(
        base_tree=base_tree,
        problems=enforcer_problems,
        written={},
        deleted=[],
        patches={},
        changed_files=[],
        base_texts={},
        head_texts={},
    )
    for raw_entry, path in zip(listed[0::2], listed[1::2]):
        read_staged_path(change, settings, raw_entry, path)
    companion = companion_check(
        change.changed_files, settings.docs_folders, settings.docs_url_path, change.base_texts, change.head_texts
    )
    for rules_path in applicable_rules_files(change.changed_files, settings.docs_folders):
        show_agent(f"rules: {rules_path}")
    for warning in companion.all_flags:
        show_agent(f"warning: {warning}")
    if companion.refused_path is not None:
        change.problems.append(companion_problem(companion.refused_path, change, settings))
    for warning in source_warnings(change.changed_files):
        show_agent(f"warning: {warning}")
    for page_path in extra_pages(change.changed_files, settings.docs_folders, settings.routed_page_keys):
        show_agent(f"warning: {page_path}: edits an existing page outside the pages likely affected")
    change.problems.extend(dense_block_problems(change.changed_files, change.base_texts, change.head_texts))
    spread_problem = change_spread_problem([*change.written, *change.deleted], settings)
    if spread_problem is not None:
        change.problems.append(spread_problem)
    manifest = json.dumps(
        {
            "written": change.written,
            "deleted": change.deleted,
            "patches": change.patches,
            "enforcers": enforcer_entries,
        }
    )
    manifest_bytes = len(manifest.encode())
    if manifest_bytes > settings.max_change_bytes:
        change.problems.append(
            f"the change is {manifest_bytes} bytes, over the {settings.max_change_bytes} byte limit, make it smaller"
        )
    if change.problems:
        show_agent("\n".join(change.problems))
        return 1
    with open(settings.manifest_path, "w") as manifest_file:
        manifest_file.write(manifest)
    show_agent(f"Wrote {settings.manifest_path}")
    return 0


@dataclass(frozen=True, slots=True, kw_only=True)
class EnforcerRunner:
    name: str
    install: tuple[str, ...]
    run: tuple[str, ...]
    lockfile: str
    is_given_changed_paths: bool
    not_run_reason: str | None


def stage_change() -> None:
    subprocess.run(["git", "add", "-A", "--", ".", f":(exclude){HARNESS_FOLDER}"], check=True)
    subprocess.run(["git", "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", HARNESS_FOLDER], check=True)


def run_enforcers(base_tree: str, edited_paths: frozenset[str]) -> tuple[list[dict], list[str]]:
    origin_url = remote_origin_url()
    credential_free_origin_url = url_without_credentials(origin_url) if origin_url else origin_url
    if origin_url == credential_free_origin_url:
        return run_enforcer_runners(base_tree, edited_paths)
    set_remote_origin_url(credential_free_origin_url)
    try:
        return run_enforcer_runners(base_tree, edited_paths)
    finally:
        set_remote_origin_url(origin_url)


def remote_origin_url() -> str | None:
    lookup = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True)
    return lookup.stdout.strip() if lookup.returncode == 0 else None


def url_without_credentials(url: str) -> str:
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=host))


def set_remote_origin_url(url: str | None) -> None:
    subprocess.run(["git", "remote", "set-url", "origin", str(url)], check=True)


def run_enforcer_runners(base_tree: str, edited_paths: frozenset[str]) -> tuple[list[dict], list[str]]:
    entries: list[dict] = []
    problems: list[str] = []
    for runner in (lint_staged_runner(), pre_commit_runner()):
        if runner is None:
            continue
        entry, problem = run_enforcer(runner, base_tree, edited_paths)
        entries.append(entry)
        if problem is not None:
            problems.append(problem)
    return entries, problems


def lint_staged_runner() -> EnforcerRunner | None:
    try:
        package = json.loads(Path("package.json").read_text())
    except (OSError, ValueError):
        package = {}
    package = package if isinstance(package, dict) else {}
    if not declares_lint_staged(package):
        return None
    package_manager = declared_package_manager(package.get("packageManager"))
    lockfile = LOCKFILE_BY_PACKAGE_MANAGER.get(package_manager or "npm", "package-lock.json")
    return EnforcerRunner(
        name="lint-staged",
        install=node_install_command(package_manager),
        run=LINT_STAGED_RUN,
        lockfile=lockfile,
        is_given_changed_paths=False,
        not_run_reason=node_install_refusal(package_manager, lockfile),
    )


def declares_lint_staged(package: dict) -> bool:
    dependency_lists = (package.get("dependencies"), package.get("devDependencies"))
    return "lint-staged" in package or any(
        isinstance(dependencies, dict) and "lint-staged" in dependencies for dependencies in dependency_lists
    )


def declared_package_manager(package_manager_field: object) -> str | None:
    if isinstance(package_manager_field, str):
        return package_manager_field.partition("@")[0]
    return next((name for name, lockfile in LOCKFILE_BY_PACKAGE_MANAGER.items() if os.path.exists(lockfile)), None)


def node_install_command(package_manager: str | None) -> tuple[str, ...]:
    corepack = ("corepack",) if shutil.which("corepack") else ("npx", "--yes", f"corepack@{COREPACK_VERSION}")
    if package_manager == "pnpm":
        return (*corepack, "pnpm", "install", "--frozen-lockfile", "--ignore-scripts")
    if package_manager == "yarn" and os.path.exists(".yarnrc.yml"):
        return (*corepack, "yarn", "install", "--immutable", "--mode=skip-build")
    if package_manager == "yarn":
        return (*corepack, "yarn", "install", "--frozen-lockfile", "--ignore-scripts")
    return ("npm", "ci", "--ignore-scripts")


def node_install_refusal(package_manager: str | None, lockfile: str) -> str | None:
    if package_manager is not None and package_manager not in LOCKFILE_BY_PACKAGE_MANAGER:
        return f"the {package_manager} package manager is not supported"
    if not os.path.exists(lockfile):
        return f"there is no {lockfile} to install its tools from"
    if subprocess.run(["git", "check-ignore", "-q", "node_modules/"]).returncode != 0:
        return "node_modules is not ignored by git, so its tools cannot be installed"
    return None


def pre_commit_runner() -> EnforcerRunner | None:
    if not os.path.exists(PRE_COMMIT_CONFIG_PATH):
        return None
    pre_commit = ("uvx", f"pre-commit@{PRE_COMMIT_VERSION}")
    return EnforcerRunner(
        name="pre-commit",
        install=(*pre_commit, "install-hooks"),
        run=(*pre_commit, "run", "--files"),
        lockfile=PRE_COMMIT_CONFIG_PATH,
        is_given_changed_paths=True,
        not_run_reason=None if shutil.which("uvx") else "uvx is not installed",
    )


def run_enforcer(runner: EnforcerRunner, base_tree: str, edited_paths: frozenset[str]) -> tuple[dict, str | None]:
    not_run_reason = runner.not_run_reason or install_runner(runner, base_tree, edited_paths)
    if not_run_reason is None and shutil.which(runner.run[0]) is None:
        not_run_reason = f"{runner.run[0]} is not installed"
    if not_run_reason is not None:
        show_agent(f"warning: the repository's {runner.name} could not run: {not_run_reason}")
        return enforcer_entry(runner, None, not_run_reason), None
    exit_code, output = run_enforcer_once(runner, base_tree, edited_paths)
    if exit_code:
        exit_code, output = run_enforcer_once(runner, base_tree, edited_paths)
    missing_tool = MISSING_TOOL_PATTERN.search(output) if exit_code else None
    if exit_code is None or missing_tool is not None:
        not_run_reason = (
            f"it did not finish within {ENFORCER_TIMEOUT_SECONDS} seconds"
            if missing_tool is None
            else f"a tool it calls is not installed ({missing_tool.group(0)})"
        )
        show_agent(f"warning: the repository's {runner.name} could not run: {not_run_reason}")
        return enforcer_entry(runner, None, not_run_reason), None
    if exit_code:
        return enforcer_entry(runner, exit_code, None), (
            f"the repository's {runner.name} failed with exit code {exit_code}. "
            f"Fix what it reports and run the check again:\n{output_tail(output)}"
        )
    return enforcer_entry(runner, 0, None), None


def install_runner(runner: EnforcerRunner, base_tree: str, edited_paths: frozenset[str]) -> str | None:
    marker = Path(f"{ENFORCER_INSTALL_MARKER_PREFIX}{runner.name}")
    lockfile_hash = hashlib.sha256(Path(runner.lockfile).read_bytes()).hexdigest()
    if marker.exists() and marker.read_text() == lockfile_hash:
        return None
    exit_code, output = run_with_timeout(runner.install)
    restore_paths_formatted_outside_change(base_tree, edited_paths)
    stage_change()
    if exit_code is None:
        return f"installing its tools did not finish within {ENFORCER_TIMEOUT_SECONDS} seconds"
    if exit_code:
        show_agent(output_tail(output))
        return f"installing its tools exited with {exit_code}"
    marker.write_text(lockfile_hash)
    return None


def run_enforcer_once(runner: EnforcerRunner, base_tree: str, edited_paths: frozenset[str]) -> tuple[int | None, str]:
    changed_files = sorted(path for path in edited_paths if os.path.isfile(path))
    exit_code, output = run_with_timeout((*runner.run, *(changed_files if runner.is_given_changed_paths else [])))
    restore_paths_formatted_outside_change(base_tree, edited_paths)
    stage_change()
    return exit_code, output


def enforcer_entry(runner: EnforcerRunner, exit_code: int | None, not_run_reason: str | None) -> dict:
    return {
        "runner": runner.name,
        "command": shlex.join(runner.run),
        "exit_code": exit_code,
        "not_run_reason": not_run_reason,
    }


def output_tail(output: str) -> str:
    return "\n".join(output.splitlines()[-ENFORCER_OUTPUT_TAIL_LINES:])


def run_with_timeout(argv: Sequence[str]) -> tuple[int | None, str]:
    with tempfile.TemporaryDirectory(prefix="writer-enforcer-corepack-") as corepack_home:
        return run_in_environment(argv, {**enforcer_environment(), "COREPACK_HOME": corepack_home})


def run_in_environment(argv: Sequence[str], environment: Mapping[str, str]) -> tuple[int | None, str]:
    try:
        process = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
            env=dict(environment),
        )
    except FileNotFoundError:
        return 127, f"{argv[0]} is not installed"
    try:
        output, _ = process.communicate(timeout=ENFORCER_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        return None, ""
    return process.returncode, output


def enforcer_environment() -> dict[str, str]:
    inherited = {
        name: value
        for name, value in os.environ.items()
        if is_enforcer_inherited_name(name) and not ENFORCER_SECRET_NAME_PATTERN.search(name)
    }
    return {
        **inherited,
        "CI": "1",
        "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
        "COREPACK_ON_UNVERIFIED_DOWNLOAD": "strict-error",
        "NODE_USE_ENV_PROXY": "1",
        "PIP_ONLY_BINARY": ":all:",
        "UV_NO_BUILD": "1",
    }


def is_enforcer_inherited_name(name: str) -> bool:
    return name in ENFORCER_INHERITED_NAMES or name.startswith(ENFORCER_INHERITED_PREFIXES)


def paths_changed_since(base_tree: str) -> frozenset[str]:
    tracked = git_output(
        "diff", "--name-only", "--no-renames", "-z", base_tree, "--", ".", f":(exclude){HARNESS_FOLDER}"
    )
    untracked = git_output("ls-files", "--others", "--exclude-standard", "-z", "--", ".", f":(exclude){HARNESS_FOLDER}")
    return frozenset(
        path.decode("utf-8", "replace") for path in [*tracked.split(b"\0"), *untracked.split(b"\0")] if path
    )


def restore_paths_formatted_outside_change(base_tree: str, edited_before: frozenset[str]) -> None:
    formatted_outside_change = sorted(paths_changed_since(base_tree) - edited_before)
    if not formatted_outside_change:
        return
    listed_in_base = git_output(
        "--literal-pathspecs", "ls-tree", "-r", "--name-only", "-z", base_tree, "--", *formatted_outside_change
    )
    paths_in_base = sorted(path.decode("utf-8", "replace") for path in listed_in_base.split(b"\0") if path)
    if paths_in_base:
        git_output("--literal-pathspecs", "checkout", base_tree, "--", *paths_in_base)
    for created_path in sorted(set(formatted_outside_change) - set(paths_in_base)):
        git_output("--literal-pathspecs", "rm", "-q", "--cached", "--ignore-unmatch", "--", created_path)
        if os.path.lexists(created_path):
            os.remove(created_path)
    show_agent(
        "The repository's tools changed files you did not edit, so the check put them back: "
        + ", ".join(formatted_outside_change)
    )


def applicable_rules_files(changed_files: list[dict], docs_folders: tuple[str, ...]) -> list[str]:
    candidate_paths = [
        f"{folder}/{name}" if folder else name
        for folder in sorted(rules_folders(changed_files, docs_folders))
        for name in sorted(RULES_FILE_NAMES)
    ]
    if not candidate_paths:
        return []
    listed = git_output("--literal-pathspecs", "ls-files", "-z", "--", *candidate_paths)
    return sorted(path.decode("utf-8", "replace") for path in listed.split(b"\0") if path)


def source_warnings(changed_files: list[dict]) -> list[str]:
    page_lines = added_page_lines(changed_files)
    if not page_lines and not added_version_lines(changed_files):
        return []
    source_paths = sorted(Path(HARNESS_FOLDER).glob(f"attachments/*/*/{SOURCE_DIFF_ATTACHMENT_NAME}"))
    if not source_paths:
        show_agent("The source change is not attached, so the server checks each added line against it.")
        return []
    source_text = source_paths[0].read_text(errors="replace")
    quotable = quotable_source(source_text)
    quote_by_line = read_quotes()
    return [
        *(
            f"no quote from the source change backs this added line: {line}"
            for line in page_lines
            if not is_quoted(quote_by_line.get(normalized(line), ""), quotable)
        ),
        *(
            f"this added line names a version number the source change does not state: {line}"
            for line in unstated_version_lines(changed_files, source_text)
        ),
    ]


def read_quotes() -> dict[str, str]:
    try:
        quotes = json.loads(Path(WRITER_QUOTES_PATH).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(quotes, dict):
        return {}
    return {normalized(line): quote for line, quote in quotes.items() if isinstance(quote, str)}


def show_agent(line: str) -> None:
    print(line)  # noqa: T201 — the sandbox agent reads the check's stdout


def git_output(*arguments: str, environment: Mapping[str, str] | None = None, stdin: bytes | None = None) -> bytes:
    return subprocess.run(["git", *arguments], check=True, capture_output=True, env=environment, input=stdin).stdout


def is_entry_changed_at_start(settings: SandboxChangeSettings, base_tree: str, name: str) -> bool:
    at_start, in_tree = (
        git_output("--literal-pathspecs", "ls-tree", "-z", commit, "--", name)
        for commit in (settings.start_sha, base_tree)
    )
    return at_start != in_tree


def change_spread_problem(changed_paths: list[str], settings: SandboxChangeSettings) -> str | None:
    if len(changed_paths) > settings.max_changed_files:
        return f"the change touches {len(changed_paths)} files, over the {settings.max_changed_files} file limit, make it smaller"
    if base_tree_lookup_count(changed_paths) > settings.max_base_tree_lookups:
        return (
            f"the change spreads across too many folders, over the {settings.max_base_tree_lookups} lookup limit, "
            "touch fewer folders"
        )
    return None


def read_staged_path(change: SandboxChange, settings: SandboxChangeSettings, raw_entry: bytes, path: bytes) -> None:
    name = path.decode("utf-8", "replace")
    old_mode_field, new_mode_field, old_blob, new_blob = raw_entry.lstrip(b":").split()[:4]
    base_mode, new_mode = int(old_mode_field, 8) or None, int(new_mode_field, 8)
    is_companion = is_companion_path(name)
    if len(path) > settings.max_path_bytes:
        change.problems.append(f"{name}: the path is longer than {settings.max_path_bytes} bytes, use a shorter name")
    if name.encode() != path:
        change.problems.append(f"{name}: the path is not UTF-8, rename it")
    if not is_companion and not is_docs_path(name, settings.docs_folders):
        docs_folders_named = ", ".join(f"{folder}/" for folder in settings.docs_folders)
        change.problems.append(
            f"{name}: only files under {docs_folders_named}, the files {', '.join(sorted(COMPANION_PATHS))}, "
            f"and the {', '.join(sorted(RULES_FILE_NAMES))} files above a changed docs page can change, "
            "undo this change"
        )
        return
    if not is_companion and not name.endswith(DOCS_SOURCE_EXTENSIONS):
        change.problems.append(
            f"{name}: only {' and '.join(DOCS_SOURCE_EXTENSIONS)} files can change under the docs folders"
        )
        return
    if is_entry_changed_at_start(settings, change.base_tree, name):
        change.problems.append(
            f"{name}: the pull request you build on has another version of this file, undo this change"
        )
        return
    if not is_editable_base_mode(base_mode):
        change.problems.append(
            f"{name}: at the base commit this path is a symlink, submodule or executable file, "
            "which cannot be edited or deleted, undo this change"
        )
        return
    if new_mode == SYMLINK_MODE:
        change.problems.append(f"{name}: symlinks cannot be part of the change, write a regular file instead")
        return
    if new_mode == SUBMODULE_MODE:
        change.problems.append(f"{name}: submodules cannot be part of the change, remove it")
        return
    is_deleted = new_mode == 0
    if is_deleted:
        change.deleted.append(name)
    head_text = "" if is_deleted else staged_head_text(change, name, new_blob.decode())
    if head_text is None:
        return
    base_text = "" if base_mode is None else decoded_text(git_output("cat-file", "blob", old_blob.decode()))
    if base_mode is not None:
        change.base_texts[name] = base_text
    status = changed_file_status(is_in_base=base_mode is not None, is_deleted=is_deleted)
    shipped_patch = staged_patch(change, change.base_tree, name) if status == "modified" else None
    try:
        change.changed_files.append(changed_file_entry(name, status, base_text, head_text, shipped_patch))
    except PatchMismatch:
        change.problems.append(f"{name}: the publish check cannot read git's diff of this file, undo this change")


def staged_head_text(change: SandboxChange, name: str, blob: str) -> str | None:
    content = git_output("cat-file", "blob", blob)
    head_text = change.head_texts[name] = decoded_text(content)
    if head_text is None:
        change.problems.append(f"{name}: the file is not UTF-8 text, save it as UTF-8")
        return None
    change.written[name] = base64.b64encode(content).decode()
    return head_text


def staged_patch(change: SandboxChange, base_tree: str, name: str) -> str | None:
    diff_lines = git_output(
        "--literal-pathspecs",
        "diff",
        "--cached",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--text",
        base_tree,
        "--",
        name,
    ).splitlines(keepends=True)
    first_hunk = next((index for index, line in enumerate(diff_lines) if line.startswith(b"@@")), len(diff_lines))
    patch = decoded_text(b"".join(diff_lines[first_hunk:]))
    if patch is not None:
        change.patches[name] = patch
    return patch


def companion_problem(refused_path: str, change: SandboxChange, settings: SandboxChangeSettings) -> str:
    refused_entry = next(entry for entry in change.changed_files if entry["filename"] == refused_path)
    refused_status = refused_entry["status"]
    base_texts, head_texts = change.base_texts, change.head_texts
    if refused_status != "modified":
        return f"{refused_path}: this file can only be edited, not added or removed, undo this change"
    if is_companion_edit_too_large(refused_entry, base_texts.get(refused_path), head_texts.get(refused_path)):
        return (
            f"{refused_path}: the edit is larger than {MAX_COMPANION_PATCH_CHARACTERS} characters, "
            "keep it to the entries for the pages this change adds, removes or renames"
        )
    if is_rules_file(refused_path):
        return (
            f"{refused_path}: only the {', '.join(sorted(RULES_FILE_NAMES))} files in the repository root "
            "or in a folder above a docs page this change edits can change, undo this change"
        )
    if refused_path.endswith(".json"):
        return (
            f"{refused_path}: the publish check refuses this edit. Only add or remove whole redirects, "
            f"each a literal source and destination starting with {settings.docs_url_path}, keep the other "
            "redirects in their order and every other key unchanged, and start each added redirect from a page "
            "this change removes or renames. Fix or undo it"
        )
    return (
        f"{refused_path}: the publish check refuses this edit. Each changed line must be plain data "
        "(keys, quoted strings, numbers, true, false, brackets and commas) and each link a site path "
        "starting with /. Fix or undo it"
    )
