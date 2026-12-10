"""Trusted Feishu and Lark URLs for messaging and QR login."""

from unittest.mock import Mock

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from fwd.adapters.feishu_dom import feishu_origin, messenger_url
from fwd.application.config_service import ConfigError
from fwd.cli.deployment_config import parse_deployment
from fwd.cli.feishu_login import _browser_failure, _scan, _sso_transit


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


@pytest.mark.parametrize(("url", "transit"), [
    ("https://accounts.doubao.com/flow-account/oauth/authorize/?biz_name=feishu&prompt=none", True),
    ("https://accounts.doubao.com:443/flow-account/oauth/authorize/unlogin?fixture=1", True),
    ("https://accounts.doubao.com/flow-account/oauth-other/authorize", False),
    ("https://accounts.doubao.com/other", False),
    ("https://accounts.doubao.com.example.test/flow-account/oauth/authorize", False),
    ("https://sub.accounts.doubao.com/flow-account/oauth/authorize", False),
    ("https://accounts.doubao.com@outside.test/flow-account/oauth/authorize", False),
    ("https://user@accounts.doubao.com/flow-account/oauth/authorize", False),
    ("https://accounts.doubao.com:8443/flow-account/oauth/authorize", False),
    ("http://accounts.doubao.com/flow-account/oauth/authorize", False),
])
def test_only_exact_https_oauth_origin_is_a_transit(url, transit):
    assert _sso_transit(url) is transit


@pytest.mark.parametrize(("url", "message"), [
    ("https://accounts.doubao.com/flow-account/oauth/authorize/unlogin", "SSO 跳转超时"),
    ("https://accounts.doubao.com.example.test/flow-account/oauth/authorize", "跳转到了非飞书地址"),
])
async def test_scan_does_not_read_dom_on_untrusted_or_stalled_sso_page(monkeypatch, url, message):
    monkeypatch.setattr("fwd.cli.feishu_login._SSO_RETURN_TIMEOUT", 0.01)
    page = Mock(spec=Page, url=url)
    page.is_closed.return_value = False
    publish = Mock()
    with pytest.raises(ConfigError, match=message):
        await _scan(page, None, Mock(), publish=publish)
    page.locator.assert_not_called()
    publish.assert_not_called()


@pytest.mark.parametrize(("detail", "message"), [
    ("Executable doesn't exist at fixture", "未找到 Playwright Chromium"),
    ("mkdir: EACCES: fixture", "请检查目录权限"),
    ("Failed to create SingletonLock: fixture", "登录目录正在使用"),
])
def test_browser_errors_have_safe_specific_diagnostics(detail, message):
    result = _browser_failure(PlaywrightError(detail))
    assert message in result
    assert "fixture" not in result
