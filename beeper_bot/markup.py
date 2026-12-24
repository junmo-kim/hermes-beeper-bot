"""Convert text between Beeper and Hermes: Beeper reads Markdown and returns HTML."""

from __future__ import annotations

import re
from html import unescape

_BLOCKS = "p|div|blockquote|pre|h[1-6]"
# Only known tags count as markup, so "a <b" and "<name>" typed by a person survive.
_TAG = re.compile(rf"<(/?)(a|br|ul|ol|li|{_BLOCKS}|strong|b|em|i|u|s|del|code|span)(\s[^<>]*)?/?>", re.I)
_BLOCK = re.compile(_BLOCKS)
_HREF = re.compile(r"""\shref\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
# Alternatives before the last one are left alone: fenced code, code spans, addresses,
# escaped characters and "~~" strikethrough.
_TILDE = re.compile(
    # Only a tilde fence may have a backtick in the rest of its opening line.
    r"^ {0,3}(?P<fence>(?P<mark>[`~])(?P=mark){2,})(?!(?<=`)[^\n]*`)[^\n]*$"
    r".*?(?:^ {0,3}(?P=fence)(?P=mark)*[ \t]*$|\Z)"
    r"|(?<!`)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)"
    r"|https?://\S+|\\.|~{2,}|(?P<single>~)", re.S | re.M)
_INDENTED_CODE = r"(?:\A|^[ \t]*\n) {4}[^\n]*(?:\n(?: {4}[^\n]*|[ \t]*$))*|"
_TILDE_NO_LIST = re.compile(_INDENTED_CODE + _TILDE.pattern, _TILDE.flags)
_LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:\s|$)", re.M)
_SCHEME = re.compile(r"^(?:https?://|mailto:|tel:)", re.I)


def escape_tildes(text: str) -> str:
    """Keep ranges readable: Beeper strikes out the text between two single tildes, which
    leaves "3050, 34" as the plain body of "30~50, 3~4"."""
    # Inside a list, indented text may be the item's own text, so it is not taken for code.
    pattern = _TILDE if _LIST_ITEM.search(text) else _TILDE_NO_LIST
    return pattern.sub(lambda m: "\\~" if m["single"] else m[0], text)


def _link(label: str, href: str) -> str:
    """Keep the address unless it repeats the label or only identifies a mentioned person."""
    if not href or href.startswith("https://matrix.to/"):
        return label
    if _SCHEME.sub("", href).rstrip("/") == _SCHEME.sub("", label.strip()).rstrip("/"):
        return label
    return f"{label} ({href})" if label.strip() else href


def plain_text(text: str) -> str:
    if not _TAG.search(text):
        return unescape(text)
    out = ""
    lists: list = []  # the next number of each open <ol>, None for <ul>
    link = None  # (start of the label in out, href)
    bullet = -1  # length of out right after a list marker: its first block stays on that line
    pos = 0

    def new_line() -> str:
        return out if not out or out.endswith("\n") or len(out) == bullet else out + "\n"

    for tag in _TAG.finditer(text):
        out += unescape(text[pos:tag.start()])
        pos = tag.end()
        closing, name = bool(tag[1]), tag[2].lower()
        if name == "br":
            out += "\n"
            pos += text.startswith("\n", pos)
        elif name in ("ul", "ol"):
            out = new_line()
            if not closing:
                lists.append(1 if name == "ol" else None)
                pos += text.startswith("\n", pos)
            elif lists:
                lists.pop()
        elif name == "li":
            out = new_line()
            if not closing:
                number = lists[-1] if lists else None
                if number is not None:
                    lists[-1] = number + 1
                out += "  " * (len(lists) - 1) + ("• " if number is None else f"{number}. ")
                bullet = len(out)
            pos += text.startswith("\n", pos)
        elif name in ("del", "s"):
            # Beeper reads "15~16, 30~40" as struck-out text; the tildes restore the ranges.
            out += "~"
        elif _BLOCK.fullmatch(name):
            out = new_line()
        elif name == "a":
            if not closing:
                href = _HREF.search(tag[3] or "")
                link = (len(out), unescape(href[1] or href[2] or "") if href else "")
            elif link:
                out = out[:link[0]] + _link(out[link[0]:], link[1])
                link = None
    out += unescape(text[pos:])
    return re.sub(r"\n{3,}", "\n\n", out).strip()
