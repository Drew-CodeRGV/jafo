"""
Subscriber accounts, plans and Stripe billing (hub only).

Plans (levels):  free 0 · plus 1 ($5/mo: every incident, audio, maps) · pro 2 ($11/mo: Console + walls)
Free viewers get the Briefing limited to newsworthy stories (newsworthy.py), no audio,
no map. Push alerts stay free.

Everything is dark until JAFO_PAYWALL=1: with it off, level() is always "pro" and the
site behaves exactly as before. Owners/admins, the edge (jafo.local), node-token
holders and JAFO_COMP_EMAILS always get pro.

Sign-in (no passwords):
  Google  /account/auth/google  reuses the admin OAuth client and its registered
          redirect URI (/admin/auth/google/callback, which hands "user" logins back here)
  Email   /account/email (POST) mails a one-time link via Resend (JAFO_RESEND_API_KEY,
          JAFO_MAIL_FROM); /account/verify?t= signs in. Hidden when Resend isn't set.
Session: signed cookie jafo_user (email), 400 days.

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

import requests
from flask import Blueprint, abort, g, jsonify, make_response, redirect, render_template, request
from itsdangerous import BadSignature

import app as A
import fleet_admin as F

bp = Blueprint("billing", __name__)

PAYWALL = os.environ.get("JAFO_PAYWALL", "").strip().lower() in ("1", "true", "yes", "on")
PLANS = {"free": 0, "plus": 1, "pro": 2}
PLAN_NAMES = {0: "Free", 1: "Plus", 2: "Pro"}
PRICES = {"plus": os.environ.get("JAFO_STRIPE_PRICE_PLUS", "").strip(),
          "pro": os.environ.get("JAFO_STRIPE_PRICE_PRO", "").strip()}
STRIPE_KEY = os.environ.get("JAFO_STRIPE_SECRET_KEY", "").strip()
WEBHOOK_SECRET = os.environ.get("JAFO_STRIPE_WEBHOOK_SECRET", "").strip()
TRIAL_DAYS = int(os.environ.get("JAFO_TRIAL_DAYS", "7"))
RESEND_KEY = os.environ.get("JAFO_RESEND_API_KEY", "").strip()
MAIL_FROM = os.environ.get("JAFO_MAIL_FROM", "JAFO <hello@jafo.live>").strip()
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
        _schema_done = True
    return conn


def _stripe():
    import stripe
    if not STRIPE_KEY:
        abort(503, "billing is not configured")
    return stripe.StripeClient(STRIPE_KEY)


# ----------------------------------------------------------------------------- who + what plan

def current_email(req=None) -> str:
    raw = (req or request).cookies.get(COOKIE, "")
    if not raw:
        return ""
    try:
        return _signer.loads(raw, max_age=COOKIE_AGE, salt="jafo-user")
    except BadSignature:
        return ""


def current_user(req=None) -> dict | None:
    if "jafo_user_row" in g:
        return g.jafo_user_row
    email, row = current_email(req), None
    if email:
        conn = _db()
        try:
            r = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            row = dict(r) if r else None
        finally:
            conn.close()
    g.jafo_user_row = row
    return row


def _user_level(u: dict | None) -> int:
    if not u:
        return 0
    if u["email"] in COMP or u["email"] in F.OWNERS:
        return 2
    if u.get("status") in LIVE_STATUS and (u.get("period_end") or 0) + GRACE > time.time():
        return PLANS.get(u.get("plan") or "free", 0)
    return 0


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


def need(lvl: int):
    """For API views: 402 JSON when the viewer's plan is below `lvl`."""
    if level() < lvl:
        abort(make_response(jsonify(error="upgrade", need="plus" if lvl == 1 else "pro",
                                    pricing="/pricing"), 402))


def page_gate(lvl: int):
    """For page views: a redirect to /pricing when below `lvl`, else None."""
    if level() >= lvl:
        return None
    nxt = request.full_path.rstrip("?")
    return redirect("/pricing?" + urllib.parse.urlencode({"need": "plus" if lvl == 1 else "pro", "next": nxt}))


def me() -> dict:
    u = current_user()
    lv = level()
    return {"paywall": PAYWALL, "level": lv, "plan": PLAN_NAMES[lv].lower(),
            "signed_in": bool(u), "email": (u or {}).get("email", ""),
            "status": (u or {}).get("status"), "period_end": (u or {}).get("period_end"),
            "trial_available": bool(TRIAL_DAYS) and not (u or {}).get("trial_used"),
            "email_login": bool(RESEND_KEY), "google_login": bool(F.G_ID and F.G_SECRET)}


# ----------------------------------------------------------------------------- sign-in

def _next(default: str = "/account") -> str:
    n = (request.values.get("next") or "").strip()
    return n if re.fullmatch(r"/(?!/)[\w\-./?=&%#]*", n or "x") else default


