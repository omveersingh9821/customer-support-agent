"""Phase 10: channels (web widget and WhatsApp), offline.

Exit criteria tested here:
  2. A duplicate webhook never produces a duplicate reply.
  3. A seller approves a return from WhatsApp.
(1, the same eval scenarios through both channels, is `EVAL_CHANNEL=... python -m evals.suite`.)
"""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from agent import chat, workflow
from app.channels_api import SimMessage, build_payload
from app.main import app
from channels import base, notify, sessions, templates, web, whatsapp, worker
from tests.test_loop import ScriptedClaude, text, tool_use
from tests.test_workflow import RETURN_ARGS

SELLER = "desi-threads"
PRIYA = "919800110137"  # Priya's number as WhatsApp sends it (digits, country code)
APPROVER = "919800000099"


@pytest.fixture(autouse=True)
def fake_whatsapp(monkeypatch):
    monkeypatch.delenv("WHATSAPP_TOKEN", raising=False)
    monkeypatch.delenv("WHATSAPP_APP_SECRET", raising=False)


def deliver(db, phone, text_=None, times=1, **kw):
    raw = json.dumps(build_payload(db, SimMessage(phone=phone, text=text_, **kw))).encode()
    return [whatsapp.handle_webhook(db, raw, whatsapp.sign(raw)) for _ in range(times)]


def sent_to(db, phone):
    return [whatsapp.shown_text(r) for r in whatsapp.outbox(db, phone)]


# ---------------------------------------------------------------- formats


def test_whatsapp_markup_and_splitting():
    md = "## Your order\n**ORD-1012** is out for delivery.\n- Courier: Ekart\n[Track](https://x.in/t)"
    assert base.to_whatsapp_markup(md) == (
        "*Your order*\n*ORD-1012* is out for delivery.\n• Courier: Ekart\nTrack: https://x.in/t"
    )
    long = ("word " * 300 + "\n\n") * 5
    parts = base.split_message(long, limit=2000)
    assert all(len(p) <= 2000 for p in parts) and len(parts) >= 3
    assert " ".join(" ".join(parts).split()) == " ".join(long.split())


def test_signature_is_checked_on_the_raw_body(mongo_db):
    raw = json.dumps(build_payload(mongo_db, SimMessage(phone=PRIYA, text="hi"))).encode()
    assert whatsapp.handle_webhook(mongo_db, raw, whatsapp.sign(raw))["ok"]
    assert not whatsapp.handle_webhook(mongo_db, raw, "sha256=" + "0" * 64)["ok"]
    assert not whatsapp.handle_webhook(mongo_db, raw + b" ", whatsapp.sign(raw))["ok"]
    assert not whatsapp.handle_webhook(mongo_db, raw, None)["ok"]


def test_parse_every_message_kind_and_skip_statuses(mongo_db):
    base_value = {"metadata": {"phone_number_id": "PNID-DESI-THREADS"}}
    msgs = [
        {"from": PRIYA, "id": "w1", "type": "text", "text": {"body": "hello"}},
        {
            "from": PRIYA,
            "id": "w2",
            "type": "image",
            "image": {"id": "m1", "mime_type": "image/jpeg", "caption": "torn"},
        },
        {
            "from": PRIYA,
            "id": "w3",
            "type": "audio",
            "audio": {"id": "m2", "mime_type": "audio/ogg; codecs=opus", "voice": True},
        },
        {
            "from": PRIYA,
            "id": "w4",
            "type": "interactive",
            "interactive": {"type": "button_reply", "button_reply": {"id": "b1", "title": "Yes"}},
        },
        {
            "from": PRIYA,
            "id": "w5",
            "type": "button",
            "button": {"payload": "cod_confirm:X", "text": "Confirm order"},
        },
    ]
    payload = {
        "entry": [
            {"changes": [{"value": base_value | {"messages": msgs}}]},
            {"changes": [{"value": base_value | {"statuses": [{"id": "w1", "status": "read"}]}}]},
        ]
    }
    got = whatsapp.parse(mongo_db, payload)
    assert [(m.kind, m.text, m.media_id, m.button_id) for m in got] == [
        ("text", "hello", None, None),
        ("image", "torn", "m1", None),
        ("audio", "", "m2", None),
        ("button", "Yes", None, "b1"),
        ("button", "Confirm order", None, "cod_confirm:X"),
    ]
    assert all(m.seller_id == SELLER for m in got)
    unknown = {
        "entry": [
            {"changes": [{"value": {"metadata": {"phone_number_id": "nope"}, "messages": msgs}}]}
        ]
    }
    assert whatsapp.parse(mongo_db, unknown) == []


