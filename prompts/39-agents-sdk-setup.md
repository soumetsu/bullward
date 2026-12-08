# Prompt 39 · Agents SDK dependency setup

Prepare the existing backend Python environment using CHECK, TAKE ACTION, and VERIFY. The original request specified `openai-agents==0.24.0` and `openai==3.52.0`. After reviewing newer releases, the student selected `openai-agents==0.26.0` and approved proceeding with `openai==3.52.0`. Ask about chart already exists. The student reports adding funds to the OpenAI project.

- CHECK the project instructions and dependency files, backend interpreter and environment, installed versions, baseline `pip check`, and compatibility of the requested pins.
- TAKE ACTION after student approval. Present the exact install command, target, and file changes. Reuse the existing environment and record the two pins in the backend manifest after installation. Get approval for package replacements needed to resolve a conflict.
- VERIFY `AsyncOpenAI`, `Agent`, `Runner`, and `function_tool` with the backend interpreter. Print the installed versions, repeat `pip check`, and record actual commands, results, remaining conflicts, and restart requirements.
