#!/usr/bin/env python3
"""
One-time Stripe setup for the jafo.live paywall (pi/web/billing.py).

    /var/jafo/venv-web/bin/python scripts/stripe_setup.py sk_test_...    # or sk_live_..., or rk_ with write access

Idempotent. Creates (or finds, by lookup_key / URL):
  * products + monthly prices: JAFO Plus $6 (jafo_plus_monthly), JAFO Pro $12 (jafo_pro_monthly)
  * the webhook endpoint  <JAFO_PUBLIC_URL>/api/billing/webhook  (subscription + checkout events)
  * the Customer Portal configuration (cancel at period end, update card, invoices, switch Plus <-> Pro)
Then prints the .env lines to add to the hub's .env. The webhook signing secret is only
shown when the endpoint is first created; re-run with --new-webhook to roll it.
"""
from __future__ import annotations

import os
import sys

import stripe

PUBLIC = os.environ.get("JAFO_PUBLIC_URL", "https://jafo.live").rstrip("/")
HOOK_URL = f"{PUBLIC}/api/billing/webhook"
EVENTS = ["checkout.session.completed", "customer.subscription.created",
          "customer.subscription.updated", "customer.subscription.deleted",
          "invoice.paid", "charge.refunded"]   # station owners' revenue share (billing._credit_invoice)
PLANS = [("plus", "JAFO Plus", 600, "Every incident, the radio audio and the live map."),
         ("pro", "JAFO Pro", 1200, "Everything in Plus, the Console, the wall displays and sharing stories.")]


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    key = (args[0] if args else os.environ.get("JAFO_STRIPE_SECRET_KEY", "")).strip()
    if not key.startswith(("sk_", "rk_")):
        sys.exit("usage: stripe_setup.py sk_test_... [--new-webhook]")
    cli = stripe.StripeClient(key)
    mode = "LIVE" if "_live_" in key else "test"
    print(f"Stripe {mode} mode\n")

    prices = {}
    for slug, name, cents, desc in PLANS:
        lk = f"jafo_{slug}_monthly"
        found = cli.v1.prices.list(params={"lookup_keys": [lk], "active": True, "limit": 1}).data
        if found and found[0].unit_amount == cents:
            prices[slug] = found[0].id
            print(f"  {name}: price {found[0].id} (exists)")
            continue
        if found:   # the price changed: new price on the same product takes over the lookup key;
            #         existing subscribers stay on the old price until moved in the Dashboard
            prod_id = found[0].product if isinstance(found[0].product, str) else found[0].product.id
            cli.v1.products.update(prod_id, params={"description": desc})
            print(f"  {name}: price was ${found[0].unit_amount / 100:.2f}, making ${cents / 100:.2f}")
        else:
            prod_id = cli.v1.products.create(params={"name": name, "description": desc,
                                                     "metadata": {"jafo_plan": slug}}).id
        p = cli.v1.prices.create(params={"product": prod_id, "currency": "usd", "unit_amount": cents,
                                         "recurring": {"interval": "month"}, "lookup_key": lk,
                                         "transfer_lookup_key": True, "metadata": {"jafo_plan": slug}})
        if found:
            cli.v1.prices.update(found[0].id, params={"active": False})
        prices[slug] = p.id
        print(f"  {name}: created price {p.id} (${cents / 100:.2f}/mo)")

    secret = ""
    hooks = [h for h in cli.v1.webhook_endpoints.list(params={"limit": 100}).data if h.url == HOOK_URL]
    if hooks and "--new-webhook" in sys.argv:
        for h in hooks:
            cli.v1.webhook_endpoints.delete(h.id)
        hooks = []
    if hooks:
        cli.v1.webhook_endpoints.update(hooks[0].id, params={"enabled_events": EVENTS})
        print(f"  webhook {hooks[0].id} -> {HOOK_URL} (exists; secret unchanged)")
    else:
        h = cli.v1.webhook_endpoints.create(params={"url": HOOK_URL, "enabled_events": EVENTS,
                                                    "description": "jafo.live paywall (billing.py)"})
        secret = h.secret
        print(f"  webhook {h.id} -> {HOOK_URL} (created)")

    prod_ids = {cli.v1.prices.retrieve(pid).product: pid for pid in prices.values()}
    portal = {
        "business_profile": {"headline": "Manage your JAFO Live subscription"},
        "features": {
            "customer_update": {"enabled": True, "allowed_updates": ["email"]},
            "invoice_history": {"enabled": True},
            "payment_method_update": {"enabled": True},
            "subscription_cancel": {"enabled": True, "mode": "at_period_end"},
            "subscription_update": {"enabled": True, "default_allowed_updates": ["price"],
                                    "proration_behavior": "create_prorations",
                                    "products": [{"product": prod, "prices": [pid]} for prod, pid in prod_ids.items()]},
        },
        "default_return_url": f"{PUBLIC}/account",
    }
    confs = [c for c in cli.v1.billing_portal.configurations.list(params={"limit": 20}).data if c.is_default]
    if confs:
        cli.v1.billing_portal.configurations.update(confs[0].id, params=portal)
        print(f"  customer portal {confs[0].id} updated")
    else:
        c = cli.v1.billing_portal.configurations.create(params=portal)
        print(f"  customer portal {c.id} created")

    print("\nAdd to the hub's /home/ubuntu/jafo/.env, then: sudo systemctl restart jafo-web\n")
    print(f"JAFO_STRIPE_SECRET_KEY={key}")
    if secret:
        print(f"JAFO_STRIPE_WEBHOOK_SECRET={secret}")
    else:
        print("# JAFO_STRIPE_WEBHOOK_SECRET=<unchanged; re-run with --new-webhook if you lost it>")
    print(f"JAFO_STRIPE_PRICE_PLUS={prices['plus']}")
    print(f"JAFO_STRIPE_PRICE_PRO={prices['pro']}")
    print("# JAFO_PAYWALL=1   <- turn the paywall on once a test checkout works")


if __name__ == "__main__":
    main()
