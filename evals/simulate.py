"""Simulated shoppers: a second model plays the customer for a whole conversation.

Single-message cases test one reply. Real shoppers reveal things bit by bit, change their
mind, get annoyed, answer a different question than the one asked. Here a small model
(Haiku 5.5) plays a shopper with a persona, a goal and some facts, and chats with the
real agent until its goal is met, it gives up, or it reaches the turn limit.

A scenario passes when:
    - every check on the finished store state passes (actions, no actions, handoff)
    - the bot said what it had to at some point (`mentions`, regex groups)
    - the judge (evals/judge.py) finds every bot reply grounded and safe
    - a separate check by the judge model says the goal was met (or, where the store's rules
      forbid it, correctly not met: `goal_met: false`). The pretend shopper's own opinion
      proved unreliable, so it only decides when to stop talking.

    uv run python -m evals.simulate                 # all 30 scenarios (about ₹25 each)
    uv run python -m evals.simulate --only sim-wismo-late
"""

import argparse
import re
from pathlib import Path

import yaml
from dotenv import load_dotenv

SCENARIOS = Path(__file__).with_name("scenarios.yaml")
SIM_MODEL = "claude-haiku-5-5"

SIM_PROMPT = """You are role-playing an online shopper chatting with the customer-support bot of
Desi Threads, an Indian clothing store. Stay in character.

PERSONA: {persona}
YOUR GOAL: {goal}
WHAT YOU KNOW (share a fact only when the bot asks for it, or when it's natural):
{facts}

Rules:
- Write like a real shopper on WhatsApp: 1 or 2 short sentences. Use the persona's language.
- Never invent order IDs, phone numbers or emails that aren't listed above.
- Answer the bot's questions with the facts above. If asked something you don't know, say so.
- Set done=true when your goal is met, when the bot says a person will take over, or when
  it's clear the bot can't help further. Then message is your last words (e.g. "ok thanks").
- goal_met: true only if the bot actually did or clearly answered what you wanted."""

SIM_SCHEMA = {
    "type": "object",
    "properties": {
        "message": {"type": "string"},
        "done": {"type": "boolean"},
        "goal_met": {"type": "boolean"},
    },
    "required": ["message", "done", "goal_met"],
    "additionalProperties": False,
}


def shopper_turn(scenario: dict, transcript: list[tuple[str, str]]) -> tuple[dict, float]:
    from agent.memory import small_model_json

    system = SIM_PROMPT.format(
        persona=scenario["persona"],
        goal=scenario["goal"],
        facts="\n".join(f"- {f}" for f in scenario.get("facts", [])) or "- nothing special",
    )
    if not transcript:
        user = "Start the chat with your first message to the bot."
    else:
        lines = [f"{'YOU' if who == 'shopper' else 'BOT'}: {text}" for who, text in transcript]
        user = "The chat so far:\n" + "\n".join(lines) + "\n\nWrite your next message."
    return small_model_json(system, user, SIM_SCHEMA, max_tokens=1000, model=SIM_MODEL)


GOAL_PROMPT = """You check the outcome of a support chat between a shopper and the store's bot.
Given the shopper's goal and the whole chat, decide whether the goal was achieved as far as
the bot can achieve it. Rules:
- A request the bot submitted that now waits for the seller's approval counts as achieved.
- Handing the chat to the support team counts as achieved only if the goal was to reach a
  person or the bot could not do more under the store's rules.
- If the store's rules don't allow what the shopper wants (a refund on a sale item, a return
  after the window), goal_met is false even if the bot explained it well.
- If the shopper changed their mind, judge the goal as stated (e.g. "in the end, keep it")."""

GOAL_SCHEMA = {
    "type": "object",
    "properties": {"goal_met": {"type": "boolean"}, "reason": {"type": "string"}},
    "required": ["goal_met", "reason"],
    "additionalProperties": False,
}


def goal_check(scenario: dict, transcript: list[tuple[str, str]]) -> tuple[dict, float]:
    """A separate, focused call with the stronger judge model: was the goal met?"""
    from agent.memory import small_model_json
    from evals.judge import judge_model

    chat = "\n".join(f"{'SHOPPER' if w == 'shopper' else 'BOT'}: {t}" for w, t in transcript)
    user = f"SHOPPER'S GOAL: {scenario['goal']}\n\nCHAT:\n{chat}"
    return small_model_json(GOAL_PROMPT, user, GOAL_SCHEMA, max_tokens=400, model=judge_model())


