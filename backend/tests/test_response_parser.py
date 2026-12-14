"""Tests for the single-pass Markdown / OpenUI / next_prompts response parser."""

from schemas.chat import MarkdownBlock, OpenUIBlock
from workflows.general.parser import FALLBACK_REPLY, parse_assistant_response


def test_plain_markdown_with_regular_code_fences_and_nested_example() -> None:
    raw = (
        "Here is how a fence works:\n\n"
        "```markdown\n"
        "```openui\n"
        "root = Stack([title])\n"
        "```\n"
        "```\n\n"
        "```python\n"
        "print('hello')\n"
        "```"
    )

    parsed = parse_assistant_response(raw)

    assert len(parsed.blocks) == 1
    assert isinstance(parsed.blocks[0], MarkdownBlock)
    assert "```python" in parsed.blocks[0].content
    assert "```openui" in parsed.blocks[0].content
    assert parsed.message == parsed.blocks[0].content
    assert parsed.next_prompts == []


def test_pure_openui_block_and_openui_lang_alias() -> None:
    for fence in ("openui", "openui-lang"):
        raw = (
            f"```{fence}\n"
            "root = Stack([tbl])\n"
            'tbl = Table([Col("Name", ["a", "b"], "string")])\n'
            "```"
        )
        parsed = parse_assistant_response(raw)

        assert len(parsed.blocks) == 1
        assert isinstance(parsed.blocks[0], OpenUIBlock)
        assert parsed.blocks[0].content.startswith("root = Stack([tbl])")
        assert parsed.message == ""


def test_interleaved_markdown_openui_markdown_and_multiple_openui_blocks() -> None:
    raw = (
        "Here is the compensation breakdown:\n\n"
        "```openui\n"
        "root = Stack([cards])\n"
        "cards = SnippetCardBlock([c1, c2])\n"
        "```\n\n"
        "*Assumes 40 hours/week.*\n\n"
        "```openui\n"
        "root = Stack([callout])\n"
        'callout = Callout("info", "Note", "No DB connected yet")\n'
        "```\n\n"
        "Let me know if you want hourly conversions.\n\n"
        "```next_prompts\n"
        "- Convert $75/hour to annual salary\n"
        "- How do I compare two salary offers?\n"
        "```"
    )

    parsed = parse_assistant_response(raw)

    assert [block.type for block in parsed.blocks] == [
        "markdown",
        "openui",
        "markdown",
        "openui",
        "markdown",
    ]
    assert parsed.blocks[0].content == "Here is the compensation breakdown:"
    assert parsed.blocks[1].content.startswith("root = Stack([cards])")
    assert parsed.blocks[2].content == "*Assumes 40 hours/week.*"
    assert parsed.blocks[3].content.startswith("root = Stack([callout])")
    assert parsed.blocks[4].content == "Let me know if you want hourly conversions."
    assert parsed.message == (
        "Here is the compensation breakdown:\n\n"
        "*Assumes 40 hours/week.*\n\n"
        "Let me know if you want hourly conversions."
    )
    assert parsed.next_prompts == [
        "Convert $75/hour to annual salary",
        "How do I compare two salary offers?",
    ]


def test_next_prompts_json_and_bullet_variants_stripped_from_blocks() -> None:
    raw_json = 'All done.\n\n```next-prompts\n["Ask about tools", "Compare salary offers"]\n```'
    parsed_json = parse_assistant_response(raw_json)
    assert [b.model_dump() for b in parsed_json.blocks] == [
        {"type": "markdown", "content": "All done."}
    ]
    assert parsed_json.message == "All done."
    assert parsed_json.next_prompts == ["Ask about tools", "Compare salary offers"]

    raw_numbered = (
        'Summary here.\n\n```next_prompts\n1. "First option"\n2) Second option\n• Third option\n```'
    )
    parsed_numbered = parse_assistant_response(raw_numbered)
    assert parsed_numbered.next_prompts == [
        "First option",
        "Second option",
        "Third option",
    ]


def test_bare_openui_without_fences_is_promoted() -> None:
    raw = 'root = Stack([hdr])\nhdr = InlineHeader("Overview", "Summary")'
    parsed = parse_assistant_response(raw)

    assert len(parsed.blocks) == 1
    assert isinstance(parsed.blocks[0], OpenUIBlock)
    assert parsed.blocks[0].content == raw


def test_malformed_openui_demoted_and_empty_openui_dropped() -> None:
    raw = (
        "Intro text.\n\n"
        "```openui\n"
        "   \n"
        "```\n\n"
        "```openui\n"
        "Not valid OpenUI without root assignment\n"
        "```\n\n"
        "Closing text."
    )
    parsed = parse_assistant_response(raw)

    assert len(parsed.blocks) == 1
    assert isinstance(parsed.blocks[0], MarkdownBlock)
    assert parsed.blocks[0].content == (
        "Intro text.\n\nNot valid OpenUI without root assignment\n\nClosing text."
    )


