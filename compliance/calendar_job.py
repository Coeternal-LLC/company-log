"""Compliance calendar: turns the company's obligations into GitHub issues ahead of each date, and
closes an issue only when a proof's evidence checks out. Run daily by compliance.yml.

Where obligations come from:
- compliance/obligations.json: seeded by Word, changed by pull request
- the record: the manager's successful add_obligation and update_obligation calls (company
  entries, action "manager tool: ..."; format in director-office docs/toolsets/compliance.md)

Where proofs come from: compliance/proofs.json, and the manager's record_proof calls. A proof
counts only if its evidence checks out here:
- seq:N                       a company entry in this record that did not fail and is not itself
                              a calendar entry
- record:operator/<name>#N    an operator entry in this record
- tx:0x...                    a successful Base transaction

Issues: one per open occurrence, labelled "compliance", opened lead_days before it is due,
labelled "overdue" after. An issue closed by hand without a proof is reopened.

  python compliance/calendar_job.py              update issues (needs GITHUB_TOKEN, GITHUB_REPOSITORY)
  python compliance/calendar_job.py --check      check the files and the record only; no network
  python compliance/calendar_job.py --dry-run    print what it would do; reads issues if a token is set
  python compliance/calendar_job.py --dry-run --office <url>
                                                 read an office's /entries instead (for staging)
Stdlib only.
"""
import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CFG = json.loads((HERE / "config.json").read_text())
API = "https://api.github.com"
TOOL = "manager tool: "
CALENDAR_TOOLS = {"add_obligation", "update_obligation", "record_proof", "list_obligations"}

ENTITIES = {"word", "creator", "spirit"}
OWNERS = {"word", "manager"}
REPEATS = {"none", "monthly", "quarterly", "yearly"}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,59}$")
SEQ_RE = re.compile(r"^seq:([0-9]+)$")
REC_RE = re.compile(r"^record:operator/([a-z0-9-]+)#([0-9]+)$")
TX_RE = re.compile(r"^tx:(0x[0-9a-f]{64})$")
MARK_RE = re.compile(r"<!-- compliance:([a-z0-9-]+)@([0-9]{4}-[0-9]{2}-[0-9]{2}) -->")


def problems(o: dict) -> list:
    """Same rules as the office's add_obligation (internal/toolsets/compliance), less the date window."""
    p = []
    if not ID_RE.match(str(o.get("id", ""))):
        p.append("id")
    if o.get("entity") not in ENTITIES:
        p.append("entity")
    if o.get("owner") not in OWNERS:
        p.append("owner")
    if o.get("repeat", "none") not in REPEATS:
        p.append("repeat")
    if not 5 <= len(str(o.get("title", "")).strip()) <= 160:
        p.append("title")
    if not 10 <= len(str(o.get("source", "")).strip()) <= 500:
        p.append("source")
    if not 5 <= len(str(o.get("proof", "")).strip()) <= 300:
        p.append("proof")
    lead = o.get("lead_days", 30)
    if not isinstance(lead, int) or isinstance(lead, bool) or not 1 <= lead <= 180:
        p.append("lead_days")
    try:
        datetime.date.fromisoformat(str(o.get("due")))
    except ValueError:
        p.append("due")
    return p


def occurrence(first: datetime.date, repeat: str, k: int):
    """The k-th occurrence, normalized like Go's time.AddDate (Jan 31 plus a month is Mar 3)."""
    if repeat in ("", "none"):
        return first if k == 0 else None
    months = {"monthly": 1, "quarterly": 3, "yearly": 12}[repeat] * k
    y, m = divmod(first.month - 1 + months, 12)
    return datetime.date(first.year + y, m + 1, 1) + datetime.timedelta(days=first.day - 1)


# The record ------------------------------------------------------------------------------------

