"""Base watcher: appends observed onchain events to events.jsonl.

Watches
- native ETH movements and outgoing transactions of each account (found by bisecting
  balance and nonce changes, then reading the matching block)
- USDC transfers to or from each account
- every log emitted by each contract, including Phala's KMS; a contract added later gets its
  earlier logs once, without alerts
- whether the office's anchors keep coming: an `anchors_stopped` event (and an issue) when the
  anchor account has sent nothing for anchor_alert_hours, after its first anchor

Every event is hash chained like the Director's records: sha256 over canonical JSON,
with prev_event_sha256 linking to the previous event. Stdlib only.
"""
import datetime
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "watch" / "config.json").read_text())
STATE = ROOT / "state" / "base.json"
EVENTS = ROOT / "events.jsonl"
SCHEMA = "coeternal.ledger.event/v0"

TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
TOPICS = {
    "0xfecb34306dd9d8b785b54d65489d06afc8822a0893ddacedff40c50a4942d0af": "ComposeHashAdded",
    "0x755b79bd4b0eeab344d032284a99003b2ddc018b646752ac72d681593a6e8947": "ComposeHashRemoved",
    "0x67fc71ab96fe3fa3c6f78e9a00e635d591b7333ce611c0380bc577aac702243b": "DeviceAdded",
    "0xe0862975ac517b0478d308012afabc4bc37c23874a18144d7f2dfb852ff95c2c": "DeviceRemoved",
    "0x8be0079c531659141344cd1fd0a4f28419497f9722a3daafe3b4186f6b6457e0": "OwnershipTransferred",
    "0xbc7cd75a20ee27fd9adebab32041f755214dbc6bffa90cc0225b39da2e5c2d3b": "Upgraded",
    "0xc7f505b2f371ae2175ee4913f4499e1f2633a7b5936321eed1cdaeb6115181d2": "Initialized",
    "0xbb2cdb6c7b362202d40373f87bc4788301cca658f91711ac1662e1ad2cba4a20": "AllowAnyDeviceSet",
    "0x0e5daa943fcd7e7182d0e893d180695c2ea9f6f1b4a1c5432faf14cf17b774e8": "UpgradesDisabled",
    # DstackKms (names checked by keccak of the event signature)
    "0x0d540ad8f39e07d19909687352b9fa017405d93c91a6760981fbae9cf28bfef7": "AppRegistered",
    "0xfd86d7f6962eba3b7a3bf9129c06c0b2f885e1c61ef2c9f0dbb856be0deefdee": "AppDeployedViaFactory",
    "0x68615a0b92795750b3d180ff73429e1291d225e449eee954a567b91104fd9837": "KmsAggregatedMrAdded",
    "0x4911843506849c85a5ca6e6e2c01eed2d3ab86baba619517a2aad9d5ab2aeff2": "OsImageHashAdded",
    "0x08bb433f12b5fd81d2d5e0deeb3b4d28371781ddbd80e9d053e7468d2b1aa82d": "AppImplementationSet",
}


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha(obj) -> str:
    return hashlib.sha256(canonical(obj)).hexdigest()


def rpc(method, params):
    last = None
    for attempt in range(8):
        url = CFG["rpcs"][attempt % len(CFG["rpcs"])]
        try:
            req = urllib.request.Request(url, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                         "params": params}).encode(),
                                         headers={"content-type": "application/json", "user-agent": "coeternal-ledger/0"})
            out = json.load(urllib.request.urlopen(req, timeout=60))
            if "error" in out:
                raise RuntimeError(out["error"])
            return out["result"]
        except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
            last = e
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"{method} failed: {last}")


_block_time = {}


def block_time(b: int) -> str:
    if b not in _block_time:
        ts = int(rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)
        _block_time[b] = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()
    return _block_time[b]


def acct_state(addr: str, b: int) -> tuple[int, int]:
    return (int(rpc("eth_getBalance", [addr, hex(b)]), 16), int(rpc("eth_getTransactionCount", [addr, hex(b)]), 16))


