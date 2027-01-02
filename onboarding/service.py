"""Sign-up, seller keys and the go-live checklist.

A seller key (`sk_seller_…`) is how the seller portal knows who is calling. Only its
SHA-256 hash is stored, so a database leak doesn't leak keys; the key is shown once.
Every portal request turns the key into a TenantDB (store/tenant.py): from then on the code
can't reach another seller's documents.

Onboarding state lives on the seller record:
    status: "sandbox" until go-live, then "live" (the web widget refuses sandbox sellers)
    onboarding: {started_at, steps: {signup, policies, store, whatsapp, settings, tests, live}}
"""

import hashlib
import re
import secrets
from datetime import UTC, datetime

from pymongo import ASCENDING
from pymongo.database import Database

from store.tenant import TenantDB

STEPS = ["signup", "policies", "store", "whatsapp", "settings", "tests", "live"]
REQUIRED_FOR_LIVE = ["policies", "store", "settings", "tests"]  # WhatsApp is optional
PASS_TO_GO_LIVE = 0.8  # share of generated test questions that must pass
LANGS = {"en", "hi", "ta", "te", "bn", "mr", "gu", "kn", "ml"}


class OnboardingError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def now() -> datetime:
    return datetime.now(UTC)


def ensure_schema(db: Database) -> None:
    db.seller_keys.create_index("key_hash", unique=True)
    db.seller_keys.create_index([("seller_id", ASCENDING)])


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]
    return s or "seller"


def issue_key(db: Database, seller_id: str, label: str = "portal") -> str:
    key = "sk_seller_" + secrets.token_urlsafe(24)
    db.seller_keys.insert_one(
        {
            "seller_id": seller_id,
            "key_hash": _hash(key),
            "prefix": key[:14],
            "label": label,
            "created_at": now(),
            "revoked": False,
        }
    )
    return key


def tenant_for_key(db: Database, key: str) -> TenantDB | None:
    if not key or not key.startswith("sk_seller_"):
        return None
    doc = db.seller_keys.find_one({"key_hash": _hash(key), "revoked": False})
    if not doc:
        return None
    return TenantDB(db, doc["seller_id"])


def signup(db: Database, name: str, tone: str, languages: list[str]) -> dict:
    """Create the seller (in sandbox) and its first key. Returns {seller_id, key}."""
    ensure_schema(db)
    name = name.strip()
    if not 2 <= len(name) <= 60:
        raise OnboardingError("Store name must be 2 to 60 characters")
    languages = [x for x in languages if x in LANGS] or ["en"]
    base, n = slug(name), 1
    seller_id = base
    while db.sellers.find_one({"seller_id": seller_id}, {"_id": 1}):
        n += 1
        seller_id = f"{base}-{n}"
    t = now()
    db.sellers.insert_one(
        {
            "seller_id": seller_id,
            "name": name,
            "support_tone": (tone or "warm, polite, concise").strip()[:80],
            "languages": languages,
            "status": "sandbox",
            "store": None,  # connected in the store step
            "limits": {},
            "onboarding": {"started_at": t, "steps": {"signup": t}},
        }
    )
    return {"seller_id": seller_id, "key": issue_key(db, seller_id)}


def mark(tenant: TenantDB, step: str) -> None:
    tenant.update_seller({f"onboarding.steps.{step}": now()})


def checklist(tenant: TenantDB) -> dict:
    seller = tenant.seller()
    steps = (seller.get("onboarding") or {}).get("steps", {})
    last_run = tenant.onboarding_tests.find_one({"kind": "run"}, sort=[("created_at", -1)])
    items = [
        {
            "step": "policies",
            "done": tenant.policy_docs.count_documents({}) > 0,
            "label": "Upload at least one policy (returns, shipping, COD)",
        },
        {
            "step": "store",
            "done": bool(seller.get("store")),
            "label": "Connect your store (or use the demo store)",
        },
        {
            "step": "whatsapp",
            "done": bool(seller.get("whatsapp")),
            "optional": True,
            "label": "Connect WhatsApp (optional: the web widget works without it)",
        },
        {
            "step": "settings",
            "done": "settings" in steps,
            "label": "Check tone, languages, business hours and approval rules",
        },
        {
            "step": "tests",
            "done": bool(last_run) and last_run["pass_rate"] >= PASS_TO_GO_LIVE,
            "label": f"Auto-generated test questions pass ({int(PASS_TO_GO_LIVE * 100)}%+)",
        },
    ]
    started = (seller.get("onboarding") or {}).get("started_at")
    live_at = steps.get("live")
    return {
        "seller_id": tenant.seller_id,
        "status": seller.get("status", "live"),
        "items": items,
        "ready": all(i["done"] for i in items if not i.get("optional")),
        "last_test_run": last_run and {k: last_run[k] for k in ("pass_rate", "passed", "total")},
        "minutes_to_live": round((_aware(live_at) - _aware(started)).total_seconds() / 60, 1)
        if started and live_at
        else None,
    }


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def go_live(tenant: TenantDB) -> dict:
    c = checklist(tenant)
    if not c["ready"]:
        missing = [i["label"] for i in c["items"] if not i["done"] and not i.get("optional")]
        raise OnboardingError("Not ready to go live: " + "; ".join(missing), status=409)
    tenant.update_seller({"status": "live"})
    mark(tenant, "live")
    return checklist(tenant)


