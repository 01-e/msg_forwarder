"""Redact credential values in diagnostic text without accessing external services."""

import re


def mask_secret(value: str) -> str:
    """Apply CONST-SEC-01 to one credential, including an empty value."""
    if len(value) <= 8:
        return "****"
    return value[:4] + "****" + value[-4:]


# Key names and their values may be quoted separately in JSON or dict reprs.
# Only horizontal whitespace can separate a key from its value in log text.
_KEY_START = r"""(?<![\w-])["']?"""
_SEPARATOR = r"""["']?[ \t]*[:=][ \t]*"""
_QUOTED = r"""(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*')"""
_BARE = r"""(?:[^\s,;&"'{}\[\]()<>]|&(?![\w.-]+=))*"""
_VALUE = rf"(?:{_QUOTED}|{_BARE})"
_SECRET_NAME = (
    r"(?:[\w-]+[_-])?(?:(?:access|refresh|bearer|bot|tenantAccess|appAccess)?token"
    r"|(?:app|client)?secret|(?:smtp)?password|passwd|api[_-]?key|authorization[_-]?code)"
)
_FIELD = re.compile(
    rf"(?P<prefix>(?<![?&]){_KEY_START}{_SECRET_NAME}{_SEPARATOR})(?P<value>{_VALUE})",
    re.IGNORECASE,
)
_QUERY_FIELD = re.compile(
    rf"""(?P<prefix>[?&]{_SECRET_NAME}=)(?P<value>{_QUOTED}|[^\s&#,"'<>)]*)""",
    re.IGNORECASE,
)
_WEBHOOK = re.compile(
    r"(?P<prefix>https?://(?:[\w-]+\.)*(?:feishu\.cn|larksuite\.com)"
    r"/open-apis/bot/(?:v2/)?hook/)(?P<value>[\w%*-]+)",
    re.IGNORECASE,
)
_BEARER = re.compile(
    r"(?P<prefix>\bBearer[ \t]+)(?P<value>[A-Za-z0-9._~+/*=-]+)",
    re.IGNORECASE,
)

# A Cookie header can contain credentials whose names are specific to the site.
# Mask each value independently so a short cookie cannot leak at either end.
_COOKIE_ASSIGNMENT = r"[\w.!#$%&'*+^|~-]+[ \t]*=[ \t]*"
_COOKIE_VALUE = rf"""{_QUOTED}|[^\s;,"']*"""
_COOKIE_ITEM = re.compile(rf"(?P<prefix>{_COOKIE_ASSIGNMENT})(?P<value>{_COOKIE_VALUE})")
_COOKIE_PAIR = rf"{_COOKIE_ASSIGNMENT}(?:{_COOKIE_VALUE})"
_COOKIE = re.compile(
    rf"(?P<prefix>{_KEY_START}(?:[\w-]+[_-])?cookie{_SEPARATOR})"
    rf"(?P<value>{_QUOTED}|{_COOKIE_PAIR}(?:;[ \t]*{_COOKIE_PAIR})*|{_BARE})",
    re.IGNORECASE,
)


def _mask_value(value: str) -> str:
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return value[0] + mask_secret(value[1:-1]) + value[-1]
    return mask_secret(value)


def _mask_match(match: re.Match[str]) -> str:
    return match["prefix"] + _mask_value(match["value"])


def _mask_cookie(match: re.Match[str]) -> str:
    value = match["value"]
    quote = value[:1] if value.startswith(('"', "'")) else ""
    body = value[1:-1] if quote else value
    if _COOKIE_ITEM.match(body):
        body = _COOKIE_ITEM.sub(_mask_match, body)
        return match["prefix"] + quote + body + quote
    return _mask_match(match)


def mask_text(text: str) -> str:
    """Redact Feishu/Lark hook tokens, bearer tokens, cookies and named secrets."""
    text = _WEBHOOK.sub(_mask_match, text)
    text = _COOKIE.sub(_mask_cookie, text)
    text = _BEARER.sub(_mask_match, text)
    text = _QUERY_FIELD.sub(_mask_match, text)
    return _FIELD.sub(_mask_match, text)
