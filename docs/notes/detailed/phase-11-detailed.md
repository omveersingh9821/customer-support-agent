# Phase 11 (detailed): multi-tenant onboarding and deployment

Simple version: [../phase-11.md](../phase-11.md).

## Exit criteria

| Criterion | Result |
| --- | --- |
| Sign-up to a working agent in under 10 minutes, timed | `scripts/onboard_timed.py` drives the real portal API with real models for a new seller (Rang Bazaar, its own 3 policies): **30.1 s** (18/20 generated tests passed, ₹22.71) and **25.0 s** (20/20, ₹22.37; policies were already embedded). System time only: a person's reading and typing isn't in it. `/portal` shows a timer from sign-up, and `minutes_to_live` is stored at go-live |
| Tenant-isolation tests pass in CI | `tests/test_tenant_isolation.py`: 18 tests, a named step in the CI `test` job |
| Pilot sellers reach 50%+ automated resolution on WISMO and returns | **Not met: no real sellers yet.** `onboarding/pilot.py` computes the weekly rates per seller (tested) |

## Files

| File | What it does |
| --- | --- |
| `store/tenant.py` | `TenantDB` / `TenantCollection`: scope reads, stamp writes, refuse cross-seller filters, `seller_id` changes and unknown collections; `$match` first in `aggregate` |
| `store/secrets.py` | Fernet encryption of per-seller secrets with `SECRETS_KEY`; `hint()` shows the last 4 characters |
| `store/db.py` | Per-seller unique indexes, all led by `seller_id`; old global unique indexes dropped; console helpers take `seller_id` |
| `store/seed.py` | `build_tenant()`: the demo store under another seller (same IDs and phones, +₹100, prefixed AWBs); `seed()` replaces one seller only |
| `onboarding/service.py` | Sign-up (slug, sandbox), seller keys (SHA-256 hash stored), checklist, go-live, demo/Shopify store connection, WhatsApp connection (number unique across sellers), settings validation |
| `onboarding/testgen.py` | 8 order cases + up to 12 grounded policy cases; runs them through `chat.run_turn` (4 threads), grades with `evals.run.grade`, marks chats `sandbox` |
| `onboarding/pilot.py` | Weekly WISMO and returns resolution per seller, excluding sandbox chats |
| `agent/metering.py` | `usage` per seller per month (`$inc`), alerts at 80% and 100%, `over_cap` |
| `agent/chat.py` | Chat IDs must belong to the caller's seller; spend-cap handoff before any model call; every finished turn metered |
| `app/seller_api.py` | `/api/portal/*`: key → TenantDB; 404 for other sellers' IDs |
| `web/portal/index.html` | The 7-step wizard with a timer |
| `channels/web.py` | The widget refuses `sandbox` sellers (403) |
| `Dockerfile`, `.dockerignore`, `docker-compose.yml` | One image (uv, no dev deps, non-root, healthcheck); API + worker |
| `app/main.py` | `/healthz` (no DB), `/readyz` (DB ping), `/portal` |
| `.github/workflows/ci.yml` | Named isolation step; `docker` job builds the image and checks `/healthz` |

## Tenant model

- Every tenant document has `seller_id`. IDs (`customer_id`, `order_id`, `return_id`) are unique per seller; AWBs stay globally unique (they're courier-wide).
- Two layers: the **agent path** was already scoped (MCP tools get the seller from the conversation, Phase 4); the **portal** only ever sees a `TenantDB`. Code that needs the raw database (workflow, RAG ingest, the agent) takes `tenant.raw` only after an ownership check.
- The query auditor (`test_every_query_on_tenant_data_carries_seller_id`) patches mongomock's `Collection` methods, runs a full tool-using turn for both sellers plus the console helpers, and fails on any query to `customers`, `orders`, `returns`, `customer_profiles`, `policy_chunks`, `policy_docs`, `usage`, `alerts` or `onboarding_tests` without `seller_id`. It found the unscoped `policy_chunks` fetch in `rag/store.py` `_vector_half`.
- Known gaps: collections keyed by globally unique IDs (`conversations`, `messages`, `traces`, `pending_actions`) are read by `conversation_id`/`action_id` inside the agent; they're safe because every entry point now checks the owning seller first (chat: `start_or_load`; portal: `TenantDB`; WhatsApp: the number maps to one seller). The older internal console endpoints (`/api/actions`, `/api/handoffs`) still have no login: they're for our team, not sellers, and should sit behind our own auth before production.

## Onboarding tests: grading

- Order cases: `include` status words per status (e.g. RTO: "return(ed|ing)? to", "couldn't be delivered"…), `tools: [verify_customer]`, `tools_any: [[get_order, get_tracking, list_orders]]`. Wrong phone: `exclude` the product name and `not_tools` the lookups.
- Policy cases: generated with `TESTGEN_MODEL` (Sonnet 5.5) using structured output; each fact group must have an alternative found verbatim (case- and whitespace-insensitive) in the named section's text. Variants add number words ("7 days" → "seven days") and rupee forms ("₹49" → "Rs. 49", "INR 49", "49 rupees").
- Go-live needs 80%+.

## Timed runs

| Run | Total | Generate | Run 20 | Passed | Cost |
| --- | --- | --- | --- | --- | --- |
| 1 | 30.1 s | 6.3 s | 16.7 s | 18/20 | ₹22.71 |
| 2 (Hinglish prompt fix) | 25.0 s | 6.3 s | 16.0 s | 20/20 | ₹22.37 |

Run 1 failures: `policy-08` (correct Hinglish answer, English-only facts: grader issue, fixed in the prompt) and `policy-12` ("ordered at 6 pm, when will it dispatch?": the bot asked for order details instead of quoting the 4 pm cut-off; a real miss, same cause as Phase 9's general-rule misses).

Live check on port 8011 (in-memory store): `/portal` 200; sign-up → sandbox; widget 403 before go-live; no key 401; demo store; preview chat answered with the new seller's own ORD-1012 (₹1,399, AWB `LIV…`); usage metered under the new seller.

## Deployment notes

- `docker compose config` validates; the image wasn't built on this machine (no Docker daemon). CI's `docker` job builds and starts it.
- The app imports and registers all 53 routes in an environment without dev dependencies (mongomock is only imported in memory mode).
- Production: 2+ API replicas behind a load balancer, one worker (the queue's lease makes more safe), MongoDB Atlas on a dedicated tier with backups, `SECRETS_KEY` and gateway keys in a secret manager, staging and production as separate Atlas projects and Qdrant collections.
- Redis from the roadmap was not added: the MongoDB queue (Phase 10) covers it at this scale.

## Cost of this phase

About ₹50 of model calls: two timed onboarding runs and one preview chat.

## Not done

- The pilot with real sellers (the third exit criterion).
- Shopify OAuth install flow (the wizard takes an Admin API token instead).
- A login for our internal console endpoints.
- Seller analytics page (stretch).
