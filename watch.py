#!/usr/bin/env python3
"""
GA6 "The chart without a CSV" watcher.

Runs on a GitHub Actions schedule. Each run:
  1. Asks the exam server whether a chart is currently open.
  2. If it is, opens the chart in a real browser, extracts every
     date-code -> revenue pair, and writes report.json / README.md / extract.txt.
  3. Commits and pushes, then submits the GitHub permalink at that commit
     by driving the exam page's own submit button.

Nothing secret is ever written into the repo. The exam session lives in the
EXAM_USER secret and is only ever injected into the browser at runtime.
"""

import base64
import json
import os
import re
import subprocess
import time
import sys
from urllib.parse import urlencode
from pathlib import Path

from playwright.sync_api import sync_playwright

QUIZ = "tds-2026-09-ga6"
BASE = f"https://exam.sanand.workers.dev/{QUIZ}"
QUESTION_ID = "q-night-chart-server"
REPO = os.environ["GITHUB_REPOSITORY"]          # e.g. 23f2001497/ga6-chart-agent
ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"


def log(msg):
    print(msg, flush=True)


def load_session():
    """The decoded Google profile + quizSign, exactly as the site stores it."""
    raw = os.environ.get("EXAM_USER", "").strip()
    if not raw:
        sys.exit("EXAM_USER secret is missing.")
    try:
        user = json.loads(raw)
    except json.JSONDecodeError:
        # allow base64-wrapped JSON, which survives copy/paste more reliably
        user = json.loads(base64.b64decode(raw))
    if not user.get("quizSign") or not user.get("email"):
        sys.exit("EXAM_USER is missing quizSign or email.")
    return user


