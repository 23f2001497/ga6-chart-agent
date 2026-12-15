#!/usr/bin/env python3
"""
GA6 "The chart without a CSV" watcher - continuous polling edition.

GitHub's cron is unreliable: a */5 schedule delivered about one run every
17 hours in practice. So instead of relying on being started often, this
process STAYS ALIVE and polls every 30 seconds for just under GitHub's
six-hour job ceiling, then exits so the next run takes over.

Each poll:
  404 -> no chart open, sleep and poll again
  200 -> chart is open: extract the series, write report.json / README.md /
         extract.txt, commit, push, and submit the permalink at that commit
  403 -> credentials rejected; fail loudly so the log says so

Nothing secret is written into the repo. The exam session lives in the
EXAM_USER secret and is only ever injected into the browser at runtime.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

from playwright.sync_api import sync_playwright

QUIZ = "tds-2026-09-ga6"
ORIGIN = "https://exam.sanand.workers.dev"
BASE = f"{ORIGIN}/{QUIZ}"
QUESTION_ID = "q-night-chart-server"
REPO = os.environ.get("GITHUB_REPOSITORY", "")
ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"
STATE = ROOT / "submitted.json"

POLL_SECONDS = 30
# GitHub hard-kills a job at 6h. Leave room to hand off cleanly.
MAX_RUNTIME = int(os.environ.get("MAX_RUNTIME_SECONDS", 5 * 3600 + 40 * 60))
HEARTBEAT_EVERY = 20  # log roughly every 10 minutes while idle


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_session():
    raw = os.environ.get("EXAM_USER", "").strip()
    if not raw:
        sys.exit("EXAM_USER secret is missing.")
    user = json.loads(raw)
    if not user.get("quizSign") or not user.get("email"):
        sys.exit("EXAM_USER is missing quizSign or email.")
    sign = str(user["quizSign"])
    parts = sign.split(".")
    if len(parts) >= 2 and parts[1].isdigit():
        log(f"quizSign minted {(time.time() - int(parts[1])) / 3600:.1f}h ago")
    return user


def prime(page, user):
    """Load the exam origin and install the session into localStorage."""
    page.goto(BASE, wait_until="domcontentloaded", timeout=60000)
    page.evaluate("(u) => localStorage.setItem('user', JSON.stringify(u))", user)
    page.reload(wait_until="domcontentloaded", timeout=60000)


def question_url(user):
    # quizSign is base64: it contains + / = and MUST be percent-encoded,
    # or '+' reaches the server as a space and the signature is rejected.
    return f"{ORIGIN}/questionData?" + urlencode({
        "email": user["email"],
        "quizSign": user["quizSign"],
        "questionId": QUESTION_ID,
    })


def poll_once(page, user):
    return page.evaluate(
        """async (u) => {
            const r = await fetch(u, { cache: 'no-store' });
            const text = await r.text();
            let json = null;
            try { json = JSON.parse(text); } catch (e) {}
            return { status: r.status, text, json };
        }""",
        question_url(user),
    )


def already_submitted(assignment):
    if not STATE.exists():
        return False
    try:
        return json.loads(STATE.read_text()).get("assignment") == assignment
    except Exception:
        return False


def harvest(obj):
    """Pull every {date_code: number} pair out of arbitrary nested JSON."""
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


def scrape_rendered_chart(page, url):
    """Read the series straight out of whichever charting library is live."""
    page.goto(url, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(3000)
    RAW.mkdir(exist_ok=True)
    (RAW / "chart.html").write_text(page.content()[:400000])
    try:
        page.screenshot(path=str(RAW / "chart.png"), full_page=True)
    except Exception:
        pass
    return page.evaluate(
        """() => {
            const out = {};
            const reg = (window.Chart && Chart.instances) ? Object.values(Chart.instances) : [];
            for (const c of reg) {
                const labels = c.data?.labels || [];
                for (const ds of (c.data?.datasets || [])) {
                    (ds.data || []).forEach((v, i) => {
                        const L = labels[i];
                        if (L != null && v != null) out[String(L)] = Number(v?.y ?? v);
                    });
                }
            }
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
            document.querySelectorAll('.js-plotly-plot').forEach(p => {
                (p.data || []).forEach(tr => (tr.x || []).forEach((x, i) => {
                    if (tr.y?.[i] != null) out[String(x)] = Number(tr.y[i]);
                }));
            });
            // last resort: any global that looks like a series
            for (const key of Object.keys(window)) {
                try {
                    const v = window[key];
                    if (v && typeof v === 'object' && !Array.isArray(v)) {
                        for (const [k2, v2] of Object.entries(v)) {
                            if (/^D\\d{1,3}$/.test(k2) && typeof v2 === 'number') out[k2] = v2;
                        }
                    }
                } catch (e) {}
            }
            return out;
        }"""
    )


def extract(page, payload):
    RAW.mkdir(exist_ok=True)
    (RAW / "questionData.json").write_text(payload["text"][:400000])
    data = payload["json"] or {}

    assignment = None
    for key in ("assignment", "id", "assignmentId", "chartId", "assignment_id"):
        if isinstance(data.get(key), str):
            assignment = data[key]
            break

    values = harvest(data)

    chart_url = data.get("url") or data.get("chartUrl") or data.get("href") or data.get("chart")
    if not values and isinstance(chart_url, str):
        if chart_url.startswith("/"):
            chart_url = ORIGIN + chart_url
        log(f"No inline series; opening chart page {chart_url}")
        scraped = scrape_rendered_chart(page, chart_url) or {}
        for k, v in scraped.items():
            if v is not None:
                try:
                    values[str(k)] = int(round(float(v)))
                except (TypeError, ValueError):
                    pass
        if not assignment:
            m = re.search(r"\b([A-Z0-9]{3,}[-_][A-Z0-9\-_]{3,})\b", page.inner_text("body"))
            if m:
                assignment = m.group(1)

    return assignment, values


def write_files(assignment, values):
    (ROOT / "report.json").write_text(
        json.dumps({"assignment": assignment, "values": values}, indent=2, sort_keys=True) + "\n"
    )
    (ROOT / "README.md").write_text(
        f"""# GA6 - The chart without a CSV

