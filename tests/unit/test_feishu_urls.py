"""Trusted Feishu and Lark URLs for messaging and QR login."""

import pytest

from fwd.adapters.feishu_dom import feishu_origin, messenger_url
from fwd.cli.deployment_config import parse_deployment


@pytest.mark.parametrize("host", [
    "feishu.cn",
    "accounts.feishu.cn",
    "passport.feishu.cn",
    "login.feishu.cn",
    "larksuite.com",
    "accounts.larksuite.com",
    "login.region.larksuite.com",
])
def test_trusted_https_origin(host):
    assert feishu_origin(f"https://{host}:443/accounts/page/login") == f"https://{host}"


@pytest.mark.parametrize("url", [
    "about:blank",
    "http://accounts.feishu.cn/accounts/page/login",
    "https://accounts.feishu.cn.example.test/accounts/page/login",
    "https://notfeishu.cn/accounts/page/login",
    "https://notlarksuite.com/accounts/page/login",
    "https://larksuite.com.example.test/accounts/page/login",
    "https://accounts.feishu.cn@example.test/accounts/page/login",
    "https://user@accounts.larksuite.com/accounts/page/login",
    "https://accounts.feishu.cn:444/accounts/page/login",
])
def test_untrusted_origin_is_rejected(url):
    with pytest.raises(ValueError):
        feishu_origin(url)


def test_login_page_is_not_a_messenger_entry():
    home = "https://tenant.larksuite.com/next/messenger/"
    assert messenger_url(home) == home
    with pytest.raises(ValueError):
        messenger_url("https://accounts.feishu.cn/accounts/page/login")


@pytest.mark.parametrize("document", ["{}", "feishu_home_url: null", 'feishu_home_url: ""'])
def test_empty_deployment_home_is_unset(document, tmp_path):
    assert parse_deployment(document, tmp_path)["feishu_home_url"] is None
