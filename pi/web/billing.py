"""
Subscriber accounts, plans and Stripe billing (hub only).

Plans (levels):  free 0 · plus 1 ($6/mo: every incident, audio, maps) · pro 2 ($12/mo: Console + walls)
Free viewers get the Briefing limited to newsworthy stories (newsworthy.py), no audio,
no map. Push alerts stay free.

Access modes (JAFO_ACCESS):
  open   (default) everything open to everyone, accounts optional; level() is always "pro".
  login  anonymous viewers get the free tier; any signed-in account gets JAFO_SIGNIN_LEVEL
         (default 2 = everything). Feature blocking without payments.
  paid   free tier for everyone; Plus/Pro need a subscription (Stripe/Apple) or an admin grant.
  JAFO_PAYWALL=1 is the older spelling of JAFO_ACCESS=paid. Owners/admins, the edge (jafo.local), node-token
holders and JAFO_COMP_EMAILS always get pro.

Sign-in:
  Google    /account/auth/google  reuses the admin OAuth client and its registered
            redirect URI (/admin/auth/google/callback, which hands "user" logins back here)
  Password  /account/signup, /account/password-login (werkzeug scrypt hashes, rate limited).
            Forgot password: /account/forgot mails a one-time link via Resend (JAFO_RESEND_API_KEY,
            JAFO_MAIL_FROM) -> /account/verify?t= signs in -> /account/password to set a new one.
            A Google sign-in proves the address, so it wipes a password nobody has verified
            (stops someone pre-registering your email with their own password).
  JAFO_LOGIN_REQUIRED=1 makes even the free tier sign-in only.
Session: signed cookie jafo_user ({e: email, v: session_ver}), 400 days. Bumping users.session_ver
(admin "sign out everywhere", disable, password change) ends every other session.
Admin: /api/admin/users* (the Users tab in /admin): search, grant/remove a plan, disable,
sign out everywhere, sign-in link, delete. Every action lands in user_admin_log.

Apple (App Store subscriptions, for a future iOS app; JAFO_APPLE_BUNDLE_ID, JAFO_APPLE_APP_ID,
JAFO_APPLE_ENV Sandbox|Production, JAFO_APPLE_PRODUCT_PLUS / _PRO, root certs in DATA_DIR/config/apple):
  POST /api/billing/apple/transaction  the app posts a StoreKit 2 signed transaction (JWS) after a purchase
  POST /api/billing/apple/notifications  App Store Server Notifications V2 (renewals, expiry, refunds)
  The app passes users.apple_token (a UUID, from /api/me) as appAccountToken so notifications find the user.
A user's plan is the better of their Stripe and Apple subscriptions.

Stripe (JAFO_STRIPE_SECRET_KEY, JAFO_STRIPE_WEBHOOK_SECRET, JAFO_STRIPE_PRICE_PLUS,
JAFO_STRIPE_PRICE_PRO; JAFO_TRIAL_DAYS, default 7, once per account):
  POST /api/billing/checkout {plan}  -> Checkout URL (or swaps the price on an existing sub)
  POST /api/billing/portal           -> Customer Portal URL (cancel, card, invoices)
  POST /api/billing/webhook          <- subscription events (the source of truth)
  scripts/stripe_setup.py creates the products/prices and the webhook endpoint.
Pages: /pricing, /account, /account/login.  JSON: /api/me.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse
from collections import defaultdict, deque

import uuid

import requests
from flask import Blueprint, abort, g, jsonify, make_response, redirect, render_template, request
from itsdangerous import BadSignature
from werkzeug.security import check_password_hash, generate_password_hash

import app as A
import fleet_admin as F
import regionhost as RH

bp = Blueprint("billing", __name__)

_PAYWALL_ENV = os.environ.get("JAFO_PAYWALL", "").strip().lower() in ("1", "true", "yes", "on")
ENV_ACCESS = os.environ.get("JAFO_ACCESS", "").strip().lower()
if ENV_ACCESS not in ("open", "login", "paid"):
    ENV_ACCESS = "paid" if _PAYWALL_ENV else "open"
_ENV_SIGNIN = os.environ.get("JAFO_SIGNIN_LEVEL", "").strip()
# The owner's switch in /admin (site_settings.access) overrides JAFO_ACCESS. These module globals are
# refreshed at the start of every request (_load_access, cached a few seconds), so callers such as
# live.py can keep reading B.PAYWALL / B.ACCESS.
ACCESS = ENV_ACCESS
PAYWALL = ACCESS != "open"          # any gating at all (callers test this)
SIGNIN_LEVEL = int(_ENV_SIGNIN or ("2" if ACCESS == "login" else "0"))
_access_cache = [0.0, None]


def _apply_access(mode: str) -> None:
    global ACCESS, PAYWALL, SIGNIN_LEVEL
    ACCESS = mode if mode in ("open", "login", "paid") else ENV_ACCESS
    PAYWALL = ACCESS != "open"
    SIGNIN_LEVEL = int(_ENV_SIGNIN or ("2" if ACCESS == "login" else "0"))


def _load_access(force: bool = False) -> None:
    if not force and time.time() - _access_cache[0] < 5:
        return
    mode = None
    try:
        conn = A.get_db()
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS site_settings (key TEXT PRIMARY KEY, value TEXT, "
                         "updated_at INTEGER, updated_by TEXT)")
            r = conn.execute("SELECT value FROM site_settings WHERE key = 'access'").fetchone()
            mode = r[0] if r else None
        finally:
            conn.close()
    except Exception:
        pass
    _access_cache[:] = [time.time(), mode]
    _apply_access(mode or ENV_ACCESS)
PLANS = {"free": 0, "plus": 1, "pro": 2}
PLAN_NAMES = {0: "Free", 1: "Plus", 2: "Pro"}
PRICES = {"plus": os.environ.get("JAFO_STRIPE_PRICE_PLUS", "").strip(),
          "pro": os.environ.get("JAFO_STRIPE_PRICE_PRO", "").strip()}
STRIPE_KEY = os.environ.get("JAFO_STRIPE_SECRET_KEY", "").strip()
WEBHOOK_SECRET = os.environ.get("JAFO_STRIPE_WEBHOOK_SECRET", "").strip()
TRIAL_DAYS = int(os.environ.get("JAFO_TRIAL_DAYS", "7"))
RESEND_KEY = os.environ.get("JAFO_RESEND_API_KEY", "").strip()
MAIL_FROM = os.environ.get("JAFO_MAIL_FROM", "JAFO <hello@jafo.live>").strip()
LOGIN_REQUIRED = os.environ.get("JAFO_LOGIN_REQUIRED", "").strip().lower() in ("1", "true", "yes", "on")
APPLE_BUNDLE = os.environ.get("JAFO_APPLE_BUNDLE_ID", "").strip()
APPLE_APP_ID = os.environ.get("JAFO_APPLE_APP_ID", "").strip()
APPLE_ENV = os.environ.get("JAFO_APPLE_ENV", "Production").strip()
APPLE_PRODUCTS = {os.environ.get("JAFO_APPLE_PRODUCT_PLUS", "live.jafo.plus.monthly").strip(): "plus",
                  os.environ.get("JAFO_APPLE_PRODUCT_PRO", "live.jafo.pro.monthly").strip(): "pro"}
COMP = {e.strip().lower() for e in os.environ.get("JAFO_COMP_EMAILS", "").split(",") if e.strip()}
COOKIE = "jafo_user"
COOKIE_AGE = 400 * 86400
LINK_TTL = 20 * 60
GRACE = 3 * 86400            # keep access this long past period_end while Stripe retries
LIVE_STATUS = ("active", "trialing", "past_due")

_signer = F._signer
_schema_done = False


def _db():
    conn = A.get_db()
    global _schema_done
    if not _schema_done:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL, name TEXT,
            created_at INTEGER, last_login_at INTEGER,
            stripe_customer_id TEXT, sub_id TEXT,
            plan TEXT DEFAULT 'free', status TEXT, period_end INTEGER,
            trial_used INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_users_customer ON users(stripe_customer_id);
        CREATE TABLE IF NOT EXISTS login_links (
            token_hash TEXT PRIMARY KEY, email TEXT, next TEXT,
            created_at INTEGER, expires_at INTEGER, used_at INTEGER
        );
        """)
        have = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        for col, typ in (("password_hash", "TEXT"), ("email_verified", "INTEGER DEFAULT 0"),
                         ("apple_token", "TEXT"), ("apple_otid", "TEXT"), ("apple_plan", "TEXT"),
                         ("apple_status", "TEXT"), ("apple_expires", "INTEGER"),
                         ("disabled", "INTEGER DEFAULT 0"), ("session_ver", "INTEGER DEFAULT 0"),
                         ("comp_plan", "TEXT"), ("comp_until", "INTEGER"), ("admin_note", "TEXT"),
                         ("last_seen_at", "INTEGER"), ("signup_method", "TEXT"), ("cancel_at", "INTEGER"),
                         ("full_access", "INTEGER DEFAULT 0"), ("full_reason", "TEXT"), ("full_until", "INTEGER"),
                         ("full_by", "TEXT"), ("full_at", "INTEGER")):
            if col not in have:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
        conn.execute("CREATE TABLE IF NOT EXISTS user_admin_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, "
                     "admin TEXT, user_id INTEGER, email TEXT, action TEXT, detail TEXT)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_user_admin_log_user ON user_admin_log(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_apple ON users(apple_otid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_apple_tok ON users(apple_token)")
        conn.commit()
        _schema_done = True
    return conn


