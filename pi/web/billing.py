"""
Subscriber accounts, plans and Stripe billing (hub only).

Plans (levels):  free 0 · plus 1 ($5/mo: every incident, audio, maps) · pro 2 ($11/mo: Console + walls)
Free viewers get the Briefing limited to newsworthy stories (newsworthy.py), no audio,
no map. Push alerts stay free.

Everything is dark until JAFO_PAYWALL=1: with it off, level() is always "pro" and the
site behaves exactly as before. Owners/admins, the edge (jafo.local), node-token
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
Session: signed cookie jafo_user (email), 400 days.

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
                         ("apple_status", "TEXT"), ("apple_expires", "INTEGER")):
            if col not in have:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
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
    lv, now = 0, time.time()
    if u.get("status") in LIVE_STATUS and (u.get("period_end") or 0) + GRACE > now:
        lv = PLANS.get(u.get("plan") or "free", 0)
    if u.get("apple_status") == "active" and (u.get("apple_expires") or 0) + GRACE > now:
        lv = max(lv, PLANS.get(u.get("apple_plan") or "free", 0))
    return lv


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
            "password_login": True, "password_reset": bool(RESEND_KEY),
            "google_login": bool(F.G_ID and F.G_SECRET), "login_required": LOGIN_REQUIRED,
            "has_password": bool((u or {}).get("password_hash")),
            "billed_by": ("apple" if _apple_live(u) else "stripe" if (u or {}).get("sub_id") and
                          (u or {}).get("status") in LIVE_STATUS else None),
            "apple_account_token": (u or {}).get("apple_token") or ""}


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


def signed_in_response(email: str, name: str | None, dest: str, verified: bool = False):
    """Create/refresh the user and set the session cookie. Also used by the
    Google callback in fleet_admin for 'user' logins (verified=True)."""
    email = email.strip().lower()
    conn = _db()
    try:
        _upsert(conn, email, name)
        if verified:
            # Proof of the address: drop a password nobody ever verified, then mark verified.
            conn.execute("UPDATE users SET password_hash = CASE WHEN COALESCE(email_verified, 0) = 0 "
                         "THEN NULL ELSE password_hash END, email_verified = 1 WHERE email = ?", (email,))
        conn.execute("UPDATE users SET apple_token = ? WHERE email = ? AND apple_token IS NULL",
                     (str(uuid.uuid4()), email))
        conn.commit()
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
                           error=request.args.get("error", ""), sent=request.args.get("sent", ""),
                           mode=request.args.get("mode", "login"), email=request.args.get("email", ""))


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
        conn.execute("INSERT INTO users (email, created_at, last_login_at, password_hash, email_verified, apple_token) "
                     "VALUES (?, ?, ?, ?, 0, ?)", (email, now, now, generate_password_hash(pw), str(uuid.uuid4())))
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
            # Reaching here through an emailed link or Google proves the address.
            conn.execute("UPDATE users SET password_hash = ?, email_verified = 1 WHERE id = ?",
                         (generate_password_hash(pw), u["id"]))
            conn.commit()
        finally:
            conn.close()
        return redirect("/account?pw=1")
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
    return render_template("account.html", view="account", welcome=request.args.get("welcome") == "1",
                           pw_saved=request.args.get("pw") == "1", **_ctx())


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
    if not (PAYWALL and LOGIN_REQUIRED):
        return None
    p = request.path
    if not (p.startswith("/live/") or p.startswith("/api/live/")) or p.startswith(_OPEN):
        return None
    if current_user() or level() >= 2:
        return None
    if p.startswith("/api/"):
        return jsonify(error="signin", login="/account/login"), 401
    return redirect("/account/login?" + urllib.parse.urlencode({"next": request.full_path.rstrip("?")}))
