"""Command-line entry point for the read-only live paper verification tool (backend/live_verify.py).

At the open:   python3 -B -m scripts.live_verify --symbols SPY,QQQ --minutes 45 --interval 1m --wait-for-open \
                   --out .bullward-local/live/report.json
Rehearsal:     python3 -B -m scripts.live_verify --symbols SPY,QQQ --minutes 5 --allow-closed \
                   --out .bullward-local/live/rehearsal.json

Paper only: refuses to start when BULLWARD_LIVE_EXECUTION or SCHWAB_LIVE_ORDERS is set and blocks every order
endpoint. Writes the JSON report and a Markdown summary next to it.

One Schwab streamer login: before a live run it probes http://127.0.0.1:8001 and :8000 /api/health (override with
--app-url, skip with --no-app-check). If a Bullward backend answers it refuses: stop the backend, or restart it with
INVEST_SCHWAB_STREAM=0, then rerun (--allow-app-running overrides with a warning).

Exit 0 pass / pass_with_notes, 1 fail, 2 inconclusive (nothing exercised, or a second Ctrl-C aborted the shutdown)
or a usage / environment error.
"""
from __future__ import annotations

from backend.live_verify import main


if __name__ == "__main__":
    raise SystemExit(main())
