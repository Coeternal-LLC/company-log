# Company record

The public record of everything done on or by Coeternal, one file per entry at
`entries/YYYY/MM/DD/<HHMMSS>-<writer>-<seq>-<hash12>.json`. Each entry has one writer, with its
own hash chain:

- `company`: the Director's office. It writes and signs its entries inside its TEE (Ed25519 and
  SLH-DSA); the mirror copies them here, and can delay one but cannot change it without detection
- `operator/<name>`: a person working for the company. `operator/rachel` holds the operator log's
  history and the reviewed rows of the Drive Sheet that followed it, imported unsigned and vouched
  for by one signed cover entry; later entries are signed one by one

Check the whole record:

```
go run github.com/Coeternal-LLC/director-office/cmd/verify@latest -signatures .
go run github.com/Coeternal-LLC/director-office/cmd/verify@latest -leaks .
```

Format: [docs/record.md](https://github.com/Coeternal-LLC/director-office/blob/main/docs/record.md).
`public-allowlist.json` lists the addresses and email that are the company's own, or test
accounts, and may appear.

## Chain watcher

`chain/` watches the company's EVM chains (Base, Ethereum, Arbitrum, OP Mainnet, Polygon; the list
is `chains` in `chain/watch/config.json`) for its onchain events: on Base, the office's app contract
and Phala's KMS, and whether anchors keep coming; on every chain, its accounts' native coin and USDC.
An EVM address is the same on every EVM chain, so the accounts are listed once. Moved here from
[Coeternal-LLC/ledger](https://github.com/Coeternal-LLC/ledger) with its full history.

- `chain/events.jsonl`: one event per line from all chains, each naming its chain in `source`, hash-chained
  (`python chain/watch/verify.py` checks it)
- `chain/state/<chain>.json`: how far the watcher has scanned each chain
- `observations/chain`: each time the chain grows, its new head, signed by GitHub
  (`verify -observations -observer-name chain -observer "Coeternal-LLC/company-log .github/workflows/chain.yml refs/heads/main" .`)
- events that change who or what can run as the company open an issue labelled `alert`

## Health

`chain/watch/health.py` asks each office for `/health`; while one is down an issue titled
`Down: <office>` stays open here, and closes itself when it answers again. Watch this repo's
issues to be told.

## Compliance calendar

`compliance/` keeps an issue open, labelled `compliance`, for each filing, tax or renewal coming
due, and closes it only when a proof is in the record. See [compliance/README.md](compliance/README.md).
