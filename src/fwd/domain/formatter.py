"""Plain-text message formats defined by BR-02."""


def format_text(text: str) -> str:
    """Pass through the original text or link verbatim."""
    return text


def format_quote(quoted_text: str | None, reply_text: str) -> str:
    """Use None for a non-text original or an unavailable recalled original."""
    original = "[原消息为非文本内容]" if quoted_text is None else quoted_text
    return f"【引用消息】{original}\n\n{reply_text}"


def format_card(
    title: str | None, summary: str | None, link: str | None
) -> str | None:
    """Return None when the card contains no displayable field."""
    title = (title or "").strip()
    summary = (summary or "").strip()
    link = (link or "").strip()

    lines: list[str] = []
    if title:
        lines.append(f"【{title}】")
    if summary:
        lines.append(summary)
    if link:
        lines.append(f"原文链接：{link}")
    return "\n".join(lines) if lines else None
