"""Read the public pricing pages once and write one dated price sheet.

What to look for on each page lives in prices/sources.json. This file holds no prices.
Any problem stops the run and no file is written. See docs/price-reader.md.
"""
import argparse
import csv
import html
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path

COLUMNS = [
    "read_date", "provider", "model", "input_usd_per_1m", "output_usd_per_1m", "unit",
    "source_url", "page_date_if_shown", "how_read", "label",
]
UNIT_TEXT = "USD per 1M tokens"
# How to turn a number on the page into USD per 1M tokens: multiply by this.
UNIT_FACTORS = {
    "usd_per_1m": Decimal(1),
    "usd_per_1k": Decimal(1000),
    "usd_per_1m_x10000": Decimal(1) / Decimal(10000),
}
HOW_READ = {"text": "Script: page text", "html": "Script: raw HTML", "markdown": "Script: page markdown"}
CARRIED_HOW_READ = "Carried forward from the {date} read, no longer on the provider's page"
KEPT_HOW_READ = "Kept from the {date} read, page not readable on {today}"
KEPT_LABEL = "published by {provider}, last read on {date}, not readable on {today}"
STEP_DATE = re.compile(r"^(.+) from (\d{4}-\d{2}-\d{2})$")
CARRIED_FROM = re.compile(r"^(?:Carried forward|Kept) from the (\d{4}-\d{2}-\d{2}) read")
USER_AGENT = ("StarfieldModelWatchPriceReader/0.1 "
              "(reads each public pricing page once a day; contact hello@starfield.net)")
DEFAULT_WINDOW = 800
DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "prices" / "sources.json"
DEFAULT_OUT_DIR = Path(__file__).resolve().parent.parent / "data" / "prices"


class PriceReadError(RuntimeError):
    """A problem with the config or the run itself. It stops the run and no file is written."""


class Unreadable(PriceReadError):
    """A page or a row could not be read today. read_prices keeps the last known price for it instead."""


def carried_from(how_read):
    """The date of the earlier read a carried-forward row comes from, or None for a row read today."""
    m = CARRIED_FROM.match(how_read or "")
    return m.group(1) if m else None


