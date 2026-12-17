# Prompt 74 · Dashboard markets and Webull strategies

Owner feedback from the local dashboard on December 17, 2026:

1. Replace unavailable Markets cards with the application's existing quote APIs. Add an Edit feature that can choose dashboard cards ranging from stock prices to paper portfolio values.
2. Change the dashboard paper-portfolio label from “Since import” to “Daily.”
3. Remove the Webull PaperTrade restriction to OpenAI + SMA where safe, and improve the available strategy/signal choices.

Implementation boundaries:

- Keep automated evaluation, risk sizing, quote gates, exits and order routing in the backend.
- Keep options on their separately reviewed OpenAI contract-selection path.
- Do not place production orders; Webull execution remains the linked paper sandbox.
- Reuse Schwab quotes with Webull fallback and device-local browser preferences for dashboard card selection.
