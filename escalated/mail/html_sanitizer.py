"""
Reduces an email's HTML body to ordinary formatting.

The body is parsed once and written out again from its parts, so only the
tags, attributes, style properties and URL schemes listed here can appear in
the result. Other tags are removed but their text is kept, except for the
elements in DROPPED_TAGS.
"""

import re
from collections import Counter
from html import escape
from html.parser import HTMLParser

TAGS = frozenset(
    "p br b strong i em u a ul ol li h1 h2 h3 h4 h5 h6 blockquote pre code"
    " table thead tbody tr th td img hr div span sub sup".split()
)
VOID_TAGS = frozenset(["br", "hr", "img"])

# Elements whose content is not readable text.
DROPPED_TAGS = frozenset(
    "title script style template noscript noframes noembed iframe object applet svg math xmp".split()
)
# Of those, the ones whose content is never shown, even when they are not closed.
_CODE_TAGS = frozenset(["script", "style"])

GLOBAL_ATTRIBUTES = ("style", "title", "dir", "lang", "align", "valign", "width", "height", "bgcolor")
TAG_ATTRIBUTES = {
    "a": ("href",),
    "img": ("src", "alt"),
    "table": ("border", "cellpadding", "cellspacing"),
    "td": ("colspan", "rowspan"),
    "th": ("colspan", "rowspan"),
    "ol": ("start", "type"),
    "ul": ("type",),
    "li": ("value",),
}

# An opening tag that ends an open one of the same name.
_NOT_NESTED = frozenset(["p", "li", "tr", "td", "th"])

_HREF = re.compile(r"(?:https?|mailto|tel):", re.IGNORECASE)
_SRC = re.compile(r"(?:https?:|cid:|data:image/(?:png|gif|jpe?g|webp);base64,)", re.IGNORECASE)
_STYLE_PROPERTY = re.compile(
    r"(?:color|background-color|font(?:-(?:family|size|style|weight|variant))?|line-height|letter-spacing"
    r"|text-(?:align|decoration|indent|transform)|vertical-align|white-space|word-break|word-wrap|overflow-wrap"
    r"|direction|width|height|max-width|min-width|list-style-type|(?:margin|padding)(?:-(?:top|right|bottom|left))?"
    r"|border(?:-(?:top|right|bottom|left))?(?:-(?:color|style|width))?|border-(?:collapse|spacing|radius))"
)
_STYLE_VALUE = re.compile(r"[\w\s.,#%()\"'!+-]+")
_STYLE_REFUSED = re.compile(r"url|expression|image|var\s*\(", re.IGNORECASE)
_NEGATIVE = re.compile(r"-|calc", re.IGNORECASE)


def _url(value: str, allowed: re.Pattern) -> str | None:
    # Browsers ignore these characters when they read the scheme.
    value = re.sub(r"[\x00-\x1f\x7f]", "", value).strip()
    return value if allowed.match(value) else None


def _style(value: str) -> str | None:
    kept = []
    for declaration in value.split(";"):
        name, _, setting = declaration.partition(":")
        name, setting = name.strip().lower(), setting.strip()
        if (
            not _STYLE_PROPERTY.fullmatch(name)
            or not _STYLE_VALUE.fullmatch(setting)
            or _STYLE_REFUSED.search(setting)
            or (name.startswith("margin") and _NEGATIVE.search(setting))
        ):
            continue
        kept.append(f"{name}: {setting}")
    return "; ".join(kept) or None


class _Writer(HTMLParser):
    def __init__(self, tags):
        super().__init__(convert_charrefs=True)
        self.tags = tags
        self.out = []
        self.open = []
        self.open_count = Counter()
        # While inside a dropped element: its name, how many of that name are
        # open, and where its content starts in the output.
        self.dropping = None
        self.depth = 0
        self.dropped_from = 0
        self.dropped_open = 0

    def handle_starttag(self, tag, attrs):
        if self.dropping:
            if tag == self.dropping:
                self.depth += 1
                return
        elif tag in DROPPED_TAGS and tag not in self.tags:
            self.dropping, self.depth = tag, 1
            self.dropped_from, self.dropped_open = len(self.out), len(self.open)
            return
        if tag not in self.tags:
            return
        if tag in _NOT_NESTED and self._may_close() and self.open[-1] == tag:
            self._close_last()
        self.out.append(f"<{tag}{self._attributes(tag, attrs)}>")
        if tag not in VOID_TAGS:
            self.open.append(tag)
            self.open_count[tag] += 1

    def handle_startendtag(self, tag, attrs):
        # The slash only counts on svg and math; elsewhere it is ignored.
        if tag not in ("svg", "math"):
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == self.dropping:
            self.depth -= 1
            if self.depth == 0:
                self._discard()
            return
        if not self.open_count[tag]:
            return
        while self._may_close():
            if self._close_last() == tag:
                return

    def handle_data(self, data):
        self.out.append(escape(data.replace("\0", ""), quote=False))

    def result(self) -> str:
        self.close()
        # Unclosed code is discarded; the text after another tag that is never
        # closed is the rest of the message.
        if self.dropping in _CODE_TAGS:
            self._discard()
        self.dropping = None
        while self.open:
            self._close_last()
        return "".join(self.out)

    def _may_close(self) -> bool:
        """Content of a dropped element never closes what was open before it."""
        return len(self.open) > (self.dropped_open if self.dropping else 0)

    def _close_last(self) -> str:
        tag = self.open.pop()
        self.open_count[tag] -= 1
        self.out.append(f"</{tag}>")
        return tag

    def _discard(self):
        for tag in self.open[self.dropped_open :]:
            self.open_count[tag] -= 1
        del self.open[self.dropped_open :]
        del self.out[self.dropped_from :]
        self.dropping = None

    @staticmethod
    def _attributes(tag, attrs) -> str:
        given = {}
        for name, value in attrs:
            # As in a browser, the first of two equal attributes counts.
            given.setdefault(name, value or "")
        out = []
        for name in (*GLOBAL_ATTRIBUTES, *TAG_ATTRIBUTES.get(tag, ())):
            if name not in given:
                continue
            value = given[name]
            if name == "href":
                value = _url(value, _HREF)
            elif name == "src":
                value = _url(value, _SRC)
            elif name == "style":
                value = _style(value)
            if value is not None:
                out.append(f' {name}="{escape(value)}"')
        return "".join(out)


def sanitize(html: str, tags=TAGS) -> str:
    if not html.strip():
        return html
    # HTMLParser raises on some malformed "<![...]>" sections: show them as text.
    for candidate in (html, html.replace("<![", "&lt;![")):
        writer = _Writer(tags)
        try:
            writer.feed(candidate)
            return writer.result()
        except AssertionError:
            continue
    return escape(html)
