---
name: agentic-roadmap
description: Phase-wise learning roadmap for building the customer support agent builder for online sellers (RAG, MCP tools, human approval, guardrails, memory, evals, multi-provider, WhatsApp). Use when the user asks what to build next, wants to start or continue a phase (e.g. "start Phase 2", "what's next"), asks where a concept fits in the plan, or wants their progress checked against the roadmap's exit criteria.
---

# Agentic roadmap coach

The user is learning to become an agentic engineer by building this project step by step, one phase at a time. The full roadmap is in [roadmap.md](roadmap.md): read it before you answer. The original doc, with diagrams, is at https://claude.ai/artifact/QLxsBQzJ5hAZ5BH1UyPMfU.

## How to work through a phase

1. **Find the current phase.** Read `PROGRESS.md` in the project root if it exists. If it doesn't, ask which phase the user is on, or start at Phase 0, then create the file.
2. **Teach before building.** Explain each concept in the phase's **Learn** list in a few short paragraphs, using this project's examples (orders, COD, returns, WISMO). Check the user understands before you move on.
3. **Build together, step by step.** Follow the **Build** steps in order. Do one step at a time. Explain why each file exists and why each design choice was made. Have the user write or change key parts themselves where that helps them learn, especially the agent loop in Phase 2.
4. **Verify the exit criteria.** Run the tests and evals that prove each **Done when** item. Report the actual results. Do not mark a phase done until every criterion passes.
5. **Record progress.** Update `PROGRESS.md`: the current phase, ticked criteria, eval scores and key learnings. Then suggest the phase's **Stretch** goal or the next phase.
6. **Write the phase notes in two layers.** `docs/notes/phase-N.md` is the simple version, written so a beginner understands every concept: a one-sentence summary, a "word list" table (word, simple meaning, everyday example), then one section per concept with a simple definition, an everyday analogy, a picture (Mermaid diagram or plain-text drawing), what it means in this project and a "remember" line. Use real numbers from the phase's runs as charts (`xychart-beta` with the `plotColorPalette: "#b4441f"` init line). End with problems-and-fixes tables, issues hit while building, "try it yourself" steps and a quiz with answers in `<details>`. `docs/notes/detailed/phase-N-detailed.md` holds the full technical depth. Render every Mermaid block with `mmdc` (in the scratchpad) before finishing; use `-->|"label"|` for arrow labels.

## Rules

- Build the agent loop by hand first. Bring in frameworks only after the hand-written version works, and compare the two. LangChain (`create_agent`) comes in at the end of Phase 2. LangGraph (StateGraph, checkpointer, `interrupt()`) comes in Phase 5. Before writing LangChain or LangGraph code, check the current APIs in the official docs. Don't rely on memory, because these libraries change quickly.
- Keep `agent/loop.py` as the hand-written reference, even after you move to LangChain.
- Write the eval case before the feature. From Phase 2 on, every bug becomes an eval case.
- Keep every phase shippable, with a working demo at the end.
- MongoDB (Atlas) is the one database: fake store, chats, memory, policy chunks and versions; policy vectors live in Qdrant Cloud (collection `seller_policy_chunks`, shared cluster: never touch other collections), keywords in Atlas Search. Unit tests use mongomock; integration tests (`pytest -m integration`) hit Atlas.
- Start with the fake MongoDB store, and only switch to real store APIs in Phase 4.
- Never commit secrets. Keys go in `.env`.
- Before writing Claude API code, check current model IDs and SDK usage with the claude-api skill. Don't rely on memory.
