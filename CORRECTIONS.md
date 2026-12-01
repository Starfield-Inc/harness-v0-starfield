# Corrections log

We fix mistakes in public. If a post, chart or data file has a mistake, we change it, add a note at the top of the post, and add an entry here. We do not edit things quietly.

Each entry has:

- an ID (C-001, C-002 and so on)
- the date we found the mistake and the date we fixed it
- the post number and its link
- what was wrong (the old text or number)
- what is right (the new text or number)
- the cause
- who found it and who checked the fix
- any chart or CSV files that changed

Newest entries go first.

How to report a mistake: email hello@starfield.net.

## Entries

### C-001

| Field | Entry |
|---|---|
| ID | C-001 |
| Date found | 2026-12-01 |
| Date fixed | 2026-12-01 |
| Post | None. The data file was public in this repository. |
| What was wrong | The price sheet of 1 Dec 2026 gave gemini-4-argon (Standard) as $2 input and $10 output per 1M tokens, with a second row "from 2026-12-01" at $4 and $20. |
| What is right | $4 input and $20 output per 1M tokens, in one row. Google's page said $2 and $10 applied through 30 November 2026, and $4 and $20 from 1 December 2026. |
| Cause | The price reader always took the first price as the current one, also after the date of the new price had come. The reader is fixed. |
| Found by | Starfield, while checking the new price tracker page against Google's pricing page |
| Checked by | The fixed reader, run again on Google's page on 1 Dec 2026 |
| Files changed | `data/prices/price-sheet-2026-12-01.csv` |

## Template (not a real correction)

This row only shows the format. It does not describe a real mistake.

| Field | Template |
|---|---|
| ID | C-000 (template only) |
| Date found | YYYY-MM-DD |
| Date fixed | YYYY-MM-DD |
| Post | Model Watch #N, link |
| What was wrong | The old text or number, copied exactly |
| What is right | The new text or number |
| Cause | Why it happened, for example "copied a price from the wrong row" |
| Found by | Name or role |
| Checked by | Name or role |
| Files changed | For example `charts/2026-10-20/001-output-price.svg`, `data/prices/price-sheet-2026-10-20.csv` |
