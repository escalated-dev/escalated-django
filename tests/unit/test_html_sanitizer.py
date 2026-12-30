import pytest

from escalated.mail.html_sanitizer import sanitize
from escalated.services.inbound_email_service import InboundEmailService


@pytest.mark.parametrize(
    "html",
    [
        "<img/src=x/onerror=alert(1)>",
        '<img src="x"onerror="alert(1)">',
        "<svg/onload=alert(1)>",
        '<a href="&#106;avascript:alert(1)">x</a>',
        '<a href="java\nscript:alert(1)">x</a>',
        '<a href="data:text/html,<script>alert(1)</script>">x</a>',
        "<script>alert(1)</script>",
        "<script>alert(1)",
        '<p style="background: url(javascript:alert(1))" onclick=alert(1)>x</p>',
        '<img src="data:image/svg+xml;base64,PHN2Zz4=">',
        "<<script>script>alert(1)<</script>/script>",
        '<div title="&quot; onmouseover=&quot;alert(1)">x</div>',
        "<svg><style><img src=x onerror=alert(1)></style></svg>",
    ],
)
def test_only_ordinary_formatting_is_left(html):
    clean = InboundEmailService._sanitize_html(html).lower()

    assert "<script" not in clean and "<svg" not in clean and "javascript" not in clean and "data:" not in clean
    assert 'onmouseover="' not in clean
    for handler in ("onerror", "onload", "onclick"):
        assert handler not in clean


def test_formatting_links_and_inline_images_are_kept():
    html = (
        '<div style="color: red; position: fixed"><p>A &amp; B <b>bold</b><br></p>'
        '<a href="https://example.com/?a=1&amp;b=2">link</a><img src="cid:logo" alt="Logo"></div>'
    )
    assert sanitize(html) == html.replace("; position: fixed", "")


def test_unknown_tags_leave_their_text_and_tags_are_balanced():
    assert sanitize("<o:p>Hello</o:p> <center>world</center>") == "Hello world"
    assert sanitize("</div></div><b>x<i>y</b>z") == "<b>x<i>y</i></b>z"
    assert sanitize("<p>one<p>two") == "<p>one</p><p>two</p>"


def test_the_head_and_code_are_dropped_but_a_tag_left_open_does_not_hide_the_message():
    page = "<html><head><title>T</title><style>p{}</style><body><p>Hi</p><svg><text>x</text></svg></body></html>"
    assert sanitize(page) == "<p>Hi</p>"
    assert sanitize("<object><p>Hi</p>") == "<p>Hi</p>"
    assert sanitize("2 < 3 & 4 > 1") == "2 &lt; 3 &amp; 4 &gt; 1"


def test_malformed_marked_sections_do_not_hide_the_message():
    # Read as text or as a comment, depending on the Python version.
    result = sanitize("<p>Hi</p><![Example]><script>x</script>")
    assert result in ("<p>Hi</p>", "<p>Hi</p>&lt;![Example]&gt;")