def _upsert(conn, email: str, name: str | None = None) -> None:
    now = int(time.time())
    conn.execute("INSERT INTO users (email, name, created_at, last_login_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT(email) DO UPDATE SET last_login_at = excluded.last_login_at, "
                 "name = COALESCE(users.name, excluded.name)", (email, name, now, now))
    conn.commit()


def signed_in_response(email: str, name: str | None, dest: str):
    """Create/refresh the user and set the session cookie. Also used by the
    Google callback in fleet_admin for 'user' logins."""
    email = email.strip().lower()
    conn = _db()
    try:
        _upsert(conn, email, name)
    finally:
        conn.close()
    resp = make_response(redirect(dest or "/account"))
    resp.set_cookie(COOKIE, _signer.dumps(email, salt="jafo-user"), max_age=COOKIE_AGE,
                    httponly=True, secure=F._cookie_secure(), samesite="Lax")
    return resp


@bp.route("/account/login")
def login_page():
    if current_user():
        return redirect(_next())
    return render_template("account_login.html", view="account", next=_next(), me=me(),
                           error=request.args.get("error", ""), sent=request.args.get("sent", ""))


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
    resp.set_cookie("jafo_oauth", _signer.dumps({"s": state, "n": nonce, "next": _next(), "mode": "user"}),
                    max_age=600, httponly=True, secure=F._cookie_secure(), samesite="Lax")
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


@bp.route("/account/email", methods=["POST"])
def email_start():
    email = (request.values.get("email") or "").strip().lower()
    nxt = _next()
    if not RESEND_KEY:
        return redirect("/account/login?error=email-not-configured")
    if not F.EMAIL_RE.match(email):
        return redirect("/account/login?" + urllib.parse.urlencode({"error": "bad-email", "next": nxt}))
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    if _limited("ip:" + ip, 8) or _limited("em:" + email, 4):
        return redirect("/account/login?" + urllib.parse.urlencode({"error": "slow-down", "next": nxt}))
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
                          json={"from": MAIL_FROM, "to": [email], "subject": "Your JAFO sign-in link",
                                "text": f"Tap to sign in to JAFO:\n\n{link}\n\nThe link works once and expires in "
                                        "20 minutes. If you didn't ask for it, ignore this email.",
                                "html": render_template("email_login.html", link=link)})
        r.raise_for_status()
    except Exception as e:
        A.app.logger.warning("sign-in email failed: %s", e)
        return redirect("/account/login?" + urllib.parse.urlencode({"error": "email-failed", "next": nxt}))
    return redirect("/account/login?" + urllib.parse.urlencode({"sent": email, "next": nxt}))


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
    return signed_in_response(row["email"], None, row["next"] or "/account")


@bp.route("/account/logout")
def logout():
    resp = make_response(redirect("/pricing"))
    resp.delete_cookie(COOKIE, samesite="Lax")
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
    return render_template("account.html", view="account", welcome=request.args.get("welcome") == "1", **_ctx())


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
    cli = _stripe()
    conn = _db()
    try:
        # Already subscribed: switch the plan in place (prorated) instead of a second subscription.
        if u.get("sub_id") and u.get("status") in LIVE_STATUS:
            sub = cli.v1.subscriptions.retrieve(u["sub_id"])
            item = sub["items"]["data"][0]
            if item["price"]["id"] != PRICES[plan]:
                sub = cli.v1.subscriptions.update(u["sub_id"], params={
                    "items": [{"id": item["id"], "price": PRICES[plan]}], "proration_behavior": "create_prorations"})
                _sync(conn, sub)
            return jsonify(ok=True, url="/account?welcome=1")
        cust = _customer(cli, conn, u)
        params = {
            "mode": "subscription", "customer": cust, "client_reference_id": str(u["id"]),
            "line_items": [{"price": PRICES[plan], "quantity": 1}],
            "allow_promotion_codes": True,
            "success_url": f"{F.PUBLIC_URL}/account?welcome=1",
            "cancel_url": f"{F.PUBLIC_URL}/pricing",
            "subscription_data": {"metadata": {"jafo_user_id": str(u["id"])}},
        }
        if TRIAL_DAYS and not u.get("trial_used"):
            params["subscription_data"]["trial_period_days"] = TRIAL_DAYS
        s = cli.v1.checkout.sessions.create(params=params)
        return jsonify(ok=True, url=s.url)
    finally:
        conn.close()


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
    conn.execute("UPDATE users SET stripe_customer_id = ?, sub_id = ?, plan = ?, status = ?, period_end = ?, "
                 "trial_used = MAX(trial_used, ?) WHERE id = ?",
                 (cust, sub["id"], plan if status in LIVE_STATUS else "free", status, int(period_end), trial, row["id"]))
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
    finally:
        conn.close()
    A.app.logger.info("stripe event %s %s", ev.type, ev.id)
    return jsonify(received=True)
