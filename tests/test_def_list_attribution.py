"""Cross-layer attribution tests for definition lists.

The ``def_list`` plugin models a definition list as one ``def_list`` token
holding a flat ordered sequence of ``def_list_head`` tokens (one per term
line) and ``def_list_item`` tokens (one per ``:``-marked definition).  A
run of consecutive heads is the set of terms that share the following run
of definitions, e.g.::

    Term A
    Term B
    : shared definition

becomes ``[head "Term A", head "Term B", item "shared definition"]`` and
renders as two ``<dt>`` followed by one ``<dd>``.

The tests in this module assert the *same* term/definition attribution on
both layers:

1. exact parse-tree (AST) structure for the shared-term cases;
2. exact rendered HTML for the attribution corpus;
3. a structural entry model extracted independently from the AST and from
   the rendered HTML (via :class:`html.parser.HTMLParser`), compared
   ``<dl>`` by ``<dl>`` and entry by entry.  A mismatch is reported with the
   ``dl``/entry/definition/block path and the two conflicting values, so a
   regression that moves a continuation block or nested block into the
   wrong entry (or leaves an adjacent paragraph inside the list) fails with
   an attribution-specific message;
4. the project's golden ``tests/fixtures/def_list.txt`` examples are run
   through the same AST/HTML correspondence check.

Only test code is delivered; the production parser/renderer are unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from mistune import create_markdown
from tests.fixtures import parse_examples

_WHITESPACE_RE = re.compile(r"\s+")

# A canonical block node: (tag/role, normalized aggregate text, children).
# ``tag == "text"`` marks a bare inline fragment (a tight ``block_text`` or
# direct text inside a ``<dd>``/``<li>``).
Node = Tuple[str, str, Tuple["Node", ...]]
EntryModel = Dict[str, Any]  # {"terms": List[str], "defs": List[List[Node]]}
DLModel = List[EntryModel]
DocumentModel = List[DLModel]


def _norm(text: str) -> str:
    """Collapse all whitespace runs (including block-boundary newlines)."""
    return _WHITESPACE_RE.sub(" ", text).strip()


# ---------------------------------------------------------------------------
# AST -> canonical entry model
# ---------------------------------------------------------------------------


def _inline_plain(tokens: List[Dict[str, Any]]) -> str:
    """Plain text of an inline token list."""
    parts: List[str] = []

    def walk(ts: List[Dict[str, Any]]) -> None:
        for tok in ts:
            t = tok.get("type")
            if "raw" in tok and isinstance(tok["raw"], str):
                parts.append(tok["raw"])
            elif t in ("softbreak", "hardbreak", "linebreak"):
                parts.append(" ")
            elif "children" in tok:
                walk(tok["children"])

    walk(tokens)
    return _norm("".join(parts))


# Block token types whose children are block-level tokens; boundaries become
# spaces when aggregating plain text so the result matches HTML text.
_BLOCK_CONTAINERS = {
    "paragraph",
    "block_text",
    "heading",
    "block_quote",
    "list",
    "list_item",
    "def_list",
    "def_list_head",
    "def_list_item",
}


def _deep_plain(tokens: List[Dict[str, Any]]) -> str:
    """Plain text of a block token tree, with block boundaries as spaces."""
    parts: List[str] = []

    def walk(ts: List[Dict[str, Any]]) -> None:
        for tok in ts:
            t = tok.get("type")
            if t == "blank_line":
                parts.append(" ")
            elif t == "text" and isinstance(tok.get("raw"), str):
                parts.append(tok["raw"])
            elif t in ("softbreak", "hardbreak", "linebreak"):
                parts.append(" ")
            elif "raw" in tok and isinstance(tok["raw"], str):
                parts.append(tok["raw"])
            elif "children" in tok:
                if t in _BLOCK_CONTAINERS:
                    parts.append(" ")
                walk(tok["children"])
                if t in _BLOCK_CONTAINERS:
                    parts.append(" ")

    walk(tokens)
    return _norm("".join(parts))


def _ast_block_nodes(tokens: List[Dict[str, Any]]) -> List[Node]:
    """Map block tokens inside a definition item / list item to nodes."""
    nodes: List[Node] = []
    for tok in tokens:
        t = tok["type"]

        if t == "blank_line":
            # Rendered as an empty string; it only influences tight/loose.
            continue

        if t == "block_text":
            # A tight definition/item renders its inline content with no
            # wrapping element.
            nodes.append(("text", _inline_plain(tok.get("children", [])), ()))
            continue

        if t == "paragraph":
            nodes.append(("p", _inline_plain(tok.get("children", [])), ()))
            continue

        if t == "heading":
            level = tok.get("attrs", {}).get("level", tok.get("level", 1))
            nodes.append((f"h{level}", _inline_plain(tok.get("children", [])), ()))
            continue

        if t == "block_code":
            code = tok.get("raw", "").strip("\n")
            nodes.append(
                ("pre", _norm(code), (("code", _norm(code), ()),))
            )
            continue

        if t == "block_quote":
            children = tuple(_ast_block_nodes(tok.get("children", [])))
            nodes.append(("blockquote", _deep_plain(tok.get("children", [])), children))
            continue

        if t == "thematic_break":
            nodes.append(("hr", "", ()))
            continue

        if t == "list":
            ordered = bool(tok.get("attrs", {}).get("ordered", tok.get("ordered", False)))
            tag = "ol" if ordered else "ul"
            items: List[Node] = []
            for item in tok.get("children", []):
                item_children = tuple(_ast_block_nodes(item.get("children", [])))
                items.append(("li", _deep_plain(item.get("children", [])), item_children))
            nodes.append((tag, _deep_plain(tok.get("children", [])), tuple(items)))
            continue

        if t == "list_item":
            children = tuple(_ast_block_nodes(tok.get("children", [])))
            nodes.append(("li", _deep_plain(tok.get("children", [])), children))
            continue

        # Unknown block token: preserve its type as the tag so drift is
        # visible instead of being silently dropped.
        if "children" in tok:
            children = tuple(_ast_block_nodes(tok["children"]))
            text = _deep_plain(tok["children"])
        else:
            children = ()
            text = tok.get("raw", "")
        nodes.append((t, _norm(text) if isinstance(text, str) else "", children))

    return nodes


def ast_dl_model(tokens: List[Dict[str, Any]]) -> DocumentModel:
    """Extract the term/definition entry model from a parsed AST."""
    dls: DocumentModel = []
    for tok in tokens:
        if tok.get("type") != "def_list":
            continue

        entries: DLModel = []
        current: Optional[EntryModel] = None

        for child in tok.get("children", []):
            child_type = child["type"]
            if child_type == "def_list_head":
                # A run of consecutive heads shares the following item run.
                if current is None or current["_has_def"]:  # type: ignore[typeddict-item]
                    current = {"terms": [], "defs": [], "_has_def": False}
                    entries.append(current)
                current["terms"].append(_inline_plain(child.get("children", [])))
            elif child_type == "def_list_item":
                if current is None:
                    current = {"terms": [], "defs": [], "_has_def": False}
                    entries.append(current)
                current["defs"].append(_ast_block_nodes(child.get("children", [])))
                current["_has_def"] = True  # type: ignore[typeddict-item]

        for entry in entries:
            entry.pop("_has_def", None)
        dls.append(entries)

    return dls


# ---------------------------------------------------------------------------
# Rendered HTML -> canonical entry model (independent parsing path)
# ---------------------------------------------------------------------------


class _HtmlNode:
    __slots__ = ("tag", "text", "kids")

    def __init__(self, tag: str, text: str = "") -> None:
        self.tag = tag
        self.text = text  # only used for "#text" leaves
        self.kids: List["_HtmlNode"] = []


class _HtmlTreeBuilder(HTMLParser):
    VOID_TAGS = frozenset(
        {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "col", "area", "base", "embed", "param", "track"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("#root")
        self.stack: List[_HtmlNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        node = _HtmlNode(tag)
        self.stack[-1].kids.append(node)
        if tag not in self.VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self.stack[-1].kids.append(_HtmlNode(tag))

    def handle_endtag(self, tag: str) -> None:
        for depth in range(len(self.stack) - 1, 0, -1):
            if self.stack[depth].tag == tag:
                del self.stack[depth:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].kids.append(_HtmlNode("#text", data))


_BLOCK_HTML_TAGS = frozenset(
    {
        "p",
        "ul",
        "ol",
        "li",
        "pre",
        "blockquote",
        "hr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
        "div",
        "section",
        "article",
        "figure",
        "figcaption",
        "details",
        "summary",
        "dl",
        "dt",
        "dd",
    }
)


def _html_plain(node: _HtmlNode) -> str:
    if node.tag == "#text":
        return node.text
    return "".join(_html_plain(child) for child in node.kids)


def _find_tags(node: _HtmlNode, tag: str, out: List[_HtmlNode]) -> None:
    for child in node.kids:
        if child.tag == tag:
            out.append(child)
        _find_tags(child, tag, out)


def _html_block_records(container: _HtmlNode) -> List[Node]:
    """Classify the direct content of a ``<dd>``/``<li>``/``<blockquote>``."""
    records: List[Node] = []
    inline_buffer: List[str] = []

    def flush_inline() -> None:
        if not inline_buffer:
            return
        text = _norm("".join(inline_buffer))
        inline_buffer.clear()
        if text:
            records.append(("text", text, ()))

    for child in container.kids:
        if child.tag == "#text":
            inline_buffer.append(child.text)
        elif child.tag in _BLOCK_HTML_TAGS and child.tag not in ("dt", "dd", "dl"):
            flush_inline()
            records.append(_html_node_model(child))
        else:
            # Inline-level element (<em>, <strong>, <code>, <a>, <br>, ...):
            # fold its text into the surrounding bare fragment.
            if child.tag == "br":
                inline_buffer.append(" ")
            elif child.tag != "img":
                inline_buffer.append(_html_plain(child))

    flush_inline()
    return records


def _html_node_model(element: _HtmlNode) -> Node:
    tag = element.tag
    text = _norm(_html_plain(element))

    if tag == "pre":
        code_children = tuple(_html_node_model(child) for child in element.kids if child.tag == "code")
        return (tag, text, code_children)

    if tag in ("ul", "ol"):
        items = tuple(_html_node_model(child) for child in element.kids if child.tag == "li")
        return (tag, text, items)

    if tag == "li":
        return (tag, text, tuple(_html_block_records(element)))

    if tag == "blockquote":
        return (tag, text, tuple(_html_block_records(element)))

    # Headings and ordinary block elements: inline content is summarized in
    # ``text``; only nested block elements carry structure.
    block_kids = tuple(
        _html_node_model(child)
        for child in element.kids
        if child.tag in _BLOCK_HTML_TAGS and child.tag not in ("dt", "dd", "dl")
    )
    return (tag, text, block_kids)


def html_dl_model(html: str) -> DocumentModel:
    """Extract the term/definition entry model from rendered HTML."""
    builder = _HtmlTreeBuilder()
    builder.feed(html)
    builder.close()

    dl_nodes: List[_HtmlNode] = []
    _find_tags(builder.root, "dl", dl_nodes)

    dls: DocumentModel = []
    for dl in dl_nodes:
        entries: DLModel = []
        current: Optional[EntryModel] = None

        for child in dl.kids:
            if child.tag == "#text":
                continue
            if child.tag == "dt":
                # Consecutive <dt> elements share the following <dd> run.
                if current is None or current["_has_def"]:  # type: ignore[typeddict-item]
                    current = {"terms": [], "defs": [], "_has_def": False}
                    entries.append(current)
                current["terms"].append(_norm(_html_plain(child)))
            elif child.tag == "dd":
                if current is None:
                    current = {"terms": [], "defs": [], "_has_def": False}
                    entries.append(current)
                current["defs"].append(_html_block_records(child))
                current["_has_def"] = True  # type: ignore[typeddict-item]

        for entry in entries:
            entry.pop("_has_def", None)
        dls.append(entries)

    return dls


def html_top_level_tags(html: str) -> List[str]:
    """Element tags directly under the document fragment (boundary check)."""
    builder = _HtmlTreeBuilder()
    builder.feed(html)
    builder.close()
    return [child.tag for child in builder.root.kids if child.tag != "#text"]


# ---------------------------------------------------------------------------
# Attribution-aware comparison
# ---------------------------------------------------------------------------


def _diff_nodes(actual: List[Node], expected: List[Node], path: str) -> List[str]:
    errors: List[str] = []
    if len(actual) != len(expected):
        errors.append(
            f"{path}: block count {len(actual)} != {len(expected)}; "
            f"tags={[node[0] for node in actual]} vs {[node[0] for node in expected]}"
        )
        return errors

    for index, (actual_node, expected_node) in enumerate(zip(actual, expected)):
        errors.extend(_diff_node(actual_node, expected_node, f"{path} block[{index}]"))
    return errors


def _diff_node(actual: Node, expected: Node, path: str) -> List[str]:
    errors: List[str] = []
    actual_tag, actual_text, actual_kids = actual
    expected_tag, expected_text, expected_kids = expected

    if actual_tag != expected_tag:
        errors.append(f"{path}: block tag/role {actual_tag!r} != {expected_tag!r}")
    if _norm(actual_text) != _norm(expected_text):
        errors.append(f"{path} <{actual_tag}>: text {actual_text!r} != expected {expected_text!r}")
    if len(actual_kids) != len(expected_kids):
        errors.append(
            f"{path} <{actual_tag}>: child count {len(actual_kids)} != {len(expected_kids)}"
        )

    for index, (actual_child, expected_child) in enumerate(zip(actual_kids, expected_kids)):
        errors.extend(
            _diff_node(actual_child, expected_child, f"{path}.{actual_tag}[{index}]")
        )
    return errors


def diff_dl_models(actual: DocumentModel, expected: DocumentModel, label: str) -> List[str]:
    """Compare two entry models and return attribution diagnostics.

    Every line names the ``<dl>`` index, entry index, the entry's terms and
    the definition/block path, so a mismatch pinpoints the mis-attributed
    content instead of only showing two unequal trees.
    """
    errors: List[str] = []

    if len(actual) != len(expected):
        errors.append(
            f"{label}: <dl> count {len(actual)} != {len(expected)} "
            f"(dl groups: {[len(dl) for dl in actual]} vs {[len(dl) for dl in expected]})"
        )
        return errors

    for dl_index, (actual_dl, expected_dl) in enumerate(zip(actual, expected)):
        if len(actual_dl) != len(expected_dl):
            errors.append(
                f"{label} dl[{dl_index}]: entry count {len(actual_dl)} != {len(expected_dl)}"
            )
            continue

        for entry_index, (actual_entry, expected_entry) in enumerate(
            zip(actual_dl, expected_dl)
        ):
            terms = actual_entry["terms"]
            location = f"{label} dl[{dl_index}] entry[{entry_index}] terms={terms!r}"

            if actual_entry["terms"] != expected_entry["terms"]:
                errors.append(
                    f"{location}: TERM GROUPING mismatch: "
                    f"{actual_entry['terms']!r} != expected {expected_entry['terms']!r}"
                )

            actual_defs = actual_entry["defs"]
            expected_defs = expected_entry["defs"]
            if len(actual_defs) != len(expected_defs):
                errors.append(
                    f"{location}: definition (<dd>) count {len(actual_defs)} != "
                    f"expected {len(expected_defs)}"
                )
                continue

            for def_index, (actual_def, expected_def) in enumerate(
                zip(actual_defs, expected_defs)
            ):
                errors.extend(
                    _diff_nodes(actual_def, expected_def, f"{location} def[{def_index}]")
                )

    return errors


def assert_models_equal(actual: DocumentModel, expected: DocumentModel, label: str) -> None:
    errors = diff_dl_models(actual, expected, label)
    if errors:
        raise AssertionError(
            "Definition-list attribution mismatch:\n  " + "\n  ".join(errors)
        )


# ---------------------------------------------------------------------------
# Curated corpus: every case exercises one or more required relationships
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DefListCase:
    name: str
    source: str
    expected_model: DocumentModel
    expected_html: str
    expected_top_level_tags: Tuple[str, ...] = ()
    expected_ast_top_types: Tuple[str, ...] = ()


_C1_SOURCE = "Term A\nTerm B\n: Shared definition.\n"
_C1_HTML = (
    "<dl>\n"
    "<dt>Term A</dt>\n"
    "<dt>Term B</dt>\n"
    "<dd>Shared definition.</dd>\n"
    "</dl>\n"
)

_C2_SOURCE = (
    "Term A\n"
    "Term B\n"
    ": First shared definition.\n"
    ": Second shared definition.\n"
)
_C2_HTML = (
    "<dl>\n"
    "<dt>Term A</dt>\n"
    "<dt>Term B</dt>\n"
    "<dd>First shared definition.</dd>\n"
    "<dd>Second shared definition.</dd>\n"
    "</dl>\n"
)

_C3_SOURCE = (
    "Term A\n"
    "Term B\n"
    ": Shared opening.\n"
    "\n"
    "    Continuation paragraph inside the shared entry.\n"
    "\n"
    "    - Nested alpha\n"
    "    - Nested beta\n"
)
_C3_HTML = (
    "<dl>\n"
    "<dt>Term A</dt>\n"
    "<dt>Term B</dt>\n"
    "<dd><p>Shared opening.</p>\n"
    "<p>Continuation paragraph inside the shared entry.</p>\n"
    "<ul>\n"
    "<li>Nested alpha</li>\n"
    "<li>Nested beta</li>\n"
    "</ul>\n"
    "</dd>\n"
    "</dl>\n"
)

_C4_SOURCE = (
    "Term\n"
    ": Definition opening.\n"
    "\n"
    "    Continuation text.\n"
    "\n"
    "        code line\n"
    "\n"
    "    > quoted continuation\n"
    "\n"
    "Outside paragraph one.\n"
    "\n"
    "Outside paragraph two.\n"
)
_C4_HTML = (
    "<dl>\n"
    "<dt>Term</dt>\n"
    "<dd><p>Definition opening.</p>\n"
    "<p>Continuation text.</p>\n"
    "<pre><code>code line</code></pre>\n"
    "<blockquote>\n"
    "<p>quoted continuation</p>\n"
    "</blockquote>\n"
    "</dd>\n"
    "</dl>\n"
    "<p>Outside paragraph one.</p>\n"
    "<p>Outside paragraph two.</p>\n"
)

_C5_SOURCE = (
    "Term\n"
    ": Tight definition.\n"
    "\n"
    "First adjacent paragraph.\n"
    "\n"
    "Second adjacent paragraph.\n"
)
_C5_HTML = (
    "<dl>\n"
    "<dt>Term</dt>\n"
    "<dd>Tight definition.</dd>\n"
    "</dl>\n"
    "<p>First adjacent paragraph.</p>\n"
    "<p>Second adjacent paragraph.</p>\n"
)

_C6_SOURCE = (
    "Term One\n"
    ": Definition one.\n"
    "\n"
    "A plain paragraph between groups.\n"
    "\n"
    "Term Two\n"
    ": Definition two.\n"
)
_C6_HTML = (
    "<dl>\n"
    "<dt>Term One</dt>\n"
    "<dd>Definition one.</dd>\n"
    "</dl>\n"
    "<p>A plain paragraph between groups.</p>\n"
    "<dl>\n"
    "<dt>Term Two</dt>\n"
    "<dd>Definition two.</dd>\n"
    "</dl>\n"
)

_C7_SOURCE = (
    "First Term\n"
    ": Definition of the first term.\n"
    "\n"
    "Second Term\n"
    ": First definition of the second term.\n"
    ": Second definition of the second term.\n"
)
_C7_HTML = (
    "<dl>\n"
    "<dt>First Term</dt>\n"
    "<dd>Definition of the first term.</dd>\n"
    "<dt>Second Term</dt>\n"
    "<dd>First definition of the second term.</dd>\n"
    "<dd>Second definition of the second term.</dd>\n"
    "</dl>\n"
)

_C8_SOURCE = (
    "Alpha\n"
    "Beta\n"
    ": Shared def with a nested list:\n"
    "\n"
    "    - item one\n"
    "    - item two\n"
    "\n"
    "    After the list, still inside the shared entry.\n"
    "\n"
    "Independent closing paragraph.\n"
)
_C8_HTML = (
    "<dl>\n"
    "<dt>Alpha</dt>\n"
    "<dt>Beta</dt>\n"
    "<dd><p>Shared def with a nested list:</p>\n"
    "<ul>\n"
    "<li>item one</li>\n"
    "<li>item two</li>\n"
    "</ul>\n"
    "<p>After the list, still inside the shared entry.</p>\n"
    "</dd>\n"
    "</dl>\n"
    "<p>Independent closing paragraph.</p>\n"
)

_C9_SOURCE = "Alpha\nBeta\nGamma\n: one shared definition\n"
_C9_HTML = (
    "<dl>\n"
    "<dt>Alpha</dt>\n"
    "<dt>Beta</dt>\n"
    "<dt>Gamma</dt>\n"
    "<dd>one shared definition</dd>\n"
    "</dl>\n"
)

_C10_SOURCE = "Term A\nTerm B\n\n: shared loose definition\n"
_C10_HTML = (
    "<dl>\n"
    "<dt>Term A</dt>\n"
    "<dt>Term B</dt>\n"
    "<dd><p>shared loose definition</p>\n"
    "</dd>\n"
    "</dl>\n"
)

_C11_SOURCE = (
    "Term A\n"
    "Term B\n"
    ": first shared\n"
    "\n"
    "    first continuation\n"
    ": second shared\n"
)
_C11_HTML = (
    "<dl>\n"
    "<dt>Term A</dt>\n"
    "<dt>Term B</dt>\n"
    "<dd><p>first shared</p>\n"
    "<p>first continuation</p>\n"
    "</dd>\n"
    "<dd>second shared</dd>\n"
    "</dl>\n"
)

CASES: Tuple[DefListCase, ...] = (
    DefListCase(
        name="multiple_terms_share_one_definition",
        source=_C1_SOURCE,
        expected_html=_C1_HTML,
        expected_model=[
            [
                {
                    "terms": ["Term A", "Term B"],
                    "defs": [[("text", "Shared definition.", ())]],
                }
            ]
        ],
        expected_top_level_tags=("dl",),
        expected_ast_top_types=("def_list",),
    ),
    DefListCase(
        name="multiple_terms_share_multiple_definitions",
        source=_C2_SOURCE,
        expected_html=_C2_HTML,
        expected_model=[
            [
                {
                    "terms": ["Term A", "Term B"],
                    "defs": [
                        [("text", "First shared definition.", ())],
                        [("text", "Second shared definition.", ())],
                    ],
                }
            ]
        ],
        expected_top_level_tags=("dl",),
        expected_ast_top_types=("def_list",),
    ),
    DefListCase(
        name="shared_terms_with_continuation_and_nested_list",
        source=_C3_SOURCE,
        expected_html=_C3_HTML,
        expected_model=[
            [
                {
                    "terms": ["Term A", "Term B"],
                    "defs": [
                        [
                            ("p", "Shared opening.", ()),
                            (
                                "p",
                                "Continuation paragraph inside the shared entry.",
                                (),
                            ),
                            (
                                "ul",
                                "Nested alpha Nested beta",
                                (
                                    ("li", "Nested alpha", (("text", "Nested alpha", ()),)),
                                    ("li", "Nested beta", (("text", "Nested beta", ()),)),
                                ),
                            ),
                        ]
                    ],
                }
            ]
        ],
        expected_top_level_tags=("dl",),
        expected_ast_top_types=("def_list",),
    ),
    DefListCase(
        name="continuation_code_and_quote_stay_in_entry_then_paragraphs_outside",
        source=_C4_SOURCE,
        expected_html=_C4_HTML,
        expected_model=[
            [
                {
                    "terms": ["Term"],
                    "defs": [
                        [
                            ("p", "Definition opening.", ()),
                            ("p", "Continuation text.", ()),
                            ("pre", "code line", (("code", "code line", ()),)),
                            (
                                "blockquote",
                                "quoted continuation",
                                (("p", "quoted continuation", ()),),
                            ),
                        ]
                    ],
                }
            ]
        ],
        expected_top_level_tags=("dl", "p", "p"),
        expected_ast_top_types=("def_list", "paragraph", "blank_line", "paragraph"),
    ),
    DefListCase(
        name="adjacent_paragraphs_remain_independent",
        source=_C5_SOURCE,
        expected_html=_C5_HTML,
        expected_model=[
            [
                {
                    "terms": ["Term"],
                    "defs": [[("text", "Tight definition.", ())]],
                }
            ]
        ],
        expected_top_level_tags=("dl", "p", "p"),
        expected_ast_top_types=("def_list", "paragraph", "blank_line", "paragraph"),
    ),
    DefListCase(
        name="paragraph_between_groups_keeps_two_lists_separate",
        source=_C6_SOURCE,
        expected_html=_C6_HTML,
        expected_model=[
            [
                {
                    "terms": ["Term One"],
                    "defs": [[("text", "Definition one.", ())]],
                }
            ],
            [
                {
                    "terms": ["Term Two"],
                    "defs": [[("text", "Definition two.", ())]],
                }
            ],
        ],
        expected_top_level_tags=("dl", "p", "dl"),
        expected_ast_top_types=("def_list", "paragraph", "blank_line", "def_list"),
    ),
    DefListCase(
        name="separate_term_groups_merge_into_one_dl_with_correct_entries",
        source=_C7_SOURCE,
        expected_html=_C7_HTML,
        expected_model=[
            [
                {
                    "terms": ["First Term"],
                    "defs": [[("text", "Definition of the first term.", ())]],
                },
                {
                    "terms": ["Second Term"],
                    "defs": [
                        [("text", "First definition of the second term.", ())],
                        [("text", "Second definition of the second term.", ())],
                    ],
                },
            ]
        ],
        expected_top_level_tags=("dl",),
        expected_ast_top_types=("def_list",),
    ),
    DefListCase(
        name="continuation_after_nested_list_stays_in_shared_entry",
        source=_C8_SOURCE,
        expected_html=_C8_HTML,
        expected_model=[
            [
                {
                    "terms": ["Alpha", "Beta"],
                    "defs": [
                        [
                            ("p", "Shared def with a nested list:", ()),
                            (
                                "ul",
                                "item one item two",
                                (
                                    ("li", "item one", (("text", "item one", ()),)),
                                    ("li", "item two", (("text", "item two", ()),)),
                                ),
                            ),
                            (
                                "p",
                                "After the list, still inside the shared entry.",
                                (),
                            ),
                        ]
                    ],
                }
            ]
        ],
        expected_top_level_tags=("dl", "p"),
        expected_ast_top_types=("def_list", "paragraph"),
    ),
    DefListCase(
        name="three_terms_share_one_definition",
        source=_C9_SOURCE,
        expected_html=_C9_HTML,
        expected_model=[
            [
                {
                    "terms": ["Alpha", "Beta", "Gamma"],
                    "defs": [[("text", "one shared definition", ())]],
                }
            ]
        ],
        expected_top_level_tags=("dl",),
        expected_ast_top_types=("def_list",),
    ),
    DefListCase(
        name="multiple_terms_share_loose_definition",
        source=_C10_SOURCE,
        expected_html=_C10_HTML,
        expected_model=[
            [
                {
                    "terms": ["Term A", "Term B"],
                    "defs": [[("p", "shared loose definition", ())]],
                }
            ]
        ],
        expected_top_level_tags=("dl",),
        expected_ast_top_types=("def_list",),
    ),
    DefListCase(
        name="continuation_between_markers_belongs_to_first_definition",
        source=_C11_SOURCE,
        expected_html=_C11_HTML,
        expected_model=[
            [
                {
                    "terms": ["Term A", "Term B"],
                    "defs": [
                        [
                            ("p", "first shared", ()),
                            ("p", "first continuation", ()),
                        ],
                        [("text", "second shared", ())],
                    ],
                }
            ]
        ],
        expected_top_level_tags=("dl",),
        expected_ast_top_types=("def_list",),
    ),
)


def _make_markdown(use_speedup: bool, ast: bool) -> Any:
    plugins = ["def_list", "speedup"] if use_speedup else ["def_list"]
    return create_markdown(renderer=None if ast else "html", plugins=plugins)


# ---------------------------------------------------------------------------
# Exact parse-tree assertions (the structure layer)
# ---------------------------------------------------------------------------


def test_multiple_terms_sharing_one_definition_have_exact_ast() -> None:
    """Two consecutive term lines become two heads sharing one item."""
    md = create_markdown(renderer=None, plugins=["def_list"])
    assert md(_C1_SOURCE) == [
        {
            "type": "def_list",
            "children": [
                {
                    "type": "def_list_head",
                    "children": [{"type": "text", "raw": "Term A"}],
                },
                {
                    "type": "def_list_head",
                    "children": [{"type": "text", "raw": "Term B"}],
                },
                {
                    "type": "def_list_item",
                    "children": [
                        {
                            "type": "block_text",
                            "children": [{"type": "text", "raw": "Shared definition."}],
                        }
                    ],
                },
            ],
        }
    ]


def test_multiple_terms_sharing_two_definitions_have_exact_ast() -> None:
    """The shared term run is followed by both definition items in order."""
    md = create_markdown(renderer=None, plugins=["def_list"])
    assert md(_C2_SOURCE) == [
        {
            "type": "def_list",
            "children": [
                {
                    "type": "def_list_head",
                    "children": [{"type": "text", "raw": "Term A"}],
                },
                {
                    "type": "def_list_head",
                    "children": [{"type": "text", "raw": "Term B"}],
                },
                {
                    "type": "def_list_item",
                    "children": [
                        {
                            "type": "block_text",
                            "children": [
                                {"type": "text", "raw": "First shared definition."}
                            ],
                        }
                    ],
                },
                {
                    "type": "def_list_item",
                    "children": [
                        {
                            "type": "block_text",
                            "children": [
                                {"type": "text", "raw": "Second shared definition."}
                            ],
                        }
                    ],
                },
            ],
        }
    ]


# ---------------------------------------------------------------------------
# Exact rendered-HTML assertions (the output layer)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
@pytest.mark.parametrize("use_speedup", [False, True], ids=["def_list", "def_list+speedup"])
def test_rendered_html_matches_expected_attribution(case: DefListCase, use_speedup: bool) -> None:
    md = _make_markdown(use_speedup, ast=False)
    assert md(case.source) == case.expected_html


# ---------------------------------------------------------------------------
# Cross-layer entry relationship: AST model == intended model == HTML model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
@pytest.mark.parametrize("use_speedup", [False, True], ids=["plain", "speedup-plugin"])
def test_ast_and_html_share_the_same_term_entry_relationships(
    case: DefListCase, use_speedup: bool
) -> None:
    ast_md = _make_markdown(use_speedup, ast=True)
    html_md = _make_markdown(use_speedup, ast=False)

    ast_tokens = ast_md(case.source)
    rendered_html = html_md(case.source)

    ast_model = ast_dl_model(ast_tokens)
    html_model = html_dl_model(rendered_html)

    # The parse tree must encode the intended term/definition grouping.
    assert_models_equal(
        ast_model,
        case.expected_model,
        label=f"{case.name} [AST vs expected]",
    )

    # The rendered HTML, parsed back independently, must encode the same
    # intended grouping.
    assert_models_equal(
        html_model,
        case.expected_model,
        label=f"{case.name} [HTML vs expected]",
    )

    # And the two delivered layers must agree with each other exactly at the
    # entry/block-attribution level.  A failure here is the "two layers
    # disagree on attribution" signal the suite is built to surface.
    assert_models_equal(
        ast_model,
        html_model,
        label=f"{case.name} [AST vs rendered HTML]",
    )


# ---------------------------------------------------------------------------
# Block boundaries around the lists
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_top_level_blocks_keep_their_boundaries(case: DefListCase) -> None:
    ast_md = create_markdown(renderer=None, plugins=["def_list"])
    html_md = create_markdown(plugins=["def_list"])

    ast_top_types = [token["type"] for token in ast_md(case.source)]
    assert tuple(ast_top_types) == case.expected_ast_top_types

    html_top_tags = html_top_level_tags(html_md(case.source))
    assert tuple(html_top_tags) == case.expected_top_level_tags

    # Every ordinary paragraph named by the boundary expectations is a real
    # top-level AST token rather than a child of a definition item.
    dl_tokens = [token for token in ast_md(case.source) if token["type"] == "def_list"]
    for dl in dl_tokens:
        for child in dl.get("children", []):
            assert child["type"] in ("def_list_head", "def_list_item")
            if child["type"] == "def_list_item":
                for block in child.get("children", []):
                    assert block["type"] not in ("def_list", "def_list_head", "def_list_item")


# ---------------------------------------------------------------------------
# Golden fixture corpus: every def_list.txt example passes the cross-check
# ---------------------------------------------------------------------------


def test_golden_def_list_fixtures_are_cross_layer_consistent() -> None:
    fixture_path = Path(__file__).parent / "fixtures" / "def_list.txt"
    examples = list(parse_examples(fixture_path.read_text(encoding="utf-8")))
    assert len(examples) >= 15  # the file ships a stable corpus of examples

    ast_md = create_markdown(renderer=None, plugins=["def_list"])
    html_md = create_markdown(plugins=["def_list"])

    dl_examples = 0
    for name, markdown_source, _expected_html in examples:
        ast_model = ast_dl_model(ast_md(markdown_source))
        html_model = html_dl_model(html_md(markdown_source))
        assert_models_equal(ast_model, html_model, label=f"fixture {name}")
        dl_examples += int(bool(ast_model))

    # The corpus contains several real definition lists (including the
    # multi-entry and nested-block cases); make sure the checker actually
    # exercised dl structures rather than only empty models.
    assert dl_examples >= 8


# ---------------------------------------------------------------------------
# The diagnostic oracle itself must catch a layer-attribution disagreement
# ---------------------------------------------------------------------------


def test_attribution_diff_reports_a_cross_layer_misattribution() -> None:
    ast_model: DocumentModel = [
        [
            {
                "terms": ["Term"],
                "defs": [[("text", "content owned by the term", ())]],
            }
        ]
    ]
    # Simulate the rendered layer attributing the same block to a different
    # definition (the kind of drift the cross-layer test must reveal).
    divergent_html_model: DocumentModel = [
        [
            {
                "terms": ["Term"],
                "defs": [[("text", "content moved to another entry", ())]],
            }
        ]
    ]

    errors = diff_dl_models(ast_model, divergent_html_model, label="synthetic-drift")
    assert errors, "the comparator must flag attribution drift"
    joined = "\n".join(errors)
    assert "dl[0] entry[0]" in joined
    assert "content owned by the term" in joined
    assert "content moved to another entry" in joined

    # A term-grouping drift (one term dropped from the shared head run) is
    # reported at the entry level as well.
    dropped_term_model: DocumentModel = [
        [
            {
                "terms": ["Term B"],
                "defs": [[("text", "content owned by the term", ())]],
            }
        ]
    ]
    term_errors = diff_dl_models(ast_model, dropped_term_model, label="synthetic-term-drift")
    assert any("TERM GROUPING mismatch" in line for line in term_errors)


def test_html_model_extractor_follows_nested_blocks_into_dd() -> None:
    """Sanity check for the independent HTML extraction path."""
    html = (
        "<dl>\n"
        "<dt>Term A</dt>\n"
        "<dt>Term B</dt>\n"
        '<dd><p>first</p>\n<ul>\n<li>one</li>\n</ul>\n'
        "<pre><code>code</code></pre>\n</dd>\n"
        "</dl>\n"
    )
    model = html_dl_model(html)
    assert model == [
        [
            {
                "terms": ["Term A", "Term B"],
                "defs": [
                    [
                        ("p", "first", ()),
                        ("ul", "one", (("li", "one", (("text", "one", ()),)),)),
                        ("pre", "code", (("code", "code", ()),)),
                    ]
                ],
            }
        ]
    ]
