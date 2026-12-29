# Prompt 95: Bullward's own chart engine

## Owner request (December 29, 2026)

> Right now i am using trading view's chart. Would it be feasible to build our own chart, using claude/other model?

> More features, trading capabilities, better performance/responsiveness, and also better ways to show things/show positions, even with automation (and not just the user selecting an indicator). Capability for it to not just be used in the main dashboard area.

> Yes, proceed, build, and fully implement it. Keep the tradingView chart, and make sure everything else is functional.

## Scope agreed in chat

1. **Core engine (`frontend/src/chart/`)**: a dependency-free HTML5 Canvas 2D renderer kept out of Vue reactivity. Index-based time axis
   (no blank overnight or weekend gaps), linear and log price scales, HiDPI rendering, a base layer and a separate overlay layer for the
   crosshair and drag previews, cursor-anchored zoom, drag pan with inertia, price-axis and time-axis scaling, conflation when zoomed far out,
   candles, volume, line and histogram indicators in their own panes, markers, screenshots.
2. **Drop-in parity**: same props, events and methods as `CandleChart.vue` (`resetView`, `visibleRange`, `screenshot`, lazy older candles,
   hover and select), so the main chart, pop-outs, Demo mode and the chart capture keep working.
3. **Keep TradingView**: `lightweight-charts` stays. A chart-engine switch chooses Bullward or TradingView and is remembered in the browser.
4. **Positions and automation on the chart without toggling indicators**: average-cost line with open P&L, working paper orders, fill markers,
   automation entry, active stop, target and trailing stop with risk and reward zones, flatten time, extended-hours shading.
5. **Trading on the chart (paper only)**: right-click to stage a buy or sell limit or stop order at a price with a confirmation step, drag a working
   manual paper order to a new price (confirm, then the existing modify route), cancel a working order, close a position. Automation-owned orders
   are shown read-only. LIVE, replay and Webull PaperTrade charts get no chart trading.
6. **Drawing tools**: horizontal line, trend line, box, Fibonacci retracement, measure, saved per ticker in the browser.
7. **Reusable outside the dashboard**: a self-loading symbol chart used in the Automation desk positions panel and the Trade Analyzer, and Bullward
   line charts for Compare and Standing Automation.

## Rules that apply

- `AGENTS.md`: browser is a stateless observer; chart orders go through the existing paper routes and server-side gates; no LIVE order path;
  no new dependencies; node tests for the pure engine math; Vite build; SmokeTest for UI flows; cross-model review before merging to `main`.
