# Prompt 41 · Chart agent chat panel

Connect a workstation chat panel to the backend SDK agent. Let users explain decision rules or assess the chart on screen. Capture the chart when the message is sent. For an unclear message such as “Should I wait?”, ask the user to choose between a rule explanation and a chart assessment. Proceed with clear requests.

Show the assistant response and expandable tool results with the ticker, chart time, choice, and any probability the provider returned. Use the same result for the chart preview and chat. Keep delayed results off a different ticker or snapshot. Rule explanations must skip chart assessment. Verify rule lookup, chart assessment, ambiguity, and tool failure in the running app. Keep credentials on the backend and leave trading actions outside this task.