def changed_blocks(addr: str, lo: int, hi: int, s_lo, s_hi) -> list[int]:
    """Blocks in (lo, hi] where the account's (balance, nonce) changed. Bisection."""
    if s_lo == s_hi:
        return []
    if hi - lo == 1:
        return [hi]
    mid = (lo + hi) // 2
    s_mid = acct_state(addr, mid)
    return changed_blocks(addr, lo, mid, s_lo, s_mid) + changed_blocks(addr, mid, hi, s_mid, s_hi)


def pad(addr: str) -> str:
    return "0x" + "0" * 24 + addr[2:]


def addr_of(topic: str) -> str:
    return "0x" + topic[-40:]


def observe_range(lo: int, hi: int, state: dict) -> list[dict]:
    """All events in blocks (lo, hi]."""
    found = []
    # native ETH and outgoing txs
    for addr, label in CFG["accounts"].items():
        prev = tuple(state["accounts"].get(addr, (None, None)))
        now = acct_state(addr, hi)
        if prev[0] is None:
            prev = acct_state(addr, lo)
        for b in changed_blocks(addr, lo, hi, prev, now):
            blk = rpc("eth_getBlockByNumber", [hex(b), True])
            hit = False
            for tx in blk["transactions"]:
                frm, to = (tx.get("from") or "").lower(), (tx.get("to") or "").lower()
                if addr not in (frm, to):
                    continue
                hit = True
                rc = rpc("eth_getTransactionReceipt", [tx["hash"]])
                fee = int(rc["gasUsed"], 16) * int(rc["effectiveGasPrice"], 16) + int(rc.get("l1Fee", "0x0"), 16)
                found.append({"block": b, "tx": tx["hash"], "source_id": tx["hash"],
                              "kind": "tx_out" if frm == addr else "eth_in", "subject": label,
                              "data": {"from": frm, "to": to, "value_wei": str(int(tx["value"], 16)),
                                       "fee_wei": str(fee) if frm == addr else None, "selector": tx["input"][:10],
                                       "status": rc["status"], "contract_created": rc.get("contractAddress")}})
            if not hit:
                found.append({"block": b, "tx": None, "source_id": f"{addr}@{b}", "kind": "balance_change_unexplained",
                              "subject": label, "data": {"note": "balance or nonce changed with no direct tx"}})
        state["accounts"][addr] = list(now)
    # USDC and contract logs, chunked
    step = CFG["chunk_blocks"]
    s = lo + 1
    while s <= hi:
        e = min(s + step - 1, hi)
        logs = []
        for addr in CFG["accounts"]:
            logs += rpc("eth_getLogs", [{"address": CFG["usdc"], "fromBlock": hex(s), "toBlock": hex(e),
                                         "topics": [TRANSFER, pad(addr)]}])
            logs += rpc("eth_getLogs", [{"address": CFG["usdc"], "fromBlock": hex(s), "toBlock": hex(e),
                                         "topics": [TRANSFER, None, pad(addr)]}])
        for c in CFG["contracts"]:
            logs += rpc("eth_getLogs", [{"address": c, "fromBlock": hex(s), "toBlock": hex(e)}])
        for lg in logs:
            b, addr = int(lg["blockNumber"], 16), lg["address"].lower()
            sid = f"{lg['transactionHash']}:{int(lg['logIndex'], 16)}"
            if addr == CFG["usdc"]:
                frm, to = addr_of(lg["topics"][1]), addr_of(lg["topics"][2])
                who = CFG["accounts"].get(frm) or CFG["accounts"].get(to)
                found.append({"block": b, "tx": lg["transactionHash"], "source_id": sid,
                              "kind": "usdc_out" if frm in CFG["accounts"] else "usdc_in", "subject": who,
                              "data": {"from": frm, "to": to, "amount_usdc": str(int(lg["data"], 16) / 1e6)}})
            else:
                found.append({"block": b, "tx": lg["transactionHash"], "source_id": sid,
                              "kind": TOPICS.get(lg["topics"][0], "log:" + lg["topics"][0]),
                              "subject": CFG["contracts"][addr],
                              "data": {"contract": addr, "topics": lg["topics"][1:], "data": lg["data"]}})
        s = e + 1
    # dedupe by source_id, order by block then id
    seen, out = set(), []
    for ev in sorted(found, key=lambda x: (x["block"], x["source_id"])):
        if ev["source_id"] not in seen:
            seen.add(ev["source_id"])
            out.append(ev)
    return out