def connect_store(
    tenant: TenantDB,
    platform: str,
    shop_domain: str = "",
    token: str = "",
    base_url: str | None = None,
) -> dict:
    """'demo': a copy of the demo store for this seller (to try the bot before connecting
    the real one). 'shopify': domain + Admin API token, stored encrypted."""
    from store import secrets as seller_secrets

    if platform == "demo":
        from store.seed import seed

        seed(tenant.raw, validators=False, documents=_demo_docs(tenant))
        cfg = {"platform": "fake", "demo": True}
    elif platform == "shopify":
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.myshopify\.com", shop_domain or ""):
            raise OnboardingError("Shop domain must look like your-store.myshopify.com")
        if len(token) < 20:
            raise OnboardingError("That doesn't look like a Shopify Admin API token")
        cfg = {
            "platform": "shopify",
            "shop_domain": shop_domain,
            "token_enc": seller_secrets.encrypt(token),
            "token_hint": seller_secrets.hint(token),
        }
        if base_url:
            cfg["base_url"] = base_url  # tests: a fake Shopify
    else:
        raise OnboardingError("platform must be demo or shopify")
    tenant.update_seller({"store": cfg})
    mark(tenant, "store")
    return {k: v for k, v in cfg.items() if k != "token_enc"}


def _demo_docs(tenant: TenantDB) -> dict:
    """The demo store under this seller, keeping the seller's own record (name, settings)."""
    from store.seed import build_tenant

    docs = build_tenant(
        tenant.seller_id, tenant.seller()["name"], awb_prefix=tenant.seller_id[:3].upper()
    )
    docs["sellers"] = [tenant.seller()]
    return docs


def connect_whatsapp(
    tenant: TenantDB, phone_number_id: str, display_phone: str, approvers: list[str]
) -> dict:
    from channels.base import digits

    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", phone_number_id or ""):
        raise OnboardingError("phone_number_id looks wrong (copy it from WhatsApp Manager)")
    taken = tenant.raw.sellers.find_one(
        {"whatsapp.phone_number_id": phone_number_id, "seller_id": {"$ne": tenant.seller_id}}
    )
    if taken:
        raise OnboardingError("That WhatsApp number is connected to another store", status=409)
    approvers = [digits(a) for a in approvers if len(digits(a)) >= 10][:5]
    if not approvers:
        raise OnboardingError("Add at least one approver number (who approves returns)")
    cfg = {
        "phone_number_id": phone_number_id,
        "display_phone": display_phone[:20],
        "approvers": approvers,
    }
    tenant.update_seller({"whatsapp": cfg})
    mark(tenant, "whatsapp")
    return cfg


def save_settings(tenant: TenantDB, body: dict) -> dict:
    from agent import returns

    changes: dict = {}
    if "tone" in body:
        changes["support_tone"] = str(body["tone"]).strip()[:80] or "warm, polite, concise"
    if "languages" in body:
        changes["languages"] = [x for x in body["languages"] if x in LANGS] or ["en"]
    if "business_hours" in body:
        bh = body["business_hours"] or {}
        if not re.fullmatch(r"\d\d:\d\d", bh.get("open", "")) or not re.fullmatch(
            r"\d\d:\d\d", bh.get("close", "")
        ):
            raise OnboardingError("business_hours needs open and close like 10:00 and 19:00")
        changes["business_hours"] = {"open": bh["open"], "close": bh["close"], "tz": "Asia/Kolkata"}
    if "escalation_email" in body:
        email = str(body["escalation_email"]).strip()
        if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise OnboardingError("escalation_email is not an email address")
        changes["escalation_email"] = email or None
    if "approval_rules" in body:
        try:
            changes["approval_rules"] = returns.validate_rules(body["approval_rules"])
        except ValueError as e:
            raise OnboardingError(str(e)) from e
    if "monthly_cap_inr" in body:
        cap = float(body["monthly_cap_inr"])
        if not 100 <= cap <= 1_000_000:
            raise OnboardingError("monthly_cap_inr must be between 100 and 10,00,000")
        changes["limits.monthly_inr"] = cap
    if changes:
        tenant.update_seller(changes)
    mark(tenant, "settings")
    seller = tenant.seller()
    return {
        k: seller.get(k)
        for k in (
            "name",
            "support_tone",
            "languages",
            "business_hours",
            "escalation_email",
            "approval_rules",
            "limits",
        )
    }
