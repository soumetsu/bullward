"""Run the fixed, historical-only portfolio screen using cached Schwab data.

Pass --launch-arena to also start the forward comparison in the workstation
backend. The command never runs an engine or sends an order. --repeat-lab is
optional and reuses the earliest saved experiments for each engine, with a zero
AI budget unless a dollar limit is explicitly given. Database must be migrated.
"""
import argparse
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from backend import ai_router, corporate_actions, database, sim_lab, spy_research
from backend.observations import DEFAULT_DB_PATH


def repeat_lab(path, profile, budget):
    with sim_lab._reader(path) as conn:
        samples = conn.execute("""SELECT config_json FROM sim_experiments
               WHERE profile_id=? AND status='completed' ORDER BY created_at""", (profile,)).fetchall()
    first = {}
    for row in samples:
        spec = json.loads(row[0])
        if spec.get("engine") and spec.get("granularity") != "continuous":
            first.setdefault(spec["engine"], spec)
    ai_router.configure(path)
    failures = []
    for mode, original in first.items():
        spec = {k: original[k] for k in ("engine", "interval", "symbols", "start_date", "end_date",
                                        "starting_equity", "ai_mode", "config", "compare_config") if k in original}
        cap = budget if mode == "auto_select" else 0.
        spec["ai_mode"] = "paired_ab" if cap else "none"
        if cap:
            spec.pop("compare_config", None)
        name = f"Continuous · {mode}" + (f" · paired USD {cap:.4f}" if cap else "")
        with sim_lab._reader(path) as c:
            prior = c.execute("""SELECT id, config_json FROM sim_experiments
                    WHERE profile_id=? AND name=? AND status='completed' ORDER BY created_at DESC LIMIT 1""",
                    (profile, name)).fetchone()
            if (prior and json.loads(prior[1]).get("policy_version") == sim_lab.policy_version(mode)
                    and json.loads(prior[1]).get("ai_budget_usd") == cap):
                if not cap:
                    continue
                metrics = c.execute("SELECT metrics_json FROM sim_runs WHERE experiment_id=? AND variant='ai'",
                                    (prior[0],)).fetchone()
                if metrics and json.loads(metrics[0]).get("ai_coverage_complete") is True:
                    continue
        config = spec.setdefault("config", {})
        if mode != "multi_sleeve":
            config["fresh_entries"] = True
        try:
            result = sim_lab.start_experiment(path, name=name, profile_id=profile, **spec, granularity="continuous",
                                              ai_budget_usd=cap, blind_dates=True, workers=1, synchronous=True)
            if result["status"] != "completed":
                raise ValueError(result.get("error") or "Incomplete experiment")
        except ValueError as exc:
            failures.append(f"{mode} ({exc})")
            continue
        print(name, [(r["variant"], r["return_pct"], r["total_trades"]) for r in result["runs"]],
              "AI cost", result.get("ai_spent_usd"), flush=True)

    if failures:
        raise ValueError("Incomplete Lab repeats: " + ", ".join(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--profile")
    parser.add_argument("--batch", help="Resume an existing comparison with the same code")
    parser.add_argument("--end", required=True)
    parser.add_argument("--launch-arena", action="store_true")
    parser.add_argument("--repeat-lab", action="store_true")
    parser.add_argument("--ai-budget", default=0., type=float)
    args = parser.parse_args()
    if not 0 <= args.ai_budget <= .50:
        parser.error("Choose an AI budget between zero and 0.50.")
    with sim_lab._reader(args.db) as c:
        if c.execute("PRAGMA user_version").fetchone()[0] != database.SCHEMA_VERSION:
            parser.error("Migrate using the workstation before running this command.")
        profiles = [p for p, in c.execute("SELECT DISTINCT profile_id FROM sim_experiments")]
        if not profiles:
            profiles = [p for p, in c.execute("SELECT id FROM workstation_profiles")]
        profile = args.profile or (profiles[0] if len(profiles) == 1 else None)
        if profile not in profiles:
            parser.error("Specify the owner of the Lab experiments with --profile.")
    actions = corporate_actions.load_actions(args.db, ["SPY"], "2017-01-03", args.end,
                                            profile_id=profile, interval="1d")
    if actions["errors"]:
        raise ValueError(f"SPY coverage incomplete: {actions['errors'][:3]}")
    batch = args.batch or spy_research.freeze(args.db, profile, args.end)
    with sim_lab._reader(args.db) as c:
        frozen = c.execute("SELECT id,scenario,variant FROM spy_trials WHERE batch=? AND profile_id=? ORDER BY rowid",
                           (batch,profile)).fetchall()
    if not frozen:
        parser.error("Unknown batch for this profile.")
    print("Batch", batch, flush=True)
    if args.launch_arena:
        spy_research.launch_forward(args.db, profile)
        print("Forward comparison registered", flush=True)
    errors = []
    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        jobs = {pool.submit(spy_research.run_trial, args.db, row["id"]):row for row in frozen}
        for job in as_completed(jobs):
            item = jobs[job]
            label = (item["scenario"],item["variant"])
            try:
                result = job.result()
                b = result["benchmark"]
                print(*label, b.get("return_pct"), b.get("excess_cagr_pp"), b["status"], flush=True)
            except Exception as exc:
                errors.append(label)
                print(*label, type(exc).__name__, str(exc)[:200], flush=True)
    matched = all(r["matched_inputs"] for r in spy_research.historical(args.db, profile, batch))
    print("Stored data", "matched in every trial" if matched else "changed during the batch", flush=True)
    if args.repeat_lab:
        repeat_lab(args.db, profile, args.ai_budget)
    if errors:
        raise SystemExit(f"{len(errors)} trials failed. Use --batch to resume after checking the failures.")
    if not matched:
        raise SystemExit("Freeze a new batch. These trials did not all read the same stored data.")


if __name__ == "__main__":
    main()