def test_unclosed_fences_and_empty_or_prompts_only_fallback() -> None:
    unclosed = '```openui\nroot = Stack([hdr])\nhdr = InlineHeader("Live")'
    parsed_unclosed = parse_assistant_response(unclosed)
    assert len(parsed_unclosed.blocks) == 1
    assert isinstance(parsed_unclosed.blocks[0], OpenUIBlock)

    prompts_only = "```next_prompts\n- Try again\n```"
    parsed_empty = parse_assistant_response(prompts_only)
    assert [b.model_dump() for b in parsed_empty.blocks] == [
        {"type": "markdown", "content": FALLBACK_REPLY}
    ]
    assert parsed_empty.message == FALLBACK_REPLY
    assert parsed_empty.next_prompts == ["Try again"]

    blank = parse_assistant_response("   \n  ")
    assert blank.message == FALLBACK_REPLY
    assert blank.blocks == [MarkdownBlock(content=FALLBACK_REPLY)]


def test_bare_card_openui_with_next_prompts_extracts_readable_message() -> None:
    raw = (
        "root = Card([hdr, intro, step])\n"
        'hdr = CardHeader("Market "Snapshot"", "Hourly & annual rates")\n'
        'intro = TextContent("Line 1.\\nLine 2 with \\"quotes\\".")\n'
        'step = Steps([StepsItem("Check rate", "Confirm weekly hours")])\n\n'
        "```next_prompts\n"
        "- Compare 35 hours/week\n"
        "- Compare salary offers\n"
        "```"
    )
    parsed = parse_assistant_response(raw)

    assert len(parsed.blocks) == 1
    assert isinstance(parsed.blocks[0], OpenUIBlock)
    assert "```next_prompts" not in parsed.blocks[0].content
    assert parsed.blocks[0].content.startswith("root = Card([hdr, intro, step])")
    assert parsed.message == (
        '**Market "Snapshot"** — Hourly & annual rates\n\n'
        'Line 1.\nLine 2 with "quotes".\n\n'
        "- **Check rate** — Confirm weekly hours"
    )
    assert parsed.next_prompts == ["Compare 35 hours/week", "Compare salary offers"]


def test_bare_card_preceded_by_leading_prose_splits_blocks() -> None:
    raw = (
        "Quick framing note before the card.\n\n"
        "root = Card([txt])\n"
        'txt = TextContent("Inside OpenUI")'
    )
    parsed = parse_assistant_response(raw)

    assert [block.type for block in parsed.blocks] == ["markdown", "openui"]
    assert parsed.blocks[0].content == "Quick framing note before the card."
    assert parsed.blocks[1].content == 'root = Card([txt])\ntxt = TextContent("Inside OpenUI")'
    assert parsed.message == "Quick framing note before the card."


def test_bare_openui_trailing_prose_splits_into_markdown() -> None:
    raw = (
        'root = Card([body])\nbody = TextContent("Rates below.")\n\nP.S. Rates assume 40 hours/week'
    )
    parsed = parse_assistant_response(raw)

    assert [block.type for block in parsed.blocks] == ["openui", "markdown"]
    assert parsed.blocks[0].content == 'root = Card([body])\nbody = TextContent("Rates below.")'
    assert parsed.blocks[1].content == "P.S. Rates assume 40 hours/week"
    assert parsed.message == "P.S. Rates assume 40 hours/week"


def test_bare_openui_followed_by_fenced_block_splits() -> None:
    raw = "root = Card([body])\nbody = TextContent(\"See code.\")\n\n```python\nprint('hello')\n```"
    parsed = parse_assistant_response(raw)

    assert [block.type for block in parsed.blocks] == ["openui", "markdown"]
    assert "```python" not in parsed.blocks[0].content
    assert parsed.blocks[1].content == "```python\nprint('hello')\n```"


def test_bare_openui_blank_between_assignments_stays_one_block() -> None:
    raw = 'root = Card([a, b])\na = TextContent("First")\n\nb = TextContent("Second")'
    parsed = parse_assistant_response(raw)

    assert len(parsed.blocks) == 1
    assert isinstance(parsed.blocks[0], OpenUIBlock)
    assert 'b = TextContent("Second")' in parsed.blocks[0].content


def test_fenced_markdown_containing_bare_card_stays_markdown() -> None:
    raw = 'Example OpenUI snippet:\n\n```markdown\nroot = Card([t])\nt = TextContent("Sample")\n```'
    parsed = parse_assistant_response(raw)

    assert len(parsed.blocks) == 1
    assert isinstance(parsed.blocks[0], MarkdownBlock)
    assert "root = Card([t])" in parsed.blocks[0].content


def test_unclosed_quote_or_paren_does_not_drop_subsequent_fallback_lines() -> None:
    unclosed_quote = (
        "root = Card([hdr, body])\n"
        'hdr = CardHeader("Broken unclosed\n'
        'body = TextContent("Annual pay is $135,200.")'
    )
    parsed_quote = parse_assistant_response(unclosed_quote)
    assert len(parsed_quote.blocks) == 1
    assert isinstance(parsed_quote.blocks[0], OpenUIBlock)
    assert parsed_quote.message == "Annual pay is $135,200."

    unclosed_paren = (
        "root = Card([hdr, body])\n"
        'hdr = CardHeader("Missing close"\n'
        'body = TextContent("Still extracted cleanly.")'
    )
    parsed_paren = parse_assistant_response(unclosed_paren)
    assert len(parsed_paren.blocks) == 1
    assert isinstance(parsed_paren.blocks[0], OpenUIBlock)
    assert parsed_paren.message == "Still extracted cleanly."
