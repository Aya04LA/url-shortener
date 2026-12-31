"""Input checks for destination URLs, aliases, and click metadata."""

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

import idna

MAX_URL_LENGTH = 2048
ALIAS = re.compile(r"[A-Za-z0-9_-]{3,32}")
HOST = re.compile(r"(?!-)[a-z0-9_-]{1,63}(\.(?!-)[a-z0-9_-]{1,63})+")
# "mailto:x" and "javascript:x" name a scheme; "example.com:8080" is a host and a port.
SCHEME = re.compile(r"([a-z][a-z0-9+.-]*):(?!\d)", re.I)
# Paths the app itself serves, so they can never be taken as aliases.
RESERVED = {"api", "s", "static", "docs", "redoc", "openapi.json", "health", "favicon.ico", "robots.txt"}

BOT = re.compile(
    r"bot|crawl|spider|slurp|preview|facebookexternalhit|whatsapp|discord|telegram|slack|curl|wget|python",
    re.I,
)


class InvalidURL(ValueError):
    """The message is shown to the user, so it's written for them."""


def _clean_host(host: str) -> str:
    """Lower-case ASCII name, or an InvalidURL. "аpple.com" with a Cyrillic а becomes
    xn--pple-43d.com, so a look-alike shows for what it is."""
    host = host.rstrip(".").lower()
    if not host.isascii():
        try:
            host = idna.encode(host, uts46=True).decode()
        except (idna.IDNAError, UnicodeError):
            raise InvalidURL("That doesn't look like a web address.") from None
    if host == "localhost":
        raise InvalidURL("That address only works on your own network.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # A last label of digits ("127.1", "0x7f.1") is an IP address in disguise.
        if len(host) > 253 or not HOST.fullmatch(host) or re.search(r"\.(\d+|0x[0-9a-f]*)$", host):
            raise InvalidURL("That doesn't look like a web address.") from None
        return host
    if not ip.is_global:
        raise InvalidURL("That address only works on your own network.")
    return f"[{ip}]" if ip.version == 6 else str(ip)


def normalize_url(raw: str, own_hosts: set[str]) -> str:
    url = raw.strip()
    if not url:
        raise InvalidURL("Paste a link to shorten.")
    if len(url) > MAX_URL_LENGTH:
        raise InvalidURL(f"That link is too long (max {MAX_URL_LENGTH} characters).")
    if any(c.isspace() or not c.isprintable() and ord(c) < 160 for c in url):
        raise InvalidURL("Links can't contain spaces.")
    # People paste "example.com/page"; assume https rather than rejecting it.
    scheme = SCHEME.match(url)
    if not scheme:
        url = "https://" + url.removeprefix("//")
    elif scheme[1].lower() not in ("http", "https"):
        raise InvalidURL("Only http and https links can be shortened.")
    try:
        url.encode()  # half of an emoji can't be stored or sent
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise InvalidURL("That doesn't look like a web address.") from None
    # "https://yourbank.com@evil.example" shows a trusted name but goes to evil.example.
    if parts.username or parts.password:
        raise InvalidURL("Links with a username or password in them aren't allowed.")
    host = _clean_host(parts.hostname or "")
    if host in own_hosts:
        raise InvalidURL("That's already a short link.")
    return urlunsplit(parts._replace(netloc=host if port is None else f"{host}:{port}"))


def validate_alias(alias: str) -> str:
    if not ALIAS.fullmatch(alias):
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
    host = "".join(c for c in host or "" if c.isprintable())
    return host[:255] or "direct"