Revenue figures extracted from the interactive chart served by the TDS
2026-09 GA6 exam server, by an agent running continuously on GitHub Actions.

- `report.json` - assignment id and the `date code -> whole dollars` map
- `extract.txt` - how the numbers were obtained, reproducibly
- `watch.py` - the agent that produced them

Assignment: `{assignment}`
Dates extracted: {len(values)}

No sign-in links, tokens or email addresses are stored in this repository.
The exam session is held only in the `EXAM_USER` Actions secret.
"""
    )
    (ROOT / "extract.txt").write_text(
        f"""HOW THESE NUMBERS WERE EXTRACTED
================================

Agent: watch.py in this repository, run by .github/workflows/watch.yml on
GitHub-hosted runners. Each run stays alive and polls every {POLL_SECONDS}
seconds for just under six hours, then hands off to the next run, so the
chart is caught whenever it opens.

Procedure
---------
1. Poll the exam server for an open chart:
      GET /questionData?email=<EMAIL>&quizSign=<SIGN>&questionId={QUESTION_ID}
   Closed, it answers 404 {{"error":"No chart is currently available."}}.
   Credentials come from the EXAM_USER Actions secret and are never written
   here. The quizSign is base64 and contains '+', '/' and '=', so the query
   string is built with urlencode - a raw '+' would arrive as a space and the
   signature would be rejected with 403.

2. When it answers 200, read the series without any CSV:
   a. Walk the returned JSON for keys matching /^D\\d+$/ mapped to numbers.
   b. If the JSON only points at a chart page, open that page in headless
      Chromium and read the series straight out of the live charting library
      instance - Chart.js `data.datasets[].data` against `data.labels`,
      ECharts `getOption()` series against the category axis, or Plotly
      `.data[].x/.y`. This reads the exact bound values rather than pixel
      positions or tooltip text, so the figures are exact, not estimated.
   c. Round each value to the nearest whole dollar.

3. Write report.json as {{"assignment": <id>, "values": {{"D01": <int>, ...}}}},
   commit it with README.md and this file in a single commit, and push.

