# Price reader

`harness/price_reader.py` reads the public pricing pages of the providers in the price sheet and writes one new dated CSV, `data/prices/price-sheet-YYYY-MM-DD.csv`. The date is the UTC date of the read. The file has the same 10 columns as the older sheets.

## Run it

```
python3 -m harness.price_reader
```

It needs only the Python standard library. Options: `--config` (default `prices/sources.json`) and `--out-dir` (default `data/prices`).

Run it once a day. It sends one request per page, with no retry and no crawling. There are 9 page addresses for 28 models, plus 2 carried-forward Mistral rows (see below), and Google adds a row for each scheduled price change shown on its page, so a sheet has about 31 rows. If a sheet for today's UTC date already exists, it stops before it sends any request and leaves the file alone.

The User-Agent names the project and gives a contact address.

## What is in `prices/sources.json`

For each page: the provider, the address, the unit the page uses, a text the page must contain to confirm that unit (`unit_check`), and an optional `page_date` pattern. For each model: an `anchor` (text that marks where the model starts) and either a `row` pattern or an `input` and an `output` pattern. The patterns look only from the anchor to the next model on the same page. No price is stored in the config or in the code.

- `mode` is `text` (the visible text of the page), `html` (the raw HTML, with HTML escapes decoded) or `markdown` (the page as the provider serves it in Markdown, unchanged). The `how_read` column says `Script: page text`, `Script: raw HTML` or `Script: page markdown`. OpenAI and xAI have the prices in page data, not in a visible table, so they are read as raw HTML. Mistral is read from `https://docs.mistral.ai/inference/pricing.md`: since 2 Nov 2026 the HTML text of its pricing page shows only some rows, while the Markdown copy of the same page has every row as one table line, such as `| [Mistral Large 4](...) | ... | Input $0.7 /M Tokens<br>Cached input $0.07 /M Tokens<br>Output $2.1 /M Tokens |`. The row pattern skips the cached-input price.
- `unit` is `usd_per_1m` (no change), `usd_per_1k` (multiply by 1,000) or `usd_per_1m_x10000` (divide by 10,000). Any other value is a config error and stops the run. The xAI page data holds each price as a whole number that is 10,000 times the USD per 1M tokens; the page's own text for grok-4.7 shows $2.00 and $6.00 for the data values 20000 and 60000.
- `unit_check` must match the page text. If the page says "per 1K tokens" and the config says per 1M, the page is unreadable and its rows keep their last price. The reader does not guess.
- `step` (Google) holds patterns for a scheduled price change. When the page shows one with a date after the read date, the reader adds a row named `<model> from <date>`. When the date is the read date or earlier, the new price is the current price: the reader writes it as the model's price and adds no dated row. The dated row then leaves the sheet, which the row checks accept. When the page shows none, no extra row is written. If it finds only the input or only the output, or two different dates, it stops.
- `anchors` (Google) replaces `anchor` with a list of anchors, one for each layout the page has used. The reader tries them in order and uses the first one it finds. If it finds none, the model is unreadable and the message lists every anchor it tried. A model has either `anchor` or `anchors`, not both. Google's page was a rendered page until 2 Nov 2026, where the model name sits on the line above "Try it in Google AI Studio". Since then the same address serves Markdoc source, where that line follows a button tag such as `{% button href="...?model=gemini-4-argon" variant="ais" %}`, several lines below the model name. Each Google model lists the old anchor first and the new one second, so the read still works if Google goes back to the rendered page. The search ends at the next model's anchor (any of its anchors) or after `window` characters (default 800), whichever comes first. Google models use a `window` of 2500, because a Markdoc block is longer.
- `after` (OpenAI) starts the search after a marker, so the first price table (Standard) is used.
- `page_date_optional` (Google) makes the page date optional. When the page shows a date, the reader writes it as usual. When the page shows none, the reader writes `none` in `page_date_if_shown` and goes on. Without this flag, a missing page date stops the run. Google's page stopped showing its "Last updated" line on 2 Nov 2026.

Labels are `published by <Provider>`. Where the provider is a host (DeepInfra, Together AI, Groq, Fireworks), the label names that host.

## Carried-forward rows

On 2 Nov 2026 Mistral took Mistral Large 3 and Mistral Medium 3.5 off its pricing page. The owner chose to keep both on the sheet, so a reader of the daily table still sees them, but with the price we last read and a label that says so. They are listed under `carried` in the Mistral block of `prices/sources.json`. Each entry has `model`, `input`, `output`, `carried_from` (the date of the last read), `source_url` (the pricing page) and `reason`.

The reader writes each entry as a row with:

- the price from the config, not from the page;
- `how_read` = `Carried forward from the <carried_from> read, no longer on the provider's page`;
- `label` = `published by Mistral, not on the page on <read date>`;
- `page_date_if_shown` = `none`.

Why the label: the price is still one Mistral published, so the label starts with `published by`, but it is not today's price on the page. The label and `how_read` say this on every row, so a reader never takes it for a fresh read. The daily checks flag carried rows every day (`carried rows`), and the price table shows `carried forward from <date>` in the Change column with one note under the tables.

A carried row is valid only while the model is absent from the page. If the page names the model again, the run fails and asks the owner to remove the `carried` entry and read the model from the page. This way an old price never stands in for a real one.

