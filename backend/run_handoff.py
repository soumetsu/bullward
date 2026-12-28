"""Read-only continuity across live runs. Historical signals never authorize orders."""
import json
from datetime import datetime, timedelta
from .venues import exists


def settings(c,book):
    if not exists(c,"run_symbols"):
        return None
    row=c.execute("""SELECT r.* FROM paper_automation_runs r WHERE book=? AND replay_start IS NULL
        AND EXISTS(SELECT 1 FROM run_symbols WHERE run=r.id) ORDER BY r.rowid DESC LIMIT 1""",(book,)).fetchone()
    if not row:
        return None
    run=row["id"]
    members=c.execute("SELECT ticker,mode FROM run_symbols WHERE run=? ORDER BY rowid",(run,)).fetchall()
    if exists(c, "scanner_membership"):
        membership = c.execute("SELECT managed_json FROM scanner_membership WHERE run=?", (run,)).fetchone()
        if membership:
            managed = set(json.loads(membership[0]))
            members = [member for member in members if member[0] not in managed]
    def has(table, column="run"):
        return exists(c,table) and bool(c.execute(f"SELECT 1 FROM {table} WHERE {column}=?",(run,)).fetchone())
    result=dict(symbols=[m[0] for m in members],mode=members[0][1],short=row["short_window"],
                long=row["long_window"], interval=row["interval"], options=has("option_runs"),
                mixed=has("mixed_runs"), scanner=has("scanner_runs", "id"))
    if exists(c,"automation_run_settings"):
        saved=c.execute("SELECT * FROM automation_run_settings WHERE run=?",(run,)).fetchone()
        if saved:
            result.update(strategy=saved["strategy"],ignore_news=bool(saved["ignore_news"]),
                          supervisor=bool(saved["supervisor"]),risk_overrides=json.loads(saved["risk_overrides"]))
            keys=saved.keys()
            result.update(interval=row["interval"],news_mode="off" if saved["ignore_news"] else "auto",
                          horizon=saved["horizon"] if "horizon" in keys else None,
                          automation_mode=saved["mode"] if "mode" in keys else "legacy",
                          legacy_mode=("mode" not in keys or saved["mode"] == "legacy"),
                          chart_image=bool(saved["chart_image"]) if "chart_image" in keys else False,
                          params=json.loads(saved["params_json"]) if "params_json" in keys and saved["params_json"] else None,
                          exit_profile=json.loads(saved["exit_profile"]) if "exit_profile" in keys and saved["exit_profile"] else None,
                          gate_acknowledged=bool(saved["gate_acknowledged"]) if "gate_acknowledged" in keys else False,
                          selection=saved["selection"] if "selection" in keys else None,
                          # AI trade review was the legacy "openai" mode; auto runs store it explicitly.
                          ai_review=bool(saved["ai_review"]) if "selection" in keys and saved["selection"]
                          else members[0][1]=="openai")
    if exists(c, "standing_versions"):
        vrow = c.execute("SELECT settings FROM standing_versions WHERE run=? ORDER BY version DESC LIMIT 1",
                         (run,)).fetchone()
        if vrow and vrow[0]:
            try:
                vdata = json.loads(vrow[0]) or {}
            except ValueError:
                vdata = {}
            for extra_key in (
                "horizon_mode", "allow_overnight", "option_expiry_cutoff",
                "small_portfolio_options_override", "universe",
                "multi_day_options_sleeve", "ai_target_advisor_enabled",
            ):
                if extra_key in vdata and vdata[extra_key] is not None:
                    result[extra_key] = vdata[extra_key]
    return result


def previous(c,run,symbol):
    row=c.execute("""SELECT j.*,s.snapshot_json FROM paper_automation_jobs j
        JOIN paper_automation_runs r ON r.id=j.run_id
        LEFT JOIN decision_snapshots s ON s.id=j.snapshot_id
        WHERE j.book=? AND j.symbol=? AND j.run_id<>? AND r.replay_start IS NULL AND j.cutoff<=?
        ORDER BY j.cutoff DESC LIMIT 1""",(run["book"],symbol,run["id"],run["started_at"])).fetchone() if exists(c,"decision_snapshots") else None
    if not row:
        return None
    facts=json.loads(row["snapshot_json"])["facts"] if row["snapshot_json"] else {}
    prior={}
    if row["decision_id"]:
        saved=c.execute("SELECT decision_json FROM decisions WHERE id=?",(row["decision_id"],)).fetchone()
        if saved:
            prior=json.loads(saved[0])
    account=facts.get("account") or {}
    contracts=[dict(code=p["symbol"],quantity=p["shares"]) for p in account.get("positions",[])
               if p.get("instrument")=="OPTION" and p["symbol"][:-15].strip()==symbol]
    return dict(previous_shares=account.get("shares"),previous_contracts=contracts,last_cutoff=row["cutoff"],restart=run["started_at"],status=row["status"],
                proposal=prior.get("proposal"),last_close=facts.get("close"),
                last_cash=account.get("cash"),
                outcome=(row["reason"] or prior.get("explanation") or "")[:350])


def summarize(previous,candles,crossovers,interval):
    start=datetime.fromisoformat(previous["last_cutoff"])
    end=datetime.fromisoformat(previous["restart"])
    if interval!="1m":
        return dict(previous,coverage="Gap summary requires one-minute bars.")
    def inside(row):
        t=datetime.fromisoformat(row["timestamp"])
        return start<=t and t+timedelta(minutes=1)<=end
    bars=[b for b in candles if inside(b)]
    signals=[s for s in crossovers if inside(s)]
    result=dict(previous,elapsed_minutes=int((end-start).total_seconds()/60),observed_minutes=len(bars),
                coverage="Recorded completed bars only. Closures and missing data can leave gaps.",
                crossover_count=len(signals),recent_crossovers=signals[-3:])
    if bars:
        last=bars[-1]["close"]
        base=previous["last_close"]
        result.update(first=bars[0]["timestamp"],last=bars[-1]["timestamp"],last_price=last,
                      high=max(b["high"] for b in bars),low=min(b["low"] for b in bars),
                      change_percent=round(100*(float(last)/float(base)-1),4) if base else None)
    return result
