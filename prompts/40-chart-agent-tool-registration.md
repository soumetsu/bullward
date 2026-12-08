# Prompt 40 · Chart agent tool registration

Register a read-only backend agent using the installed OpenAI Agents SDK. Reuse the app's current decision rules and the Ask about chart Decisions API workflow. Register one function tool for explaining labels, strategy, and outcomes, and one for explicitly requested chart assessments. For ambiguous requests, ask whether the user wants a rule explanation or a new assessment.

Capture the chart in the browser and bind it to the backend request. Keep credentials on the backend. Return the actual tool results and errors. Verify tool names, descriptions, input schemas, and connections using controlled responses before adding a chat interface. Report what still needs a live call. Follow CHECK, TAKE ACTION, and VERIFY for any dependency change.
