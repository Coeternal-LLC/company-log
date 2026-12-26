"""Health check: asks each office for /health and keeps one GitHub issue open per office while
it is down. Run every 10 minutes by health.yml (started by the outside scheduler).

- An office counts as down only after every attempt fails (no answer, an HTTP error, or ok not
  true), so one slow response does not page anyone.
- Down and no open issue: open one, labeled "down", titled "Down: <name>". GitHub notifies
  everyone watching the repo.
- Up and an issue is open: comment with how long it was down, and close it.
- The status page (docs/index.html) reads these issues, so it needs nothing committed.
- Staging is not watched: it sleeps when idle, so being unreachable is normal there. A failed
  staging-idle run in director-office is its down alert.
Stdlib only. Needs GITHUB_TOKEN and GITHUB_REPOSITORY (both set in Actions).
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "watch" / "health.json").read_text())
API = "https://api.github.com"


def now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def check(url: str) -> str:
    """Returns "" if healthy, else what went wrong."""
    problems = []
    for attempt in range(CFG["attempts"]):
        if attempt:
            time.sleep(CFG["retry_wait_s"])
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "coeternal-health"})
            with urllib.request.urlopen(req, timeout=CFG["timeout_s"]) as r:
                body = json.loads(r.read(64 * 1024) or b"{}")
            if body.get("ok") is True:
                return ""
            problems.append("answered but not ok: " + json.dumps(body)[:200])
        except urllib.error.HTTPError as e:
            problems.append(f"HTTP {e.code}")
        except Exception as e:  # timeouts, DNS, TLS, refused connections, bad JSON
            problems.append(f"{type(e).__name__}: {e}"[:200])
    return "; ".join(problems)


def gh(method: str, path: str, body=None):
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                                          "Accept": "application/vnd.github+json", "User-Agent": "coeternal-health",
                                          "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    label = CFG["label"]
    try:
        gh("POST", f"/repos/{repo}/labels", {"name": label, "color": "D93F0B",
                                             "description": "An office is not answering its health check"})
    except urllib.error.HTTPError as e:
        if e.code != 422:  # 422: the label already exists
            raise
    open_issues = gh("GET", f"/repos/{repo}/issues?state=open&labels={label}&per_page=100") or []
    summary = []
    for t in CFG["targets"]:
        title = "Down: " + t["name"]
        issue = next((i for i in open_issues if i["title"] == title), None)
        problem = check(t["url"])
        stamp = now().strftime("%Y-%m-%d %H:%M UTC")
        if problem and not issue:
            gh("POST", f"/repos/{repo}/issues", {"title": title, "labels": [label], "body":
               f"The {t['name']} ({t['about']}) did not answer its health check at {stamp}, "
               f"after {CFG['attempts']} attempts {CFG['retry_wait_s']} s apart.\n\n"
               f"Checked: {t['url']}\n\nWhat went wrong: `{problem}`\n\n"
               "This issue closes itself when the office answers again. If it stays open, look at the "
               "office's CVM in the Phala dashboard and its latest deploy run."})
            summary.append(f"{t['name']}: DOWN (opened issue): {problem}")
        elif problem:
            summary.append(f"{t['name']}: still down (issue #{issue['number']}): {problem}")
        elif issue:
            opened = datetime.datetime.fromisoformat(issue["created_at"].replace("Z", "+00:00"))
            mins = int((now() - opened).total_seconds() // 60)
            gh("POST", f"/repos/{repo}/issues/{issue['number']}/comments",
               {"body": f"Answering again at {stamp}, about {mins // 60} h {mins % 60} min after this issue opened."})
            gh("PATCH", f"/repos/{repo}/issues/{issue['number']}", {"state": "closed", "state_reason": "completed"})
            summary.append(f"{t['name']}: back up (closed issue #{issue['number']})")
        else:
            summary.append(f"{t['name']}: up")
    print("\n".join(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
