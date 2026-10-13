"""Input checks for destination URLs, aliases, and click metadata."""

import re
from urllib.parse import urlsplit

MAX_URL_LENGTH = 2048
ALIAS = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
# Paths the app itself serves, so they can never be taken as aliases.
RESERVED = {"api", "s", "static", "docs", "redoc", "openapi.json", "health", "favicon.ico", "robots.txt"}

BOT = re.compile(
    r"bot|crawl|spider|slurp|preview|facebookexternalhit|whatsapp|discord|telegram|slack|curl|wget|python",
    re.I,
)


class InvalidURL(ValueError):
    """The message is shown to the user, so it's written for them."""


def normalize_url(raw: str, own_hosts: set[str]) -> str:
    url = raw.strip()
    if not url:
        raise InvalidURL("Paste a link to shorten.")
    if len(url) > MAX_URL_LENGTH:
        raise InvalidURL(f"That link is too long (max {MAX_URL_LENGTH} characters).")
    if any(c.isspace() or ord(c) < 32 for c in url):
        raise InvalidURL("Links can't contain spaces.")
    # People paste "example.com/page"; assume https rather than rejecting it.
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise InvalidURL("Only http and https links can be shortened.")
    # "https://yourbank.com@evil.example" shows a trusted name but goes to evil.example.
    if parts.username or parts.password:
        raise InvalidURL("Links with a username or password in them aren't allowed.")
    host = (parts.hostname or "").lower()
    if not host or ("." not in host and host != "localhost"):
        raise InvalidURL("That doesn't look like a web address.")
    if host in own_hosts:
        raise InvalidURL("That's already a short link.")
    return url


def validate_alias(alias: str) -> str:
    if not ALIAS.match(alias):
        raise InvalidURL("Aliases are 3–32 letters, numbers, - or _.")
    if alias.lower() in RESERVED:
        raise InvalidURL("That alias is reserved. Try another.")
    return alias


def classify_device(user_agent: str) -> str:
    ua = user_agent.lower()
    if not ua:
        return "unknown"
    if BOT.search(ua):
        return "bot"
    if "ipad" in ua or "tablet" in ua:
        return "tablet"
    if "mobi" in ua or "android" in ua or "iphone" in ua:
        return "mobile"
    return "desktop"


def referrer_host(referrer: str) -> str:
    try:
        host = urlsplit(referrer).hostname
    except ValueError:
        host = None
    return host[:255] if host else "direct"