def _stripe():
    import stripe
    if not STRIPE_KEY:
        abort(503, "billing is not configured")
    return stripe.StripeClient(STRIPE_KEY)


# ----------------------------------------------------------------------------- who + what plan

def _session(req=None) -> tuple[str, int]:
    raw = (req or request).cookies.get(COOKIE, "")
    if not raw:
        return "", 0
    try:
        v = _signer.loads(raw, max_age=COOKIE_AGE, salt="jafo-user")
    except BadSignature:
        return "", 0
    if isinstance(v, dict):
        return str(v.get("e") or ""), int(v.get("v") or 0)
    return str(v), 0          # cookies from before session versions


def current_email(req=None) -> str:
    u = current_user(req)
    return u["email"] if u else ""


def current_user(req=None) -> dict | None:
    """The signed-in, enabled user whose session is still valid, else None."""
    if "jafo_user_row" in g:
        return g.jafo_user_row
    (email, ver), row = _session(req), None
    if email:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            row = dict(r) if r else None
            if row and (row.get("disabled") or int(row.get("session_ver") or 0) != ver):
                row = None
            elif row and (row.get("last_seen_at") or 0) < time.time() - 900:
                conn.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (int(time.time()), row["id"]))
                conn.commit()
        finally:
            conn.close()
    g.jafo_user_row = row
    return row


def tier(u: dict | None) -> int:
    """Subscriber level: what the account pays for or was given (owners/comp = Pro). Ignores the
    free access a sign-in gets in login mode, so it is the level shown on accounts."""
    if not u:
        return 0
    # Owner/comp emails only count once the address is proven (Google or an emailed link), so a
    # password sign-up with someone else's address gets nothing.
    if (u["email"] in COMP or u["email"] in F.OWNERS) and u.get("email_verified"):
        return 2
    lv, now = 0, time.time()
    if u.get("comp_plan") in PLANS and (not u.get("comp_until") or u["comp_until"] > now):
        lv = max(lv, PLANS[u["comp_plan"]])
    if u.get("status") in LIVE_STATUS and (u.get("period_end") or 0) + GRACE > now:
        lv = max(lv, PLANS.get(u.get("plan") or "free", 0))
    if u.get("apple_status") == "active" and (u.get("apple_expires") or 0) + GRACE > now:
        lv = max(lv, PLANS.get(u.get("apple_plan") or "free", 0))
    if lv < 2 and u.get("email_verified"):
        lv = max(lv, seat_level(u["email"])[0])     # a station owner gave them a membership
    return lv


def _user_level(u: dict | None) -> int:
    if not u:
        return 0
    return 2 if full_allowed(u) else max(SIGNIN_LEVEL, tier(u))


# ----------------------------------------------------------------------------- "all content" (unredacted)
# A human-gated switch, never part of a plan: the owner has it, and only the owner can grant it to a
# person they have identified (law enforcement, medical, ...). With it on, transcripts are shown
# unredacted (names, house numbers, plates as spoken). Viewers flip it on/off for themselves
# (cookie jafo_full, 12 h); every request served unredacted is logged ("full view <email> <path>").
FULL_COOKIE = "jafo_full"
FULL_REASONS = {"law": "Law enforcement", "medical": "Medical", "fire": "Fire / EMS", "press": "Press", "other": "Other"}


def full_scope(u: dict | None):
    """Where this person may see unredacted transcripts: "all" (owner, or granted by the owner),
    a set of region ids (a station owner: their own live station's area), or None."""
    if not u or not u.get("email_verified") or u.get("disabled"):
        return None
    if u["email"] in F.OWNERS:
        return "all"
    if u.get("full_access") and (not u.get("full_until") or u["full_until"] > time.time()):
        return "all"
    conn = _perk_db()
    try:
        regions = {r[0] for r in conn.execute(f"SELECT n.region_id FROM nodes n WHERE LOWER(n.owner_email) = ? "
                                              f"AND {_live_nodes_sql()}", (u["email"].lower(),))}
    finally:
        conn.close()
    return regions or None


def full_allowed(u: dict | None) -> bool:
    return full_scope(u) is not None


def _node_full_scope(req):
    """A jafo.local station whose operator switched on unredacted (header X-Jafo-Full: 1 on its node-token
    requests): its own region only."""
    if req.headers.get("X-Jafo-Full") != "1" or not A._req_token(req):
        return None
    nid = A._node_id_from_token(req)
    if nid is None:
        return None
    conn = A.get_db()
    try:
        r = conn.execute("SELECT region_id FROM nodes WHERE id = ? AND status = 'active'", (nid,)).fetchone()
    finally:
        conn.close()
    return {r[0]} if r else None


def full_view(req=None, region_id=None) -> bool:
    """Should this request get unredacted content? Switch on + allowed + (for a station owner or a
    jafo.local station) the content is in their own region. Logged once per request."""
    req = req or request
    if "jafo_full_scope" not in g:
        scope, who = None, ""
        try:
            if not A._is_edge_node():
                scope = _node_full_scope(req)
                who = "node" if scope else ""
                if scope is None and req.cookies.get(FULL_COOKIE) == "1":
                    u = current_user(req)
                    scope, who = full_scope(u), (u or {}).get("email", "")
        except Exception:
            scope = None
        g.jafo_full_scope, g.jafo_full_who = scope, who
    scope = g.jafo_full_scope
    if scope is None:
        return False
    ok = scope == "all" or (region_id is not None and region_id in scope) or (region_id is None and scope == "all")
    if ok and req.path.startswith("/api/") and not g.get("jafo_full_logged"):
        g.jafo_full_logged = True
        A.app.logger.info("full view %s %s", g.jafo_full_who, req.full_path.rstrip("?"))
    return ok


@bp.route("/api/account/full", methods=["POST"])
def account_full():
    u = current_user()
    if not full_allowed(u):
        return jsonify(error="not-allowed"), 403
    on = bool((request.get_json(silent=True) or {}).get("on"))
    resp = jsonify(ok=True, on=on)
    dom = RH.cookie_domain(request.host)
    if on:
        resp.set_cookie(FULL_COOKIE, "1", max_age=12 * 3600, httponly=True, secure=F._cookie_secure(),
                        samesite="Lax", domain=dom)
    else:
        resp.delete_cookie(FULL_COOKIE, samesite="Lax")
        if dom:
            resp.delete_cookie(FULL_COOKIE, samesite="Lax", domain=dom)
    A.app.logger.info("full view switch %s -> %s", u["email"], "on" if on else "off")
    resp.headers["Cache-Control"] = "no-store"
    return resp


def role(email: str | None) -> str | None:
    """'owner' (JAFO_ADMIN_EMAILS), 'admin' (added by an owner in the admin), or None."""
    email = (email or "").lower()
    if not email:
        return None
    if email in F.OWNERS:
        return "owner"
    conn = A.get_db()
    try:
        r = conn.execute("SELECT 1 FROM admin_users WHERE email = ?", (email,)).fetchone()
    except Exception:
        r = None
    finally:
        conn.close()
    return "admin" if r else None


def can_share(req=None) -> bool:
    """Sharing stories (the share sheet, rendering a new card/video) is for Pro subscribers: subscriber
    level Pro (paid, granted, comp, owner). Not the free access of open/login mode. Also the hub's own
    jobs (social_post.py calls http://127.0.0.1:8080 with no proxy headers), the edge and node/admin tokens."""
    req = req or request
    try:
        if A._is_edge_node() or (A._req_token(req) and (A._node_id_from_token(req) is not None or A._admin_token_in_request(req))):
            return True
        if req.remote_addr in ("127.0.0.1", "::1") and not req.headers.get("X-Forwarded-For") \
                and not req.headers.get("X-Real-IP"):
            return True
    except Exception:
        pass
    return tier(current_user(req)) >= 2


def account_admin_email(req=None) -> str:
    """The signed-in account's email if it is a verified owner/admin, else ''."""
    u = current_user(req)
    if not u or not u.get("email_verified"):
        return ""
    return u["email"] if role(u["email"]) else ""


def tier_source(u: dict | None) -> str:
    """Why the account has its subscriber level, in words."""
    if not u:
        return ""
    now = time.time()
    if u["email"] in F.OWNERS and u.get("email_verified"):
        return "Owner: always Pro"
    if u["email"] in COMP and u.get("email_verified"):
        return "Complimentary Pro"
    if _apple_live(u):
        return "App Store subscription"
    if u.get("status") in LIVE_STATUS and (u.get("period_end") or 0) + GRACE > now and u.get("plan") != "free":
        return {"trialing": "Free trial", "past_due": "Payment problem"}.get(u.get("status"), "Subscription")
    if u.get("email_verified") and seat_level(u["email"])[0] >= max(PLANS.get(u.get("comp_plan") or "free", 0), 1):
        return f"Station membership · {seat_level(u['email'])[1]}"
    if u.get("comp_plan") in PLANS and (not u.get("comp_until") or u["comp_until"] > now):
        return "Given by JAFO" + (" until " + time.strftime("%b %-d, %Y", time.localtime(u["comp_until"]))
                                  if u.get("comp_until") else "")
    return ""


