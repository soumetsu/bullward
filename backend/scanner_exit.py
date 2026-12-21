"""Verify exclusive local ledger ownership before a deterministic scanner sell."""

from datetime import datetime


def owned(connection, job, instrument, code, *, target=None, order_id=None):
    from .paper import position
    from .venues import linked

    if linked(connection, job["book"]):
        return None
    rows = connection.execute(
        """SELECT p.*, f.ref AS last_fill FROM automation_positions p
           JOIN scanner_last_fill f ON f.book=p.book AND f.code=p.code AND f.instrument=p.instrument
           WHERE p.book=? AND p.symbol=? AND p.code=? AND p.instrument=?
           AND p.status IN ('pending','open','exiting','error')""",
        (job["book"], job["symbol"], code, instrument),
    ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    if (row["run"] != job["run_id"] or row["venue"] != "local" or row["exit_state"] is not None
            or row["quantity"] <= 0 or not row["opened_at"]
            or datetime.fromisoformat(row["opened_at"]) > datetime.fromisoformat(job["cutoff"])):
        return None
    if not connection.execute(
        "SELECT 1 FROM paper_automation_jobs WHERE id=? AND run_id=? AND book=? AND symbol=?",
        (row["entry_job"], job["run_id"], job["book"], job["symbol"]),
    ).fetchone():
        return None
    if target is None:
        if row["status"] != "open":
            return None
    elif (row["id"], row["status"], row["exit_order"]) != (target, "exiting", order_id):
        return None

    if instrument == "stock":
        held = position(connection, job["book"], code)["shares"]
        entry = connection.execute(
            """SELECT o.quantity FROM paper_orders o JOIN paper_automation_jobs j ON j.order_id=o.id
               WHERE o.id=? AND o.account_id=? AND o.symbol=? AND o.side='buy' AND o.status='filled' AND j.id=?""",
            (row["entry_order"], job["book"], code, row["entry_job"]),
        ).fetchone()
        if row["last_fill"] != str(row["entry_order"]) or connection.execute(
            """SELECT 1 FROM paper_orders WHERE account_id=? AND symbol=? AND status='pending' AND id<>?""",
            (job["book"], code, order_id or 0),
        ).fetchone():
            return None
    else:
        contract = connection.execute(
            "SELECT qty FROM contracts WHERE book=? AND code=?", (job["book"], code),
        ).fetchone()
        held = contract["qty"] if contract else 0
        entry = connection.execute(
            """SELECT qty FROM tickets WHERE id=? AND book=? AND code=? AND side='BUY' AND status='filled' AND job=?""",
            (row["entry_ref"], job["book"], code, row["entry_job"]),
        ).fetchone()
        if row["last_fill"] != row["entry_ref"]:
            return None
    return row if entry and held == entry[0] == row["quantity"] else None


def target_for_job(connection, job_id):
    row = connection.execute("SELECT position FROM scanner_exit_targets WHERE job=?", (job_id,)).fetchone()
    return row[0] if row else None
