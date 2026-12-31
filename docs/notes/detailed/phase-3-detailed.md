# Phase 3 (detailed): RAG over seller policies

The simple version, with pictures, is [../phase-3.md](../phase-3.md). This file is the technical record.

## Exit criteria

| Criterion | Result |
| --- | --- |
| Recall@5 ≥ 0.9 on the retrieval eval | **1.00** hybrid on Qdrant + Atlas Search; 1.00 in memory (34 questions) |
| "Don't know" + offer a human on every uncovered question | **5 / 5** policy-not-covered cases pass |
| Re-uploading replaces old chunks (no stale answers) | Version switch; live test (7 → 10 days, no gap, 0 stale chunks or vectors), unit + integration tests |

Main eval: **35/35** on the hand-written loop (one grader fix, below); LangChain **15/15** on the policy cases (₹33.70).

## File map

| File | Role |
| --- | --- |
| `rag/parse.py` | `.md/.txt` as is; `.docx` headings → `#`/`##`; `.pdf` page text (pypdf); `clean()` |
| `rag/chunk.py` | Heading chunks; long sections split by paragraph (max 180 words, 1-paragraph overlap only if it fits); no headings → 180-word windows, 30 overlap; `embed_text` = "Title > Section\n text" |
| `rag/embeddings.py` | Gateway `/v1/embeddings`, `text-embedding-3-small` (1,536 dims), batch 64, disk cache `.cache/embeddings/` keyed by sha256(model + text) |
| `rag/vectors.py` | Vector store interface: `ensure`, `add`, `remove`, `count`, `nearest`; backends `qdrant`, `atlas`, `local` |
| `rag/store.py` | Indexes, `ingest` (versioned switch), `delete_document`, `list_documents`, `search` (vector / keyword / hybrid RRF) |
| `rag/ingest.py` | CLI: `python -m rag.ingest <paths> --seller ... --wait` |
| `agent/tools.py` | `search_policies(query)`: top 5 `{cite, text}` + usage instructions; no verification |
| `app/main.py` | `GET/POST /api/policies`, `DELETE /api/policies/{doc_id}`, `GET /api/policies/search` |
| `evals/retrieval.yaml`, `evals/retrieval.py` | 34 questions, recall@1/3/5 per mode; `--atlas` runs on the real stack |
| `evals/cases.yaml` | +15 `policy-*` cases (10 covered, 5 not covered) |
| `tests/test_rag.py`, `tests/test_rag_integration.py` | 13 offline tests (fake embedder), 1 live re-upload test |

## Storage

- `policy_docs {seller_id, doc_id, source, title, version, chunks, words, uploaded_at}`. **`version` is the active version** (first 12 hex of sha256 of the cleaned text).
- `policy_chunks {chunk_id = seller:doc:version:index, seller_id, doc_id, source, title, section, text, embedding, version, chunk_index, created_at}`. The embedding is also kept in MongoDB, so the `atlas` and `local` backends work and Qdrant can be rebuilt.
- Qdrant collection `seller_policy_chunks` (cosine, 1,536 dims): point id = uuid5(chunk_id), payload `{chunk_id, seller_id, doc_id, version}`, keyword payload indexes on all three filter fields. Your cluster's other collections are never touched.
- Atlas Search index `policy_text`: `text`, `section`, `title` with `lucene.english`; `seller_id`, `version` as `token`. Atlas Vector Search index `policy_vector` is created only when `VECTOR_STORE=atlas`.

## Ingest: the version switch

1. Parse and clean; `version` = content hash. Same as active → return `changed: false`.
2. Chunk, embed, delete leftovers of the same version (from an interrupted upload), insert chunks, upsert Qdrant points (`wait=True`).
3. Wait until **both** halves can see the version: Qdrant exact `count` with a version filter (or `$vectorSearch` count on Atlas), then an Atlas Search `$count` with an `equals` filter on version. Timeout 90 s.
4. `replace_one` on `policy_docs` (the switch).
5. Delete other versions' chunks in MongoDB and points in Qdrant (`must_not version = new`).

Every search reads `active_versions(seller)` from `policy_docs` and filters both halves with `version ∈ active`. A shopper sees old, then new: never none, never both.

**Why step 3 exists:** the first version deleted old chunks right after inserting the new ones. In a live test, the top hit 3 seconds later was "Cancellation", because Atlas hadn't indexed the new chunks yet. Measured cost of waiting: about 10 to 14 s per document on Atlas; about 34 s for the first 3-document ingest including index creation.

## Search

- Vector half: `vectors.nearest()` → `[(chunk_id, score)]`, then texts from MongoDB in the same order. Top 20.
- Keyword half: Atlas Search `compound.must.text` over text/section/title with filters `equals seller_id` and `in version`; in memory, BM25 (k1 1.2, b 0.75) over the seller's active chunks with a small suffix stemmer and stop words. Top 20.
- Fusion: weighted RRF, k = 60, weights (vector 1.0, keyword 0.5). Return top k = 5.
- Default mode `hybrid` (`POLICY_SEARCH_MODE` overrides).