def _apple_live(u: dict | None) -> bool:
    return bool(u) and u.get("apple_status") == "active" and (u.get("apple_expires") or 0) > time.time()


def level(req=None) -> int:
    """0 free, 1 plus, 2 pro for this request (cached per request)."""
    if not PAYWALL:
        return 2
    if "jafo_level" in g:
        return g.jafo_level
    req = req or request
    lv = 0
    try:
        if A._is_edge_node() or A._admin_ok(req) or (A._req_token(req) and A._node_id_from_token(req) is not None):
            lv = 2
    except Exception:
        pass
    if lv < 2:
        lv = max(lv, _user_level(current_user(req)))
    g.jafo_level = lv
    return lv


def _signin_unlocks(lvl: int) -> bool:
    """Would signing in (no payment) lift this viewer to `lvl`?"""
    return ACCESS == "login" and SIGNIN_LEVEL >= lvl and not current_user()


def need(lvl: int):
    """For API views: 402 JSON when the viewer's plan is below `lvl`."""
    if level() < lvl:
        nd = "plus" if lvl == 1 else "pro"
        if _signin_unlocks(lvl):
            abort(make_response(jsonify(error="signin", need=nd, login="/account/login"), 402))
        abort(make_response(jsonify(error="upgrade", need=nd, pricing="/pricing"), 402))


def page_gate(lvl: int):
    """For page views: a redirect to sign-in (login mode) or /pricing when below `lvl`, else None."""
    if level() >= lvl:
        return None
    nxt = request.full_path.rstrip("?")
    nd = "plus" if lvl == 1 else "pro"
    if _signin_unlocks(lvl):
        return redirect("/account/login?" + urllib.parse.urlencode({"next": nxt, "why": nd}))
    return redirect("/pricing?" + urllib.parse.urlencode({"need": nd, "next": nxt}))


def me() -> dict:
    u = current_user()
    lv = level()
    return {"paywall": PAYWALL, "mode": ACCESS, "accounts": True,
            "gate": "signin" if (ACCESS == "login" and not u and SIGNIN_LEVEL > 0) else "plan",
            "signin_level": SIGNIN_LEVEL, "level": lv, "plan": PLAN_NAMES[lv].lower(),
            "signed_in": bool(u), "email": (u or {}).get("email", ""),
            "status": (u or {}).get("status"), "period_end": (u or {}).get("period_end"),
            "trial_available": bool(TRIAL_DAYS) and not (u or {}).get("trial_used"),
            "password_login": True, "password_reset": bool(RESEND_KEY),
            "google_login": bool(F.G_ID and F.G_SECRET), "login_required": LOGIN_REQUIRED,
            "has_password": bool((u or {}).get("password_hash")),
            "billed_by": ("apple" if _apple_live(u) else "stripe" if (u or {}).get("sub_id") and
                          (u or {}).get("status") in LIVE_STATUS else None),
            "apple_account_token": (u or {}).get("apple_token") or "",
            "role": role(u["email"]) if u and u.get("email_verified") else None, "tier": tier(u), "tier_name": PLAN_NAMES[tier(u)],
            "tier_source": tier_source(u), "cancel_at": (u or {}).get("cancel_at"),
            "sub_plan": (u or {}).get("plan") if (u or {}).get("status") in LIVE_STATUS else None,
            "billing_ready": bool(STRIPE_KEY and PRICES["plus"] and PRICES["pro"]),
            "full_allowed": full_allowed(u), "full_on": bool(u) and request.cookies.get(FULL_COOKIE) == "1" and full_allowed(u),
            "full_scope": ("all" if full_scope(u) == "all" else "region" if full_scope(u) else None),
            "can_share": can_share(),
            "stations": my_stations(u) if request.path in ("/account", "/api/me") else []}


# ----------------------------------------------------------------------------- sign-in

def _next(default: str = "/account") -> str:
    n = (request.values.get("next") or "").strip()
    if RH.safe_next(n):        # https://<region>.jafo.live/... (sign-in finishes on the apex)
        return n
    return n if re.fullmatch(r"/(?!/)[\w\-./?=&%#]*", n or "x") else default


def _upsert(conn, email: str, name: str | None = None) -> None:
    now = int(time.time())
    conn.execute("INSERT INTO users (email, name, created_at, last_login_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT(email) DO UPDATE SET last_login_at = excluded.last_login_at, "
                 "name = COALESCE(users.name, excluded.name)", (email, name, now, now))
    conn.commit()


