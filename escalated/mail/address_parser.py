"""
Reads the mailboxes in an RFC 5322 address header (From, To), as
escalated-laravel's ``AddressParser`` does.

Text in a quoted display name or a comment is never taken for an address. One
pass over the value; a quote, comment or angle bracket that is never closed is
ordinary text, as providers also hand over decoded names.
"""

import re

_ADDRESS = re.compile(
    r'(?:"(?:[^"\\\x00-\x1f]|\\[^\x00-\x1f])*"|[^\s"<>()@,;:\\]+)@[^\s"<>()@,;:\\]+',
)


def sender(value) -> tuple[str, str]:
    """
    The one sender of a message, as ``(name, email)``. When the value names
    several mailboxes, or none, the email is empty and the name holds the text
    as it was sent, so nobody is taken for the sender.
    """
    value = str(value or "")
    mailboxes = parse(value)
    if len(mailboxes) == 1 and mailboxes[0][1]:
        return mailboxes[0]
    return unidentified(value)


def unidentified(value: str) -> tuple[str, str]:
    return _clean(value)[:255], ""


def first_email(value) -> str:
    """The first address in a recipient list, or an empty string."""
    return next((email for _, email in parse(str(value or "")) if email), "")


def parse(value: str) -> list[tuple[str, str]]:
    """
    Every mailbox in the value, as ``(name, email)``. A mailbox whose address
    cannot be told apart (two bracketed addresses under one name, or an entry
    with an @ that is not exactly an address) has an empty email.
    """
    mailboxes = []
    # name is for display; bare keeps quotes, for an address without brackets.
    name, bare, angles = [], [], []
    at = False  # Whether bare has an @ outside quotes.
    unclosed = set()
    length = len(value)

    i = 0
    while i <= length:
        char = value[i] if i < length else ","

        if char in ",;":
            text = "".join(bare)
            if not angles:
                email = _address(text)
            else:
                email = _address(angles[0]) if len(angles) == 1 and "@" not in text else ""
            if angles or email or at:
                mailboxes.append((_clean("".join(name)) if angles else "", email))
                name, bare, angles, at = [], [], [], False
            else:
                # "Doe, Jane <jane@example.com>": still part of the name.
                name.append(char)
                bare = []
            i += 1
            continue

        if char in '"(<' and char not in unclosed:
            end = _closing(value, i)
            if end is None:
                unclosed.add(char)
            else:
                inner = value[i + 1 : end]
                if char == '"':
                    name.append(re.sub(r"\\(.)", r"\1", inner, flags=re.S))
                    bare.append(f'"{inner}"')
                elif char == "<":
                    angles.append(inner)
                    # From here on, bare is what follows the brackets.
                    bare, at = [], False
                i = end + 1
                continue

        name.append(char)
        # "Team: a@example.com, b@example.com;" names a group first.
        if char == ":" and not at:
            bare = []
        else:
            bare.append(char)
            at = at or char == "@"
        i += 1

    return mailboxes


def _closing(value: str, start: int) -> int | None:
    """Position of the character that closes the quote, comment or bracket opened at start."""
    opened = value[start]
    depth = 1
    quoted = False
    i = start + 1
    while i < len(value):
        char = value[i]
        if char == "\\" and (opened != "<" or quoted):
            i += 1
        elif opened == '"':
            if char == '"':
                return i
        elif opened == "(":
            depth += {"(": 1, ")": -1}.get(char, 0)
            if depth == 0:
                return i
        elif char == '"':
            quoted = not quoted
        elif char == ">" and not quoted:
            return i
        i += 1
    return None


def _address(text: str) -> str:
    """The address in the text, or an empty string when it is not exactly one."""
    text = text.strip()
    return text if _ADDRESS.fullmatch(text) else ""


def _clean(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()