4. Submit the GitHub permalink pinned to that commit SHA by loading the GA6
   page in the same browser and pressing "Submit and grade", so the page's
   own code signs the submission (it signs with RSA-OAEP over a SHA-256
   digest; letting the page do it avoids reimplementing that).

Reproducing by hand
-------------------
    pip install playwright && playwright install chromium
    EXAM_USER='<the user object from localStorage on the GA6 page>' \\
    GITHUB_REPOSITORY='{REPO}' MAX_RUNTIME_SECONDS=120 python watch.py

Raw captures from the run that produced report.json are in raw/.
"""
    )


def commit_and_push(assignment):
    STATE.write_text(json.dumps({"assignment": assignment, "at": time.time()}, indent=2) + "\n")
    subprocess.run(["git", "config", "user.name", "ga6-chart-agent"], check=True)
    subprocess.run(["git", "config", "user.email", "actions@github.com"], check=True)
    subprocess.run(["git", "add", "-A"], check=False)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode != 0:
        subprocess.run(["git", "commit", "-m", f"Chart {assignment}: extract revenue and publish report"], check=True)
        subprocess.run(["git", "push"], check=False)
    return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def submit(page, user, permalink):
    prime(page, user)
    box = page.locator(f"#{QUESTION_ID}")
    box.wait_for(state="visible", timeout=30000)
    box.fill(permalink)
    page.get_by_role("button", name=re.compile("Submit and grade", re.I)).click()
    page.wait_for_timeout(8000)
    try:
        page.get_by_role("button", name=re.compile(r"^\s*Save\s*$", re.I)).first.click()
        page.wait_for_timeout(8000)
    except Exception as e:
        log(f"Save button not clicked: {e}")
    RAW.mkdir(exist_ok=True)
    try:
        page.screenshot(path=str(RAW / "submitted.png"), full_page=True)
    except Exception:
        pass
    body = page.inner_text("body")
    m = re.search(r"Best score:\s*[\d.]+", body)
    log(f"After submit -> {m.group(0) if m else 'no score line found'}")


def handle_open_chart(page, user, payload):
    assignment, values = extract(page, payload)
    log(f"CHART OPEN. assignment={assignment} values={len(values)}")
    if not values:
        log("Chart open but nothing extracted - raw/ holds the capture.")
    if assignment and already_submitted(assignment):
        log(f"Already submitted {assignment}; not resubmitting.")
        return
    write_files(assignment, values)
    sha = commit_and_push(assignment)
    permalink = f"https://github.com/{REPO}/blob/{sha}/report.json"
    log(f"PERMALINK {permalink}")
    submit(page, user, permalink)


def main():
    user = load_session()
    stop_at = time.time() + MAX_RUNTIME
    log(f"Watching until {time.strftime('%H:%M:%S', time.localtime(stop_at))} "
        f"({MAX_RUNTIME // 60} min), polling every {POLL_SECONDS}s")

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        prime(page, user)

        n = 0
        while time.time() < stop_at:
            n += 1
            try:
                payload = poll_once(page, user)
            except Exception as e:
                log(f"Poll error ({e}); re-priming the page.")
                try:
                    prime(page, user)
                except Exception as e2:
                    log(f"Re-prime failed: {e2}")
                time.sleep(POLL_SECONDS)
                continue

            status = payload["status"]

            if status == 404:
                if n % HEARTBEAT_EVERY == 1:
                    log(f"poll #{n}: no chart open")
                time.sleep(POLL_SECONDS)
                continue

            if status in (401, 403):
                log(f"AUTH REJECTED (HTTP {status}): {payload['text'][:200]}")
                browser.close()
                sys.exit("EXAM_USER rejected. Refresh the secret.")

            if status == 200:
                try:
                    handle_open_chart(page, user, payload)
                except Exception as e:
                    log(f"Handling the open chart failed: {e}")
                    RAW.mkdir(exist_ok=True)
                    (RAW / "error.txt").write_text(repr(e))
                # keep watching: the window may still be open and best score counts
                time.sleep(POLL_SECONDS)
                continue

            log(f"Unexpected HTTP {status}: {payload['text'][:200]}")
            time.sleep(POLL_SECONDS)

        log(f"Shift over after {n} polls. Handing off to the next run.")
        browser.close()


if __name__ == "__main__":
    main()