# Events that change who or what can run as the company: each opens a GitHub issue (see the
# workflow), so a change nobody expected is noticed within minutes instead of found in an audit.
ALERT_KINDS = {"ComposeHashAdded", "ComposeHashRemoved", "DeviceAdded", "DeviceRemoved", "OwnershipTransferred",
               "Upgraded", "AllowAnyDeviceSet", "UpgradesDisabled", "balance_change_unexplained",
               # the KMS deciding which OS images and KMS builds it trusts, or changing its own code
               "KmsAggregatedMrAdded", "OsImageHashAdded", "AppImplementationSet", "anchors_stopped"}
# Other apps registering with Phala's KMS are recorded but are no news about the company.
QUIET_KINDS = {"AppRegistered", "AppDeployedViaFactory"}
# Unidentified KMS event emitted alongside every KMS change; the named event beside it alerts.
QUIET_TOPICS = {"log:0x341d3bc64e32172fc5bcf27b0f7f69dc5adc19af64b7aa1dee361e5883c32375"}


def alertable(ev: dict) -> bool:
    if ev["kind"] in QUIET_TOPICS:
        return False
    if ev["kind"] in QUIET_KINDS:
        return CFG["contracts"].get(ev.get("data", {}).get("contract", "")) is not None and ours(ev)
    return ev["kind"] in ALERT_KINDS or ev["kind"].startswith("log:")


def ours(ev: dict) -> bool:
    """Whether a KMS registration event names one of the company's contracts or accounts."""
    d = ev.get("data", {})
    blob = (" ".join(d.get("topics", [])) + " " + d.get("data", "")).lower()
    return any(a[2:] in blob for a in list(CFG["accounts"]) + list(CFG["contracts"]) if a != d.get("contract"))


def write_alert(rec: dict) -> None:
    path = os.environ.get("LEDGER_ALERTS")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")


def last_event():
    if not EVENTS.exists():
        return None
    lines = [l for l in EVENTS.read_text().splitlines() if l.strip()]
    return json.loads(lines[-1]) if lines else None


def main():
    """Catch up to the chain head in passes of 20000 blocks, saving after each pass, within a time budget.
    Scheduled runs can be hours apart, so one run has to be able to cover a long gap."""
    deadline = time.monotonic() + CFG.get("run_budget_s", 480)
    backfill_new_contracts(deadline)
    while time.monotonic() < deadline:
        if not run_pass():
            break
    check_anchors()


def append_events(events: list[dict], alerts: bool = True) -> None:
    prev = last_event()
    seq = prev["seq"] + 1 if prev else 0
    prev_hash = prev["event_sha256"] if prev else None
    observed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with EVENTS.open("ab") as f:
        for ev in events:
            rec = {"schema": SCHEMA, "seq": seq, "prev_event_sha256": prev_hash, "observed_at": observed_at,
                   "source": CFG["chain"], "block_time": block_time(ev["block"]), **ev}
            rec["event_sha256"] = sha(rec)
            f.write(canonical(rec) + b"\n")
            prev_hash, seq = rec["event_sha256"], seq + 1
            if alerts and alertable(rec):
                write_alert(rec)
            print(rec["block_time"], rec["kind"], rec["subject"], rec["source_id"])


