"""Beeper returns message text as HTML and reads outgoing text as Markdown."""
import pytest

from beeper_bot.markup import escape_tildes, plain_text


@pytest.mark.parametrize("html, plain", [
    ("just text\n  as typed ", "just text\n  as typed "),
    # Untagged text is escaped too.
    ("Settings &gt; A &amp; B", "Settings > A & B"),
    ("&lt;b&gt; is a tag, &amp;lt; is not", "<b> is a tag, &lt; is not"),
    # Characters that only look like markup survive.
    ("1 < 2 <3 a<b <unknown> x", "1 < 2 <3 a<b <unknown> x"),
    ("Added ✅<br>Dec 25", "Added ✅\nDec 25"),
    ("16,500<br>\n[end]", "16,500\n[end]"),
    ("<p>One<br>two</p>\n<p>Three</p>", "One\ntwo\n\nThree"),
    ("<p>Hours <strong>9:00</strong>, <em>daily</em></p>", "Hours 9:00, daily"),
    ("from 15<del>16 to 30</del>40 min", "from 15~16 to 30~40 min"),
    ("<p>Bring:</p>\n<ul>\n<li>hat</li>\n<li>coat</li>\n</ul>\n<p>Bye</p>", "Bring:\n\n• hat\n• coat\n\nBye"),
    ("Checking.<p>Sources:</p><ul><li>one</li><li>two</li></ul>", "Checking.\nSources:\n• one\n• two"),
    ("<ol><li>first</li><li>second<ul><li>inner</li></ul></li><li>third</li></ol>",
     "1. first\n2. second\n  • inner\n3. third"),
    ("<ul><li><p>loose</p></li></ul>", "• loose"),
    ('See <a href="https://x.example/?a=1&amp;b=2" target="_blank">the map</a>.',
     "See the map (https://x.example/?a=1&b=2)."),
    # A bare address is not repeated.
    ('<a href="https://x.example/">https://x.example</a>', "https://x.example"),
    ('<a href="http://notes.md">notes.md</a>', "notes.md"),
    ('ok <a href="https://matrix.to/#/@bot:example.org">@Bot</a> add it', "ok @Bot add it"),
    ("<a href='https://x.example'>unclosed", "unclosed"),
])
def test_plain_text(html, plain):
    assert plain_text(html) == plain


@pytest.mark.parametrize("text, sent", [
    ("no tildes", "no tildes"),
    ("30~50 min, 3~4 pm", "30\\~50 min, 3\\~4 pm"),
    ("~20°C", "\\~20°C"),
    # Deliberate strikethrough and text that is already escaped stay as written.
    ("~~old 1~2~~ new", "~~old 1\\~2~~ new"),
    ("3\\~4 and \\\\~5", "3\\~4 and \\\\\\~5"),
    # A backslash would show up in code and break an address.
    ("`a~b` and ``c`~d`` 1~2", "`a~b` and ``c`~d`` 1\\~2"),
    ("```\n~/bin 1~2\n```\n1~2", "```\n~/bin 1~2\n```\n1\\~2"),
    ("~~~\n1~2\n~~~\n1~2", "~~~\n1~2\n~~~\n1\\~2"),
    ("[me](https://x.example/~me/) 1~2", "[me](https://x.example/~me/) 1\\~2"),
    ("```a~b``` 1~2", "```a~b``` 1\\~2"),
    # Four spaces after a blank line are code, but in a list they continue the item.
    ("Run:\n\n    ls ~/a ~/b\n\n1~2", "Run:\n\n    ls ~/a ~/b\n\n1\\~2"),
    ("- day\n\n    1~2, 3~4", "- day\n\n    1\\~2, 3\\~4"),
    ("day\n    1~2, 3~4", "day\n    1\\~2, 3\\~4"),
    # A closing fence stands alone on its line; an unclosed one runs to the end.
    ("```\n``` 1~2\n```\n3~4", "```\n``` 1~2\n```\n3\\~4"),
    ("````\n1~2 3~4", "````\n1~2 3~4"),
    ("~~~ a`b\n1~2\n~~~\n3~4", "~~~ a`b\n1~2\n~~~\n3\\~4"),
    ("stray ` tick 1~2", "stray ` tick 1\\~2"),
])
def test_escape_tildes(text, sent):
    assert escape_tildes(text) == sent
