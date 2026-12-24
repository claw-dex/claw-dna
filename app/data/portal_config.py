"""Portal configuration (memory/portal_config.json) — read side.

Writes go through ``save_portal_config`` in ``app/data/write.py``. The portal
login lives in Caddy and KeePass, see ``scripts/portal_config.py``.
"""

from urllib.parse import urlsplit
from urllib.request import urlopen

from app.data._cache import _mfile_cache
from app.shared import PORTAL_CONFIG_PATH

_AUTH_ROUTE_URL = "http://localhost:2019/id/portal_auth"


@_mfile_cache(lambda: PORTAL_CONFIG_PATH, lambda: {})
def load_portal_config(data):
    """Load portal_config.json (timezone, public_url, …) — mtime-cached."""
    return data if isinstance(data, dict) else {}


def public_hostname() -> str:
    """Lower-cased host[:port] of the configured public URL, or "" if unset."""
    url = str(load_portal_config().get("public_url") or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = f"https://{url}"
    return urlsplit(url).netloc.lower()


def login_enabled() -> bool:
    """True if Caddy asks for the portal login. Never cached: it guards access."""
    try:
        with urlopen(_AUTH_ROUTE_URL, timeout=2) as resp:
            return resp.status == 200
    except OSError:
        return False


def create_login(username: str, password: str) -> str | None:
    """Save the portal login and turn it on. Returns an error message, or None."""
    from scripts import portal_config

    return portal_config.create_login(username, password)