class Record:
    """Entries by writer and seq, from this record's files or from an office's /entries."""

    def __init__(self, office: str = ""):
        self.office = office
        self.company = {}  # seq -> entry
        if office:
            url = office.rstrip("/") + "/entries?from=0&limit=10000"
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "coeternal-compliance"}), timeout=60) as r:
                for line in r.read().decode().splitlines():
                    if line.strip():
                        e = json.loads(line)
                        self.company[int(e["seq"])] = e
        else:
            for f in (ROOT / "entries").glob("**/*-company-*.json"):
                e = json.loads(f.read_text())
                self.company[int(e["seq"])] = e

    def operator_entry(self, name: str, seq: int):
        if self.office:
            return None  # an office's log holds no operator entries
        hits = list((ROOT / "entries").glob(f"**/*-operator-{name}-{seq:06d}-*.json"))
        return json.loads(hits[0].read_text()) if hits else None

    def manager_results(self):
        for seq in sorted(self.company):
            e = self.company[seq]
            if e.get("kind") != "result" or e.get("outcome") != "success" or e.get("role") != "manager":
                continue
            name = str(e.get("action", ""))
            if name.startswith(TOOL) and name[len(TOOL):] in CALENDAR_TOOLS:
                yield seq, name[len(TOOL):], ((e.get("output") or {}).get("result") or {})


def base_tx_ok(tx: str) -> bool:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx]}).encode()
    req = urllib.request.Request(CFG["base_rpc"], data=body, headers={"Content-Type": "application/json",
                                                                        "User-Agent": "coeternal-compliance"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            receipt = json.loads(r.read()).get("result")
    except Exception as e:  # unreachable RPC: not proven this run, try again next run
        print(f"  Base RPC: {type(e).__name__}: {e}", file=sys.stderr)
        return False
    return bool(receipt) and receipt.get("status") == "0x1"


def evidence_problem(ev: str, rec: Record, offline: bool) -> str:
    """"" if the evidence checks out, else why not."""
    m = SEQ_RE.match(ev)
    if m:
        e = rec.company.get(int(m.group(1)))
        if not e:
            return f"no company entry {m.group(1)} in the record"
        act = str(e.get("action", ""))
        if act.startswith(TOOL) and act[len(TOOL):] in CALENDAR_TOOLS:
            return f"company entry {m.group(1)} is a calendar entry, not evidence"
        if e.get("kind") == "result" and e.get("outcome") != "success":
            return f"company entry {m.group(1)} is a failed result"
        return ""
    m = REC_RE.match(ev)
    if m:
        return "" if rec.operator_entry(m.group(1), int(m.group(2))) else f"no entry {m.group(2)} from operator/{m.group(1)} in the record"
    m = TX_RE.match(ev)
    if m:
        if offline:
            return "not checked offline"
        return "" if base_tx_ok(m.group(1)) else f"transaction {m.group(1)} is not a successful Base transaction (yet)"
    return "not seq:N, record:operator/<name>#N or tx:0x..."


# The calendar ----------------------------------------------------------------------------------

def calendar(rec: Record, offline: bool):
    """Returns (obligations by id, errors). Each obligation gets origin, proofs (checked) and rejected."""
    errors = []
    cal = {}
    seed = json.loads((HERE / "obligations.json").read_text())
    for o in seed["obligations"]:
        p = problems(o)
        if p:
            errors.append(f"obligations.json {o.get('id')}: bad {', '.join(p)}")
            continue
        if o["id"] in cal:
            errors.append(f"obligations.json: {o['id']} twice")
            continue
        cal[o["id"]] = dict(o, origin="compliance/obligations.json", proofs=[], rejected=[])
    proofs = [dict(p, origin="compliance/proofs.json") for p in json.loads((HERE / "proofs.json").read_text())["proofs"]]
    for seq, tool, res in rec.manager_results():
        if tool in ("add_obligation", "update_obligation"):
            o = res.get("obligation") or {}
            oid = o.get("id")
            prev = cal.get(oid)
            if prev and prev["origin"] == "compliance/obligations.json":
                errors.append(f"company entry {seq}: {oid} is a seeded obligation; the manager's version is ignored")
            elif tool == "add_obligation" and not prev:
                cal[oid] = dict(o, origin=f"company entry {seq}", proofs=[], rejected=[])
            elif prev:
                cal[oid] = dict(o, origin=prev["origin"], proofs=[], rejected=[])
        elif tool == "record_proof":
            proofs.append(dict(res.get("proof") or {}, origin=f"company entry {seq}"))
    for p in proofs:
        o = cal.get(p.get("id"))
        if not o:
            errors.append(f"proof from {p['origin']}: no obligation {p.get('id')}")
            continue
        why = evidence_problem(str(p.get("evidence", "")), rec, offline)
        (o["rejected"] if why else o["proofs"]).append(dict(p, problem=why))
    return cal, errors


def open_occurrence(o: dict):
    """The earliest occurrence without a checked proof, or None when all are proven."""
    first = datetime.date.fromisoformat(o["due"])
    proven = {p.get("due") for p in o["proofs"]}
    for k in range(1000):
        d = occurrence(first, o.get("repeat", "none"), k)
        if d is None:
            return None
        if d.isoformat() not in proven:
            return d
    return None


# GitHub ----------------------------------------------------------------------------------------

class GitHub:
    def __init__(self, dry: bool):
        self.dry = dry
        self.token = os.environ.get("GITHUB_TOKEN", "")
        self.repo = os.environ.get("GITHUB_REPOSITORY", "Coeternal-LLC/company-log")

    def call(self, method, path, body=None):
        if self.dry and method != "GET":
            print(f"  would {method} {path} {json.dumps(body)[:160] if body else ''}")
            return {}
        req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json",
                                              "User-Agent": "coeternal-compliance", "X-GitHub-Api-Version": "2022-11-28"})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def label(self, name, color, about):
        try:
            self.call("POST", f"/repos/{self.repo}/labels", {"name": name, "color": color, "description": about})
        except urllib.error.HTTPError as e:
            if e.code != 422:  # already exists
                raise

    def issues(self):
        if not self.token:
            return []
        out, page = [], 1
        while True:
            got = self.call("GET", f"/repos/{self.repo}/issues?state=all&labels={CFG['label']}&per_page=100&page={page}") or []
            out += [i for i in got if "pull_request" not in i]
            if len(got) < 100:
                return out
            page += 1