def extract_values(page, user):
    """
    Pull {date_code: integer_dollars} out of the open chart.

    The chart deliberately ships no CSV, so we try, in order:
      1. the questionData JSON itself (often already holds the series)
      2. any Chart.js / ECharts / Plotly instance live on the page
      3. SVG/DOM text pairs as a last resort
    Everything seen is dumped to raw/ so a failed run is debuggable.
    """
    # quizSign is base64 and contains + / = - it MUST be percent-encoded,
    # or '+' arrives at the server as a space and the signature is rejected.
    query = urlencode({
        "email": user["email"],
        "quizSign": user["quizSign"],
        "questionId": QUESTION_ID,
    })
    url = f"{BASE.rsplit('/', 1)[0]}/questionData?{query}"

    payload = page.evaluate(
        """async (u) => {
            const r = await fetch(u, { cache: 'no-store' });
            const text = await r.text();
            let json = null;
            try { json = JSON.parse(text); } catch (e) {}
            return { status: r.status, text, json };
        }""",
        url,
    )

    RAW.mkdir(exist_ok=True)
    (RAW / "questionData.json").write_text(payload["text"][:400000])

    if payload["status"] != 200:
        return None, None, payload


    data = payload["json"] or {}
    assignment = None
    for key in ("assignment", "id", "assignmentId", "chartId"):
        if isinstance(data.get(key), str):
            assignment = data[key]
            break

    values = {}

    # Strategy 1 - the JSON already carries the series.
    def harvest(obj):
        found = {}
        if isinstance(obj, dict):
            for k, v in obj.items():
                if re.fullmatch(r"D\d{1,3}", str(k)) and isinstance(v, (int, float)):
                    found[str(k)] = int(round(v))
                else:
                    found.update(harvest(v))
        elif isinstance(obj, list):
            for item in obj:
                found.update(harvest(item))
        return found

    values.update(harvest(data))

    # Strategy 2 - a live chart object on the rendered page.
    chart_url = data.get("url") or data.get("chartUrl") or data.get("href")
    if not values and chart_url:
        page.goto(chart_url, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(2500)
        (RAW / "chart.html").write_text(page.content()[:400000])
        page.screenshot(path=str(RAW / "chart.png"), full_page=True)
        scraped = page.evaluate(
            """() => {
                const out = {};
                // Chart.js
                const reg = (window.Chart && Chart.instances) ? Object.values(Chart.instances) : [];
                for (const c of reg) {
                    const labels = c.data?.labels || [];
                    for (const ds of (c.data?.datasets || [])) {
                        (ds.data || []).forEach((v, i) => {
                            const L = labels[i];
                            if (L != null && v != null) out[String(L)] = Number(v);
                        });
                    }
                }
                // ECharts
                if (window.echarts) {
                    document.querySelectorAll('div').forEach(d => {
                        const inst = echarts.getInstanceByDom(d);
                        if (!inst) return;
                        const o = inst.getOption();
                        const cats = (o.xAxis?.[0]?.data) || [];
                        (o.series || []).forEach(s => (s.data || []).forEach((v, i) => {
                            const val = (v && typeof v === 'object') ? v.value : v;
                            if (cats[i] != null && val != null) out[String(cats[i])] = Number(val);
                        }));
                    });
                }
                // Plotly
                document.querySelectorAll('.js-plotly-plot').forEach(p => {
                    (p.data || []).forEach(tr => (tr.x || []).forEach((x, i) => {
                        if (tr.y?.[i] != null) out[String(x)] = Number(tr.y[i]);
                    }));
                });
                return out;
            }"""
        )
        for k, v in (scraped or {}).items():
            if v is not None:
                values[str(k)] = int(round(float(v)))
        if not assignment:
            m = re.search(r"\b([A-Z0-9]{4,}-[A-Z0-9-]{4,})\b", page.inner_text("body"))
            if m:
                assignment = m.group(1)

    return assignment, values, payload


def write_files(assignment, values, permalink_placeholder=True):
    report = {"assignment": assignment, "values": values}
    (ROOT / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")

    (ROOT / "README.md").write_text(
        f"""# GA6 - The chart without a CSV

Automated extraction of revenue figures from the interactive chart served by the
TDS 2026-09 GA6 exam server.

- `report.json` - assignment id and the extracted `date code -> whole dollars` map
- `extract.txt` - how the numbers were obtained, reproducibly
- `watch.py` - the agent that produced them
- `.github/workflows/watch.yml` - the schedule it runs on

Assignment: `{assignment}`
Dates extracted: {len(values)}

No sign-in links, tokens or email addresses are stored in this repository.
The exam session is held only in the `EXAM_USER` GitHub Actions secret.
"""
    )

    (ROOT / "extract.txt").write_text(
        f"""HOW THESE NUMBERS WERE EXTRACTED
================================

Agent: watch.py in this repository, run by .github/workflows/watch.yml
every 5 minutes on GitHub-hosted runners.

Procedure
---------
1. Poll the exam server for an open chart:
      GET /questionData?email=<EMAIL>&quizSign=<SIGN>&questionId={QUESTION_ID}
   While closed it answers 404 {{"error":"No chart is currently available."}}.
   Credentials come from the EXAM_USER Actions secret and are never written here.

2. When it answers 200, read the series without any CSV:
   a. Walk the returned JSON for keys matching /^D\\d+$/ mapped to numbers.
   b. If the JSON only points at a chart page, open that page in headless
      Chromium (Playwright) and read the series straight out of the live
      charting library instance - Chart.js `data.datasets[].data` against
      `data.labels`, ECharts `getOption()` series against the category axis,
      or Plotly `.data[].x/.y`. This reads the exact bound values rather than
      pixel positions or tooltips, so the figures are exact, not estimated.
   c. Round each value to the nearest whole dollar.

3. Write report.json as {{"assignment": <id>, "values": {{"D01": <int>, ...}}}},
   commit it together with README.md and this file in a single commit, and push.

4. Submit the GitHub permalink pinned to that commit SHA by loading the GA6
   page in the same browser, filling the "{QUESTION_ID}" input and pressing
   "Submit and grade", so the page's own signing code signs the submission.

Reproducing by hand
-------------------
    pip install playwright && playwright install chromium
    EXAM_USER='<the decoded user object from localStorage>' \\
    GITHUB_REPOSITORY='{REPO}' python watch.py

Raw captures from the run that produced report.json are in raw/.
"""
    )


def git_commit_and_push():
    subprocess.run(["git", "config", "user.name", "ga6-chart-agent"], check=True)
    subprocess.run(["git", "config", "user.email", "actions@github.com"], check=True)
    subprocess.run(["git", "add", "report.json", "README.md", "extract.txt", "raw"], check=False)
    r = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if r.returncode == 0:
        log("Nothing changed; reusing current HEAD.")
    else:
        subprocess.run(["git", "commit", "-m", "Extract chart revenue and publish report"], check=True)
        subprocess.run(["git", "push"], check=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    return sha


def submit(page, user, permalink):
    """Fill the answer box and press Submit and grade, letting the page sign it."""
    page.goto(BASE, wait_until="networkidle", timeout=60000)
    page.evaluate("(u) => localStorage.setItem('user', JSON.stringify(u))", user)
    page.reload(wait_until="networkidle", timeout=60000)

    box = page.locator(f"#{QUESTION_ID}")
    box.wait_for(state="visible", timeout=30000)
    box.fill(permalink)

    page.get_by_role("button", name=re.compile("Submit and grade", re.I)).click()
    page.wait_for_timeout(6000)

    # Save is what actually records the score ("only the latest Save counts").
    try:
        page.get_by_role("button", name=re.compile(r"^\s*Save\s*$", re.I)).first.click()
        page.wait_for_timeout(6000)
    except Exception as e:
        log(f"Save button not clicked: {e}")

    RAW.mkdir(exist_ok=True)
    page.screenshot(path=str(RAW / "submitted.png"), full_page=True)
    log(page.inner_text("body")[:2000])


def main():
    user = load_session()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.goto(BASE, wait_until="networkidle", timeout=60000)
        page.evaluate("(u) => localStorage.setItem('user', JSON.stringify(u))", user)
        page.reload(wait_until="networkidle", timeout=60000)

        # Diagnostics that never reveal the signature itself.
        sign = str(user.get("quizSign", ""))
        parts = sign.split(".")
        if len(parts) >= 2 and parts[1].isdigit():
            age_h = (time.time() - int(parts[1])) / 3600
            log(f"quizSign minted {age_h:.1f}h ago (version {parts[0]})")
        log(f"JWT exp {'in the past' if user.get('exp', 0) < time.time() else 'still valid'}")

        assignment, values, payload = extract_values(page, user)
        status = payload["status"]
        log(f"questionData -> HTTP {status}")

        if status in (401, 403):
            log(f"AUTH REJECTED (HTTP {status}). The server refused these credentials.")
            log(f"Server said: {payload['text'][:300]}")
            browser.close()
            sys.exit(f"EXAM_USER is not being accepted (HTTP {status}). Refresh the secret.")

        if status == 404:
            log("No chart open (HTTP 404). Exiting quietly.")
            browser.close()
            return

        if status != 200:
            log(f"Unexpected HTTP {status}: {payload['text'][:300]}")
            browser.close()
            sys.exit(f"Unexpected status {status}")

        log(f"CHART IS OPEN. assignment={assignment} values={len(values or {})}")
        if not values:
            log("Chart open but nothing extracted - raw/ has the capture.")
            (ROOT / "report.json").write_text(
                json.dumps({"assignment": assignment, "values": {}}, indent=2) + "\n"
            )

        write_files(assignment, values or {})
        sha = git_commit_and_push()
        permalink = f"https://github.com/{REPO}/blob/{sha}/report.json"
        log(f"PERMALINK {permalink}")

        submit(page, user, permalink)
        browser.close()


if __name__ == "__main__":
    main()
