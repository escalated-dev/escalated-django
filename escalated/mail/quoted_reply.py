"""
Cuts the quoted history off an emailed reply, so only the new text is saved
on the ticket. A port of escalated-laravel's ``Mail\\QuotedReply``.

The cut is made at the earliest of:

1. the marker line every notification carries while agent replies or
   requester stripping are on: ``##- Reply above this line -##`` (the words
   are translated; any line between ``##-`` and ``-##`` counts);
2. a ``-----Original Message-----`` line (Outlook desktop, Lotus);
3. an ``On <date>, <name> wrote:`` line (Gmail, Apple Mail, Thunderbird),
   also when a client wraps it over two or three lines or quotes it with
   ``>``;
4. an Outlook header block: a ``From:`` line followed within four lines by
   ``Sent:`` or ``Date:``, together with the ``____`` rule above it.

Lines 2 to 4 are also matched in German, French, Spanish, Dutch and Italian.
Text above the cut is kept as written. If nothing is left above the cut
(someone replied below the quote), the body is kept whole by default rather
than losing what they wrote.

HTML bodies are cut on a parsed tree: at the first quote container Gmail,
Apple Mail or Outlook writes (``gmail_quote``, ``blockquote type=cite``,
``divRplyFwdMsg``, the Outlook border-top header div) or the first text
matching the lines above. The markup above the cut keeps its formatting.

Agent replies pass ``keep_whole_if_empty=False``, so a reply with nothing
above the quote comes back empty and is rejected instead of posting the
quoted notification back to the customer.
"""

from __future__ import annotations

import html as html_module
import re
from html.parser import HTMLParser

from django.utils.translation import gettext

#: A marker line, possibly quoted with ">" by the replying client.
MARKER_PATTERN = re.compile(r"^[\s>﻿​]*##-.*-##\s*$")

_ORIGINAL_MESSAGE_PATTERN = re.compile(
    r"^[\s>]*-{2,}\s*(Original Message|Ursprüngliche Nachricht|Message d'origine|Mensaje original"
    r"|Oorspronkelijk bericht|Messaggio originale)\s*-{2,}\s*$",
    re.IGNORECASE,
)
# A complete attribution line ending in "wrote:" (or a translation).
_WROTE_PATTERN = re.compile(
    r"^[\s>]*(On|Am|Le|El|Op|Il)\s.+(wrote|schrieb|a écrit|escribió|schreef|ha scritto)\s*:\s*$",
    re.IGNORECASE,
)
_WROTE_START_PATTERN = re.compile(r"^[\s>]*(On|Am|Le|El|Op|Il)\s.+", re.IGNORECASE)
_WROTE_END_PATTERN = re.compile(r"(wrote|schrieb|a écrit|escribió|schreef|ha scritto)\s*:\s*$", re.IGNORECASE)
_HEADER_FROM_PATTERN = re.compile(r"^[\s>]*\*?(From|Von|De|Van|Da)\s*:\*?\s*\S", re.IGNORECASE)
_HEADER_SENT_PATTERN = re.compile(
    r"^[\s>]*\*?(Sent|Date|Gesendet|Datum|Envoyé|Enviado|Fecha|Verzonden|Inviato|Data)\s*:\*?\s*\S",
    re.IGNORECASE,
)
_RULE_PATTERN = re.compile(r"^[\s>]*_{8,}\s*$")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def marker_line() -> str:
    """The marker line put at the top of notifications, in the active language."""
    return "##- " + gettext("Reply above this line") + " -##"


def strip_text(text: str, keep_whole_if_empty: bool = True) -> str:
    """Cut quoted history from a plain-text body."""
    lines = _LINE_BREAK.split(text)
    cut = _cut_line(lines)
    if cut is None:
        return text

    kept = "\n".join(lines[:cut]).rstrip()
    if not kept.strip():
        return text if keep_whole_if_empty else ""
    return kept


def strip_html(html: str, keep_whole_if_empty: bool = True) -> str:
    """Cut quoted history from an HTML body."""
    if not html or not html.strip():
        return html

    try:
        root = _parse(html)
    except Exception:  # noqa: BLE001 - a body we cannot parse is kept as it is
        return html

    # A full document (Outlook, Apple Mail): work inside its <body>.
    body = _find(root, lambda node: isinstance(node, _Element) and node.tag == "body")
    scope = body or root

    start = _first_quote_node(scope)
    if start is None:
        return html

    _remove_from(start, scope)

    kept = "".join(_serialize(child) for child in scope.children).rstrip()
    if not html_module.unescape(re.sub(r"<[^>]*>", "", kept)).strip():
        return html if keep_whole_if_empty else ""
    return kept


