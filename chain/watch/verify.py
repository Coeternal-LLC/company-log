"""Check that events.jsonl is an intact hash chain. Exit 1 on any problem."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from watch import EVENTS, sha  # noqa: E402

problems, prev = [], None
for i, line in enumerate(l for l in EVENTS.read_text().splitlines() if l.strip()):
    ev = json.loads(line)
    body = {k: v for k, v in ev.items() if k != "event_sha256"}
    if sha(body) != ev["event_sha256"]:
        problems.append(f"seq {ev['seq']}: hash mismatch")
    if ev["prev_event_sha256"] != prev or ev["seq"] != i:
        problems.append(f"seq {ev['seq']}: broken chain")
    prev = ev["event_sha256"]
print("\n".join(problems) or f"ok, {i + 1} events")
sys.exit(1 if problems else 0)
