"""WhatsApp message templates (Phase 10).

Outside the 24-hour window only templates approved by Meta may be sent. Each seller
submits these in WhatsApp Manager; the text below is what we submit and what the fake
mode shows. {{1}}, {{2}} ... are filled from `params` in order.
"""

from pymongo.database import Database

from channels import sessions
from channels.base import digits
from channels.whatsapp import WhatsAppClient
from store.chats import now

TEMPLATES = {
    "order_out_for_delivery": {
        "category": "UTILITY",
        "text": "Hi {{1}}, your {{2}} order {{3}} is out for delivery today with {{4}} "
        "(AWB {{5}}). Please keep your phone reachable. Reply here if you need help.",
    },
    "cod_confirmation": {
        "category": "UTILITY",
        "text": "Hi {{1}}, please confirm your Cash on Delivery order {{2}} from {{3}} for "
        "₹{{4}}. We ship it once you confirm.",
        "buttons": ["Confirm order", "Cancel order"],
    },
    "order_update": {
        "category": "UTILITY",
        "text": "Update from {{1}}: {{2}}",
    },
}


def render(name: str, params: list[str]) -> str:
    text = TEMPLATES[name]["text"]
    for i, p in enumerate(params, start=1):
        text = text.replace("{{" + str(i) + "}}", str(p))
    return text


def _seller_name(db: Database, seller_id: str) -> str:
    return (db.sellers.find_one({"seller_id": seller_id}, {"name": 1}) or {}).get("name", "")


def _customer(db: Database, seller_id: str, customer_id: str) -> dict:
    return db.customers.find_one({"seller_id": seller_id, "customer_id": customer_id}) or {}


def out_for_delivery(db: Database, seller_id: str) -> list[str]:
    """Tell every shopper whose order is out for delivery today. Returns the order IDs."""
    client, sent = WhatsAppClient(db, seller_id), []
    for order in db.orders.find({"seller_id": seller_id, "status": "out_for_delivery"}):
        c = _customer(db, seller_id, order["customer_id"])
        s = order.get("shipment") or {}
        params = [
            c.get("name", "there").split()[0],
            _seller_name(db, seller_id),
            order["order_id"],
            s.get("courier", "our courier"),
            s.get("awb", "-"),
        ]
        if client.template(
            f"ofd:{order['order_id']}:{now().date()}",
            digits(c.get("phone", "")),
            "order_out_for_delivery",
            params,
        ):
            sent.append(order["order_id"])
    return sent


def cod_confirmations(db: Database, seller_id: str) -> list[str]:
    """Ask COD shoppers to confirm orders that haven't shipped: fewer refused deliveries."""
    client, sent = WhatsAppClient(db, seller_id), []
    done = {d["order_id"] for d in db.cod_confirmations.find({"seller_id": seller_id})}
    for order in db.orders.find(
        {"seller_id": seller_id, "payment_mode": "cod", "status": "placed"}
    ):
        if order["order_id"] in done:
            continue
        c = _customer(db, seller_id, order["customer_id"])
        params = [
            c.get("name", "there").split()[0],
            order["order_id"],
            _seller_name(db, seller_id),
            f"{order['amount_inr']:,}",
        ]
        buttons = [f"cod_confirm:{order['order_id']}", f"cod_cancel:{order['order_id']}"]
        if client.template(
            f"cod:{order['order_id']}",
            digits(c.get("phone", "")),
            "cod_confirmation",
            params,
            buttons=buttons,
        ):
            db.cod_confirmations.update_one(
                {"seller_id": seller_id, "order_id": order["order_id"]},
                {"$setOnInsert": {"status": "asked", "asked_at": now()}},
                upsert=True,
            )
            sent.append(order["order_id"])
    return sent


def send_update(db: Database, seller_id: str, to: str, key: str, text: str) -> None:
    """A free-form message inside the 24-hour window, the order_update template outside."""
    client = WhatsAppClient(db, seller_id)
    if sessions.in_window(db, seller_id, to):
        client.text(key, to, text)
    else:
        client.template(key, to, "order_update", [_seller_name(db, seller_id), text])
