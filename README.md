# GA6 - The chart without a CSV

Agent that watches the TDS 2026-09 GA6 exam server for the chart question,
extracts the revenue figures, publishes `report.json`, and submits the
permalink - unattended, on GitHub's runners.

`report.json`, `README.md` and `extract.txt` are rewritten by the agent at the
moment the chart opens.

No sign-in links, tokens or email addresses live in this repository.
The exam session is held only in the `EXAM_USER` Actions secret.
