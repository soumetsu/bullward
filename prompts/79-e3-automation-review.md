# Prompt 79 E3 — Review fixes for strategy selection and pause/resume

Apply the Prompt 78 E and Prompt 79 E2 review findings on current main. Preserve first-candle entry parity with the walk-forward scorecards. Work with local paper simulation and sandbox fixtures. Leave schema v10 for coordinator renumbering and leave all changes uncommitted.

- Freeze the exact order in Python before review. Fence entries across a portfolio and ticker, and use the protective position claim for deterministic managed reversals.
- Coordinate Pause and Webull dispatch. Protect each reported partial fill and cancel the unfilled remainder independently. Share the exchange-calendar 0DTE cutoff across the entry, exit, and feasibility paths.
- Preserve the entry strategy variant, guard paid preview by portfolio, and revalidate selection evidence and confirmations. Derive and persist the real shortlist and last pick time.
- Bound live candle history. Suppress stale actions after resume and isolate startup recovery failures. Restore a saved fixed strategy through an explicit action and remove the legacy automation glyph.
- Verify with temporary databases, mocked providers, the targeted regressions, full pytest, Node tests, the Vite build, and the isolated browser SmokeTest at desktop width and 390px in both themes. Record open findings for coordinator review.
