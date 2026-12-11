"""
Region subdomains (hub only): <slug>.jafo.live serves that region.

    JAFO_REGION_DOMAIN=jafo.live   turns it on (leave unset until DNS + TLS cover the names;
                                   scripts/region-domains.sh does the certificate)
    JAFO_REGION_REDIRECT=1         also sends old jafo.live/live/<slug>/... page URLs and the
                                   jafo.live front door to the region's subdomain

On rgv.jafo.live:
    /  /map  /pro  /about  /build  /join  /wall  /wall/<name>  /v/<name>
        are served as /live/rgv/... (the address bar keeps the short path)
    /live/rgv/...  still works as is (installed apps and the service worker use it)
    /api/live/* without ?region= default to rgv (live._region reads environ["jafo.region"])
    /admin, /ops, /fleet  go to the apex (admin cookies live there)
The sign-in cookie (jafo_user) is set for the whole domain, so one sign-in covers every region.
jafo.local (the Pi edge) never sets JAFO_REGION_DOMAIN and is unaffected.
"""
from __future__ import annotations

import os
import re
import threading
import time
import urllib.parse

from werkzeug.utils import redirect

DOMAIN = os.environ.get("JAFO_REGION_DOMAIN", "").strip().lower().lstrip(".")
REDIRECT_OLD = os.environ.get("JAFO_REGION_REDIRECT", "").strip().lower() in ("1", "true", "yes", "on")
APEX_ONLY = ("/admin", "/ops", "/fleet")
_PAGE = re.compile(r"^/(map|about|build|join|pro|wall(?:/[\w-]+)?|v/[\w-]+)?/?$")
_OLD = re.compile(r"^/live/([\w-]+)(/(?:map|about|build|join|pro|wall(?:/[\w-]+)?|v/[\w-]+))?/?$")

_slugs: tuple[float, frozenset] = (0.0, frozenset())
_lock = threading.Lock()


def _region_slugs() -> frozenset:
    global _slugs
    if time.time() - _slugs[0] < 60:
        return _slugs[1]
    with _lock:
        try:
            import app as A
            conn = A.get_db()
            try:
                s = frozenset(r[0] for r in conn.execute("SELECT slug FROM regions") if r[0])
            finally:
                conn.close()
        except Exception:
            s = _slugs[1]
        _slugs = (time.time(), s)
    return s


def enabled() -> bool:
    return bool(DOMAIN)


def host_region(host: str) -> str | None:
    """The region slug a Host header points at, or None (apex, www, other names, off)."""
    if not DOMAIN:
        return None
    h = (host or "").split(":")[0].strip().lower().rstrip(".")
    if not h.endswith("." + DOMAIN):
        return None
    label = h[: -len(DOMAIN) - 1]
    return label if label in _region_slugs() else None


def region_url(slug: str, path: str = "/") -> str:
    """Absolute URL of a page in a region: on its subdomain when enabled, else /live/<slug>."""
    if DOMAIN:
        return f"https://{slug}.{DOMAIN}{path}"
    return f"/live/{slug}" + ("" if path in ("", "/") else path)


def cookie_domain(host: str) -> str | None:
    """Domain for cookies that must cross region subdomains (the sign-in cookie)."""
    h = (host or "").split(":")[0].strip().lower()
    if DOMAIN and (h == DOMAIN or h.endswith("." + DOMAIN)):
        return DOMAIN
    return None


def safe_next(url: str) -> bool:
    """Absolute post-sign-in destinations allowed: https on the apex or a region subdomain."""
    if not DOMAIN:
        return False
    p = urllib.parse.urlparse(url)
    return p.scheme == "https" and (p.hostname == DOMAIN or host_region(p.hostname or "") is not None)


class Middleware:
    def __init__(self, wsgi_app):
        self.app = wsgi_app

    def __call__(self, environ, start_response):
        if not DOMAIN:
            return self.app(environ, start_response)
        host = environ.get("HTTP_HOST", "")
        path = environ.get("PATH_INFO", "") or "/"
        qs = environ.get("QUERY_STRING", "")
        slug = host_region(host)
        if slug:
            environ["jafo.region"] = slug
            if path.startswith(APEX_ONLY):
                return redirect(f"https://{DOMAIN}{path}" + (f"?{qs}" if qs else ""), 302)(environ, start_response)
            m = _PAGE.match(path)
            if m:
                environ["PATH_INFO"] = f"/live/{slug}" + (f"/{m.group(1)}" if m.group(1) else "")
            return self.app(environ, start_response)
        h = host.split(":")[0].lower()
        if REDIRECT_OLD and h in (DOMAIN, "www." + DOMAIN) and environ.get("REQUEST_METHOD") == "GET" \
                and "source=pwa" not in qs:
            m = _OLD.match(path)
            if m and m.group(1) in _region_slugs():
                return redirect(region_url(m.group(1), m.group(2) or "/") + (f"?{qs}" if qs else ""),
                                302)(environ, start_response)
        return self.app(environ, start_response)
