"""The eval gate and scorecard logic (no model calls)."""

from evals.suite import QUICK, gate, load_all, scorecard


def row(i, passed, cat="wismo", cost=5.0):
    return {
        "id": i,
        "passed": passed,
        "category": cat,
        "cost_inr": cost,
        "seconds": 3.0,
        "steps": 3,
    }


def test_all_eval_files_load_with_unique_ids_and_150_plus_cases():
    cases, scenarios = load_all()
    assert len(cases) + len(scenarios) >= 150
    assert len(scenarios) == 30
    ids = {x["id"] for x in cases + scenarios}
    assert all(q in ids for q in QUICK)  # the PR smoke set only names real cases


def test_gate_fails_when_the_score_drops_beyond_tolerance():
    baseline = {"cases": {f"c{i}": True for i in range(10)}}
    same = [row(f"c{i}", True) for i in range(10)]
    assert gate(same, baseline)[0]
    two_worse = [row(f"c{i}", i >= 2) for i in range(10)]
    assert gate(two_worse, baseline, tolerance=2)[0]  # noise
    three_worse = [row(f"c{i}", i >= 3) for i in range(10)]
    ok, msg = gate(three_worse, baseline, tolerance=2)
    assert not ok
    assert "newly failing: c0, c1, c2" in msg


def test_gate_only_compares_cases_the_baseline_has():
    baseline = {"cases": {"a": True, "b": False}}
    results = [row("a", True), row("b", True), row("new", False)]
    ok, msg = gate(results, baseline, tolerance=0)
    assert ok and "2/2 pass now, 1/2 in the baseline" in msg


def test_scorecard_groups_by_category_and_totals():
    rows = scorecard([row("a", True), row("b", False), row("c", True, "policy", 3.0)])
    by = {r["category"]: r for r in rows}
    assert by["wismo"]["passed"] == 1 and by["wismo"]["cases"] == 2
    assert by["ALL"]["pass_rate"] == round(2 / 3, 3)
    assert by["ALL"]["cost_inr"] == 13.0
