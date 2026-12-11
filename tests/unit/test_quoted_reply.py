"""Cutting quoted history from emailed replies, with real mail-client bodies as fixtures."""

from pathlib import Path

import pytest

from escalated.mail import quoted_reply

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "email_replies"


def reply_fixture(name):
    # newline="" keeps the CRLF line endings real mail has.
    with open(FIXTURES / name, encoding="utf-8", newline="") as handle:
        return handle.read()


def test_text_fixtures_keep_real_mail_line_endings():
    assert "\r\n" in reply_fixture("gmail.txt")
    assert "\r\n" in reply_fixture("outlook.txt")


@pytest.mark.parametrize(
    "fixture,expected",
    [
        ("gmail.txt", "I've reset the printer queue. Can you try again and let me know?\n\nDana"),
        ("apple-ios.txt", "Thanks, that fixed it.\n\nSent from my iPhone"),
        ("apple-macos.txt", "Will do, I'll send the label today."),
        ("outlook.txt", "Hi Sam,\n\nThe replacement ships Monday.\n\nRegards,\nDana Agent"),
        ("outlook-original-message.txt", "Approved, go ahead with the refund."),
    ],
    ids=[
        "Gmail, attribution wrapped over two lines",
        "Apple Mail on iOS, quoted attribution",
        "Apple Mail on macOS",
        "Outlook, From/Sent block under a rule",
        "Outlook, Original Message line",
    ],
)
def test_keeps_only_the_new_text_of_a_plain_text_reply(fixture, expected):
    assert quoted_reply.strip_text(reply_fixture(fixture)) == expected


def test_cuts_at_the_marker_line_alone():
    assert quoted_reply.strip_text("Sounds good.\n\n##- Reply above this line -##\nOld text") == "Sounds good."
    assert quoted_reply.strip_text("Ja.\n> ##- Oberhalb dieser Zeile antworten -##\n> Alt") == "Ja."


def test_leaves_a_body_without_quoted_history_unchanged():
    body = "Line one\n\nOn second thought, keep it open.\nThanks"

    assert quoted_reply.strip_text(body) == body


def test_keeps_the_whole_body_when_nothing_is_above_the_quote_unless_told_not_to():
    body = "On Tue, Dec 9, 2026 at 10:15 AM Acme <a@b.c> wrote:\n> old\n\nMy answer below the quote."

    assert quoted_reply.strip_text(body) == body
    assert quoted_reply.strip_text(body, keep_whole_if_empty=False) == ""


@pytest.mark.parametrize(
    "fixture,kept,removed",
    [
        (
            "gmail.html",
            ["<b>Can you try again</b>", "Dana"],
            ["gmail_quote", "wrote:", "Reply above this line", "still smoking"],
        ),
        (
            "outlook.html",
            ["<i>Monday</i>", "Dana"],
            ["From:", "divRplyFwdMsg", "Reply above this line", "ESC-00042"],
        ),
        (
            "apple.html",
            ["<u>fixed</u>", "Sent from my iPhone"],
            ["wrote:", "blockquote", "Reply above this line"],
        ),
    ],
    ids=["Gmail", "Outlook", "Apple Mail"],
)
def test_keeps_the_formatting_above_the_cut_in_an_html_reply(fixture, kept, removed):
    html = quoted_reply.strip_html(reply_fixture(fixture))

    for fragment in kept:
        assert fragment in html
    for fragment in removed:
        assert fragment not in html


def test_leaves_html_without_a_quote_unchanged():
    html = "<p>Just an answer, <b>no</b> quote.</p>"

    assert quoted_reply.strip_html(html) == html


def test_an_html_reply_with_nothing_above_the_quote_is_kept_whole_unless_told_not_to():
    html = '<blockquote type="cite">old</blockquote>'

    assert quoted_reply.strip_html(html) == html
    assert quoted_reply.strip_html(html, keep_whole_if_empty=False) == ""


def test_the_marker_line_is_cut_wherever_it_is_quoted():
    assert quoted_reply.MARKER_PATTERN.search(quoted_reply.marker_line())
    assert quoted_reply.MARKER_PATTERN.search("> > ##- Répondez au-dessus de cette ligne -##")
