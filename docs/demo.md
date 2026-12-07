# Short demo checklist

All orders stay in SQLite. Keep credentials, notifications and private windows out of any recording.

## Before presenting

1. Start the two [local services](../README.md#setup-and-run). Run `python -m scripts.smoke_test --workstation` and `python -m scripts.smoke_test --voice-auto`. These use disposable data, controlled answers and synthetic audio.
2. Run `python -m scripts.check_demo` for OpenAI model visibility only. Actual model and audio use can incur charges. Check microphone permission, speakers and billing separately when ready.
3. Run `python -m backend.webull AAPL` to check snapshot permission. The last check returned a subscription denial. Use the **Yahoo Finance (archive)** recording for the historical segment and label it clearly. A new checkout has no private market database.

## Walk through the workstation

1. Open **Replay**, choose December 3, 2026 for both dates on the saved AAPL recording, and press **Play**. Stay on **Replay**, pause and use **Indicators → Show SMA markers**. Show the short and long lines and a completed crossover.
2. Open **Backtest** for that day. Show an order, its later fill, ending equity and the zero-cost assumptions. The [two-hour reference](backtesting.md) uses a narrower time range than a whole day.
3. When ready for paid calls, pause on a one-minute replay shortly before a crossover. Start **Paper automation**, then advance one observation at a time across the close. Inspect the saved image, proposed action, reviewer verdict, local checks and fill or skip. Advance to a later eligible observation for a pending order. Stop automation promptly. A model may legitimately decline. **Ask about chart** gives a separate manual analysis.
4. Open **Discuss in chat or by voice** on a saved decision. Ask what evidence supported it and whether it filled. Compare the reply with the ledger. Start voice, grant microphone access, ask two follow-ups and end voice. Check that the microphone turns off.
5. For a future process screencast, show the prompt, changes, a failure and rerun in the verification log, then the clean-checkout result. Identify controlled versus live observations and record any missing access. No live demonstration or recording was made in this session.