def signed_in_response(email: str, name: str | None, dest: str, verified: bool = False):
    """Create/refresh the user and set the session cookie. Also used by the
    Google callback in fleet_admin for 'user' logins (verified=True)."""
    email = email.strip().lower()
    conn = _db()
    try:
        _upsert(conn, email, name)
        if verified:
            # Proof of the address: drop a password nobody ever verified, then mark verified.
            # The first proof also ends every session opened before it (someone who signed up
            # with this address and a password, before its owner showed up).
            conn.execute("UPDATE users SET password_hash = CASE WHEN COALESCE(email_verified, 0) = 0 "
                         "THEN NULL ELSE password_hash END, session_ver = COALESCE(session_ver, 0) + "
                         "CASE WHEN COALESCE(email_verified, 0) = 0 THEN 1 ELSE 0 END, "
                         "email_verified = 1 WHERE email = ?", (email,))
        conn.execute("UPDATE users SET apple_token = ? WHERE email = ? AND apple_token IS NULL",
                     (str(uuid.uuid4()), email))
        conn.execute("UPDATE users SET signup_method = ? WHERE email = ? AND signup_method IS NULL",
                     ("google" if verified else "password", email))
        conn.commit()
        row = conn.execute("SELECT disabled, session_ver FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    if row["disabled"]:
        return _back(error="disabled")
    resp = make_response(redirect(dest or "/account"))
    set_session(resp, email, int(row["session_ver"] or 0))
    return resp


def attach_session(resp, email: str, name: str | None = None) -> None:
    """Also sign an admin's Google login into their JAFO account (creates it if needed)."""
    email = email.strip().lower()
    conn = _db()
    try:
        _upsert(conn, email, name)
        conn.execute("UPDATE users SET email_verified = 1, signup_method = COALESCE(signup_method, 'google'), "
                     "apple_token = COALESCE(apple_token, ?) WHERE email = ?", (str(uuid.uuid4()), email))
        conn.commit()
        row = conn.execute("SELECT disabled, session_ver FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    if row and not row["disabled"]:
        set_session(resp, email, int(row["session_ver"] or 0))


def set_session(resp, email: str, ver: int) -> None:
    resp.set_cookie(COOKIE, _signer.dumps({"e": email, "v": ver}, salt="jafo-user"), max_age=COOKIE_AGE,
                    httponly=True, secure=F._cookie_secure(), samesite="Lax",
                    domain=RH.cookie_domain(request.host))   # one sign-in for every <region>.jafo.live


@bp.route("/account/login")
def login_page():
    if current_user():
        return redirect(_next())
    return render_template("account_login.html", view="account", next=_next(), me=me(),
                           error=request.args.get("error", ""), sent=request.args.get("sent", ""),
                           mode=request.args.get("mode", "login"), email=request.args.get("email", ""),
                           why=request.args.get("why", "") if ACCESS == "login" else "")


@bp.route("/account/auth/google")
def google_start():
    if not (F.G_ID and F.G_SECRET):
        return redirect("/account/login?error=google-not-configured")
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    q = urllib.parse.urlencode({
        "client_id": F.G_ID, "redirect_uri": F.REDIRECT, "response_type": "code",
        "scope": "openid email profile", "state": state, "nonce": nonce, "prompt": "select_account",
    })
    resp = make_response(redirect("https://accounts.google.com/o/oauth2/v2/auth?" + q))
    nxt = _next()
    if RH.host_region(request.host) and nxt.startswith("/"):
        nxt = f"https://{request.host.split(':')[0]}{nxt}"   # the callback runs on the apex
    resp.set_cookie("jafo_oauth", _signer.dumps({"s": state, "n": nonce, "next": nxt, "mode": "user"}),
                    max_age=600, httponly=True, secure=F._cookie_secure(), samesite="Lax",
                    domain=RH.cookie_domain(request.host))
    return resp


_mail_hits: dict[str, deque] = defaultdict(deque)


def _limited(key: str, n: int, per: int = 3600) -> bool:
    q, now = _mail_hits[key], time.time()
    while q and q[0] < now - per:
        q.popleft()
    if len(q) >= n:
        return True
    q.append(now)
    return False


def _ip() -> str:
    return request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()


def _back(**q) -> "Response":
    return redirect("/account/login?" + urllib.parse.urlencode({k: v for k, v in q.items() if v}))


def _send_link(email: str, nxt: str, subject: str, intro: str) -> bool:
    tok = secrets.token_urlsafe(32)
    now = int(time.time())
    conn = _db()
    try:
        conn.execute("INSERT INTO login_links (token_hash, email, next, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                     (hashlib.sha256(tok.encode()).hexdigest(), email, nxt, now, now + LINK_TTL))
        conn.execute("DELETE FROM login_links WHERE expires_at < ?", (now - 86400,))
        conn.commit()
    finally:
        conn.close()
    link = f"{F.PUBLIC_URL}/account/verify?t={tok}"
    try:
        r = requests.post("https://api.resend.com/emails", timeout=10,
                          headers={"Authorization": f"Bearer {RESEND_KEY}"},
                          json={"from": MAIL_FROM, "to": [email], "subject": subject,
                                "text": f"{intro}\n\n{link}\n\nThe link works once and expires in 20 minutes. "
                                        "If you didn't ask for it, ignore this email.",
                                "html": render_template("email_login.html", link=link, intro=intro, subject=subject)})
        r.raise_for_status()
        return True
    except Exception as e:
        A.app.logger.warning("account email failed: %s", e)
        return False


MIN_PW = 8


@bp.route("/account/signup", methods=["POST"])
def signup():
    email = (request.form.get("email") or "").strip().lower()
    pw = request.form.get("password") or ""
    nxt = _next()
    if not F.EMAIL_RE.match(email):
        return _back(error="bad-email", next=nxt, mode="signup")
    if len(pw) < MIN_PW:
        return _back(error="short-password", next=nxt, mode="signup", email=email)
    if _limited("su:" + _ip(), 10):
        return _back(error="slow-down", next=nxt, mode="signup")
    conn = _db()
    try:
        if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            return _back(error="exists", next=nxt, email=email)
        now = int(time.time())
        conn.execute("INSERT INTO users (email, created_at, last_login_at, password_hash, email_verified, apple_token, "
                     "signup_method) VALUES (?, ?, ?, ?, 0, ?, 'password')", (email, now, now, generate_password_hash(pw), str(uuid.uuid4())))
        conn.commit()
    finally:
        conn.close()
    return signed_in_response(email, None, nxt)


@bp.route("/account/password-login", methods=["POST"])
def password_login():
    email = (request.form.get("email") or "").strip().lower()
    pw = request.form.get("password") or ""
    nxt = _next()
    if _limited("pl:" + _ip(), 20, 900) or _limited("pe:" + email, 8, 900):
        return _back(error="slow-down", next=nxt, email=email)
    conn = _db()
    try:
        r = conn.execute("SELECT password_hash FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    if not r or not r["password_hash"] or not check_password_hash(r["password_hash"], pw):
        return _back(error="bad-login", next=nxt, email=email)
    return signed_in_response(email, None, nxt)


@bp.route("/account/forgot", methods=["POST"])
def forgot():
    email = (request.form.get("email") or "").strip().lower()
    if not RESEND_KEY:
        return _back(error="reset-not-configured", email=email)
    if not F.EMAIL_RE.match(email):
        return _back(error="bad-email", mode="forgot")
    if _limited("ip:" + _ip(), 8) or _limited("em:" + email, 4):
        return _back(error="slow-down", mode="forgot")
    conn = _db()
    try:
        known = conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    # Same answer either way, so the form can't be used to test which emails have accounts.
    if known and not _send_link(email, "/account/password?reset=1", "Reset your JAFO password",
                                "Tap to sign in to JAFO and choose a new password:"):
        return _back(error="email-failed", mode="forgot")
    return _back(sent=email)


@bp.route("/account/password", methods=["GET", "POST"])
def set_password():
    u = current_user()
    if not u:
        return redirect("/account/login?next=/account/password")
    if request.method == "POST":
        pw = request.form.get("password") or ""
        if len(pw) < MIN_PW:
            return redirect("/account/password?error=short-password")
        conn = _db()
        try:
            # A new password signs out every other session. (Verification only comes from
            # Google or an emailed link, never from setting a password.)
            ver = int(u.get("session_ver") or 0) + 1
            conn.execute("UPDATE users SET password_hash = ?, session_ver = ? WHERE id = ?",
                         (generate_password_hash(pw), ver, u["id"]))
            conn.commit()
        finally:
            conn.close()
        resp = make_response(redirect("/account?pw=1"))
        set_session(resp, u["email"], ver)
        return resp
    return render_template("account_password.html", view="account", error=request.args.get("error", ""),
                           reset=request.args.get("reset") == "1", **_ctx())


@bp.route("/account/verify")
def email_verify():
    tok = request.args.get("t", "")
    th = hashlib.sha256(tok.encode()).hexdigest()
    now = int(time.time())
    conn = _db()
    try:
        row = conn.execute("SELECT * FROM login_links WHERE token_hash = ?", (th,)).fetchone()
        if not row or row["used_at"] or row["expires_at"] < now:
            return redirect("/account/login?error=link-expired")
        conn.execute("UPDATE login_links SET used_at = ? WHERE token_hash = ?", (now, th))
        conn.commit()
    finally:
        conn.close()
    return signed_in_response(row["email"], None, row["next"] or "/account", verified=True)


@bp.route("/account/logout")
def logout():
    resp = make_response(redirect("/pricing" if ACCESS == "paid" else "/"))
    resp.delete_cookie(COOKIE, samesite="Lax")
    if RH.cookie_domain(request.host):
        resp.delete_cookie(COOKIE, samesite="Lax", domain=RH.cookie_domain(request.host))
    return resp


# ----------------------------------------------------------------------------- pages

def _ctx() -> dict:
    conn = A.get_db()
    try:
        r = conn.execute("SELECT slug, name FROM regions ORDER BY id LIMIT 1").fetchone()
    finally:
        conn.close()
    slug = os.environ.get("JAFO_DEFAULT_REGION") or (r["slug"] if r else "rgv")
    return {"region_slug": slug, "me": me(), "user": current_user(), "trial_days": TRIAL_DAYS,
            "billing_ready": bool(STRIPE_KEY and PRICES["plus"] and PRICES["pro"])}


@bp.route("/pricing")
def pricing():
    need_ = request.args.get("need", "")
    return render_template("pricing.html", view="pricing", need=need_ if need_ in ("plus", "pro") else "",
                           next=_next(""), **_ctx())


@bp.route("/account")
def account():
    if not current_user():
        return redirect("/account/login?next=/account")
    return render_template("account.html", view="account", welcome=request.args.get("welcome") == "1",
                           pw_saved=request.args.get("pw") == "1", changed=request.args.get("changed", ""),
                           comp=COMP, **_ctx())


@bp.route("/api/me")
def api_me():
    resp = jsonify(me())
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ----------------------------------------------------------------------------- Stripe

def _customer(cli, conn, u: dict) -> str:
    if u.get("stripe_customer_id"):
        return u["stripe_customer_id"]
    c = cli.v1.customers.create(params={"email": u["email"], "metadata": {"jafo_user_id": str(u["id"])}})
    conn.execute("UPDATE users SET stripe_customer_id = ? WHERE id = ?", (c.id, u["id"]))
    conn.commit()
    return c.id


@bp.route("/api/billing/checkout", methods=["POST"])
def checkout():
    u = current_user()
    if not u:
        return jsonify(error="signin", login="/account/login?next=/pricing"), 401
    plan = ((request.get_json(silent=True) or {}).get("plan") or request.values.get("plan") or "").lower()
    if plan not in PRICES or not PRICES[plan]:
        abort(400)
    if _apple_live(u):
        return jsonify(error="apple", message="Your subscription is through the App Store. Change it in the JAFO app "
                                              "or in iPhone Settings > Apple ID > Subscriptions."), 409
    cli = _stripe()
    conn = _db()
    try:
        # Already subscribed: switch the plan in place (prorated) instead of a second subscription.
        if u.get("sub_id") and u.get("status") in LIVE_STATUS:
            sub = cli.v1.subscriptions.retrieve(u["sub_id"])
            item = sub["items"]["data"][0]
            if item["price"]["id"] != PRICES[plan] or sub.get("cancel_at_period_end"):
                params = {"cancel_at_period_end": False}      # changing plan also undoes a pending cancel
                if item["price"]["id"] != PRICES[plan]:
                    params.update(items=[{"id": item["id"], "price": PRICES[plan]}],
                                  proration_behavior="create_prorations")
                sub = cli.v1.subscriptions.update(u["sub_id"], params=params)
                _sync(conn, sub)
            return jsonify(ok=True, url="/account?welcome=1")
        region = _region_for_request()
        if region:
            conn.execute("UPDATE users SET region_slug = COALESCE(region_slug, ?) WHERE id = ?", (region, u["id"]))
            conn.commit()
        cust = _customer(cli, conn, u)
        params = {
            "mode": "subscription", "customer": cust, "client_reference_id": str(u["id"]),
            "line_items": [{"price": PRICES[plan], "quantity": 1}],
            "allow_promotion_codes": True,
            "success_url": f"{F.PUBLIC_URL}/account?welcome=1",
            "cancel_url": f"{F.PUBLIC_URL}/pricing",
            "subscription_data": {"metadata": {"jafo_user_id": str(u["id"]), "jafo_region": region or ""}},
        }
        if TRIAL_DAYS and not u.get("trial_used"):
            params["subscription_data"]["trial_period_days"] = TRIAL_DAYS
        s = cli.v1.checkout.sessions.create(params=params)
        return jsonify(ok=True, url=s.url)
    finally:
        conn.close()


@bp.route("/api/billing/change", methods=["POST"])
def change_plan():
    """Self-serve upgrade/downgrade from /account. Free = cancel at the end of the paid period
    (they keep the plan until then); Plus/Pro = switch in place (prorated) or open Checkout."""
    u = current_user()
    if not u:
        return jsonify(error="signin", login="/account/login?next=/account"), 401
    plan = str((request.get_json(silent=True) or {}).get("plan") or "").lower()
    if plan not in PLANS:
        return jsonify(error="bad plan"), 400
    if (u["email"] in F.OWNERS or u["email"] in COMP) and u.get("email_verified"):
        return jsonify(error="included", message="This account always has Pro."), 409
    if _apple_live(u):
        return jsonify(error="apple", message="Your subscription is through the App Store. Change it in iPhone "
                                              "Settings > your name > Subscriptions."), 409
    live = bool(u.get("sub_id")) and u.get("status") in LIVE_STATUS
    if plan == "free":
        if not live:
            return jsonify(ok=True, message="You're on Free.")
        cli = _stripe()
        conn = _db()
        try:
            _sync(conn, cli.v1.subscriptions.update(u["sub_id"], params={"cancel_at_period_end": True}))
        finally:
            conn.close()
        return jsonify(ok=True, url="/account?changed=free")
    if not STRIPE_KEY or not PRICES.get(plan):
        return jsonify(error="soon", message="Subscriptions open soon."), 503
    return checkout()


@bp.route("/api/billing/portal", methods=["POST"])
def portal():
    u = current_user()
    if not u or not u.get("stripe_customer_id"):
        return jsonify(error="no-billing"), 400
    s = _stripe().v1.billing_portal.sessions.create(params={
        "customer": u["stripe_customer_id"], "return_url": f"{F.PUBLIC_URL}/account"})
    return jsonify(ok=True, url=s.url)


def _plan_for_price(price_id: str) -> str:
    for k, v in PRICES.items():
        if v and v == price_id:
            return k
    return "free"


def _sync(conn, sub) -> None:
    """Copy a Stripe subscription onto its user row."""
    item = sub["items"]["data"][0] if sub.get("items") and sub["items"]["data"] else None
    period_end = sub.get("current_period_end") or (item or {}).get("current_period_end") or 0
    plan = _plan_for_price(item["price"]["id"]) if item else "free"
    status = sub.get("status")
    trial = 1 if (sub.get("trial_end") or status == "trialing") else 0
    cust = sub.get("customer")
    cust = cust if isinstance(cust, str) else (cust or {}).get("id")
    uid = (sub.get("metadata") or {}).get("jafo_user_id")
    row = conn.execute("SELECT id, sub_id FROM users WHERE stripe_customer_id = ?", (cust,)).fetchone() if cust else None
    if not row and uid:
        row = conn.execute("SELECT id, sub_id FROM users WHERE id = ?", (int(uid),)).fetchone()
    if not row:
        A.app.logger.warning("stripe: no user for customer %s", cust)
        return
    # An older, cancelled subscription must not overwrite a newer live one.
    if row["sub_id"] and row["sub_id"] != sub["id"] and status not in LIVE_STATUS:
        return
    cancel_at = int(sub.get("cancel_at") or (period_end if sub.get("cancel_at_period_end") else 0)) or None
    conn.execute("UPDATE users SET stripe_customer_id = ?, sub_id = ?, plan = ?, status = ?, period_end = ?, "
                 "trial_used = MAX(trial_used, ?), cancel_at = ? WHERE id = ?",
                 (cust, sub["id"], plan if status in LIVE_STATUS else "free", status, int(period_end), trial,
                  cancel_at if status in LIVE_STATUS else None, row["id"]))
    conn.commit()


@bp.route("/api/billing/webhook", methods=["POST"])
def webhook():
    if not (STRIPE_KEY and WEBHOOK_SECRET):
        abort(503)
    cli = _stripe()
    try:
        ev = cli.construct_event(request.get_data(), request.headers.get("Stripe-Signature", ""), WEBHOOK_SECRET)
    except Exception:
        abort(400)
    obj = ev.data.object
    conn = _db()
    try:
        if ev.type == "checkout.session.completed" and obj.get("subscription"):
            sub = obj["subscription"]
            _sync(conn, cli.v1.subscriptions.retrieve(sub if isinstance(sub, str) else sub["id"]))
        elif ev.type.startswith("customer.subscription."):
            _sync(conn, obj)
        elif ev.type == "invoice.paid":
            conn.close()
            conn = _perk_db()
            _credit_invoice(conn, obj)               # station owners' share of local subscriptions
        elif ev.type == "charge.refunded":
            inv_id = obj.get("invoice")
            if isinstance(inv_id, dict):
                inv_id = inv_id.get("id")
            if not inv_id and obj.get("payment_intent"):
                try:   # newer API versions link charges to invoices through invoice_payments
                    pi = obj["payment_intent"] if isinstance(obj["payment_intent"], str) else obj["payment_intent"]["id"]
                    ips = cli.v1.invoice_payments.list(params={"payment": {"type": "payment_intent", "payment_intent": pi}})
                    inv_id = ips.data[0]["invoice"] if ips.data else None
                except Exception as e:
                    A.app.logger.warning("stripe refund: no invoice for %s: %s", obj.get("id"), e)
            conn.close()
            conn = _perk_db()
            _reverse_invoice(conn, inv_id if isinstance(inv_id, str) else None,
                             int(obj.get("amount_refunded") or 0), int(obj.get("amount") or 0))
    finally:
        conn.close()
    A.app.logger.info("stripe event %s %s", ev.type, ev.id)
    return jsonify(received=True)


# ----------------------------------------------------------------------------- Apple (App Store)

_apple_verifier = None


def _apple():
    """SignedDataVerifier for StoreKit 2 / Server Notifications V2 JWS payloads."""
    global _apple_verifier
    if _apple_verifier is None:
        if not APPLE_BUNDLE:
            abort(503, "App Store billing is not configured")
        from appstoreserverlibrary.models.Environment import Environment
        from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier
        certs = [f.read_bytes() for f in sorted((A.DATA_DIR / "config" / "apple").glob("*.cer"))]
        if not certs:
            abort(503, "Apple root certificates missing")
        env = Environment.SANDBOX if APPLE_ENV.lower() == "sandbox" else Environment.PRODUCTION
        _apple_verifier = SignedDataVerifier(certs, True, env, APPLE_BUNDLE,
                                             int(APPLE_APP_ID) if APPLE_APP_ID.isdigit() else None)
    return _apple_verifier


def _apple_apply(conn, tx, user_id: int | None = None) -> bool:
    """Record a verified App Store transaction on its user. Finds the user by
    appAccountToken, then originalTransactionId, then the explicit user_id."""
    row = None
    if tx.appAccountToken:
        row = conn.execute("SELECT id FROM users WHERE apple_token = ?", (str(tx.appAccountToken).lower(),)).fetchone()
    if not row and tx.originalTransactionId:
        row = conn.execute("SELECT id FROM users WHERE apple_otid = ?", (tx.originalTransactionId,)).fetchone()
    if not row and user_id:
        row = {"id": user_id}
    if not row:
        A.app.logger.warning("apple: no user for transaction %s", tx.originalTransactionId)
        return False
    plan = APPLE_PRODUCTS.get(tx.productId or "", "free")
    expires = int((tx.expiresDate or 0) / 1000)
    status = "revoked" if tx.revocationDate else ("active" if expires > time.time() else "expired")
    conn.execute("UPDATE users SET apple_otid = ?, apple_plan = ?, apple_status = ?, apple_expires = ? WHERE id = ?",
                 (tx.originalTransactionId, plan, status, expires, row["id"]))
    conn.commit()
    return True


@bp.route("/api/billing/apple/transaction", methods=["POST"])
def apple_transaction():
    """The iOS app posts {signedTransaction} (StoreKit 2 Transaction.jwsRepresentation)
    right after a purchase or restore, while signed in to the same JAFO account."""
    u = current_user()
    if not u:
        return jsonify(error="signin"), 401
    jws = ((request.get_json(silent=True) or {}).get("signedTransaction") or "").strip()
    if not jws:
        abort(400)
    v = _apple()
    try:
        tx = v.verify_and_decode_signed_transaction(jws)
    except Exception as e:
        A.app.logger.warning("apple: bad transaction: %s", e)
        return jsonify(error="invalid"), 400
    if tx.appAccountToken and u.get("apple_token") and str(tx.appAccountToken).lower() != u["apple_token"].lower():
        return jsonify(error="other-account"), 409   # bought while signed in as someone else
    conn = _db()
    try:
        _apple_apply(conn, tx, u["id"])
    finally:
        conn.close()
    g.pop("jafo_user_row", None)
    g.pop("jafo_level", None)
    return jsonify(ok=True, me=me())


@bp.route("/api/billing/apple/notifications", methods=["POST"])
def apple_notifications():
    """App Store Server Notifications V2 (set this URL in App Store Connect)."""
    payload = (request.get_json(silent=True) or {}).get("signedPayload", "")
    v = _apple()
    try:
        n = v.verify_and_decode_notification(payload)
    except Exception as e:
        A.app.logger.warning("apple: bad notification: %s", e)
        abort(400)
    info = n.data.signedTransactionInfo if n.data else None
    if info:
        tx = _apple().verify_and_decode_signed_transaction(info)
        conn = _db()
        try:
            _apple_apply(conn, tx)
        finally:
            conn.close()
    A.app.logger.info("apple notification %s/%s", n.rawNotificationType, n.rawSubtype)
    return jsonify(ok=True)


# ----------------------------------------------------------------------------- JAFO_LOGIN_REQUIRED

_OPEN = ("/live/sw.js", "/live/manifest.webmanifest", "/api/live/push/", "/api/live/join", "/api/live/reverse")


@bp.before_app_request
def _login_wall():
    """With JAFO_PAYWALL and JAFO_LOGIN_REQUIRED on, /live pages and their APIs need an account
    (any plan). Owners, the edge and node tokens pass; share pages (/i/<id>) stay public."""
    _load_access()      # the owner's site-access switch (site_settings), refreshed every few seconds
    if not (PAYWALL and LOGIN_REQUIRED):   # any mode but open
        return None
    p = request.path
    if not (p.startswith("/live/") or p.startswith("/api/live/")) or p.startswith(_OPEN):
        return None
    if current_user() or level() >= 2:
        return None
    if p.startswith("/api/"):
        return jsonify(error="signin", login="/account/login"), 401
    return redirect("/account/login?" + urllib.parse.urlencode({"next": request.full_path.rstrip("?")}))


# ----------------------------------------------------------------------------- admin: users

def _admin() -> str:
    F._need_admin()
    return F._who() or "token"


def _log(conn, admin: str, u: dict, action: str, detail: str = "") -> None:
    conn.execute("INSERT INTO user_admin_log (at, admin, user_id, email, action, detail) VALUES (?, ?, ?, ?, ?, ?)",
                 (int(time.time()), admin, u["id"], u["email"], action, detail))
    A.app.logger.info("user admin %s %s %s %s", admin, action, u["email"], detail)


def _describe(u: dict) -> dict:
    """What an admin needs to see about one user (no secrets)."""
    now = time.time()
    src = []
    if u["email"] in F.OWNERS:
        src.append("owner")
    if u["email"] in COMP:
        src.append("comp (.env)")
    if u.get("comp_plan") in PLANS and (not u.get("comp_until") or u["comp_until"] > now):
        src.append(f"granted {u['comp_plan']}" + (" until " + time.strftime("%Y-%m-%d", time.gmtime(u["comp_until"]))
                                                  if u.get("comp_until") else ""))
    if u.get("status") in LIVE_STATUS and (u.get("period_end") or 0) + GRACE > now:
        src.append(f"stripe {u.get('plan')} ({u.get('status')})")
    if _apple_live(u):
        src.append(f"apple {u.get('apple_plan')}")
    lv = _user_level(u)
    return {
        "id": u["id"], "email": u["email"], "name": u.get("name"),
        "created_at": u.get("created_at"), "last_login_at": u.get("last_login_at"),
        "last_seen_at": u.get("last_seen_at"),
        "method": u.get("signup_method") or ("password" if u.get("password_hash") else "google"),
        "has_password": bool(u.get("password_hash")), "verified": bool(u.get("email_verified")),
        "disabled": bool(u.get("disabled")),
        "level": lv, "plan": PLAN_NAMES[lv], "sources": src,
        "comp_plan": u.get("comp_plan"), "comp_until": u.get("comp_until"),
        "stripe_customer_id": u.get("stripe_customer_id"), "sub_id": u.get("sub_id"),
        "stripe_plan": u.get("plan"), "stripe_status": u.get("status"), "period_end": u.get("period_end"),
        "apple_plan": u.get("apple_plan"), "apple_status": u.get("apple_status"),
        "apple_expires": u.get("apple_expires"), "note": u.get("admin_note") or "",
        "role": role(u["email"]), "tier": tier(u), "tier_name": PLAN_NAMES[tier(u)],
        "full": full_allowed(u), "full_reason": FULL_REASONS.get(u.get("full_reason") or "", ""),
        "full_until": u.get("full_until"), "full_by": u.get("full_by"), "full_at": u.get("full_at"),
        "tier_source": tier_source(u), "cancel_at": u.get("cancel_at"),
    }


def _add_months(ts: int, months: int) -> int:
    """Same day-of-month N months later (clamped to the month's last day), local time."""
    import calendar
    t = time.localtime(ts)
    y, m = divmod(t.tm_mon - 1 + months, 12)
    y, m = t.tm_year + y, m + 1
    d = min(t.tm_mday, calendar.monthrange(y, m)[1])
    return int(time.mktime((y, m, d, t.tm_hour, t.tm_min, t.tm_sec, 0, 0, -1)))


def _get_user(conn, uid: int) -> dict:
    r = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not r:
        abort(make_response(jsonify(error="no such user"), 404))
    return dict(r)


_FILTERS = {
    "all": "1",
    "paying": "(status IN ('active','trialing','past_due') OR apple_status = 'active')",
    "trial": "status = 'trialing'",
    "granted": "comp_plan IN ('plus','pro') AND (comp_until IS NULL OR comp_until > strftime('%s','now'))",
    "disabled": "disabled = 1",
    "full": "full_access = 1 AND (full_until IS NULL OR full_until > strftime('%s','now'))",
    "new": "created_at > strftime('%s','now') - 7*86400",
    "active": "COALESCE(last_seen_at, last_login_at) > strftime('%s','now') - 7*86400",
}


@bp.route("/api/admin/users")
def admin_users():
    _admin()
    q = (request.args.get("q") or "").strip().lower()
    flt = _FILTERS.get(request.args.get("filter") or "all", "1")
    limit = min(max(int(request.args.get("limit") or 100), 1), 500)
    offset = max(int(request.args.get("offset") or 0), 0)
    where, args = [flt], []
    if q:
        where.append("(LOWER(email) LIKE ? OR LOWER(COALESCE(name,'')) LIKE ? OR LOWER(COALESCE(admin_note,'')) LIKE ?)")
        args += [f"%{q}%"] * 3
    sql_w = " AND ".join(where)
    conn = _db()
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM users WHERE {sql_w}", args).fetchone()[0]
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM users WHERE {sql_w} ORDER BY created_at DESC LIMIT ? OFFSET ?", args + [limit, offset])]
        stats = {k: conn.execute(f"SELECT COUNT(*) FROM users WHERE {w}").fetchone()[0] for k, w in _FILTERS.items()}
    finally:
        conn.close()
    resp = jsonify(users=[_describe(r) for r in rows], total=total, stats=stats, mode=ACCESS,
                   viewer_owner=_admin() in F.OWNERS,
                   signin_level=SIGNIN_LEVEL, reset_mail=bool(RESEND_KEY), stripe=bool(STRIPE_KEY),
                   stripe_test=STRIPE_KEY.startswith("sk_test"))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/api/admin/users/<int:uid>")
def admin_user(uid: int):
    _admin()
    conn = _db()
    try:
        u = _get_user(conn, uid)
        log = [dict(r) for r in conn.execute(
            "SELECT at, admin, action, detail FROM user_admin_log WHERE user_id = ? ORDER BY id DESC LIMIT 50", (uid,))]
    finally:
        conn.close()
    resp = jsonify(user=_describe(u), log=log)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/api/admin/users/<int:uid>", methods=["POST"])
def admin_user_action(uid: int):
    who = _admin()
    d = request.get_json(silent=True) or {}
    act = str(d.get("action") or "")
    out: dict = {}
    conn = _db()
    try:
        u = _get_user(conn, uid)
        if act == "grant":
            plan = str(d.get("plan") or "")
            if plan not in ("plus", "pro", "none"):
                return jsonify(error="plan must be plus, pro or none"), 400
            # Free of charge for N months (12 = a year) or N days, or with no end (0 / missing).
            months, days = int(d.get("months") or 0), int(d.get("days") or 0)
            until, span = None, "no end date"
            if plan != "none" and months > 0:
                until = _add_months(int(time.time()), months)
                span = f"{months // 12} year{'s' if months > 12 else ''}" if months % 12 == 0 else \
                    f"{months} month{'s' if months > 1 else ''}"
            elif plan != "none" and days > 0:
                until, span = int(time.time()) + days * 86400, f"{days} days"
            conn.execute("UPDATE users SET comp_plan = ?, comp_until = ? WHERE id = ?",
                         (None if plan == "none" else plan, until, uid))
            _log(conn, who, u, "grant", plan if plan == "none" else f"{plan}, {span}")
        elif act in ("full-grant", "full-revoke"):
            if who not in F.OWNERS:
                return jsonify(error="Only an owner can grant the all-content switch."), 403
            if act == "full-grant":
                reason = str(d.get("reason") or "")
                if reason not in FULL_REASONS:
                    return jsonify(error="Pick who they are (law enforcement, medical, ...)."), 400
                if not u.get("email_verified"):
                    return jsonify(error="Their email isn't verified yet. Ask them to sign in with Google, or send "
                                         "them a sign-in link, first."), 409
                months = int(d.get("months") or 0)
                until = _add_months(int(time.time()), months) if months > 0 else None
                conn.execute("UPDATE users SET full_access = 1, full_reason = ?, full_until = ?, full_by = ?, "
                             "full_at = ? WHERE id = ?", (reason, until, who, int(time.time()), uid))
                _log(conn, who, u, "full-grant", FULL_REASONS[reason] + (f", {months} months" if until else ", no end"))
            else:
                conn.execute("UPDATE users SET full_access = 0, full_until = NULL WHERE id = ?", (uid,))
                _log(conn, who, u, "full-revoke")
        elif act in ("make-admin", "remove-admin"):
            if who not in F.OWNERS:
                return jsonify(error="Only an owner can change who is an admin."), 403
            if u["email"] in F.OWNERS:
                return jsonify(error="Owners are set in the hub .env (JAFO_ADMIN_EMAILS)."), 400
            if act == "make-admin":
                conn.execute("INSERT OR IGNORE INTO admin_users (email, added_by, added_at) VALUES (?, ?, ?)",
                             (u["email"], who, int(time.time())))
            else:
                conn.execute("DELETE FROM admin_users WHERE email = ?", (u["email"],))
            _log(conn, who, u, act)
        elif act in ("disable", "enable"):
            conn.execute("UPDATE users SET disabled = ?, session_ver = COALESCE(session_ver, 0) + ? WHERE id = ?",
                         (1 if act == "disable" else 0, 1 if act == "disable" else 0, uid))
            _log(conn, who, u, act)
        elif act == "signout":
            conn.execute("UPDATE users SET session_ver = COALESCE(session_ver, 0) + 1 WHERE id = ?", (uid,))
            _log(conn, who, u, "signout", "every session")
        elif act == "clear-password":
            conn.execute("UPDATE users SET password_hash = NULL, session_ver = COALESCE(session_ver, 0) + 1 "
                         "WHERE id = ?", (uid,))
            _log(conn, who, u, "clear-password")
        elif act == "note":
            note = str(d.get("note") or "")[:500]
            conn.execute("UPDATE users SET admin_note = ? WHERE id = ?", (note, uid))
            _log(conn, who, u, "note", note[:80])
        elif act == "link":
            # A one-time sign-in link that lands on "choose a new password": emailed when Resend
            # is set up and asked for, else handed back for the admin to send (24 h).
            sent = False
            if d.get("email") and RESEND_KEY:
                sent = _send_link(u["email"], "/account/password?reset=1", "Reset your JAFO password",
                                  "Tap to sign in to JAFO and choose a new password:")
            if not sent:
                tok, now = secrets.token_urlsafe(32), int(time.time())
                conn.execute("INSERT INTO login_links (token_hash, email, next, created_at, expires_at) "
                             "VALUES (?, ?, ?, ?, ?)", (hashlib.sha256(tok.encode()).hexdigest(), u["email"],
                                                        "/account/password?reset=1", now, now + 86400))
                out["link"] = f"{F.PUBLIC_URL}/account/verify?t={tok}"
            out["emailed"] = sent
            _log(conn, who, u, "link", "emailed" if sent else "copied")
        elif act == "delete":
            if (u.get("status") in LIVE_STATUS and u.get("sub_id")) or _apple_live(u):
                return jsonify(error="This person has a live subscription. Cancel it in Stripe "
                                     "(or it ends in the App Store) before deleting the account."), 409
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            _log(conn, who, u, "delete")
            conn.commit()
            return jsonify(ok=True, deleted=True)
        else:
            return jsonify(error="unknown action"), 400
        conn.commit()
        u = _get_user(conn, uid)
    finally:
        conn.close()
    return jsonify(ok=True, user=_describe(u), **out)


@bp.route("/api/admin/users.csv")
def admin_users_csv():
    import csv
    import io
    _admin()
    conn = _db()
    try:
        rows = [_describe(dict(r)) for r in conn.execute("SELECT * FROM users ORDER BY created_at")]
    finally:
        conn.close()
    buf = io.StringIO()
    cols = ["id", "email", "name", "plan", "method", "verified", "disabled", "created_at", "last_login_at",
            "last_seen_at", "stripe_status", "period_end", "apple_status", "comp_plan", "comp_until", "note"]
    w = csv.writer(buf)
    w.writerow(cols + ["sources"])
    for r in rows:
        w.writerow([time.strftime("%Y-%m-%d %H:%M", time.gmtime(r[c])) if c.endswith(("_at", "_end", "_until")) and r[c]
                    else r[c] for c in cols] + ["; ".join(r["sources"])])
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=jafo-users.csv"
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ----------------------------------------------------------------------------- admin: site access switch

ACCESS_LABELS = {"open": "All content open to everyone",
                 "login": "Free account required for audio, map and every incident",
                 "paid": "Paid plans (Free / Plus / Pro)"}


@bp.route("/api/admin/access", methods=["GET", "POST"])
def admin_access():
    who = _admin()
    if request.method == "POST":
        if who not in F.OWNERS:
            return jsonify(error="Only an owner can change site access."), 403
        mode = str((request.get_json(silent=True) or {}).get("mode") or "")
        if mode not in ACCESS_LABELS:
            return jsonify(error="mode must be open, login or paid"), 400
        if mode == "paid" and not (STRIPE_KEY and PRICES["plus"] and PRICES["pro"]):
            return jsonify(error="Paid plans need Stripe set up first."), 409
        conn = A.get_db()
        try:
            conn.execute("INSERT INTO site_settings (key, value, updated_at, updated_by) VALUES ('access', ?, ?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at, "
                         "updated_by = excluded.updated_by", (mode, int(time.time()), who))
            conn.commit()
        finally:
            conn.close()
        A.app.logger.info("site access -> %s by %s", mode, who)
        _load_access(force=True)
    conn = A.get_db()
    try:
        r = conn.execute("SELECT value, updated_at, updated_by FROM site_settings WHERE key = 'access'").fetchone()
    finally:
        conn.close()
    resp = jsonify(mode=ACCESS, label=ACCESS_LABELS[ACCESS], env_default=ENV_ACCESS,
                   changed_at=r["updated_at"] if r else None, changed_by=r["updated_by"] if r else None,
                   can_change=who in F.OWNERS, paid_ready=bool(STRIPE_KEY and PRICES["plus"] and PRICES["pro"]),
                   login_required=LOGIN_REQUIRED, signin_level=SIGNIN_LEVEL)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ----------------------------------------------------------------------------- station owner perks
# Someone who runs a JAFO station (a jafo.local Pi) and gets it approved onto jafo.live gets
# STATION_SEATS memberships to hand out: 1 Pro (starts on themselves) + 2 Plus. They hold while
# the station is active and has reported in the last STATION_FRESH_DAYS (real hardware, not
# just a form). Owners assign them on /account; they count in tier() like any other plan.
STATION_SEATS = ("pro", "plus", "plus")
STATION_FRESH_DAYS = int(os.environ.get("JAFO_STATION_FRESH_DAYS", "30"))
REV_SHARE = float(os.environ.get("JAFO_STATION_REV_SHARE", "0.5"))   # of each local subscription payment (Drew: 50%)
_perk_schema = False


def _perk_db():
    global _perk_schema
    conn = _db()
    if not _perk_schema:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS station_seats (
            id INTEGER PRIMARY KEY AUTOINCREMENT, node_id INTEGER NOT NULL, plan TEXT NOT NULL,
            email TEXT, assigned_at INTEGER, assigned_by TEXT);
        CREATE INDEX IF NOT EXISTS idx_station_seats_email ON station_seats(email);
        CREATE INDEX IF NOT EXISTS idx_station_seats_node ON station_seats(node_id);
        CREATE TABLE IF NOT EXISTS revenue_share (
            id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, source TEXT, ref TEXT,
            user_id INTEGER, subscriber TEXT, region_slug TEXT, node_id INTEGER, owner_email TEXT,
            gross_cents INTEGER, share_cents INTEGER, currency TEXT,
            status TEXT DEFAULT 'owed', paid_at INTEGER, paid_by TEXT, note TEXT,
            UNIQUE(source, ref, node_id));
        CREATE INDEX IF NOT EXISTS idx_revenue_share_owner ON revenue_share(owner_email, status);
        """)
        have = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        if "region_slug" not in have:
            conn.execute("ALTER TABLE users ADD COLUMN region_slug TEXT")
        have = {r[1] for r in conn.execute("PRAGMA table_info(station_requests)")}
        if have and "source" not in have:
            conn.execute("ALTER TABLE station_requests ADD COLUMN source TEXT")
        conn.commit()
        _perk_schema = True
    return conn


def _live_nodes_sql() -> str:
    return (f"n.status = 'active' AND n.owner_email IS NOT NULL AND n.owner_email != '' "
            f"AND n.last_seen_at > strftime('%s','now') - {STATION_FRESH_DAYS * 86400}")


def _ensure_seats(conn, node_id: int, owner_email: str) -> None:
    if conn.execute("SELECT 1 FROM station_seats WHERE node_id = ? LIMIT 1", (node_id,)).fetchone():
        return
    now = int(time.time())
    for plan in STATION_SEATS:
        conn.execute("INSERT INTO station_seats (node_id, plan, email, assigned_at, assigned_by) VALUES (?, ?, ?, ?, ?)",
                     (node_id, plan, owner_email.lower() if plan == "pro" else None, now if plan == "pro" else None,
                      "station"))
    conn.commit()


def seat_level(email: str | None) -> tuple[int, str]:
    """(level, station name) from a station-owner seat held by this email, if the station is live."""
    if not email:
        return 0, ""
    key = "jafo_seat_" + email
    if key in g:
        return g.get(key)
    conn = _perk_db()
    try:
        for n in conn.execute(f"""SELECT n.id FROM nodes n WHERE LOWER(n.owner_email) = ? AND {_live_nodes_sql()}
                                  AND NOT EXISTS (SELECT 1 FROM station_seats s WHERE s.node_id = n.id)""",
                              (email.lower(),)).fetchall():
            _ensure_seats(conn, n["id"], email)      # a newly live station: its owner starts on the Pro seat
        r = conn.execute(f"""SELECT MAX(CASE s.plan WHEN 'pro' THEN 2 WHEN 'plus' THEN 1 ELSE 0 END) lv,
                                    MIN(n.display_name) name
                             FROM station_seats s JOIN nodes n ON n.id = s.node_id
                             WHERE s.email = ? AND {_live_nodes_sql()}""", (email.lower(),)).fetchone()
    finally:
        conn.close()
    out = (int(r["lv"] or 0), r["name"] or "") if r else (0, "")
    setattr(g, key, out)
    return out


def my_stations(u: dict | None) -> list[dict]:
    """Stations this (verified) user owns, with their seats and earnings."""
    if not u or not u.get("email_verified"):
        return []
    conn = _perk_db()
    try:
        nodes = [dict(r) for r in conn.execute(
            f"""SELECT n.id, n.display_name, n.status, n.last_seen_at, r.slug region_slug, r.name region_name,
                       ({_live_nodes_sql()}) live
                FROM nodes n LEFT JOIN regions r ON r.id = n.region_id WHERE LOWER(n.owner_email) = ?""",
            (u["email"].lower(),))]
        for n in nodes:
            if n["live"]:
                _ensure_seats(conn, n["id"], u["email"])
            n["seats"] = [dict(s) for s in conn.execute(
                "SELECT id, plan, email, assigned_at FROM station_seats WHERE node_id = ? "
                "ORDER BY plan = 'plus', id", (n["id"],))]
            e = conn.execute("""SELECT COALESCE(SUM(CASE WHEN status = 'owed' THEN share_cents END), 0) owed,
                                       COALESCE(SUM(CASE WHEN status = 'paid' THEN share_cents END), 0) paid,
                                       COALESCE(SUM(CASE WHEN status != 'reversed' AND at > strftime('%s','now','start of month')
                                                    THEN share_cents END), 0) month,
                                       COUNT(DISTINCT CASE WHEN status != 'reversed' THEN user_id END) subscribers
                                FROM revenue_share WHERE node_id = ?""", (n["id"],)).fetchone()
            n["earnings"] = dict(e)
        return nodes
    finally:
        conn.close()


@bp.route("/api/account/seats", methods=["POST"])
def account_seat():
    """A station owner gives one of their seats to an email (or frees it with email='')."""
    u = current_user()
    if not u or not u.get("email_verified"):
        return jsonify(error="Sign in with Google (or a sign-in link) to manage your station."), 401
    d = request.get_json(silent=True) or {}
    email = str(d.get("email") or "").strip().lower()
    if email and not F.EMAIL_RE.match(email):
        return jsonify(error="That doesn't look like an email address."), 400
    conn = _perk_db()
    try:
        s = conn.execute("""SELECT s.*, n.owner_email FROM station_seats s JOIN nodes n ON n.id = s.node_id
                            WHERE s.id = ?""", (int(d.get("seat") or 0),)).fetchone()
        if not s or (s["owner_email"] or "").lower() != u["email"].lower():
            return jsonify(error="That isn't one of your station's memberships."), 403
        if email and conn.execute("SELECT 1 FROM station_seats WHERE node_id = ? AND email = ? AND id != ?",
                                  (s["node_id"], email, s["id"])).fetchone():
            return jsonify(error="That person already has one of your memberships."), 409
        conn.execute("UPDATE station_seats SET email = ?, assigned_at = ?, assigned_by = ? WHERE id = ?",
                     (email or None, int(time.time()) if email else None, u["email"], s["id"]))
        conn.commit()
    finally:
        conn.close()
    A.app.logger.info("station seat %s %s -> %s by %s", s["id"], s["plan"], email or "(free)", u["email"])
    return jsonify(ok=True)


# ----------------------------------------------------------------------------- revenue share (50%)
# A subscriber's region is where they subscribed from (users.region_slug, set at checkout from the
# region subdomain / page they came from). Every paid Stripe invoice credits REV_SHARE of the amount
# paid to the owners of that region's live stations (split evenly; JAFO owners excluded), as rows
# in revenue_share (status owed -> paid when an admin records the payout; refunds reverse them).

def _region_for_request() -> str | None:
    slug = RH.host_region(request.host)
    if slug:
        return slug
    d = request.get_json(silent=True) or {}
    for cand in (d.get("region"), request.args.get("region")):
        if cand and re.fullmatch(r"[\w-]{1,40}", str(cand)):
            return str(cand)
    m = re.search(r"/live/([\w-]+)", request.referrer or "") or \
        re.match(r"https://([\w-]+)\." + re.escape(RH.DOMAIN or "x") + "/", request.referrer or "")
    return m.group(1) if m else None


def _credit_invoice(conn, inv) -> None:
    amount = int(inv.get("amount_paid") or 0)
    if amount <= 0:
        return
    cust = inv.get("customer")
    cust = cust if isinstance(cust, str) else (cust or {}).get("id")
    u = conn.execute("SELECT id, email, region_slug FROM users WHERE stripe_customer_id = ?", (cust,)).fetchone()
    region = (u["region_slug"] if u else None) or ((inv.get("subscription_details") or {}).get("metadata") or {}).get("jafo_region")
    if not u or not region:
        return
    owners = conn.execute(f"""SELECT n.id, LOWER(n.owner_email) owner FROM nodes n JOIN regions r ON r.id = n.region_id
                              WHERE r.slug = ? AND {_live_nodes_sql()}""", (region,)).fetchall()
    owners = [o for o in owners if o["owner"] not in F.OWNERS and o["owner"] != u["email"]]
    if not owners:
        return
    share = int(round(amount * REV_SHARE / len(owners)))
    for o in owners:
        conn.execute("""INSERT OR IGNORE INTO revenue_share (at, source, ref, user_id, subscriber, region_slug, node_id,
                        owner_email, gross_cents, share_cents, currency) VALUES (?, 'stripe', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     (int(inv.get("created") or time.time()), inv["id"], u["id"], u["email"], region, o["id"], o["owner"],
                      amount, share, (inv.get("currency") or "usd").lower()))
    conn.commit()


def _reverse_invoice(conn, invoice_id: str, refunded: int, paid: int) -> None:
    if not invoice_id or paid <= 0:
        return
    if refunded >= paid:
        conn.execute("UPDATE revenue_share SET status = 'reversed', note = 'refunded' "
                     "WHERE source = 'stripe' AND ref = ? AND status = 'owed'", (invoice_id,))
    else:   # partial refund: shrink what's still owed
        conn.execute("UPDATE revenue_share SET share_cents = CAST(share_cents * ? AS INTEGER), note = 'partly refunded' "
                     "WHERE source = 'stripe' AND ref = ? AND status = 'owed'", (1 - refunded / paid, invoice_id))
    conn.commit()


@bp.route("/api/admin/payouts", methods=["GET", "POST"])
def admin_payouts():
    who = _admin()
    conn = _perk_db()
    try:
        if request.method == "POST":
            if who not in F.OWNERS:
                return jsonify(error="Only an owner can record payouts."), 403
            owner = str((request.get_json(silent=True) or {}).get("owner") or "").lower()
            n = conn.execute("UPDATE revenue_share SET status = 'paid', paid_at = ?, paid_by = ? "
                             "WHERE owner_email = ? AND status = 'owed'", (int(time.time()), who, owner)).rowcount
            conn.commit()
            A.app.logger.info("payout recorded %s rows for %s by %s", n, owner, who)
        rows = [dict(r) for r in conn.execute("""
            SELECT owner_email, COUNT(DISTINCT user_id) subscribers,
                   SUM(CASE WHEN status = 'owed' THEN share_cents ELSE 0 END) owed,
                   SUM(CASE WHEN status = 'paid' THEN share_cents ELSE 0 END) paid,
                   MAX(paid_at) last_paid, GROUP_CONCAT(DISTINCT region_slug) regions
            FROM revenue_share WHERE status != 'reversed' GROUP BY owner_email ORDER BY owed DESC""")]
        stations = [dict(r) for r in conn.execute(f"""
            SELECT n.id, n.display_name, LOWER(n.owner_email) owner, r.slug region, n.last_seen_at, ({_live_nodes_sql()}) live,
                   (SELECT COUNT(*) FROM station_seats s WHERE s.node_id = n.id AND s.email IS NOT NULL) seats_used,
                   (SELECT COUNT(*) FROM station_seats s WHERE s.node_id = n.id) seats
            FROM nodes n LEFT JOIN regions r ON r.id = n.region_id WHERE n.owner_email IS NOT NULL ORDER BY n.id""")]
    finally:
        conn.close()
    return jsonify(owners=rows, stations=stations, share=REV_SHARE, fresh_days=STATION_FRESH_DAYS,
                   can_pay=who in F.OWNERS)
