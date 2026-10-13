import pytest

from app.config import database_settings
from app.urls import InvalidURL, classify_device, normalize_url, referrer_host, validate_alias

OWN = {"snip.example"}


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("https://example.com/a?b=1#c", "https://example.com/a?b=1#c"),
        ("  http://example.com  ", "http://example.com"),
        ("example.com/page", "https://example.com/page"),
        ("http://localhost:3000/x", "http://localhost:3000/x"),
    ],
)
def test_accepts_and_normalizes(raw, expected):
    assert normalize_url(raw, OWN) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "javascript:alert(1)",
        "ftp://example.com/file",
        "data:text/html,hi",
        "https://bank.com@evil.example/login",
        "https://exa mple.com",
        "https://nodot",
        "https://snip.example/abc1234",
        "https://example.com/" + "a" * 3000,
    ],
)
def test_rejects_unsafe_or_invalid(raw):
    with pytest.raises(InvalidURL):
        normalize_url(raw, OWN)


@pytest.mark.parametrize("alias", ["my-link", "Q4_launch", "abc"])
def test_valid_aliases(alias):
    assert validate_alias(alias) == alias


@pytest.mark.parametrize("alias", ["ab", "has space", "x" * 33, "api", "Static", "s", "a/b"])
def test_invalid_or_reserved_aliases(alias):
    with pytest.raises(InvalidURL):
        validate_alias(alias)


@pytest.mark.parametrize(
    "ua,device",
    [
        ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148", "mobile"),
        ("Mozilla/5.0 (Linux; Android 14) Mobile Safari", "mobile"),
        ("Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X)", "tablet"),
        ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0", "desktop"),
        ("Slackbot-LinkExpanding 1.0", "bot"),
        ("curl/8.5.0", "bot"),
        ("", "unknown"),
    ],
)
def test_classify_device(ua, device):
    assert classify_device(ua) == device


def test_referrer_host():
    assert referrer_host("https://news.ycombinator.com/item?id=1") == "news.ycombinator.com"
    assert referrer_host("") == "direct"
    assert referrer_host("not a url") == "direct"


def test_database_url_from_provider():
    url, args = database_settings("postgresql://u:p@host.neon.tech/db?sslmode=require&channel_binding=require")
    assert url == "postgresql+asyncpg://u:p@host.neon.tech/db"
    assert args == {"ssl": "require"}
    assert database_settings("sqlite+aiosqlite:///x.db") == ("sqlite+aiosqlite:///x.db", {})