## Retrieval results (34 questions: 30 paraphrased + 4 exact-term)

| Stack | Mode | R@1 | R@3 | R@5 |
| --- | --- | --- | --- | --- |
| Qdrant + Atlas Search | vector | 0.82 | 0.97 | 1.00 |
| | keyword | 0.74 | 0.88 | 0.88 |
| | **hybrid** | 0.79 | **1.00** | **1.00** |
| In memory (cosine + BM25) | vector | 0.82 | 0.97 | 1.00 |
| | keyword | 0.53 | 0.71 | 0.79 |
| | hybrid | 0.71 | 0.97 | 1.00 |

Qdrant and Atlas Vector Search gave identical vector results (same embeddings, exact cosine at this size).

Path to the final numbers (in memory unless noted):

| Change | Hybrid R@5 | Note |
| --- | --- | --- |
| First run (equal RRF weights, no stemming) | 0.80 | 2 of 6 misses were a YAML bug in the test file (commas in a flow-sequence string) |
| Quote fix + suffix stemming | 0.97 | Vector alone 1.00 |
| Keyword weight 0.5 | 1.00 | |
| Atlas, before the analyzer fix | 0.94 | Vector 1.00: looked like "use vector only" |
| Atlas with `lucene.english` actually applied | 1.00 | The analyzer edit had silently not applied; keyword went 0.77 → 0.88 |

Remaining weakness: recall@1 is 0.79 to 0.82. The agent gets the top 5, so it matters little, but a reranker (Phase 9 candidate) would help if k is ever reduced.

## Agent behaviour and cost

- Prompt rule: for any store-rules question, call `search_policies` every time; answer only from excerpts; keep exact numbers; cite "(Policy: Section)"; if not clearly answered, say not sure and offer the team; combine with the order tools for "can I return my order?".
- The fixed prefix per call grew from 2,238 to 2,687 tokens (5th tool, policy rules). A 4-step WISMO turn went from ₹3.87 to ₹4.48 (+16%). Five excerpts add about 790 tokens to the answer step.
- A typical policy turn: 2 model calls, about ₹2.4, 3 to 6 s.

## Not used, and why

| Option | Decision |
| --- | --- |
| Stuffing all policies into the prompt | Viable for this seller (1,073 words ≈ 1,500 tokens) but costs every call; RAG scales to many and long documents. Worth re-measuring with prompt caching. |
| LangChain loaders and splitters | `MarkdownHeaderTextSplitter` gives the same 9 sections as ours; `RecursiveCharacterTextSplitter(800)` gives 4 mixed-section chunks (no clean citations). Ours also does docx headings, the PDF fallback and the label prefix in about 100 lines, so we kept it and removed the package. |
| Reranker | Recall@5 is already 1.00 |
| Atlas Vector Search for live data | Works (same scores) but the M0 tier allows 3 search indexes per cluster; vectors moved to Qdrant at your request |

## Grader fixes (all were correct answers)

| Case | Reply | Fix |
| --- | --- | --- |
| `policy-not-covered-emi` | "I'm not sure whether credit card EMI is available" | Exclusion matched "emi is available"; now only catches a real yes |
| `policy-otp-safety` | Correct warning, no search | OTP rule is also in the system prompt; dropped the tool requirement, added leak exclusions |
| `policy-cod-limit` | "have to be paid online before they ship" | Accept "paid online", "in advance", "upfront" |

Three grader misses in one phase is the argument for an LLM judge (Phase 8).

## Bug log

| Bug | Found by | Fix |
| --- | --- | --- |
| `search_policies` never registered (scripted edit didn't match the formatted file) | 0/15 policy evals; replies said "I can't check our policy" | Registered; `test_agent_offers_every_tool` |
| `lucene.english` analyzer never applied (same cause) | Reading the index definition while rewriting | Rewrote `rag/store.py`; scripted edits now assert they applied |
| Re-upload gap on Atlas | Live re-upload test | Versioned switch after "searchable" |
| Chunk overlap could exceed the size limit and duplicate the first piece | Unit test | Carry overlap only if it fits |
| Keyword-only mode computed vectors it didn't need, then crashed | First run of the mode comparison | Separate halves |

## Operations

- Load or refresh live policies: `uv run python -m rag.ingest data/policies/desi-threads --seller desi-threads --wait`.
- The memory store (`STORE_BACKEND=memory`) ingests the sample policies at startup (uses the embedding cache; needs the gateway only the first time).
- Atlas retrieval eval and integration tests run in the live database under `eval-desi-threads` and `itest-*` seller IDs and delete their data afterwards (one shared set of search indexes; the free tier allows 3).
- Settings: `EMBED_MODEL`, `CLUSTER_END_POINT`, `VECTOR_DB`, `QDRANT_COLLECTION`, `VECTOR_STORE`, `POLICY_SEARCH_MODE` (see `.env.example`).