class _TextExtractor(HTMLParser):
    BLOCK = {"tr", "p", "div", "li", "br", "table", "section", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def page_text(raw):
    """Visible text of a page: one line per block, blank lines dropped."""
    parser = _TextExtractor()
    parser.feed(raw)
    lines = (re.sub(r"[ \t\xa0]+", " ", line).strip() for line in "".join(parser.parts).split("\n"))
    return "\n".join(line for line in lines if line)


def fetch(url):
    """One plain GET, no retry. Raises on any error."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _number(text, who, what):
    try:
        return Decimal(text)
    except InvalidOperation:
        raise Unreadable(f"{who}: could not read the {what} as a number (got {text!r})") from None


def _group(match, name):
    groups = match.groupdict()
    if name in groups:
        return groups[name]
    return match.group(1)


def _plain(value):
    return format(value.normalize(), "f")


def _iso_date(text, who):
    for fmt in ("%Y-%m-%d", "%B %d, %Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date().isoformat()
        except ValueError:
            pass
    raise Unreadable(f"{who}: could not read the date {text!r}")


def _factor(unit, who):
    if unit not in UNIT_FACTORS:
        raise PriceReadError(f"{who}: unknown unit {unit!r} in the config; use one of {sorted(UNIT_FACTORS)}")
    return UNIT_FACTORS[unit]


def _anchors(model):
    """A model has one "anchor" or a list of "anchors", one per page layout, tried in order."""
    return [model["anchor"]] if "anchor" in model else model["anchors"]


def _window(source, model, others, who):
    anchors = _anchors(model)
    base = source.find(model["after"]) if "after" in model else 0
    start, anchor = -1, None
    if base >= 0:
        for anchor in anchors:
            start = source.find(anchor, base)
            if start >= 0:
                break
    if start < 0:
        tried = ", ".join(repr(a) for a in anchors)
        raise Unreadable(f"{who}: model not found on the page (tried anchors {tried})")
    end = start + model.get("window", DEFAULT_WINDOW)
    for other in others:
        for other_anchor in _anchors(other):
            pos = source.find(other_anchor, start + len(anchor))
            if pos >= 0:
                end = min(end, pos)
    return source[start:end]


def _search(pattern, window, who, what):
    match = re.search(pattern, window)
    if not match:
        raise Unreadable(f"{who}: {what} not found (pattern {pattern!r})")
    return match


def _read_model(page, model, source, mode):
    who = f"{page['provider']} / {model['model']}"
    factor = _factor(model.get("unit", page.get("unit", "usd_per_1m")), who)
    others = [m for m in page["models"] if m is not model and m.get("mode", "text") == mode]
    window = _window(source, model, others, who)
    if "row" in model:
        match = _search(model["row"], window, who, "price row")
        in_text, out_text = _group(match, "input"), _group(match, "output")
    else:
        in_text = _group(_search(model["input"], window, who, "input price"), "value")
        out_text = _group(_search(model["output"], window, who, "output price"), "value")
    price_in = _number(in_text, who, "input price") * factor
    price_out = _number(out_text, who, "output price") * factor
    _check_prices(price_in, price_out, who)
    rows = [(model["model"], price_in, price_out)]
    step = model.get("step")
    if step:
        rows += _read_step(step, window, model["model"], factor, who)
    return rows


def _apply_due_step(found, read_date):
    """A provider can keep listing "old price through D, new price from E" after E has come. From E on, the new
    price is the current one, so it becomes the model's price and the dated row is not written."""
    if len(found) < 2:
        return found
    (name, *_), (step_name, step_in, step_out) = found
    if STEP_DATE.fullmatch(step_name).group(2) > read_date:
        return found
    return [(name, step_in, step_out)]


def _check_prices(price_in, price_out, who):
    if price_in <= 0 or price_out <= 0:
        raise Unreadable(f"{who}: prices must be positive (input {price_in}, output {price_out})")
    if price_in > price_out:
        raise Unreadable(f"{who}: input price {price_in} is above output price {price_out}; check the pattern")


def _read_step(step, window, name, factor, who):
    """A scheduled price change shown on the page. No match for both patterns means no change."""
    found = {k: re.search(step[k], window) for k in ("input", "output")}
    if not any(found.values()):
        return []
    if not all(found.values()):
        missing = [k for k, v in found.items() if not v]
        raise Unreadable(f"{who}: the page shows a scheduled change but the {missing[0]} step was not found")
    dates = {_iso_date(_group(m, "date"), who) for m in found.values()}
    if len(dates) != 1:
        raise Unreadable(f"{who}: scheduled input and output changes have different dates {sorted(dates)}")
    price_in = _number(_group(found["input"], "value"), who, "step input price") * factor
    price_out = _number(_group(found["output"], "value"), who, "step output price") * factor
    _check_prices(price_in, price_out, who + " (scheduled change)")
    return [(f"{name} from {dates.pop()}", price_in, price_out)]


def _read_page(page, raw, read_date):
    """Return (rows, failed). A page-level problem raises Unreadable. failed holds (model, reason) for each model
    on the page that could not be read, and read_prices keeps its last price."""
    provider = page["provider"]
    text = page_text(raw)
    unit_check = page.get("unit_check")
    if unit_check and not re.search(unit_check, text):
        raise Unreadable(
            f"{provider}: unit check failed on {page['url']}: the page does not say {unit_check!r}, "
            f"but the config says the unit is {page.get('unit', 'usd_per_1m')}")
    page_date = "none"
    if page.get("page_date"):
        if page.get("page_date_optional"):
            match = re.search(page["page_date"], text)
        else:
            match = _search(page["page_date"], text, provider, "page date")
        if match:
            page_date = _iso_date(_group(match, "date"), provider)
    sources = {"text": text, "html": html.unescape(raw), "markdown": raw}
    for model in page["models"]:
        if ("anchor" in model) == ("anchors" in model):
            raise PriceReadError(f"{provider} / {model['model']}: give either 'anchor' or 'anchors' in the config")
        if model.get("mode", "text") not in HOW_READ:
            raise PriceReadError(f"{provider} / {model['model']}: unknown mode {model.get('mode', 'text')!r}")
    rows, failed = [], []
    for model in page["models"]:
        mode = model.get("mode", "text")
        try:
            found = _apply_due_step(_read_model(page, model, sources[mode], mode), read_date)
        except Unreadable as err:
            failed.append((model["model"], str(err)))
            continue
        for name, price_in, price_out in found:
            rows.append({
                "read_date": read_date, "provider": provider, "model": name,
                "input_usd_per_1m": _plain(price_in), "output_usd_per_1m": _plain(price_out),
                "unit": UNIT_TEXT, "source_url": page["url"], "page_date_if_shown": page_date,
                "how_read": HOW_READ[mode], "label": f"published by {provider}",
            })
    rows += [_carried_row(page, entry, raw, read_date, text) for entry in page.get("carried", [])]
    return rows, failed


def _carried_row(page, entry, raw, read_date, text=None):
    """A row the provider took off its page, kept with the price of its last read and labelled as such."""
    provider = page["provider"]
    who = f"{provider} / {entry.get('model')} (carried forward)"
    for key in ("model", "input", "output", "carried_from", "reason", "source_url"):
        if not entry.get(key):
            raise PriceReadError(f"{who}: the carried entry in the config has no {key}")
    pattern = entry.get("listed_as")
    listed = bool(re.search(pattern, text)) if pattern and text is not None else entry["model"] in (raw or "")
    if listed:
        raise PriceReadError(
            f"{who}: the page {page['url']} lists this model again. Remove its 'carried' entry "
            f"from the config and read it from the page, so an old price never replaces a real one")
    when = _iso_date(entry["carried_from"], who)
    price_in = _number(str(entry["input"]), who, "input price")
    price_out = _number(str(entry["output"]), who, "output price")
    _check_prices(price_in, price_out, who)
    return {
        "read_date": read_date, "provider": provider, "model": entry["model"],
        "input_usd_per_1m": _plain(price_in), "output_usd_per_1m": _plain(price_out),
        "unit": UNIT_TEXT, "source_url": entry["source_url"], "page_date_if_shown": "none",
        "how_read": CARRIED_HOW_READ.format(date=when),
        "label": f"published by {provider}, not on the page on {read_date}",
    }


def _kept_rows(provider, name, last_rows, read_date):
    """The last known rows of a model that could not be read today (its step rows too), with the price unchanged."""
    base = last_rows.get((provider, name))
    if base is None:
        return []
    # A step row counts only when it comes from the same sheet as the base row and its date is still ahead.
    # A step whose date has come is the price that applies now, so it replaces the base price.
    steps = []
    for (prov, model), row in last_rows.items():
        m = STEP_DATE.fullmatch(model)
        if prov == provider and m and m.group(1) == name and row["read_date"] == base["read_date"]:
            steps.append((m.group(2), row))
    due = [row for day, row in sorted(steps) if day <= read_date]
    current = {**base, **{k: due[-1][k] for k in ("input_usd_per_1m", "output_usd_per_1m")}} if due else base
    out = []
    for row in [current] + [row for day, row in sorted(steps) if day > read_date]:
        last = carried_from(base.get("how_read")) or base["read_date"]
        out.append({**row, "read_date": read_date, "page_date_if_shown": "none",
                    "how_read": KEPT_HOW_READ.format(date=last, today=read_date),
                    "label": KEPT_LABEL.format(provider=provider, date=last, today=read_date)})
    return out


def read_prices(config, fetch_page, now, last_rows=None, report=None):
    """Fetch every page once and return all rows. A page or a model that cannot be read keeps its last price
    (last_rows maps (provider, model) to the newest earlier row) and is named in report. A problem with the config
    or the run raises PriceReadError, and so does a day on which nothing at all could be read."""
    read_date = now().astimezone(timezone.utc).date().isoformat()
    last_rows = last_rows or {}
    report = report if report is not None else []
    rows, fresh = [], 0
    for page in config["pages"]:
        provider = page["provider"]
        try:
            try:
                raw = fetch_page(page["url"])
            except Exception as err:
                raise Unreadable(f"{provider}: could not fetch {page['url']}: {err}") from err
            page_rows, failed = _read_page(page, raw, read_date)
        except Unreadable as err:
            page_rows = [_carried_row(page, entry, None, read_date) for entry in page.get("carried", [])]
            failed = [(m["model"], str(err)) for m in page["models"]]
        fresh += sum(1 for r in page_rows if not r["how_read"].startswith("Carried forward"))
        rows += page_rows
        for name, reason in failed:
            kept = _kept_rows(provider, name, last_rows, read_date)
            rows += kept
            report.append(f"{provider} / {name}: {reason}" + ("" if kept else " (no earlier price to keep, so no row)"))
    if not fresh:
        raise PriceReadError("no price could be read from any page: " + "; ".join(report[:3]))
    return rows


def last_rows_before(out_dir, read_date):
    """Newest earlier row of each (provider, model) from the dated sheets in out_dir."""
    found = {}
    for path in sorted(Path(out_dir).glob("price-sheet-????-??-??.csv"), reverse=True):
        if path.stem.removeprefix("price-sheet-") >= read_date:
            continue
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    found.setdefault((row.get("provider") or "", row.get("model") or ""), row)
        except (OSError, UnicodeDecodeError, csv.Error):
            continue
    return found


def write_sheet(rows, out_dir):
    dates = {r["read_date"] for r in rows}
    if len(dates) != 1:
        raise PriceReadError(f"a sheet needs exactly one read date, got {sorted(dates)}")
    path = Path(out_dir) / f"price-sheet-{dates.pop()}.csv"
    if path.exists():
        raise PriceReadError(f"{path} already exists; not overwriting it")
    with open(path, "x", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return path


def _utc_now():
    return datetime.now(timezone.utc)


def run(config_path, out_dir, fetch=fetch, now=_utc_now):
    started = now().astimezone(timezone.utc)
    target = Path(out_dir) / f"price-sheet-{started.date().isoformat()}.csv"
    if target.exists():
        raise PriceReadError(f"{target} already exists. The reader runs once a day; no request was made.")
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    report = []
    rows = read_prices(config, fetch, lambda: started, last_rows_before(out_dir, started.date().isoformat()), report)
    for line in report:
        print(f"NOT READABLE: {line}", file=sys.stderr)
    if now().astimezone(timezone.utc).date() != started.date():
        raise PriceReadError("the read crossed midnight UTC, so the rows would not share one date; run it again")
    return write_sheet(rows, out_dir)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    args = parser.parse_args(argv)
    try:
        path = run(args.config, args.out_dir)
    except PriceReadError as err:
        print(f"FAILED, no file written: {err}", file=sys.stderr)
        return 1
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