When a provider adds or drops a model, the `same rows` check fails unless the change is listed in `prices/row-changes.json` under a date after the previous sheet's date, up to and including this sheet's date. The 2026-11-02 entry lists the new Mistral Large 4 row.

## Rows the reader cannot read

A page or a model that cannot be read does not stop the run. The reader keeps the last known price of each unreadable row and writes the sheet. The kept row has the same 10 columns:

- `read_date` is today.
- The prices are the ones of the last read. The reader takes them from the newest earlier sheet in the same folder.
- `how_read` is "Kept from the D read, page not readable on D2".
- `label` is "published by X, last read on D, not readable on D2". D is the date of the last real read, so it stays the same for as long as the page stays unreadable.

The reader prints one line `NOT READABLE: provider / model: reason` to standard error for each such row, and the daily job lists them in the FLAG check `unreadable rows`. The check `carried rows` flags them too, and the check `stale rows` flags a row that has not been read for 7 days or more. A kept row never counts as a price change.

A model that has no earlier row, because it is new, gets no row. The line says "no earlier price to keep, so no row".

These cases are unreadable rows: a page cannot be fetched (network error or HTTP error), the unit check fails, a required page date is missing (all models of that page), a model is not found on its page, a price is not found or is not a number, a price is zero or below, the input price is above the output price, or a scheduled change on the page is incomplete.

## What makes the run fail

These stop the run with a message that names the provider and the model, and write no file:

- not one price could be read from any page;
- the config names an unknown unit or mode, or a model has both or neither of `anchor` and `anchors`;
- a carried entry has no `carried_from` date (or no model, price, source or reason);
- a carried model is on the page again (a carried entry may set `listed_as`, a pattern searched in the page text, when the model name also appears in a menu on the page);
- the run crosses midnight UTC, so the rows would not share one date.

The reader never guesses a price. The only old values on a sheet are the carried rows, which come from the config, and the kept rows, which come from the last sheet. Both say so in their label. If a provider's page changes layout, its rows are kept at their last price, the daily job flags them, and a person has to fix the config for that provider.

## Tests

`python3 -m unittest tests.test_price_reader` runs without network. It uses small hand-written snippets in `tests/fixtures/price_reader/`, and one saved provider page: `mistral_pricing_2026-12-01.html`, a cut-down copy of the Mistral pricing page as served on 1 Dec 2026. The Mistral tests run the real Mistral block of `prices/sources.json` against it. A test also checks that `prices/sources.json` covers the models of `price-sheet-2026-10-20.csv`, with the same provider, model and page address, apart from the later Mistral changes and the removal of grok-build-0.1 from the xAI page.

## Limits

- A script read is only as good as the pattern. A pattern could match the wrong table if a page is redesigned in a way that keeps the same words. Compare each new sheet with the last one and look at any price that changed.
- Pages that need JavaScript to show prices are not supported. A headless browser (Playwright) is not used. All 10 pages return their prices in the HTML that a plain request gets.
- Only the Standard price for short prompts is read. Cached, batch, priority and long-prompt prices are not.
- Check each provider's terms of use for scripted reads before you run this on a schedule. See the next section.

## Terms of use check (1 Dec 2026)

Each pricing page was checked once for robots rules and for terms about automated reads and about copying. This is research for a person to read, not legal advice. The job reads each page once a day with one plain request, names itself in the User-Agent, and publishes only the price numbers with the source page named and linked.

No provider's robots.txt blocks its pricing page. Fireworks is no longer read (see its row). The verdicts:

| Provider | Verdict | Why |
|---|---|---|
| Google | Allowed | Its terms forbid automated access only when it ignores robots.txt, and robots.txt allows the page. |
| Together AI | Allowed | No clause on bots, scraping or copying the site. A clause bars benchmarking of the Services, which is about the Services, not the price page. |
| Anthropic | Unclear | The consumer terms bar access to the Services "through automated or non-human means". They do not say whether a public pricing page counts. |
| OpenAI | Unclear | The terms bar programmatic extraction of data from the Services, and say Services include documentation and websites. They bind account holders. |
| Mistral | Unclear | The commercial terms bar extracting content from the Mistral products. The documentation is defined separately. |
| Groq | Unclear | The website terms bar scraping, but say they do not apply to GroqCloud. The console docs may count as either. |
| DeepInfra | Unclear | No bot clause. A general clause bars copying and reproducing the provider's property. |
| xAI | Unclear | The current terms could not be opened (HTTP 403). Older versions mention bots. |
| Fireworks | Not read any more | The terms (last updated 10 July 2026) were read in full text on 1 Dec 2026. They cover the website and documentation for anyone who accesses them. Clause 2.2(e) bars copying and distributing any part, including by "automated or non-automated scraping", and 2.2(j) bars access by means Fireworks does not provide or authorize. The reader stopped reading Fireworks on 1 Dec 2026. Older sheets keep their Fireworks rows. |

For xAI, its own terms pages refused the request. A third-party copy of its acceptable use policy, read on 1 Dec 2026, bars access "through unauthorized automated or non-human means". A person should read the official text. The owner decides what to do with the unclear ones. Choices: ask the provider in writing for permission and keep the reply, read that page by hand, or publish only the numbers with a link back and no copied text. Until the owner decides, the job keeps reading them.
