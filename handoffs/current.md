# Current project state

December 21, 2026 · Bullward trading workstation, checkout root `.`.

- **Branch & sync:** `main` is committed, pushed, and synchronized with `origin/main` (integration commit `082bcc1` + this rollout record). Working tree is clean. `autotrade_backend.md` is preserved untouched at repo root for the next development session.
- **Services & live databases:** `bullward-backend-8001.service` (PID 614029) and `bullward-frontend-5175.service` (PID 614071) are healthy on `127.0.0.1:8001` and `127.0.0.1:5175`, running `main` on schema **v13** (`primary` 64 tables, `bars` 3 tables; `quick_check=ok`, `foreign_key_check=0`). HTTP 200 verified for `/api/health`, `/`, proxied `/api/health`, and proxied `/api/ai/providers`.
- **Pre-v13 backups & restore step:**
  - `.bullward-local/backups/market-observations.pre-p86-v9.sqlite3` (3,969,687,552 bytes, v9, `quick_check=ok`, `fk=0`)
  - `.bullward-local/backups/market-observations.pre-p86-v9.paper-bars.sqlite3` (40,960 bytes, v9, `quick_check=ok`, `fk=0`)
  - To roll back to v9: `python -m scripts.services stop`, copy both `.pre-p86-v9` files over `backend/data/market-observations.sqlite3*` (removing `-wal`/`-shm`), check out `362a593`, and run `python -m scripts.services start`.
- **Integrated & verified:** combines Prompts 84–85 (`main`) with `soumetsu/p83-integration` (DeepSeek/OpenAI routing v10, scanner membership v11, auto strategy selection & pause/resume v12, standing automation & portfolio indicators v13, historical Demo, scalp/Webull safety, Gemini High fixes #2/#4/#5), Gemini Finding #3, and all 6 Codex cross-model review findings. Full pytest **1,334 passed + 283 subtests**, Node **189 passed**, Vite **144 modules**, Brave SmokeTests (`--workstation`, `--demo`, `--standing`) passed. See [verification](../docs/verification.md).
- **Remaining unmerged work elsewhere (preserved, not deleted):** `soumetsu/p79-compare-ux` (27 uncommitted paths on `b26fc52`, deferred pending F2 review fixes); legacy/superseded worktrees (`p78-deepseek`, `p78-auto-strategy`, `p83-demo`, `p83-portfolio`, `p83-integration`, `Prompt-Planning`, `Proxmox`, `pre-autotrade-integration`) and stashes (`d3-rebase`, `e3-rebase`) remain intact for later cleanup.
- **Next step:** start a fresh development session using [autotrade_backend.md](../autotrade_backend.md).

Read [unfinished work](unfinished.md) for deferred items and verification gaps.
