"""Return and cancellation RULES, as code.

The policy document (RAG, Phase 3) is for EXPLAINING rules to shoppers. Deciding
whether a return is allowed must not depend on the model reading prose correctly, so
the same rules live here as the seller's configuration, and every decision is
deterministic and testable:

    seller.return_rules    window_days, damaged_report_days, photos_needed_for_damage,
                           non_returnable_categories, sale_items_exchange_only
    seller.approval_rules  which actions may run WITHOUT a seller click

Days are counted from the delivery DATE: "within 7 days" means delivered_on + 7 is the
last day (day 7 is allowed, day 8 is not).
"""

from datetime import date, timedelta

from connectors.common import fmt_date, store_today

DEFAULT_RETURN_RULES = {
    "window_days": 7,
    "damaged_report_days": 2,  # "within 48 hours of delivery"
    "photos_needed_for_damage": 3,  # two of the item + one of the shipping label
    "non_returnable_categories": ["innerwear"],
    "sale_items_exchange_only": True,
    "confirm_categories": {"jewellery": "the seal is unbroken and the tag is attached"},
}

# Cancelling an unpaid COD order costs nothing, so no one needs to approve it. A small
# return is cheaper to accept than to review. Everything else waits for the seller.
DEFAULT_APPROVAL_RULES = [
    {"name": "small_return", "action": "return", "max_amount_inr": 500},
    {
        "name": "unpaid_cod_cancel",
        "action": "cancel",
        "statuses": ["placed"],
        "payment_modes": ["cod"],
    },
]

DAMAGE_REASONS = {"damaged", "defective", "wrong_item"}
REASON_TYPES = [
    "size_or_fit",
    "changed_mind",
    "quality",
    "damaged",
    "defective",
    "wrong_item",
    "other",
]


def seller_rules(db, seller_id: str) -> tuple[dict, list[dict]]:
    seller = db.sellers.find_one({"seller_id": seller_id}) or {}
    return (
        DEFAULT_RETURN_RULES | (seller.get("return_rules") or {}),
        seller.get("approval_rules", DEFAULT_APPROVAL_RULES),
    )


def check_return(
    facts: dict,
    reason_type: str | None,
    resolution: str | None,
    photos: int,
    rules: dict,
    today: date | None = None,
) -> dict:
    """Is this return allowed? Returns {eligible, reasons, ...} with plain-words reasons.

    reason_type and resolution may be None (not asked yet). The checks that don't depend
    on them still run, so "already returned" or "window closed" is said at once; if those
    pass, eligible is None and `needs` lists the missing details.
    """
    today = today or store_today()
    out = {"order_id": facts["order_id"], "eligible": False, "reasons": [], "needs": []}
    if facts.get("existing_return"):
        r = facts["existing_return"]
        out["reasons"].append(
            f"This order already has a return request ({r['return_id']}, status {r['status']})."
        )
        return out
    if facts["status"] != "delivered" or not facts.get("delivered_on"):
        out["reasons"].append(
            f"The order is not delivered yet (status: {facts['status']}). Returns open after "
            "delivery."
        )
        return out

    delivered = date.fromisoformat(facts["delivered_on"])
    days = (today - delivered).days
    out["delivered_on"] = fmt_date_d(delivered)
    out["days_since_delivery"] = days
    damage = reason_type in DAMAGE_REASONS

    if reason_type is None or resolution is None:
        # The damage window is shorter than the normal one, so once the normal window is
        # closed no return of any kind is possible.
        last = delivered + timedelta(days=rules["window_days"])
        out["window_ends"] = fmt_date_d(last)
        if today > last:
            out["reasons"].append(
                f"The {rules['window_days']}-day return window ended on {fmt_date_d(last)}."
            )
            return out
        out["eligible"] = None
        out["needs"] = [
            k for k, v in (("reason_type", reason_type), ("resolution", resolution)) if v is None
        ]
        damage_by = fmt_date_d(delivered + timedelta(days=rules["damaged_report_days"]))
        notes = [
            f"Damaged, defective or wrong items must be reported by {damage_by}, with 3 photos."
        ]
        if facts.get("category") in rules["non_returnable_categories"]:
            out["eligible_only_if"] = (
                f"it arrived damaged, defective or wrong ({facts['category']}: hygiene rule); "
                "a fit or preference return is not possible"
            )
            notes.append(
                f"{facts['category'].title()} can be returned only if it arrived "
                "damaged, defective or wrong (hygiene)."
            )
        if facts.get("on_sale") and rules["sale_items_exchange_only"]:
            notes.append("Sale item: exchange for size only, no refund (unless damaged).")
        out["rules_that_apply"] = notes
        return out

    if damage:
        last = delivered + timedelta(days=rules["damaged_report_days"])
        out["report_by"] = fmt_date_d(last)
        if today > last:
            out["reasons"].append(
                f"Damaged, defective or wrong items must be reported within 48 hours of "
                f"delivery (by {fmt_date_d(last)})."
            )
            return out
        if photos < rules["photos_needed_for_damage"]:
            out["needs"].append(
                f"{rules['photos_needed_for_damage']} photos: two clear photos of the item and "
                "one of the shipping label"
            )
            return out
        out["eligible"] = True  # damage overrides sale / innerwear exclusions (policy)
    else:
        last = delivered + timedelta(days=rules["window_days"])
        out["window_ends"] = fmt_date_d(last)
        if today > last:
            out["reasons"].append(
                f"The {rules['window_days']}-day return window ended on {fmt_date_d(last)}."
            )
            return out
        if facts.get("category") in rules["non_returnable_categories"]:
            out["reasons"].append(
                f"{facts['category'].title()} can't be returned for hygiene reasons (unless it "
                "arrived damaged, defective or wrong)."
            )
            return out
        if facts.get("on_sale") and rules["sale_items_exchange_only"] and resolution != "exchange":
            out["reasons"].append(
                "Sale items can't be returned for a refund; they can be exchanged for a "
                "different size, once."
            )
            out["alternative"] = "exchange for size"
            return out
        out["eligible"] = True

    confirm = rules.get("confirm_categories", {}).get(facts.get("category") or "")
    if confirm:
        out["confirm_with_shopper"] = confirm
    out["refund_to"] = (
        "original payment method" if facts["payment_mode"] == "prepaid" else "bank account or UPI"
    )
    return out


def fmt_date_d(d: date) -> str:
    from datetime import datetime

    return fmt_date(datetime(d.year, d.month, d.day))


def matching_rule(action_type: str, facts: dict, approval_rules: list[dict]) -> str | None:
    """The name of the auto-approve rule this action satisfies, or None (seller decides)."""
    for rule in approval_rules:
        if rule.get("action") != action_type:
            continue
        if "max_amount_inr" in rule and facts.get("amount_inr", 10**9) > rule["max_amount_inr"]:
            continue
        if "statuses" in rule and facts.get("status") not in rule["statuses"]:
            continue
        if "payment_modes" in rule and facts.get("payment_mode") not in rule["payment_modes"]:
            continue
        if action_type == "return" and facts.get("category") is None:
            continue  # unknown category (e.g. some platforms): a person should look
        return rule.get("name", "rule")
    return None


def validate_rules(rules) -> list[dict]:
    """The seller's auto-approve rules: a list of {action: return|cancel, ...}. [] = the
    seller approves everything. Raises ValueError for anything else."""
    if not isinstance(rules, list) or any(
        not isinstance(r, dict) or r.get("action") not in ("return", "cancel") for r in rules
    ):
        raise ValueError("approval_rules: a list of {action: return|cancel, ...}")
    return rules