def body_for(o: dict, due: datetime.date) -> str:
    who = "Word: a person must sign, pay or file this" if o["owner"] == "word" else "the manager"
    lines = [f"**{o['title']}**", "",
             f"- Company: {o['entity'].capitalize()}",
             f"- Due: {due.isoformat()}" + (f" (repeats {o['repeat']})" if o.get("repeat", "none") != "none" else ""),
             f"- Owner: {who}",
             f"- Source: {o['source']}",
             f"- Done when: {o['proof']}"]
    if o.get("notes"):
        lines.append(f"- Notes: {o['notes']}")
    lines.append(f"- From: {o['origin']}")
    for p in o["rejected"]:
        if p.get("due") == due.isoformat():
            lines.append(f"- Proof that did not check out ({p['origin']}): `{p.get('evidence')}`: {p['problem']}")
    lines += ["",
              "This issue closes itself once a proof for this date checks out: the manager's `record_proof`, or a line in "
              "`compliance/proofs.json` citing a record entry or a Base transaction. Closing it by hand reopens it.",
              "", f"<!-- compliance:{o['id']}@{due.isoformat()} -->"]
    return "\n".join(lines)


def run(args, rec=None, gh=None) -> int:
    rec = rec or Record(args.office)
    offline = args.check
    cal, errors = calendar(rec, offline)
    for e in errors:
        print("ERROR " + e)
    today = datetime.date.fromisoformat(args.today) if args.today else datetime.datetime.now(ZoneInfo(CFG["timezone"])).date()
    if args.check:
        for oid, o in sorted(cal.items()):
            d = open_occurrence(o) if not o.get("retired") else None
            print(f"{oid}: {'retired' if o.get('retired') else (d or 'done')}"
                  + "".join(f"\n  rejected proof {p.get('due')}: {p['problem']}" for p in o["rejected"]))
        return 1 if errors else 0

    gh = gh or GitHub(args.dry_run)
    if not args.dry_run:
        gh.label(CFG["label"], "0E8A16", "A compliance obligation coming due")
        gh.label(CFG["overdue_label"], "B60205", "A compliance obligation past its due date")
        for n in sorted(ENTITIES):
            gh.label(n, "C5DEF5", f"Concerns Coeternal {n.capitalize()} LLC")
        for n in sorted(OWNERS):
            gh.label("owner: " + n, "FBCA04", f"{n.capitalize()} does it")
    by_mark = {}
    for i in gh.issues():
        m = MARK_RE.search(i.get("body") or "")
        if m:
            by_mark[(m.group(1), m.group(2))] = i
    summary = []
    for oid, o in sorted(cal.items()):
        proven = {p["due"]: p for p in o["proofs"]}
        # Close the issues of proven occurrences.
        for (mid, mdue), i in by_mark.items():
            if mid != oid:
                continue
            if mdue in proven and i["state"] == "open":
                p = proven[mdue]
                gh.call("POST", f"/repos/{gh.repo}/issues/{i['number']}/comments", {"body":
                        f"Done: {p.get('summary', '')}\n\nEvidence `{p['evidence']}` checked; proof from {p['origin']}."})
                gh.call("PATCH", f"/repos/{gh.repo}/issues/{i['number']}", {"state": "closed", "state_reason": "completed"})
                summary.append(f"{oid} {mdue}: proven, closed #{i['number']}")
            elif o.get("retired") and i["state"] == "open":
                gh.call("POST", f"/repos/{gh.repo}/issues/{i['number']}/comments", {"body": f"Retired: {o['retired']}"})
                gh.call("PATCH", f"/repos/{gh.repo}/issues/{i['number']}", {"state": "closed", "state_reason": "not_planned"})
                summary.append(f"{oid}: retired, closed #{i['number']}")
        if o.get("retired"):
            continue
        due = open_occurrence(o)
        if due is None:
            summary.append(f"{oid}: done")
            continue
        days = (due - today).days
        if days > o.get("lead_days", 30):
            summary.append(f"{oid}: due {due}, issue opens in {days - o.get('lead_days', 30)} days")
            continue
        labels = [CFG["label"], o["entity"], "owner: " + o["owner"]] + ([CFG["overdue_label"]] if days < 0 else [])
        title = f"Due {due.isoformat()}: {o['title']}"
        i = by_mark.get((oid, due.isoformat()))
        if not i:
            new = gh.call("POST", f"/repos/{gh.repo}/issues", {"title": title, "body": body_for(o, due), "labels": labels,
                          **({"assignees": [CFG["word_assignee"]]} if o["owner"] == "word" and CFG["word_assignee"] else {})})
            summary.append(f"{oid} {due}: opened #{new.get('number', '?')}" + (" (overdue)" if days < 0 else ""))
            continue
        if i["state"] == "closed":
            gh.call("POST", f"/repos/{gh.repo}/issues/{i['number']}/comments", {"body":
                    "Reopened: no proof for this date has checked out. Record one with the manager's `record_proof`, or add it "
                    "to `compliance/proofs.json` citing a record entry or a Base transaction."})
            gh.call("PATCH", f"/repos/{gh.repo}/issues/{i['number']}", {"state": "open"})
            summary.append(f"{oid} {due}: closed without proof, reopened #{i['number']}")
        have = {l["name"] for l in i.get("labels", [])}
        if days < 0 and CFG["overdue_label"] not in have:
            gh.call("POST", f"/repos/{gh.repo}/issues/{i['number']}/labels", {"labels": [CFG["overdue_label"]]})
            gh.call("POST", f"/repos/{gh.repo}/issues/{i['number']}/comments", {"body":
                    f"Overdue since {due.isoformat()}. Overdue obligations go to the Director's review."})
            summary.append(f"{oid} {due}: overdue, labelled #{i['number']}")
        elif i["title"] != title or (i.get("body") or "") != body_for(o, due):
            gh.call("PATCH", f"/repos/{gh.repo}/issues/{i['number']}", {"title": title, "body": body_for(o, due)})
            summary.append(f"{oid} {due}: updated #{i['number']}")
        else:
            summary.append(f"{oid} {due}: open #{i['number']}, {days} days left")
    # Issues for obligations no longer in the calendar.
    for (mid, mdue), i in by_mark.items():
        if mid not in cal and i["state"] == "open":
            gh.call("POST", f"/repos/{gh.repo}/issues/{i['number']}/comments", {"body":
                    f"{mid} is no longer in the calendar; retire obligations instead of deleting them."})
            gh.call("PATCH", f"/repos/{gh.repo}/issues/{i['number']}", {"state": "closed", "state_reason": "not_planned"})
            summary.append(f"{mid}: not in the calendar, closed #{i['number']}")
    print("\n".join(summary))
    return 1 if errors else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="check files and record only; no network")
    ap.add_argument("--dry-run", action="store_true", help="print what would change")
    ap.add_argument("--office", default="", help="read an office's /entries instead of this record")
    ap.add_argument("--today", default="", help="pretend today is this date (tests)")
    a = ap.parse_args()
    if a.office and not (a.dry_run or a.check):
        sys.exit("--office only with --dry-run or --check: issues come from the record")
    sys.exit(run(a))
