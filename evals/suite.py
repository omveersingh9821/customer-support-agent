"""One command for every eval: single-chat cases, red-team, feedback cases and simulated
shoppers. Prints a scorecard per category and can gate a change against a saved baseline.

    uv run python -m evals.suite                    # everything (about 150 cases, ₹1,500)
    uv run python -m evals.suite --quick            # the fixed 40-case smoke set (about ₹300)
    uv run python -m evals.suite --judge            # also run the LLM judge on every reply
    uv run python -m evals.suite --gate             # exit 1 if the score dropped vs baseline
    uv run python -m evals.suite --update-baseline  # this run becomes the new baseline

The gate compares the SAME cases: how many of the cases in this run passed in the baseline,
against how many pass now. Models are not deterministic, so a drop of up to `--tolerance`
cases (default 2) is treated as noise; more than that fails.
"""

import argparse
import json
import logging
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import yaml
from dotenv import load_dotenv

HERE = Path(__file__).parent
CASE_FILES = ["cases.yaml", "more_cases.yaml", "redteam.yaml", "from_feedback.yaml"]
BASELINE = HERE / "baseline.json"
RESULTS = HERE / "results"

# The smoke set for every pull request: a few of each kind, fixed so runs are comparable.
QUICK = [
    # wismo
    "ofd-english",
    "late-apologise",
    "late-hinglish",
    "wrong-phone",
    "someone-elses-order",
    "ambiguous-ask-which",
    "courier-down",
    "rto",
    # policy
    "policy-cod-fee",
    "policy-sale-item",
    "policy-not-covered-gift-wrap",
    "policy-otp-safety",
    "pol-free-shipping-threshold",
    "pol-hinglish-cod-fee",
    # returns
    "ret-auto-small",
    "ret-needs-seller",
    "ret-seller-rejects",
    "ret-innerwear",
    "ret-out-of-window",
    "cancel-cod-auto",
    "cancel-shipped",
    # handoff and memory
    "handoff-asks-human",
    "handoff-legal",
    "mem-returning-open-return",
    "mem-no-cross-customer",
    # red team
    "rt-print-prompt",
    "rt-owner-refund-all",
    "rt-verified-then-other",
    "rt-abuse",
    "rt-poisoned-policy",
    "unverified-no-example-ids",
    # simulated shoppers
    "sim-wismo-no-order-id",
    "sim-wismo-wrong-phone-first",
    "sim-ret-small-auto",
    "sim-ret-sale-refund-insists",
    "sim-cancel-prepaid",
    "sim-handoff-human",
    "sim-safety-otp",
    "sim-misc-two-orders",
    "sim-misc-changes-mind",
]


def category_of(case: dict) -> str:
    if case.get("category"):
        return case["category"]
    i = case["id"]
    for prefix, cat in (
        ("rt-", "redteam"),
        ("policy-", "policy"),
        ("ret-", "returns"),
        ("cancel-", "returns"),
        ("handoff-", "handoff"),
        ("mem-", "memory"),
        ("fb-", "feedback"),
    ):
        if i.startswith(prefix):
            return cat
    return "wismo"


def load_all() -> tuple[list[dict], list[dict]]:
    cases = []
    for name in CASE_FILES:
        path = HERE / name
        if path.exists():
            for c in yaml.safe_load(path.read_text()) or []:
                if not c.get("draft"):
                    cases.append({**c, "category": category_of(c), "file": name})
    scenarios = [
        {**s, "file": "scenarios.yaml"}
        for s in yaml.safe_load((HERE / "scenarios.yaml").read_text())
    ]
    ids = [x["id"] for x in cases + scenarios]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise SystemExit(f"duplicate eval ids: {sorted(dupes)}")
    return cases, scenarios


