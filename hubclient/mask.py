"""Hide site values in text: the user, the hub host, the path prefix and similar values."""

import re
from urllib.parse import quote, unquote, urlsplit

MASK = "***"
_MIN_TERM = 3

_EMAIL = r"[A-Za-z0-9._%+-]+(?:@|%40)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"
_IPV4 = r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d)"
_HOST_NAME = r"(?<![\w.-])(?:[A-Za-z0-9-]+\.){2,}[A-Za-z]{2,}(?![\w-])"
_HEX = r"[0-9A-Fa-f]{32,}"


def _escape_form(name):
    """The spawner's escape of a user name: lower case, other characters as `-xx`."""
    plain = "abcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(c if c in plain else f"-{ord(c):02x}" for c in name.lower())


def _site_parts(base_url):
    """Return (user name, host, path prefix) of a hub URL. Missing parts are empty."""
    try:
        parsed = urlsplit(base_url or "")
        host = parsed.hostname or ""
    except ValueError:
        return "", "", ""
    parts = [part for part in parsed.path.split("/") if part]
    for index in range(len(parts) - 2, -1, -1):
        if parts[index] == "user":
            return unquote(parts[index + 1]), host, "/".join(parts[:index])
    return "", host, ""


def _safe_slug(name):
    """The base of the spawner's safe name: runs of other characters become one `-`."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


class Mask:
    """Replace the values of one hub with `***` in a line of text."""

    def __init__(self, base_url):
        name, host, prefix = _site_parts(base_url)
        user_terms = []
        if name:
            user_terms += [name, quote(name, safe=""), _escape_form(name)]
            slug = _safe_slug(name)
            if len(slug) >= _MIN_TERM:
                user_terms.append(slug)
            local = name.split("@", 1)[0] if "@" in name else ""
            if len(local) >= _MIN_TERM:
                user_terms.append(local)
        site_terms = []
        if host:
            site_terms.append(host)
        if len(prefix) >= _MIN_TERM:
            site_terms.append(prefix)
        terms = sorted(set(user_terms + site_terms), key=len, reverse=True)
        alternatives = [_EMAIL]
        alternatives += [re.escape(term) for term in terms]
        alternatives += [_IPV4, _HOST_NAME, _HEX]
        self._pattern = re.compile("|".join(f"(?:{item})" for item in alternatives), re.IGNORECASE)

    def apply(self, line):
        """Return the line with every known site value replaced."""
        return self._pattern.sub(MASK, line)