def contract_logs(addr: str, lo: int, hi: int) -> list[dict]:
    found = []
    step = CFG.get("backfill_chunk_blocks", CFG["chunk_blocks"])
    for s in range(lo + 1, hi + 1, step):
        e = min(s + step - 1, hi)
        for lg in rpc("eth_getLogs", [{"address": addr, "fromBlock": hex(s), "toBlock": hex(e)}]):
            b = int(lg["blockNumber"], 16)
            found.append({"block": b, "tx": lg["transactionHash"], "source_id": f"{lg['transactionHash']}:{int(lg['logIndex'], 16)}",
                          "kind": TOPICS.get(lg["topics"][0], "log:" + lg["topics"][0]),
                          "subject": CFG["contracts"][addr],
                          "data": {"contract": addr, "topics": lg["topics"][1:], "data": lg["data"]}})
    return sorted(found, key=lambda x: (x["block"], x["source_id"]))


def backfill_new_contracts(deadline: float) -> None:
    """A contract added to the config after the watcher passed its start block gets its earlier logs
    once, up to where the watcher had got; from then on run_pass covers it like the others."""
    if not STATE.exists():
        return
    state = json.loads(STATE.read_text())
    if "contracts" in state:
        done = set(state["contracts"])
    else:  # before this was tracked: the contracts already watched are those with events
        done = set()
        if EVENTS.exists():
            for line in EVENTS.read_text().splitlines():
                c = json.loads(line).get("data", {}).get("contract")
                if c:
                    done.add(c)
    for addr in CFG["contracts"]:
        if addr in done or time.monotonic() > deadline:
            continue
        print(f"backfilling {addr} from block {CFG['start_block']} to {state['last_block']}")
        append_events(contract_logs(addr, CFG["start_block"], state["last_block"]), alerts=False)  # history, not news
        done.add(addr)
    state["contracts"] = sorted(done)
    STATE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def check_anchors() -> None:
    """Alert, once, when the office's anchors stop: no transaction from the anchor account for longer
    than anchor_alert_hours, after at least one was seen. Anchors come at most every 6 hours."""
    limit = CFG.get("anchor_alert_hours")
    acct = next((a for a, label in CFG["accounts"].items() if label.startswith("anchor account")), None)
    if not limit or not acct or not EVENTS.exists():
        return
    last = None
    for line in EVENTS.read_text().splitlines():
        ev = json.loads(line)
        if ev.get("kind") == "tx_out" and ev.get("subject", "").startswith("anchor account"):
            last = ev
        if ev.get("kind") == "anchors_stopped":
            last = last if last and last["seq"] > ev["seq"] else None  # already alerted for this gap
    if last is None:
        return
    t = datetime.datetime.fromisoformat(last["block_time"].replace("Z", "+00:00"))
    gap = datetime.datetime.now(datetime.timezone.utc) - t
    if gap.total_seconds() > limit * 3600:
        hours = int(gap.total_seconds() // 3600)
        head = int(rpc("eth_blockNumber", []), 16) - CFG["confirmations"]
        append_events([{"block": head, "tx": None, "source_id": f"anchors_stopped@{last['source_id']}",
                        "kind": "anchors_stopped", "subject": CFG["accounts"][acct],
                        "data": {"note": f"no anchor for {hours} h; the last was {last['tx']} at {last['block_time']}"}}])


def run_pass() -> bool:
    """Observe the next stretch of blocks; False when caught up."""
    state = json.loads(STATE.read_text()) if STATE.exists() else {"last_block": CFG["start_block"], "accounts": {}}
    head = int(rpc("eth_blockNumber", []), 16) - CFG["confirmations"]
    lo = state["last_block"]
    if head <= lo:
        print("caught up")
        return False
    hi = min(head, lo + 20000)
    events = observe_range(lo, hi, state)
    append_events(events)
    state["last_block"] = hi
    STATE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    print(f"scanned {lo + 1}..{hi}, {len(events)} events")
    return hi < head


if __name__ == "__main__":
    sys.exit(main())
