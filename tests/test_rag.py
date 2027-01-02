"""Phase 3 RAG, offline: chunking, parsing, ingest/re-upload, seller isolation, search.

A fake embedder (word hashing) replaces the real model: deterministic, free, no network.
"""

import hashlib
import io
import math

import pytest

from agent import tools
from rag import chunk, embeddings, parse, store

POLICY = b"""# Test Store: Returns Policy

Last updated: 1 Jan 2027

## Return window

You can return items within **7 days of delivery**.

## Sale items

Sale items cannot be returned; exchange for size once.
"""


def fake_embed(texts):
    out = []
    for t in texts:
        v = [0.0] * 64
        for w in store.tokens(t):
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        out.append([x / n for x in v])
    return out


@pytest.fixture(autouse=True)
def no_network_embeddings(monkeypatch):
    monkeypatch.setattr(embeddings, "embed", fake_embed)


def test_chunks_follow_headings_and_carry_their_location():
    chunks = chunk.chunk_document(POLICY.decode())
    assert [c.section for c in chunks] == ["Overview", "Return window", "Sale items"]
    assert chunks[1].embed_text.startswith("Test Store: Returns Policy > Return window\n")


def test_long_section_splits_with_overlap_and_no_headings_uses_windows():
    para = " ".join(["word"] * 59)
    long_doc = "# T\n\n## Big\n\n" + "\n\n".join([para + f" p{i}" for i in range(5)])
    parts = chunk.chunk_document(long_doc)  # 5 x 60 words, max 180 per piece
    assert [c.section for c in parts] == ["Big (part 1)", "Big (part 2)"]
    assert all(chunk.words(c.text) <= chunk.MAX_WORDS for c in parts)
    assert "p2" in parts[0].text and "p2" in parts[1].text  # one paragraph of overlap
    flat = chunk.chunk_document(" ".join(f"w{i}" for i in range(400)), fallback_title="Plain")
    assert [c.section for c in flat] == ["Part 1", "Part 2", "Part 3"]
    assert flat[0].title == "Plain"


def test_docx_headings_become_markdown():
    import docx

    d = docx.Document()
    d.add_heading("Shop Policy", level=1)
    d.add_heading("Return window", level=2)
    d.add_paragraph("Return within 7 days.")
    buf = io.BytesIO()
    d.save(buf)
    text = parse.to_text("policy.docx", buf.getvalue())
    assert "# Shop Policy" in text and "## Return window" in text


def test_unsupported_file_is_refused():
    with pytest.raises(parse.UnsupportedFile):
        parse.to_text("policy.xlsx", b"x")


def test_ingest_then_search_finds_the_right_section(mongo_db):
    result = store.ingest(mongo_db, "s1", "returns.md", POLICY)
    assert result["changed"] and result["chunks"] == 3
    top = store.search(mongo_db, "s1", "how many days to return items", k=1)[0]
    assert top["section"] == "Return window"


def test_reupload_replaces_old_chunks_and_same_file_is_a_no_op(mongo_db):
    store.ingest(mongo_db, "s1", "returns.md", POLICY)
    v2 = POLICY.replace(b"7 days", b"10 days")
    result = store.ingest(mongo_db, "s1", "returns.md", v2)
    assert result["changed"] and result["replaced_chunks"] == 3
    texts = [c["text"] for c in mongo_db.policy_chunks.find({"seller_id": "s1"})]
    assert len(texts) == 3 and not any("7 days" in t for t in texts)
    assert store.ingest(mongo_db, "s1", "returns.md", v2)["changed"] is False


def test_inactive_version_is_invisible_to_search(mongo_db):
    store.ingest(mongo_db, "s1", "returns.md", POLICY)
    # Simulate an upload caught between steps 1 and 3: new chunks stored, not yet active.
    mongo_db.policy_chunks.insert_one(
        {
            "chunk_id": "s1:returns:new:1",
            "seller_id": "s1",
            "doc_id": "returns",
            "version": "new",
            "source": "returns.md",
            "title": "T",
            "section": "Return window",
            "text": "within 30 days",
            "embedding": fake_embed(["within 30 days"])[0],
        }
    )
    hits = store.search(mongo_db, "s1", "return within days", k=5)
    assert all("30 days" not in h["text"] for h in hits)


def test_sellers_never_see_each_others_policies(mongo_db):
    store.ingest(mongo_db, "s1", "returns.md", POLICY)
    store.ingest(mongo_db, "s2", "returns.md", POLICY.replace(b"7 days", b"15 days"))
    hits = store.search(mongo_db, "s1", "return window days", k=10)
    assert hits and all("15 days" not in h["text"] for h in hits)


def test_delete_document_removes_everything(mongo_db):
    store.ingest(mongo_db, "s1", "returns.md", POLICY)
    assert store.delete_document(mongo_db, "s1", "returns") == 3
    assert store.search(mongo_db, "s1", "return window") == []


def test_rrf_rewards_agreement_and_respects_weights():
    a = [{"chunk_id": "x"}, {"chunk_id": "y"}]
    b = [{"chunk_id": "y"}, {"chunk_id": "z"}]
    assert [h["chunk_id"] for h in store.rrf(a, b)] == ["y", "x", "z"]
    # y is in both lists, so it still wins at weight 0.1; at 0 only list a counts.
    assert [h["chunk_id"] for h in store.rrf(a, b, weights=(1.0, 0.1))][0] == "y"
    assert [h["chunk_id"] for h in store.rrf(a, b, weights=(1.0, 0.0))][0] == "x"


def test_search_policies_tool_cites_sections_and_needs_no_verification(mongo_db):
    store.ingest(mongo_db, "desi-threads", "returns.md", POLICY)
    ctx = tools.ToolContext(db=mongo_db, seller_id="desi-threads")
    result, is_error = tools.execute(ctx, "search_policies", {"query": "sale items return"})
    assert not is_error
    assert result["results"][0]["cite"] == "Test Store: Returns Policy > Sale items"


def test_search_policies_with_no_documents_says_so(mongo_db):
    ctx = tools.ToolContext(db=mongo_db, seller_id="nobody")
    result, is_error = tools.execute(ctx, "search_policies", {"query": "returns"})
    assert result["error"] == "no_policies" and is_error


def test_agent_offers_every_tool(mongo_db):
    # Regression: an edit once failed silently and the model never saw search_policies.
    ctx = tools.ToolContext(db=mongo_db, seller_id="desi-threads")
    assert [t["name"] for t in tools.definitions(ctx)] == [
        "verify_customer",
        "list_orders",
        "get_order",
        "get_tracking",
        "search_policies",
        "check_return_eligibility",
        "request_return",
        "request_cancellation",
        "get_request_status",
        "handoff_to_human",
    ]
