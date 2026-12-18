# Prompt 76 — Durable services and reload fix, training folder review, account sign-up and onboarding

Date: December 17, 2026

Owner prompt (via `/orchestration`):

> Run multiple agents for these. Ultracode is active. I would prefer higher models for development or anything open ended (but pick each one that is relevant). Usage right now for each available model: Codex: 5hr at 0%, weekly at 16%. Claude: 5hr at 13%, weekly at 66%. Antigravity: 5hr at 58%, weekly at 85%; beware. Before working on these tasks, find and use existing file(s), if there are any (such as handoffs or something else related), to write down all these tasks, and their progress. After each milestone that you will determine, update it.
>
> Pick a model (or this one) to fix these bugs. There is a background command in the background; either help it finish or close it. [Screenshot: Orca browser on `127.0.0.1:5175?source=automation` showing "Nothing is running on 127.0.0.1:5175 yet — ERR_CONNECTION_REFUSED".] There is also another same error with the front end when reloading. Address the issue cause, and fix it so that it works while reloading, having multiple instances of it open (such as with orca-browser, or regular browser). I recently got a notification on webull stating that OpenAI was trying to use my API, and i did not see it until now. Consider this, and prompt me if needed.
>
> Use another lighter model for this (or this one): Review the folder named "training". It should contain things about the algorithm and with ai usage. Analyze if it is still relevant and can be implemented, or is outdated/already implemented. If so, create a folder called "archive", where future AI agents and models will ignore it unless EXPLICITLY stated to (and if it doesn't need to be used/looked at, but doesn't need to be deleted either). In the future, you can put anything else in here when applicable.
>
> In another model (or this one): Make the "account" system (user login and password, in which one account can contain multiple portfolios) more usable, with an entire "sign up" screen, and a welcome screen that prompts the user to select their needs (such as time horizon, any existing experience, any existing brokerages, and more that you should decide and implement). Have these preferences be able to be saved for each account. Make this rudimentary for now, as this will be expanded on later, especially for the accounts and especially since the database is only local, and not on my proxmox lab yet (or cloud service). For the front end as well, improve all pages' UX/UI that include switching accounts (such as the paper trade, or positions tab), to better interpret/switch between them. Also, in positions, include the ability to choose all portfolios (in the same dropdown menu or other UI function).

## Coordinator plan

| Task | Worker | Worktree |
| --- | --- | --- |
| A. Durable services, reload and multi-tab fix, Webull token-request audit | Codex (gpt-5.6-sol, high) | child `svc-reload` |
| B. Review `training/`, create `archive/` | Claude Sonnet 5.5 (lighter) | child `training-archive` |
| C. Accounts: sign-up, sign-in, onboarding preferences, portfolio switching, Positions "All portfolios" | Codex (gpt-5.6-sol, high) | child `accounts-onboarding` |
| Review | Claude Opus 5.5 (coordinator) reads each diff before merge | main |

Antigravity is not used this round (weekly usage at 85%).

## Follow-up (same session)

> I've left it unanswered. To clarify, it says that the webull acc linked to (my number) is currently being accessed using the open api. i think i saw open, and thought it meant openai.
>
> Remove the old/outdated agents.md.