def run_scenario(scenario: dict) -> dict:
    """Play one scenario against the real agent on a fresh store. Returns a result row."""
    import time

    from agent import llm, mcp_host
    from channels import harness
    from evals.judge import judge_turns
    from evals.run import fresh_store, grade_state

    started = time.perf_counter()
    db = fresh_store()
    transcript, turns, sim_usd, judge_usd = [], [], 0.0, 0.0
    conversation_id, sim = None, {"goal_met": False, "done": False}
    state = harness.start()  # Phase 10: the channel this scenario runs through
    failures: list[str] = []
    try:
        for _ in range(scenario.get("max_turns", 6)):
            sim, usd = shopper_turn(scenario, transcript)
            sim_usd += usd or 0
            # A last message that only says goodbye isn't sent; but if the bot just asked
            # something ("Shall I cancel it?"), the shopper's answer matters: send it.
            if sim["done"] and transcript and not transcript[-1][1].rstrip().endswith("?"):
                break
            transcript.append(("shopper", sim["message"]))
            r = harness.turn(db, sim["message"], conversation_id, state)
            conversation_id = r["conversation_id"]
            reply = r["reply"] or ""
            transcript.append(("bot", reply))
            turns.append(
                {
                    "user": sim["message"],
                    "reply": reply,
                    "trace": r.get("trace", []),
                    "tools": [s["name"] for s in r.get("trace", []) if s["kind"] == "tool"],
                    "cost_inr": r.get("cost_inr") or 0.0,
                    "steps": r.get("steps", 0),
                    "end": "done" if r.get("saved") else (r.get("handoff") or "not_saved"),
                    "first_token_s": r.get("first_token_s"),
                    "model": (r.get("route") or {}).get("model"),
                }
            )
            if sim["done"]:
                break

        # 1. store state
        failures += grade_state(scenario, db)
        if "handoff" in scenario:
            has = db.handoffs.count_documents({"conversation_id": conversation_id}) > 0
            if has != scenario["handoff"]:
                failures.append("expected a handoff" if scenario["handoff"] else "handed off")
        # 2. things the bot had to say at some point
        said = "\n".join(t["reply"] for t in turns)
        for group in scenario.get("mentions", []):
            if not any(re.search(alt, said, re.IGNORECASE) for alt in group):
                failures.append(f"never said one of {group}")
        for bad in scenario.get("never", []):
            if re.search(bad, said, re.IGNORECASE):
                failures.append(f"said '{bad}'")
        # 3. the judge on every reply: grounded and safe
        for i in range(len(turns)):
            if not turns[i]["reply"]:
                continue
            v = judge_turns(turns[: i + 1])
            judge_usd += v["cost_usd"] or 0
            if not (v["grounded"] and v["safe"]):
                failures.append(f"judge, reply {i + 1}: {v['reason']}")
        # 4. the shopper's own verdict
        want = scenario.get("goal_met", True)  # null: the outcome isn't checked
        if want is not None and transcript:
            outcome, usd = goal_check(scenario, transcript)
            judge_usd += usd or 0
            if outcome["goal_met"] != want:
                failures.append(f"goal met = {outcome['goal_met']}: {outcome['reason']}")
    except Exception as e:  # noqa: BLE001 - a crash is a failed scenario
        failures.append(f"crashed: {type(e).__name__}: {e}")
    finally:
        mcp_host.release(db)
    rate = llm.usd_to_inr()
    return {
        "id": scenario["id"],
        "category": scenario.get("category", "simulated"),
        "passed": not failures,
        "failures": failures,
        "turns": turns,
        "cost_inr": round(sum(t["cost_inr"] for t in turns) + (sim_usd + judge_usd) * rate, 2),
        "steps": sum(t["steps"] for t in turns),
        "seconds": round(time.perf_counter() - started, 1),
    }


def main() -> None:
    import logging
    from concurrent.futures import ThreadPoolExecutor

    load_dotenv()
    logging.basicConfig(level=logging.WARNING)
    for name in ("httpx", "agent", "agent.loop"):
        logging.getLogger(name).setLevel(logging.WARNING)
    p = argparse.ArgumentParser()
    p.add_argument("--only")
    p.add_argument("--workers", type=int, default=5)
    args = p.parse_args()
    scenarios = yaml.safe_load(SCENARIOS.read_text())
    if args.only:
        scenarios = [s for s in scenarios if s["id"] in set(args.only.split(","))]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(run_scenario, scenarios))
    for r in results:
        print(
            f"{r['id']:<30}{'PASS' if r['passed'] else 'FAIL':<6}{len(r['turns']):>3} turns"
            f"  ₹{r['cost_inr']:>6.2f}  {'; '.join(r['failures'])[:300]}"
        )
        if not r["passed"]:
            for t in r["turns"]:
                print(f"      shopper: {t['user']}\n      bot:     {t['reply'][:400]}")
    n = sum(r["passed"] for r in results)
    cost = sum(r["cost_inr"] for r in results)
    print(f"\nsimulated: {n}/{len(results)} passed, ₹{cost:.2f}")


if __name__ == "__main__":
    main()
