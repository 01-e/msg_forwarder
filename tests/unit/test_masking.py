import pytest

from fwd.domain.masking import mask_secret, mask_text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", "****"),
        ("a", "****"),
        ("12345678", "****"),
        ("123456789", "1234****6789"),
        ("abcd-hidden-wxyz", "abcd****wxyz"),
        ("甲乙丙丁戊己庚辛壬", "甲乙丙丁****己庚辛壬"),
    ],
)
def test_mask_secret_length_boundary(value: str, expected: str) -> None:
    assert mask_secret(value) == expected


def test_mixed_exception_preserves_context_and_masks_each_credential() -> None:
    prefix = "https://open.feishu.cn/open-apis/bot/v2/hook/"
    message = (
        f"POST {prefix}abcd-example-wxyz?retry=1 failed (429)\n"
        "Authorization: Bearer aBc1.payload.XyZ9\n"
        "Cookie: sid=small; session_id=start-middle-last; empty=\n"
        'detail={"access_token": "12345678", "smtp_password": "mail secret word"}'
    )
    expected = (
        f"POST {prefix}abcd****wxyz?retry=1 failed (429)\n"
        "Authorization: Bearer aBc1****XyZ9\n"
        "Cookie: sid=****; session_id=star****last; empty=****\n"
        'detail={"access_token": "****", "smtp_password": "mail****word"}'
    )
    assert mask_text(message) == expected
    assert mask_text(expected) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("TOKEN=", "TOKEN=****"),
        ("token=''", "token='****'"),
        ("app_secret=\nstatus=ok", "app_secret=****\nstatus=ok"),
        ("X-API-Key: 12345678", "X-API-Key: ****"),
        ("authorization: bearer ABCD+/._~1234==", "authorization: bearer ABCD****34=="),
        ("?token=abcdefghijk&attempt=2", "?token=abcd****hijk&attempt=2"),
        ("?access_token=1234#section", "?access_token=****#section"),
        ('{"refreshToken": "abcdefghijk"}', '{"refreshToken": "abcd****hijk"}'),
        ("{'Cookie': 'x=1234; y=87654321'}", "{'Cookie': 'x=****; y=****'}"),
        (
            'Cookie: sid="some long value"; s=12345',
            'Cookie: sid="some****alue"; s=****',
        ),
        ("SOURCE_COOKIE=abcdefghijk", "SOURCE_COOKIE=abcd****hijk"),
        ("Cookie: session=abcdefghijk==", "Cookie: session=abcd****jk=="),
        ("Cookie: sid=abcd&private|wxyz; n=1", "Cookie: sid=abcd****wxyz; n=****"),
        ("smtp_password=abc&def", "smtp_password=****"),
        (
            "https://open.larksuite.com/open-apis/bot/v2/hook/12345678#retry",
            "https://open.larksuite.com/open-apis/bot/v2/hook/****#retry",
        ),
        ("", ""),
        (
            "retry_count=2 token_count=3\nstatus=ok",
            "retry_count=2 token_count=3\nstatus=ok",
        ),
    ],
)
def test_mask_text_formats(message: str, expected: str) -> None:
    assert mask_text(message) == expected
