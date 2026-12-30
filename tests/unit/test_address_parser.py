import pytest

from escalated.mail import address_parser


@pytest.mark.parametrize(
    ("header", "email", "name"),
    [
        ("jane@example.com", "jane@example.com", ""),
        ("<jane@example.com>", "jane@example.com", ""),
        ("Jane Doe <jane@example.com>", "jane@example.com", "Jane Doe"),
        ('"Doe, Jane" <jane@example.com>', "jane@example.com", "Doe, Jane"),
        (r'"Jane \"JD\" Doe" <jane@example.com>', "jane@example.com", 'Jane "JD" Doe'),
        ("Doe, Jane <jane@example.com>", "jane@example.com", "Doe, Jane"),
        ("Jane\r\n Doe\r\n\t<jane@example.com>", "jane@example.com", "Jane Doe"),
        ("jane@example.com <jane@example.com>", "jane@example.com", "jane@example.com"),
        ('"<other@example.org>" <jane@example.com>', "jane@example.com", "<other@example.org>"),
        ("(<other@example.org>) jane@example.com", "jane@example.com", ""),
        ("Jane (a (b) <other@example.org>) <jane@example.com>", "jane@example.com", "Jane"),
        ('Jane "JD <jane@example.com>', "jane@example.com", 'Jane "JD'),
        ("Jane :( <jane@example.com>", "jane@example.com", "Jane :("),
        (r'Jane <"a\">b"@example.org>', r'"a\">b"@example.org', "Jane"),
        ("Jane @ Acme <jane@example.com>", "jane@example.com", "Jane @ Acme"),
        ("jane@example.com (Doe, Jane)", "jane@example.com", ""),
        ("jane@example.com, ", "jane@example.com", ""),
        ("Team: jane@example.com;", "jane@example.com", ""),
        ('"<other@example.org>"@example.com', '"<other@example.org>"@example.com', ""),
    ],
)
def test_reads_the_one_sender(header, email, name):
    assert address_parser.sender(header) == (name, email)


@pytest.mark.parametrize(
    "header",
    [
        "a@example.com, b@example.org",
        "A <a@example.com>, B <b@example.org>",
        "<a@example.com> <b@example.org>",
        "<a@example.com> b@example.org",
        "a@example.com, b @ example.org",
        "b @ example.org; a@example.com",
        "a@example.com, b (x) @ (y) example.org",
        "A <a@example.com>, <b(x)@example.org>",
        "a@example.com (x, b@example.org",
        "a@example.com, B <b@example.org",
        "Team: a@example.com, b@example.org;",
        "b@example.org: a@example.com",
        "a@example.com, b@[IPv6:2001:db8::1]",
        '"a"@example.com, "b, c"@example.org',
        "Jane Doe",
        "a@example.com b@example.org",
    ],
)
def test_several_or_no_addresses_identify_nobody(header):
    assert address_parser.sender(header) == (header, "")


def test_first_recipient():
    assert address_parser.first_email('"x@y.z" <a@example.com>, b@example.org') == "a@example.com"
    assert address_parser.first_email("nobody") == ""


@pytest.mark.parametrize(
    "value",
    ["a" + " " * 200000 + "x<", "<" * 200000, "(" * 200000, '"' * 200001, "a@b," * 50000, '<"' + "\\" * 200000],
    ids=["spaces", "angles", "parentheses", "quotes", "addresses", "backslashes"],  # Windows limits their length.
)
def test_long_values_are_read_in_one_pass(value):
    address_parser.sender(value)
