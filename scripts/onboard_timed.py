"""Time a new seller from sign-up to a working agent (Phase 11 exit criterion 1).

Drives the real seller portal API (in process) with the real models: sign-up, upload 3
policies, demo store, settings, generate 20 test questions, run them, go live, then one
shopper chat through the web widget. Uses an in-memory MongoDB, so nothing real changes.

    uv run python -m scripts.onboard_timed
"""

import json
import pathlib
import time

import mongomock
from dotenv import load_dotenv


def main() -> None:
    load_dotenv(".env")
    from fastapi.testclient import TestClient

    from app.main import app, store_db
    from store.seed import seed

    db = mongomock.MongoClient(tz_aware=True)["onboard_timed"]
    seed(db, validators=False)  # the platform already has another seller (Desi Threads)
    app.dependency_overrides[store_db] = lambda: db
    client = TestClient(app)
    steps, t0 = [], time.perf_counter()

    def step(name, fn):
        s = time.perf_counter()
        out = fn()
        steps.append({"step": name, "seconds": round(time.perf_counter() - s, 1)})
        print(f"{steps[-1]['seconds']:>6}s  {name}")
        return out

    r = step(
        "sign up",
        lambda: client.post(
            "/api/portal/signup",
            json={"name": "Rang Bazaar", "tone": "friendly and short", "languages": ["en", "hi"]},
        ).json(),
    )
    key = {"Authorization": f"Bearer {r['key']}"}

    def upload():
        for f in sorted(pathlib.Path("data/policies/rang-bazaar").glob("*.md")):
            res = client.post(
                "/api/portal/policies",
                headers=key,
                files={"file": (f.name, f.read_bytes(), "text/markdown")},
            )
            res.raise_for_status()

    step("upload 3 policies", upload)
    step(
        "connect store (demo)",
        lambda: client.post(
            "/api/portal/store", json={"platform": "demo"}, headers=key
        ).raise_for_status(),
    )
    step(
        "settings",
        lambda: client.put(
            "/api/portal/settings",
            headers=key,
            json={
                "tone": "friendly and short",
                "business_hours": {"open": "10:00", "close": "19:00"},
                "monthly_cap_inr": 3000,
            },
        ).raise_for_status(),
    )
    gen = step(
        "generate test questions",
        lambda: client.post("/api/portal/tests/generate", headers=key).json(),
    )
    run = step(
        "run test questions", lambda: client.post("/api/portal/tests/run", headers=key).json()
    )
    live = step("go live", lambda: client.post("/api/portal/go-live", headers=key))
    seller_id = r["seller_id"]

    def widget():
        res = client.post(
            f"/widget/{seller_id}/chat",
            json={"session": "timed" * 4, "message": "Is there a COD fee?"},
        )
        return res.text

    shown = step("first widget chat", widget)
    total = round(time.perf_counter() - t0, 1)
    fails = [x for x in run["results"] if not x["passed"]]
    print(
        f"\nquestions: {len(gen['cases'])}  passed {run['passed']}/{run['total']} "
        f"({run['pass_rate']:.0%})  go-live: {live.status_code}  "
        f"cost ₹{run['cost_inr'] + gen['generation_cost_inr']:.2f}"
    )
    for x in fails:
        print(f"  FAIL {x['id']}: {x['question']!r} -> {'; '.join(x['failures'])[:160]}")
    print(f"TOTAL {total}s = {total / 60:.1f} min (sign-up to a working agent)")
    out = pathlib.Path("evals/results") / time.strftime("%Y%m%d-%H%M%S-onboard.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "steps": steps,
                "total_s": total,
                "cases": gen["cases"],
                "run": run,
                "widget": shown[-600:],
            },
            default=str,
            indent=1,
        )
    )
    print("saved", out)


if __name__ == "__main__":
    main()
