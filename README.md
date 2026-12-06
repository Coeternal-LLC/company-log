# Company log

The public copy of Coeternal's company log: one file per entry, at
`entries/YYYY/MM/DD/<seq>-<hash>.json`. The Director's office writes the log inside its TEE;
this repo mirrors it.

Every entry is hash-chained and signed inside the TEE (Ed25519 and SLH-DSA), so whoever copies
entries here can delay them but cannot change one without detection. Check the whole log:

```
go run github.com/Coeternal-LLC/director-office/cmd/verify@latest -signatures .
```

Format: see the [director-office README](https://github.com/Coeternal-LLC/director-office#company-log-v1).

## Chain watcher

`chain/` watches Base for the company's onchain events: the office's app contract, Phala's KMS,
its accounts' ETH and USDC, and whether anchors keep coming. Moved here from
[Coeternal-LLC/ledger](https://github.com/Coeternal-LLC/ledger) with its full history.

- `chain/events.jsonl`: one event per line, hash-chained (`python chain/watch/verify.py` checks it)
- `chain/state/base.json`: how far the watcher has scanned
- `observations/chain`: each time the chain grows, its new head, signed by GitHub
  (`verify -observations -observer-name chain -observer "Coeternal-LLC/company-log .github/workflows/chain.yml refs/heads/main" .`)
- events that change who or what can run as the company open an issue labelled `alert`

## Health

`chain/watch/health.py` asks each office for `/health`; while one is down an issue titled
`Down: <office>` stays open here, and closes itself when it answers again. Watch this repo's
issues to be told.
