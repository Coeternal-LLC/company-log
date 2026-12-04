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