def _cut_line(lines: list[str]) -> int | None:
    """Index of the first line of quoted history, or None."""
    count = len(lines)
    for i, line in enumerate(lines):
        if MARKER_PATTERN.search(line) or _ORIGINAL_MESSAGE_PATTERN.search(line):
            return _include_rule_above(lines, i)

        if _WROTE_PATTERN.search(line):
            return i

        # Gmail wraps a long attribution: "On ..., Name <" / "address> wrote:".
        if _WROTE_START_PATTERN.search(line):
            for j in range(i + 1, min(i + 2, count - 1) + 1):
                if not lines[j].strip():
                    break
                if _WROTE_END_PATTERN.search(lines[j]):
                    return i

        if _HEADER_FROM_PATTERN.search(line):
            for j in range(i + 1, min(i + 4, count - 1) + 1):
                if _HEADER_SENT_PATTERN.search(lines[j]):
                    return _include_rule_above(lines, i)

    return None


def _include_rule_above(lines: list[str], index: int) -> int:
    """Move a cut up to an Outlook "________" rule just above it, skipping blank lines between them."""
    for k in range(index - 1, -1, -1):
        if not lines[k].strip():
            continue
        return k if _RULE_PATTERN.search(lines[k]) else index
    return index


# ---------------------------------------------------------------------------
# A small HTML tree, enough to find the quote and keep the markup above it.
# ---------------------------------------------------------------------------

_VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_RAW_TEXT_TAGS = {"script", "style"}


class _Node:
    parent: _Element | None = None


class _Text(_Node):
    def __init__(self, text, raw=False):
        self.text = text
        self.raw = raw


class _Raw(_Node):
    """Markup kept as written: comments, doctype, processing instructions."""

    def __init__(self, markup):
        self.markup = markup


class _Element(_Node):
    def __init__(self, tag, attrs, start_tag, void=False):
        self.tag = tag
        self.attrs = attrs
        self.start_tag = start_tag
        self.void = void
        self.children = []

    def attr(self, name):
        for key, value in self.attrs:
            if key == name:
                return value or ""
        return ""

    def append(self, node):
        node.parent = self
        self.children.append(node)


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Element("#root", [], "")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        element = _Element(tag, attrs, self.get_starttag_text() or f"<{tag}>", void=tag in _VOID_TAGS)
        self.stack[-1].append(element)
        if not element.void:
            self.stack.append(element)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].append(_Element(tag, attrs, self.get_starttag_text() or f"<{tag}/>", void=True))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        raw = self.stack[-1].tag in _RAW_TEXT_TAGS
        current = self.stack[-1]
        last = current.children[-1] if current.children else None
        if isinstance(last, _Text) and last.raw == raw:
            last.text += data
        else:
            current.append(_Text(data, raw=raw))

    def handle_comment(self, data):
        self.stack[-1].append(_Raw(f"<!--{data}-->"))

    def handle_decl(self, decl):
        self.stack[-1].append(_Raw(f"<!{decl}>"))

    def handle_pi(self, data):
        self.stack[-1].append(_Raw(f"<?{data}>"))

    def unknown_decl(self, data):
        self.stack[-1].append(_Raw(f"<![{data}]>"))


def _parse(html: str) -> _Element:
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


def _walk(node: _Element):
    """Every node under ``node``, depth-first in document order."""
    for child in node.children:
        yield child
        if isinstance(child, _Element):
            yield from _walk(child)


def _find(node: _Element, predicate):
    return next((child for child in _walk(node) if predicate(child)), None)


def _first_quote_node(root: _Element):
    for node in _walk(root):
        if isinstance(node, _Element) and _is_quote_container(node):
            return node
        if isinstance(node, _Text) and not node.raw:
            for line in _LINE_BREAK.split(node.text):
                if MARKER_PATTERN.search(line) or _ORIGINAL_MESSAGE_PATTERN.search(line) or _WROTE_PATTERN.search(line):
                    return node
    return None


def _is_quote_container(element: _Element) -> bool:
    tag = element.tag
    classes = f" {element.attr('class').lower()} "
    element_id = element.attr("id").lower()
    style = re.sub(r"\s+", "", element.attr("style")).lower()
    return (
        " gmail_quote " in classes  # Gmail
        or (tag == "blockquote" and element.attr("type").lower() == "cite")  # Apple Mail, Thunderbird
        or " moz-cite-prefix " in classes  # Thunderbird attribution
        or element_id in ("divrplyfwdmsg", "appendonsend")  # Outlook on the web / new Outlook
        or " outlookmessageheader " in classes
        or (tag == "div" and "border:none;border-top:solid" in style)  # Outlook desktop header block
    )


def _remove_from(node: _Node, root: _Element) -> None:
    """Remove a node and everything after it in document order, up to the root."""
    current = node
    while current is not None and current is not root:
        parent = current.parent
        index = next(i for i, child in enumerate(parent.children) if child is current)
        parent.children = parent.children[: index if current is node else index + 1]
        current = parent


def _serialize(node: _Node) -> str:
    if isinstance(node, _Text):
        return node.text if node.raw else html_module.escape(node.text, quote=False)
    if isinstance(node, _Raw):
        return node.markup
    inner = "".join(_serialize(child) for child in node.children)
    if node.void:
        return node.start_tag
    return f"{node.start_tag}{inner}</{node.tag}>"
