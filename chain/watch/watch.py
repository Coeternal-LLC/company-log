"""Chain watcher: appends observed onchain events to events.jsonl.

Runs over every EVM chain in config.json ("chains"). The accounts are the same on all of them,
since an EVM address is the same on every EVM chain; contracts belong to one chain.

Watches, on each chain
- native coin movements and outgoing transactions of each account (found by bisecting
  balance and nonce changes, then reading the matching block). Bisecting needs the chain's
  past state; where no RPC serves it, an `account_changed_unlocated` event records the change
  and the block range it happened in instead
- USDC transfers to or from each account
- every log emitted by each contract, including Phala's KMS; a contract added later gets its
  earlier logs once, without alerts
- whether the office's anchors keep coming (on the chain marked "anchors"): an
  `anchors_stopped` event (and an issue) when the anchor account has sent nothing for
  anchor_alert_hours, after its first anchor

All chains write to one events.jsonl, each event naming its chain in `source`. Every event is
hash chained like the Director's records: sha256 over canonical JSON, with prev_event_sha256
linking to the previous event. Each chain keeps its own scan position in state/<chain>.json.
Stdlib only.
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
EVENTS = ROOT / "events.jsonl"
SCHEMA = "coeternal.ledger.event/v0"
ACCOUNTS = {a.lower(): label for a, label in CFG["accounts"].items()}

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


class StateUnavailable(Exception):
    """No RPC for this chain serves account state at the block asked for."""


class Chain:
    def __init__(self, name: str, cfg: dict):
        self.name, self.cfg = name, cfg
        self.usdc = cfg["usdc"].lower()
        self.contracts = {a.lower(): label for a, label in cfg.get("contracts", {}).items()}
        self.state_path = ROOT / "state" / f"{name}.json"
        self._block_time = {}

    def rpc(self, method, params, attempts=8):
        last = None
        rpcs = self.cfg["rpcs"]
        for attempt in range(attempts):
            url = rpcs[attempt % len(rpcs)]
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
                # once every RPC has been tried, back off before the next round
                if attempt + 1 >= len(rpcs):
                    time.sleep(2 + attempt * 2)
        raise RuntimeError(f"{self.name} {method} failed: {last}")

    def head(self) -> int:
        return int(self.rpc("eth_blockNumber", []), 16) - self.cfg["confirmations"]

    def block_time(self, b: int) -> str:
        if b not in self._block_time:
            ts = int(self.rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)
            self._block_time[b] = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()
        return self._block_time[b]

    def acct_state(self, addr: str, b) -> tuple[int, int]:
        tag = b if isinstance(b, str) else hex(b)
        try:
            # several rounds over the RPCs: a node without past state refuses at once, and a free archive
            # RPC may ask us to slow down (HTTP 429), so give the backoff time to work
            n = 5 * len(self.cfg["rpcs"])
            return (int(self.rpc("eth_getBalance", [addr, tag], n), 16),
                    int(self.rpc("eth_getTransactionCount", [addr, tag], n), 16))
        except RuntimeError as e:
            raise StateUnavailable(str(e)) from e

    def changed_blocks(self, addr: str, lo: int, hi: int, s_lo, s_hi) -> list[int]:
        """Blocks in (lo, hi] where the account's (balance, nonce) changed. Bisection."""
        if s_lo == s_hi:
            return []
        if hi - lo == 1:
            return [hi]
        mid = (lo + hi) // 2
        s_mid = self.acct_state(addr, mid)
        return self.changed_blocks(addr, lo, mid, s_lo, s_mid) + self.changed_blocks(addr, mid, hi, s_mid, s_hi)

    def load_state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {"last_block": self.cfg["start_block"], "accounts": {}}

    def save_state(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def pad(addr: str) -> str:
    return "0x" + "0" * 24 + addr[2:]


def addr_of(topic: str) -> str:
    return "0x" + topic[-40:]


def observe_range(ch: Chain, lo: int, hi: int, state: dict) -> list[dict]:
    """All events in blocks (lo, hi] on one chain."""
    found = []
    # native coin and outgoing txs
    for addr, label in ACCOUNTS.items():
        prev = tuple(state["accounts"].get(addr, (None, None)))
        try:
            now = ch.acct_state(addr, hi)
        except StateUnavailable as e:  # hi is too far behind the head for these RPCs: retry next run
            raise RuntimeError(f"no state at block {hi}: {e}") from e
        try:
            if prev[0] is None:
                prev = ch.acct_state(addr, lo)
            blocks = ch.changed_blocks(addr, lo, hi, prev, now)
        except StateUnavailable as e:
            found.append({"block": hi, "tx": None, "source_id": f"{addr}@{lo}-{hi}",
                          "kind": "account_changed_unlocated", "subject": label,
                          "data": {"from_block": lo + 1, "to_block": hi,
                                   "before": None if prev[0] is None else {"balance_wei": str(prev[0]), "nonce": prev[1]},
                                   "after": {"balance_wei": str(now[0]), "nonce": now[1]},
                                   "note": "balance or nonce changed in this range; could not read past state to find the block (see error)",
                                   "error": str(e)[:200]}})
            blocks = []
        for b in blocks:
            blk = ch.rpc("eth_getBlockByNumber", [hex(b), True])
            hit = False
            for tx in blk["transactions"]:
                frm, to = (tx.get("from") or "").lower(), (tx.get("to") or "").lower()
                if addr not in (frm, to):
                    continue
                hit = True
                rc = ch.rpc("eth_getTransactionReceipt", [tx["hash"]])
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
    step = ch.cfg["chunk_blocks"]
    s = lo + 1
    while s <= hi:
        e = min(s + step - 1, hi)
        logs = []
        for addr in ACCOUNTS:
            logs += ch.rpc("eth_getLogs", [{"address": ch.usdc, "fromBlock": hex(s), "toBlock": hex(e),
                                            "topics": [TRANSFER, pad(addr)]}])
            logs += ch.rpc("eth_getLogs", [{"address": ch.usdc, "fromBlock": hex(s), "toBlock": hex(e),
                                            "topics": [TRANSFER, None, pad(addr)]}])
        for c in ch.contracts:
            logs += ch.rpc("eth_getLogs", [{"address": c, "fromBlock": hex(s), "toBlock": hex(e)}])
        for lg in logs:
            b, addr = int(lg["blockNumber"], 16), lg["address"].lower()
            sid = f"{lg['transactionHash']}:{int(lg['logIndex'], 16)}"
            if addr == ch.usdc:
                frm, to = addr_of(lg["topics"][1]), addr_of(lg["topics"][2])
                who = ACCOUNTS.get(frm) or ACCOUNTS.get(to)
                found.append({"block": b, "tx": lg["transactionHash"], "source_id": sid,
                              "kind": "usdc_out" if frm in ACCOUNTS else "usdc_in", "subject": who,
                              "data": {"from": frm, "to": to, "amount_usdc": str(int(lg["data"], 16) / 1e6)}})
            else:
                found.append({"block": b, "tx": lg["transactionHash"], "source_id": sid,
                              "kind": TOPICS.get(lg["topics"][0], "log:" + lg["topics"][0]),
                              "subject": ch.contracts[addr],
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
               "account_changed_unlocated",
               # the KMS deciding which OS images and KMS builds it trusts, or changing its own code
               "KmsAggregatedMrAdded", "OsImageHashAdded", "AppImplementationSet", "anchors_stopped"}
# Other apps registering with Phala's KMS are recorded but are no news about the company.
QUIET_KINDS = {"AppRegistered", "AppDeployedViaFactory"}
# Unidentified KMS event emitted alongside every KMS change; the named event beside it alerts.
QUIET_TOPICS = {"log:0x341d3bc64e32172fc5bcf27b0f7f69dc5adc19af64b7aa1dee361e5883c32375"}


def alertable(ch: Chain, ev: dict) -> bool:
    if ev["kind"] in QUIET_TOPICS:
        return False
    if ev["kind"] in QUIET_KINDS:
        return ch.contracts.get(ev.get("data", {}).get("contract", "")) is not None and ours(ch, ev)
    return ev["kind"] in ALERT_KINDS or ev["kind"].startswith("log:")


def ours(ch: Chain, ev: dict) -> bool:
    """Whether a KMS registration event names one of the company's contracts or accounts."""
    d = ev.get("data", {})
    blob = (" ".join(d.get("topics", [])) + " " + d.get("data", "")).lower()
    return any(a[2:] in blob for a in list(ACCOUNTS) + list(ch.contracts) if a != d.get("contract"))


def write_alert(ch: Chain, rec: dict) -> None:
    path = os.environ.get("LEDGER_ALERTS")
    if path:
        out = dict(rec)
        if rec.get("tx") and ch.cfg.get("explorer"):
            out["tx_url"] = f"{ch.cfg['explorer']}/tx/{rec['tx']}"
        with open(path, "a") as f:
            f.write(json.dumps(out, sort_keys=True) + "\n")


def last_event():
    if not EVENTS.exists():
        return None
    lines = [l for l in EVENTS.read_text().splitlines() if l.strip()]
    return json.loads(lines[-1]) if lines else None


def append_events(ch: Chain, events: list[dict], alerts: bool = True) -> None:
    prev = last_event()
    seq = prev["seq"] + 1 if prev else 0
    prev_hash = prev["event_sha256"] if prev else None
    observed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with EVENTS.open("ab") as f:
        for ev in events:
            rec = {"schema": SCHEMA, "seq": seq, "prev_event_sha256": prev_hash, "observed_at": observed_at,
                   "source": ch.name, "block_time": ch.block_time(ev["block"]), **ev}
            rec["event_sha256"] = sha(rec)
            f.write(canonical(rec) + b"\n")
            prev_hash, seq = rec["event_sha256"], seq + 1
            if alerts and alertable(ch, rec):
                write_alert(ch, rec)
            print(ch.name, rec["block_time"], rec["kind"], rec["subject"], rec["source_id"])


def contract_logs(ch: Chain, addr: str, lo: int, hi: int) -> list[dict]:
    found = []
    step = ch.cfg.get("backfill_chunk_blocks", ch.cfg["chunk_blocks"])
    for s in range(lo + 1, hi + 1, step):
        e = min(s + step - 1, hi)
        for lg in ch.rpc("eth_getLogs", [{"address": addr, "fromBlock": hex(s), "toBlock": hex(e)}]):
            b = int(lg["blockNumber"], 16)
            found.append({"block": b, "tx": lg["transactionHash"], "source_id": f"{lg['transactionHash']}:{int(lg['logIndex'], 16)}",
                          "kind": TOPICS.get(lg["topics"][0], "log:" + lg["topics"][0]),
                          "subject": ch.contracts[addr],
                          "data": {"contract": addr, "topics": lg["topics"][1:], "data": lg["data"]}})
    return sorted(found, key=lambda x: (x["block"], x["source_id"]))


def backfill_new_contracts(ch: Chain, deadline: float) -> None:
    """A contract added to the config after the watcher passed its start block gets its earlier logs
    once, up to where the watcher had got; from then on run_pass covers it like the others."""
    if not ch.state_path.exists():
        return
    state = ch.load_state()
    if "contracts" in state:
        done = set(state["contracts"])
    else:  # before this was tracked: the contracts already watched are those with events
        done = set()
        if EVENTS.exists():
            for line in EVENTS.read_text().splitlines():
                ev = json.loads(line)
                c = ev.get("data", {}).get("contract")
                if c and ev.get("source") == ch.name:
                    done.add(c)
    for addr in ch.contracts:
        if addr in done or time.monotonic() > deadline:
            continue
        print(f"{ch.name}: backfilling {addr} from block {ch.cfg['start_block']} to {state['last_block']}")
        append_events(ch, contract_logs(ch, addr, ch.cfg["start_block"], state["last_block"]), alerts=False)  # history, not news
        done.add(addr)
    state["contracts"] = sorted(done)
    ch.save_state(state)


def check_anchors(ch: Chain) -> None:
    """Alert, once, when the office's anchors stop: no transaction from the anchor account for longer
    than anchor_alert_hours, after at least one was seen. Anchors come at most every 6 hours."""
    limit = CFG.get("anchor_alert_hours")
    acct = next((a for a, label in ACCOUNTS.items() if label.startswith("anchor account")), None)
    if not ch.cfg.get("anchors") or not limit or not acct or not EVENTS.exists():
        return
    last = None
    for line in EVENTS.read_text().splitlines():
        ev = json.loads(line)
        if ev.get("source") != ch.name:
            continue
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
        append_events(ch, [{"block": ch.head(), "tx": None, "source_id": f"anchors_stopped@{last['source_id']}",
                            "kind": "anchors_stopped", "subject": ACCOUNTS[acct],
                            "data": {"note": f"no anchor for {hours} h; the last was {last['tx']} at {last['block_time']}"}}])


def run_pass(ch: Chain) -> bool:
    """Observe the next stretch of blocks on one chain; False when caught up."""
    state = ch.load_state()
    head = ch.head()
    lo = state["last_block"]
    if head <= lo:
        print(f"{ch.name}: caught up")
        return False
    hi = min(head, lo + ch.cfg.get("pass_blocks", 20000))
    events = observe_range(ch, lo, hi, state)
    append_events(ch, events)
    state["last_block"] = hi
    ch.save_state(state)
    print(f"{ch.name}: scanned {lo + 1}..{hi}, {len(events)} events")
    return hi < head


def main(only=None):
    """Catch every chain up to its head, a pass at a time and in turn, saving after each pass, within a
    time budget. Scheduled runs can be hours apart, so one run has to be able to cover a long gap.
    A chain whose RPCs all fail is skipped for this run; the others still get recorded."""
    deadline = time.monotonic() + CFG.get("run_budget_s", 480)
    chains = [Chain(n, c) for n, c in CFG["chains"].items() if not only or n in only]
    failed = []
    for ch in chains:
        try:
            backfill_new_contracts(ch, deadline)
        except Exception as e:
            print(f"{ch.name}: backfill failed: {e}")
    busy = list(chains)
    while busy and time.monotonic() < deadline:
        for ch in list(busy):
            try:
                more = run_pass(ch)
            except Exception as e:  # one chain's trouble must not stop the others
                print(f"{ch.name}: pass failed, skipped this run: {e}")
                failed.append(ch.name)
                more = False
            if not more:
                busy.remove(ch)
    for ch in chains:
        if ch.name not in failed:
            try:
                check_anchors(ch)
            except Exception as e:
                print(f"{ch.name}: anchor check failed: {e}")
    return 1 if failed and len(failed) == len(chains) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