def test_webhook_verification_endpoint():
    client = TestClient(app)
    ok = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.challenge": "42",
            "hub.verify_token": whatsapp.verify_token(),
        },
    )
    assert ok.status_code == 200 and ok.text == "42"
    bad = client.get(
        "/webhooks/whatsapp",
        params={"hub.mode": "subscribe", "hub.challenge": "42", "hub.verify_token": "wrong"},
    )
    assert bad.status_code == 403


# ---------------------------------------------------------------- exit criterion 2


def test_a_duplicate_webhook_never_produces_a_duplicate_reply(mongo_db, monkeypatch):
    fake = ScriptedClaude([([text("Hello! How can I help?")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    results = deliver(mongo_db, PRIYA, "hi", times=3)  # Meta retries the same webhook
    assert [r["queued"] for r in results] == [1, 0, 0]
    assert [r["duplicates"] for r in results] == [0, 1, 1]
    worker.process_pending(mongo_db)
    worker.process_pending(mongo_db)  # a second worker pass finds nothing to do
    assert sent_to(mongo_db, PRIYA) == ["Hello! How can I help?"]
    assert len(fake.calls) == 1  # the model ran once


def test_a_crashed_job_is_retried_without_sending_twice(mongo_db, monkeypatch):
    fake = ScriptedClaude([([text("Part one.\n\n" + "x " * 2500)], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    deliver(mongo_db, PRIYA, "hi")
    item = worker.claim(mongo_db)
    worker.process(mongo_db, item)  # sent, then "crashed" before marking done
    n = len(sent_to(mongo_db, PRIYA))
    mongo_db.wa_inbound.update_one(
        {"_id": item["_id"]}, {"$set": {"lease_until": item["lease_until"] - timedelta(hours=1)}}
    )
    worker.process_pending(mongo_db)  # the lease ran out: it runs again
    assert len(sent_to(mongo_db, PRIYA)) == n >= 2  # long reply split; nothing sent twice


def test_a_burst_of_messages_is_answered_once_in_order(mongo_db, monkeypatch):
    fake = ScriptedClaude([([text("Sure, checking.")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    for t in ("hi", "my order is late", "ORD-1012"):
        deliver(mongo_db, PRIYA, t)
    worker.process_pending(mongo_db)
    assert len(fake.calls) == 1
    assert fake.calls[0]["messages"][-1]["content"].endswith("hi\nmy order is late\nORD-1012")
    assert sent_to(mongo_db, PRIYA) == ["Sure, checking."]


# ---------------------------------------------------------------- exit criterion 3

SHOPPER = "919800410548"  # the customer who owns ORD-1026 (delivered, returnable)


def test_a_seller_approves_a_return_from_whatsapp(mongo_db, monkeypatch):
    fake = ScriptedClaude(
        [
            (
                [tool_use("t1", "verify_customer", phone="98004 10548", order_id="ORD-1026")],
                "tool_use",
            ),
            ([tool_use("t2", "request_return", order_id="ORD-1026", **RETURN_ARGS)], "tool_use"),
            ([text("I've sent your return request to the store for approval.")], "end_turn"),
        ]
    )
    monkeypatch.setattr(chat, "open_stream", fake)
    deliver(mongo_db, SHOPPER, "I want to return ORD-1026, it's too big. Phone 98004 10548")
    worker.process_pending(mongo_db)
    action = mongo_db.pending_actions.find_one({"order_id": "ORD-1026"})
    assert action["status"] == "pending_approval"

    # The seller's phone got the request with buttons
    card = whatsapp.outbox(mongo_db, APPROVER)[-1]
    buttons = card["body"]["interactive"]["action"]["buttons"]
    assert [b["reply"]["title"] for b in buttons] == ["Approve", "Reject"]
    assert action["action_id"] in card["body"]["interactive"]["body"]["text"]

    # The seller taps Approve
    deliver(mongo_db, APPROVER, button_id=buttons[0]["reply"]["id"], button_title="Approve")
    worker.process_pending(mongo_db)
    done = workflow.get_action(mongo_db, action["action_id"])
    assert done["status"] == "executed" and done["decided_by"].startswith("seller:whatsapp:")
    assert "executed" in sent_to(mongo_db, APPROVER)[-1]
    # ... and the shopper hears at once, in plain words
    assert sent_to(mongo_db, SHOPPER)[-1].startswith("Good news: your return for ORD-1026")
    assert "Store update for request" not in sent_to(mongo_db, SHOPPER)[-1]


def test_only_approver_numbers_can_decide(mongo_db, monkeypatch):
    fake = ScriptedClaude([([text("I can't do that, sorry.")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    mongo_db.pending_actions.insert_one(
        {
            "action_id": "ACT-X",
            "seller_id": SELLER,
            "status": "pending_approval",
            "order_id": "ORD-1026",
            "type": "return",
        }
    )
    deliver(mongo_db, PRIYA, button_id="approve:ACT-X", button_title="Approve")
    worker.process_pending(mongo_db)
    assert mongo_db.pending_actions.find_one({"action_id": "ACT-X"})["status"] == "pending_approval"


# ---------------------------------------------------------------- window, templates, voice


def test_outside_24_hours_only_templates_are_sent(mongo_db):
    sessions.touch(mongo_db, SELLER, "whatsapp", PRIYA)
    templates.send_update(mongo_db, SELLER, PRIYA, "k1", "Your refund is on its way.")
    mongo_db.channel_sessions.update_one(
        {"user_key": PRIYA}, {"$set": {"last_inbound_at": sessions.now() - timedelta(hours=25)}}
    )
    templates.send_update(mongo_db, SELLER, PRIYA, "k2", "Your refund is on its way.")
    kinds = [r["body"]["type"] for r in whatsapp.outbox(mongo_db, PRIYA)]
    assert kinds == ["text", "template"]
    assert sent_to(mongo_db, PRIYA)[-1] == "Update from Desi Threads: Your refund is on its way."


def test_proactive_templates(mongo_db):
    whatsapp.ensure_schema(mongo_db)
    ofd = templates.out_for_delivery(mongo_db, SELLER)
    assert len(ofd) == 6 and templates.out_for_delivery(mongo_db, SELLER) == []  # once a day
    cod = templates.cod_confirmations(mongo_db, SELLER)
    assert len(cod) == 3
    rec = mongo_db.wa_outbox.find_one({"key": f"cod:{cod[0]}"})
    comps = rec["body"]["template"]["components"]
    assert [c["parameters"][0]["payload"] for c in comps if c["type"] == "button"] == [
        f"cod_confirm:{cod[0]}",
        f"cod_cancel:{cod[0]}",
    ]
    # the shopper taps Confirm
    deliver(mongo_db, rec["to"], button_id=f"cod_confirm:{cod[0]}", button_title="Confirm order")
    worker.process_pending(mongo_db)
    assert mongo_db.cod_confirmations.find_one({"order_id": cod[0]})["status"] == "confirmed"


def test_voice_note_is_transcribed_then_answered(mongo_db, monkeypatch):
    fake = ScriptedClaude([([text("Let me check that for you.")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    monkeypatch.setattr(worker.voice, "transcribe", lambda audio, mime: "mera order kahan hai")
    deliver(mongo_db, PRIYA, audio_b64="AAAA", audio_type="audio/ogg")
    worker.process_pending(mongo_db)
    assert fake.calls[0]["messages"][-1]["content"].endswith("(voice note) mera order kahan hai")
    assert sent_to(mongo_db, PRIYA) == ["Let me check that for you."]


def test_a_voice_note_we_cannot_hear_asks_to_type(mongo_db, monkeypatch):
    monkeypatch.setattr(worker.voice, "transcribe", lambda audio, mime: "")
    deliver(mongo_db, PRIYA, audio_b64="AAAA", audio_type="audio/ogg")
    worker.process_pending(mongo_db)
    assert "type your question" in sent_to(mongo_db, PRIYA)[0]


def test_image_is_saved_as_a_return_photo(mongo_db, monkeypatch):
    fake = ScriptedClaude([([text("Thanks for the photo.")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    deliver(mongo_db, PRIYA, "it's torn", image_b64="/9j/4AAQ", image_type="image/jpeg")
    worker.process_pending(mongo_db)
    cid = sessions.conversation_for(mongo_db, SELLER, "whatsapp", PRIYA)
    assert mongo_db.chat_photos.count_documents({"conversation_id": cid}) == 1


def test_one_chat_per_number_until_a_day_of_silence(mongo_db, monkeypatch):
    fake = ScriptedClaude([([text("ok")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    deliver(mongo_db, PRIYA, "hi")
    deliver(mongo_db, PRIYA, "again")  # separate worker passes, same chat
    worker.process_pending(mongo_db)
    first = sessions.conversation_for(mongo_db, SELLER, "whatsapp", PRIYA)
    mongo_db.channel_sessions.update_one(
        {"user_key": PRIYA}, {"$set": {"last_inbound_at": sessions.now() - timedelta(days=2)}}
    )
    assert sessions.conversation_for(mongo_db, SELLER, "whatsapp", PRIYA) != first


# ---------------------------------------------------------------- web widget


def test_widget_only_sends_shopper_safe_fields(mongo_db, monkeypatch):
    fake = ScriptedClaude(
        [
            (
                [tool_use("t1", "verify_customer", phone="98001 10137", order_id="ORD-1012")],
                "tool_use",
            ),
            ([text("Your kurta is out for delivery today.")], "end_turn"),
        ]
    )
    monkeypatch.setattr(chat, "open_stream", fake)
    events = list(web.events(mongo_db, SELLER, "s" * 20, "where is ORD-1012? 98001 10137"))
    allowed = {"start", "delta", "status", "replace", "done"}
    assert {e["type"] for e in events} <= allowed
    done = events[-1]
    assert set(done) == {"type", "reply", "with_human", "handed_off"}
    assert done["reply"] == "Your kurta is out for delivery today."
    blob = json.dumps(events)
    assert "cost" not in blob and "verify_customer" not in blob and "claude" not in blob
    hist = web.history(mongo_db, SELLER, "s" * 20)["messages"]
    assert [m["role"] for m in hist] == ["user", "assistant"]


def test_widget_checks_session_and_allowed_origins(mongo_db):
    web.check(mongo_db, SELLER, "a" * 20, "https://anything.example")
    with pytest.raises(web.WidgetError):
        web.check(mongo_db, SELLER, "bad session!", None)
    with pytest.raises(web.WidgetError):
        web.check(mongo_db, "no-such-seller", "a" * 20, None)
    mongo_db.sellers.update_one(
        {"seller_id": SELLER}, {"$set": {"widget.allowed_origins": ["https://desithreads.in"]}}
    )
    web.check(mongo_db, SELLER, "a" * 20, "https://desithreads.in")
    with pytest.raises(web.WidgetError) as e:
        web.check(mongo_db, SELLER, "a" * 20, "https://evil.example")
    assert e.value.status == 403


def test_widget_http_stream_and_cors(api_db, monkeypatch):
    monkeypatch.setattr(chat, "open_stream", ScriptedClaude([([text("Hi there!")], "end_turn")]))
    client = TestClient(app)
    r = client.post(
        "/widget/desi-threads/chat",
        json={"session": "w" * 20, "message": "hello"},
        headers={"Origin": "https://shop.example"},
    )
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
    assert '"reply": "Hi there!"' in r.text
    assert client.get("/widget/widget.js").status_code == 200


def test_update_text_for_shoppers_has_no_model_instructions(mongo_db):
    mongo_db.pending_actions.insert_one(
        {
            "action_id": "ACT-R",
            "type": "return",
            "order_id": "ORD-1",
            "status": "rejected",
            "note": "worn item",
        }
    )
    t = notify.shopper_text(mongo_db, {"action_id": "ACT-R", "event": "rejected"})
    assert "worn item" in t and "Explain" not in t and "REJECTED" not in t


def test_while_a_human_has_the_chat_the_bot_stays_silent_on_whatsapp(mongo_db, monkeypatch):
    from agent import handoff

    fake = ScriptedClaude([([text("ok")], "end_turn")])
    monkeypatch.setattr(chat, "open_stream", fake)
    deliver(mongo_db, PRIYA, "hi")
    worker.process_pending(mongo_db)
    cid = sessions.conversation_for(mongo_db, SELLER, "whatsapp", PRIYA)
    handoff.auto_handoff(mongo_db, cid, "shopper_asked", "wants a person")
    deliver(mongo_db, PRIYA, "hello? anyone there?")
    worker.process_pending(mongo_db)
    item = mongo_db.wa_inbound.find_one({"text": "hello? anyone there?"})
    assert item["status"] == "done" and item["result"]["steps"] == 0
    assert item["result"]["with_human"] and sent_to(mongo_db, PRIYA) == ["ok"]
    assert len(fake.calls) == 1
