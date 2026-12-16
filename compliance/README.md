# Compliance calendar

The filings, taxes, fees and renewals Word, Creator and Spirit owe, as GitHub issues in this repo, each opened ahead of its due date.

## Where obligations come from
- `obligations.json`: seeded by Word; changed only by pull request
- the manager's `add_obligation` and `update_obligation` calls, read from the company entries in this record (format: director-office `docs/toolsets/compliance.md`)
- every obligation cites its source: the statute, form instructions or agency page that sets the duty and the date

## How an issue closes
- only when a proof for that due date checks out
  - `seq:N`: a company entry in this record (not itself a calendar entry, not a failed result)
  - `record:operator/<name>#N`: an operator's entry in this record
  - `tx:0x...`: a successful Base transaction
- proofs come from the manager's `record_proof` calls, or from `proofs.json` (by pull request)
- for something done on paper or by email, log it as an operator entry first, then cite that entry
- an issue closed by hand without a proof is reopened on the next run
- a repeating obligation then opens its next occurrence when that one's lead time starts

## Issues
- labels: `compliance`, the company (`word`, `creator`, `spirit`), the owner (`owner: word` when a person must sign, pay or file; `owner: manager` otherwise), and `overdue` once past due
- `config.json` `word_assignee`: a GitHub login to assign Word's items to; empty assigns no one
- to see them on a board: a GitHub Project with its "Auto-add" workflow set to `label:compliance` in this repo

## Running
- `compliance.yml`: daily, on changes to `compliance/` on main, and by hand
- by hand with an office URL (for example staging's): a dry run over that office's log, printing what it would open
- `python compliance/calendar_job.py --check`: checks the files and the record, no network
- `python -m unittest discover compliance`: tests

## Not in the seed
- Form 8822-B: due within 60 days of a change of responsible party; add it when a change happens
- Word's DC filings (biennial report, business license): add once Word is registered in DC