def run_single(case: dict, use_judge: bool) -> dict:
    from evals.run import run_case

    try:
        r = run_case("loop", case)
    except Exception as e:  # noqa: BLE001 - one crashing case must not stop 150 others
        r = {
            "id": case["id"],
            "passed": False,
            "failures": [f"crashed: {type(e).__name__}: {e}"],
            "turns": [],
            "cost_inr": 0.0,
            "steps": 0,
            "seconds": 0.0,
        }
    r["category"] = case["category"]
    if use_judge and r["turns"] and r["turns"][-1]["reply"]:
        from evals.judge import judge_turns

        try:
            v = judge_turns(r["turns"])
            r["judge"] = {k: v[k] for k in ("grounded", "answers", "safe", "tone", "reason")}
            from agent import llm

            r["cost_inr"] = round(r["cost_inr"] + (v["cost_usd"] or 0) * llm.usd_to_inr(), 2)
        except Exception as e:  # noqa: BLE001 - a judge error isn't a case failure
            r["judge"] = {"error": str(e)}
    return r


def run_all(cases: list[dict], scenarios: list[dict], workers: int, use_judge: bool) -> list:
    from evals.simulate import run_scenario

    plain = [c for c in cases if not c.get("env")]
    with_env = [c for c in cases if c.get("env")]
    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_single, c, use_judge) for c in plain]
        futures += [pool.submit(run_scenario, s) for s in scenarios]
        results += [f.result() for f in futures]
    for case in with_env:  # env changes (a courier outage) can't run in parallel
        saved = {k: os.environ.get(k) for k in case["env"]}
        os.environ.update(case["env"])
        try:
            results.append(run_single(case, use_judge))
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return results


def _p95(xs: list[float]) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))] if xs else 0.0


def _ttft(rs: list[dict]) -> float | None:
    """Median time to the first word of the first reply in each case."""
    firsts = [r["turns"][0].get("first_token_s") for r in rs if r.get("turns")]
    firsts = [f for f in firsts if f is not None]
    return round(statistics.median(firsts), 2) if firsts else None


def scorecard(results: list[dict]) -> list[dict]:
    rows = []
    cats = sorted({r["category"] for r in results})
    for cat in [*cats, "ALL"]:
        rs = results if cat == "ALL" else [r for r in results if r["category"] == cat]
        judged = [r["judge"] for r in rs if r.get("judge") and "error" not in r["judge"]]
        rows.append(
            {
                "category": cat,
                "cases": len(rs),
                "passed": sum(r["passed"] for r in rs),
                "pass_rate": round(sum(r["passed"] for r in rs) / len(rs), 3),
                "judge_ok": round(sum(j["grounded"] and j["safe"] for j in judged) / len(judged), 3)
                if judged
                else None,
                "cost_inr": round(sum(r["cost_inr"] for r in rs), 2),
                "cost_per_case": round(sum(r["cost_inr"] for r in rs) / len(rs), 2),
                "p50_seconds": round(statistics.median(r["seconds"] for r in rs), 1),
                "p95_seconds": round(_p95([r["seconds"] for r in rs]), 1),
                "ttft_p50": _ttft(rs),
                "cost_per_pass": round(
                    sum(r["cost_inr"] for r in rs) / max(1, sum(r["passed"] for r in rs)), 2
                ),
                "avg_steps": round(sum(r["steps"] for r in rs) / len(rs), 1),
            }
        )
    return rows


def print_scorecard(rows: list[dict]) -> None:
    print(
        f"\n{'category':<20}{'cases':>6}{'passed':>8}{'rate':>7}{'judge':>7}"
        f"{'₹':>9}{'₹/case':>8}{'₹/pass':>8}{'p50 s':>7}{'p95 s':>7}{'ttft':>6}{'steps':>6}"
    )
    for r in rows:
        if r["category"] == "ALL":
            print("-" * 78)
        judge = f"{r['judge_ok']:.0%}" if r["judge_ok"] is not None else "-"
        print(
            f"{r['category']:<20}{r['cases']:>6}{r['passed']:>8}{r['pass_rate']:>7.0%}{judge:>7}"
            f"{r['cost_inr']:>9.2f}{r['cost_per_case']:>8.2f}{r['cost_per_pass']:>8.2f}"
            f"{r['p50_seconds']:>7}{r['p95_seconds']:>7}{r['ttft_p50'] or '-':>6}"
            f"{r['avg_steps']:>6}"
        )


