"""Tests for calendar_job.py with a fake record and a fake GitHub. Run: python -m unittest discover compliance"""
import argparse
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import calendar_job as job  # noqa: E402


class FakeRecord(job.Record):
    def __init__(self, company=None, operators=None):
        self.office, self.company, self.operators = "", company or {}, operators or {}

    def operator_entry(self, name, seq):
        return self.operators.get((name, seq))


class FakeGitHub(job.GitHub):
    def __init__(self):
        self.dry, self.token, self.repo, self.store, self.log = False, "x", "o/r", {}, []

    def issues(self):
        return [dict(i) for i in self.store.values()]

    def label(self, *a):
        pass

    def call(self, method, path, body=None):
        self.log.append((method, path, body))
        parts = path.split("/")
        if method == "POST" and path.endswith("/issues"):
            n = len(self.store) + 1
            self.store[n] = {"number": n, "state": "open", "title": body["title"], "body": body["body"],
                             "labels": [{"name": l} for l in body["labels"]]}
            return self.store[n]
        n = int(parts[5]) if len(parts) > 5 else 0
        if method == "PATCH":
            self.store[n].update({k: v for k, v in body.items() if k in ("state", "title", "body")})
        if method == "POST" and path.endswith("/labels"):
            self.store[n]["labels"] += [{"name": l} for l in body["labels"]]
        return {}


OB = {"id": "creator-form-8832", "entity": "creator", "title": "File Form 8832", "due": "2027-02-17",
      "repeat": "none", "lead_days": 45, "owner": "word", "source": "https://www.irs.gov/instructions/i8832",
      "proof": "Word's record entry"}
YEARLY = dict(OB, id="creator-form-1120", title="File Form 1120", due="2027-04-15", repeat="yearly", lead_days=60)


class Test(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        shutil.copy(job.HERE / "config.json", self.dir)
        self.old, job.HERE = job.HERE, self.dir
        self.write([OB, YEARLY], [])

    def tearDown(self):
        job.HERE = self.old
        shutil.rmtree(self.dir)

    def write(self, obs, proofs):
        (self.dir / "obligations.json").write_text(json.dumps({"obligations": obs}))
        (self.dir / "proofs.json").write_text(json.dumps({"proofs": proofs}))

    def run_on(self, today, rec, gh):
        return job.run(argparse.Namespace(check=False, dry_run=False, office="", today=today), rec, gh)

    def test_opens_in_lead_window_and_overdue(self):
        gh, rec = FakeGitHub(), FakeRecord()
        self.run_on("2026-12-20", rec, gh)
        self.assertEqual(gh.store, {})
        self.run_on("2027-01-10", rec, gh)
        self.assertEqual(len(gh.store), 1)
        self.assertIn("<!-- compliance:creator-form-8832@2027-02-17 -->", gh.store[1]["body"])
        self.run_on("2027-02-18", rec, gh)
        names = {l["name"] for l in gh.store[1]["labels"]}
        self.assertIn("overdue", names)
        self.assertEqual(len(gh.store), 2)  # the 1120 opened too

    def test_closed_by_hand_is_reopened_and_proof_closes(self):
        gh = FakeGitHub()
        rec = FakeRecord(operators={("rachel", 401): {"seq": 401}})
        self.run_on("2027-01-10", rec, gh)
        gh.store[1]["state"] = "closed"
        self.run_on("2027-01-11", rec, gh)
        self.assertEqual(gh.store[1]["state"], "open")
        self.write([OB, YEARLY], [{"id": "creator-form-8832", "due": "2027-02-17", "evidence": "record:operator/rachel#999",
                                   "summary": "Mailed certified"}])
        self.run_on("2027-01-12", rec, gh)
        self.assertEqual(gh.store[1]["state"], "open")
        self.assertIn("did not check out", gh.store[1]["body"])
        self.write([OB, YEARLY], [{"id": "creator-form-8832", "due": "2027-02-17", "evidence": "record:operator/rachel#401",
                                   "summary": "Mailed certified"}])
        self.run_on("2027-01-13", rec, gh)
        self.assertEqual(gh.store[1]["state"], "closed")

    def test_manager_entries_and_repeat(self):
        gh = FakeGitHub()
        self.write([], [])
        company = {
            5: {"seq": 5, "kind": "result", "outcome": "success", "role": "manager", "action": "manager tool: add_obligation",
                "output": {"result": {"obligation": YEARLY}}},
            6: {"seq": 6, "kind": "result", "outcome": "success", "role": "manager", "action": "manager tool: send_email"},
            7: {"seq": 7, "kind": "result", "outcome": "success", "role": "manager", "action": "manager tool: record_proof",
                "output": {"result": {"proof": {"id": "creator-form-1120", "due": "2027-04-15", "evidence": "seq:5", "summary": "x"}}}},
            8: {"seq": 8, "kind": "result", "outcome": "success", "role": "manager", "action": "manager tool: record_proof",
                "output": {"result": {"proof": {"id": "creator-form-1120", "due": "2027-04-15", "evidence": "seq:6", "summary": "Filed"}}}},
        }
        rec = FakeRecord(company)
        cal, errors = job.calendar(rec, offline=True)
        o = cal["creator-form-1120"]
        self.assertEqual([p["evidence"] for p in o["rejected"]], ["seq:5"])  # a calendar entry is not evidence
        self.assertEqual(str(job.open_occurrence(o)), "2028-04-15")

    def test_go_like_month_arithmetic(self):
        import datetime
        self.assertEqual(job.occurrence(datetime.date(2027, 1, 31), "monthly", 1), datetime.date(2027, 3, 3))
        self.assertEqual(job.occurrence(datetime.date(2028, 2, 29), "yearly", 1), datetime.date(2029, 3, 1))

    def test_seed_problems(self):
        self.assertEqual(job.problems(dict(OB, lead_days=0, entity="acme")), ["entity", "lead_days"])


if __name__ == "__main__":
    unittest.main()
