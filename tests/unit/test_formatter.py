import pytest

from fwd.domain.formatter import format_card, format_quote, format_text


@pytest.mark.parametrize(
    "original",
    [
        "",
        " \t\r\n",
        "\n  第一行\r\n\t第二行\n\n第三行  \n",
        "https://example.org/a%20b?code=Aa&name=%E4%B8%AD#Part",
        "见链接：\nhttps://example.org/\r\n",
    ],
)
def test_plain_text_and_links_are_verbatim(original: str) -> None:
    assert format_text(original) == original


@pytest.mark.parametrize(
    ("original", "reply", "expected"),
    [
        ("原文", "回复", "【引用消息】原文\n\n回复"),
        (" 前文\r\n后文 ", "\n回复\t", "【引用消息】 前文\r\n后文 \n\n\n回复\t"),
        (None, "新正文", "【引用消息】[原消息为非文本内容]\n\n新正文"),
        (None, "", "【引用消息】[原消息为非文本内容]\n\n"),
        ("", "回复", "【引用消息】\n\n回复"),
    ],
)
def test_quote_template(original: str | None, reply: str, expected: str) -> None:
    assert format_quote(original, reply) == expected


@pytest.mark.parametrize(
    ("title", "summary", "link", "expected"),
    [
        ("通知", "说明", "https://e.cn", "【通知】\n说明\n原文链接：https://e.cn"),
        ("通知", "说明", " \t", "【通知】\n说明"),
        ("通知", "\r\n", "https://e.cn", "【通知】\n原文链接：https://e.cn"),
        (None, "说明", "https://e.cn", "说明\n原文链接：https://e.cn"),
        ("通知", "", None, "【通知】"),
        ("\u3000", "说明", "", "说明"),
        ("", None, "https://e.cn", "原文链接：https://e.cn"),
        (" \t", "\n\r", "\u3000", None),
        (None, None, None, None),
        ("", "", "", None),
        (" 通知\n", "\n第一段\n\n第二段\r\n", None, "【通知】\n第一段\n\n第二段"),
    ],
)
def test_card_omits_blank_fields_in_order(
    title: str | None, summary: str | None, link: str | None, expected: str | None
) -> None:
    assert format_card(title, summary, link) == expected