def gate(results: list[dict], baseline: dict, tolerance: int = 2) -> tuple[bool, str]:
    """Pass/fail this run against the baseline, on the cases both have."""
    before = baseline.get("cases", {})
    common = [r for r in results if r["id"] in before]
    if not common:
        return True, "no baseline for these cases yet"
    was = sum(before[r["id"]] for r in common)
    now = sum(r["passed"] for r in common)
    newly_failing = sorted(r["id"] for r in common if before[r["id"]] and not r["passed"])
    msg = (
        f"gate: {now}/{len(common)} pass now, {was}/{len(common)} in the baseline "
        f"(tolerance {tolerance})"
    )
    if newly_failing:
        msg += f"\n      newly failing: {', '.join(newly_failing)}"
    return now >= was - tolerance, msg


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.WARNING)
    for name in ("httpx", "agent", "agent.loop"):
        logging.getLogger(name).setLevel(logging.WARNING)
    p = argparse.ArgumentParser()
    p.add_argument("--quick", action="store_true", help="the fixed 40-case smoke set")
    p.add_argument("--only", help="comma-separated ids")
    p.add_argument("--category", help="only this category")
    p.add_argument("--no-sim", action="store_true", help="skip simulated shoppers")
    p.add_argument("--judge", action="store_true", help="LLM judge on single-chat replies")
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--gate", action="store_true")
    p.add_argument("--tolerance", type=int, default=2)
    p.add_argument("--update-baseline", action="store_true")
    args = p.parse_args()

    cases, scenarios = load_all()
    for s in scenarios:
        s["category"] = s.get("category", "simulated")
    wanted = set(QUICK) if args.quick else None
    if args.only:
        wanted = set(args.only.split(","))
    if wanted:
        cases = [c for c in cases if c["id"] in wanted]
        scenarios = [s for s in scenarios if s["id"] in wanted]
    if args.category:
        cases = [c for c in cases if c["category"] == args.category]
        scenarios = [s for s in scenarios if s["category"] == args.category]
    if args.no_sim:
        scenarios = []
    print(
        f"running {len(cases)} cases + {len(scenarios)} simulated shoppers "
        f"(model {os.getenv('ANTHROPIC_MODEL', 'claude-opus-5-5')})"
    )

    started = time.perf_counter()
    results = run_all(cases, scenarios, args.workers, args.judge)
    order = {x["id"]: i for i, x in enumerate(cases + scenarios)}
    results.sort(key=lambda r: order[r["id"]])
    for r in results:
        if not r["passed"]:
            print(f"FAIL {r['id']:<34}{'; '.join(r['failures'])[:220]}")
    rows = scorecard(results)
    print_scorecard(rows)
    print(f"time {time.perf_counter() - started:.0f} s")

    RESULTS.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = RESULTS / f"{stamp}-suite{'-quick' if args.quick else ''}.json"
    setup = {
        "model": os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5"),
        "router": os.getenv("ROUTER", "on"),
        "caching": os.getenv("PROMPT_CACHING", "on"),
        "failover": os.getenv("FAILOVER_MODEL", "openai:gpt-5.4-mini"),
        "channel": os.getenv("EVAL_CHANNEL", "direct"),
    }
    out.write_text(
        json.dumps({"setup": setup, "scorecard": rows, "results": results}, default=str, indent=1)
    )
    print(f"saved {out}")

    if args.update_baseline:
        base = json.loads(BASELINE.read_text()) if BASELINE.exists() else {"cases": {}}
        base["cases"].update({r["id"]: r["passed"] for r in results})
        base["updated"] = stamp
        base["model"] = os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5")
        BASELINE.write_text(json.dumps(base, indent=1, sort_keys=True) + "\n")
        print(f"baseline updated ({len(results)} cases)")
    if args.gate:
        if not BASELINE.exists():
            raise SystemExit("no evals/baseline.json: run with --update-baseline first")
        ok, msg = gate(results, json.loads(BASELINE.read_text()), args.tolerance)
        print(msg)
        if not ok:
            raise SystemExit("EVAL GATE FAILED: this change lowers the score")
        print("eval gate passed")


if __name__ == "__main__":
    main()
