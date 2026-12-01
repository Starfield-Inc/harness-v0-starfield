"""Checks on a daily price sheet, compared with the sheet from the day before."""
import csv
import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

from harness.checks import Check, FAIL, FLAG, PASS
from harness.price_reader import STEP_DATE, carried_from

COLUMNS = ["read_date", "provider", "model", "input_usd_per_1m", "output_usd_per_1m",
           "unit", "source_url", "page_date_if_shown", "how_read", "label"]
NUMBER = re.compile(r"\d+(\.\d+)?")
FILE_DATE = re.compile(r"price-sheet-(\d{4}-\d{2}-\d{2})\.csv")
DEFAULT_ROW_CHANGES = Path(__file__).resolve().parents[2] / "prices" / "row-changes.json"


def _load(path: Path):
    """Return (header, rows, error). A bad file gives an error text, never an exception."""
    try:
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            return reader.fieldnames or [], list(reader), None
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        return [], [], f"cannot read {path.name}: {e}"


def _load_row_changes(path: Path, day, since=None):
    """Return (accepted changes for this sheet, error). The change is {"added", "removed", "note"}.
    It holds every entry dated after `since` (the previous sheet's date) up to `day`, because a change listed
    on a day with no sheet first shows on the next sheet. With no `since`, only the entry for `day` counts."""
    try:
        listed = json.loads(Path(path).read_text(encoding="utf-8"))
        dates = [d for d in sorted(listed) if d == day or (since and day and since < d <= day)]
        if not dates:
            return None, None
        entries = [listed[d] for d in dates]
        return {"added": {tuple(k) for e in entries for k in e.get("added", [])},
                "removed": {tuple(k) for e in entries for k in e.get("removed", [])},
                "note": "; ".join(e["note"] for e in entries)}, None
    except (OSError, ValueError, AttributeError, TypeError, KeyError) as e:
        return None, f"cannot read {Path(path).name}: {type(e).__name__}: {e}"


def _key(row):
    # The Google step rows carry their step in the model name, so provider and model are unique.
    return (row.get("provider") or "", row.get("model") or "")


def _price(text):
    text = (text or "").strip()
    return Decimal(text) if NUMBER.fullmatch(text) else None


def _result(name, problems, ok_text):
    return Check(name, FAIL, "; ".join(problems)) if problems else Check(name, PASS, ok_text)


def _columns(today, prev):
    header = today["header"]
    problems = [] if header == COLUMNS else [f"got {header}"]
    return _result("columns", problems, "10 columns as in the spec")


def _read_date(today, prev):
    m = FILE_DATE.fullmatch(today["path"].name)
    if not m:
        return Check("read date", FAIL, f"file name {today['path'].name} does not match price-sheet-YYYY-MM-DD.csv")
    bad = [f"{_key(r)} has {r.get('read_date')!r}" for r in today["rows"] if r.get("read_date") != m.group(1)]
    return _result("read date", bad, f"all rows read on {m.group(1)}")


def _row_diff(today, prev):
    """Rows gone and rows new since the previous sheet, and the part of each not listed as accepted."""
    t = Counter(_key(r) for r in today["rows"])
    p = Counter(_key(r) for r in prev["rows"])
    missing, new = sorted((p - t).elements()), sorted((t - p).elements())
    accepted = today["accepted"] or {"added": set(), "removed": set()}
    unlisted_missing = [k for k in missing if k not in accepted["removed"] and k not in _due_steps(today, prev)]
    unlisted_new = [k for k in new if k not in accepted["added"]]
    return missing, new, unlisted_missing, unlisted_new


def _due_steps(today, prev):
    """Dated rows of the previous sheet whose date has come while their model is still listed. The reader folds
    such a row into the model's price, so its absence is expected."""
    m = FILE_DATE.fullmatch(today["path"].name)
    if not m:
        return set()
    names = {_key(r) for r in today["rows"]}
    return {(provider, model) for provider, model in (_key(r) for r in prev["rows"])
            if (s := STEP_DATE.fullmatch(model)) and s.group(2) <= m.group(1) and (provider, s.group(1)) in names}


def _accepted_text(today):
    if not today["accepted"]:
        return "the date of a scheduled price step has come, so its row is now the model's price"
    return f"listed in row-changes.json for {today['accepted_date']}: {today['accepted']['note']}"


def _row_count(today, prev):
    n, p = len(today["rows"]), len(prev["rows"])
    if n == p:
        return Check("row count", PASS, f"{n} rows, same as the previous sheet")
    detail = f"{n} rows today, {p} in the previous sheet"
    _, _, unlisted_missing, unlisted_new = _row_diff(today, prev)
    if unlisted_missing or unlisted_new:
        return Check("row count", FAIL, detail)
    return Check("row count", FLAG, f"{detail}; {_accepted_text(today)}")


def _same_rows(today, prev):
    missing, new, unlisted_missing, unlisted_new = _row_diff(today, prev)
    if not (missing or new):
        return Check("same rows", PASS, "same provider and model rows as the previous sheet")
    problems = []
    if unlisted_missing:
        problems.append(f"missing: {unlisted_missing}")
    if unlisted_new:
        problems.append(f"new: {unlisted_new}")
    if problems:
        return Check("same rows", FAIL, "; ".join(problems))
    changes = [f"{label}: {keys}" for label, keys in (("missing", missing), ("new", new)) if keys]
    return Check("same rows", FLAG, f"{'; '.join(changes)}; {_accepted_text(today)}")


def _carried_rows(today, prev):
    carried = [f"{_key(r)} carried from {d}" for r in today["rows"] if (d := carried_from(r.get("how_read")))]
    if carried:
        return Check("carried rows", FLAG,
                     "not read today, price from an earlier read: " + "; ".join(carried))
    return Check("carried rows", PASS, "every row was read from its page today")


STALE_DAYS = 7


def _stale_rows(today, prev):
    """A row the reader could not read keeps its last price. After STALE_DAYS days that is a problem for a person."""
    m = FILE_DATE.fullmatch(today["path"].name)
    if not m:
        return Check("stale rows", PASS, "no read date to compare with")
    day, stale = date.fromisoformat(m.group(1)), []
    for r in today["rows"]:
        last = carried_from(r.get("how_read")) if (r.get("how_read") or "").startswith("Kept from") else None
        if last and (day - date.fromisoformat(last)).days >= STALE_DAYS:
            stale.append(f"{_key(r)} last read on {last}")
    if stale:
        return Check("stale rows", FLAG, f"not read for {STALE_DAYS} days or more: " + "; ".join(stale))
    return Check("stale rows", PASS, f"no row is older than {STALE_DAYS} days")


def _page_dates(today, prev):
    def dates(rows):
        by_provider = {}
        for r in rows:
            if not carried_from(r.get("how_read")):
                by_provider.setdefault(r.get("provider") or "", set()).add(r.get("page_date_if_shown") or "none")
        return by_provider

    before, now = dates(prev["rows"]), dates(today["rows"])
    lost = []
    for provider in sorted(now):
        seen = before.get(provider, set()) - {"none"}
        if seen and "none" in now[provider]:
            lost.append(f"{provider} shows no page date today, last seen {max(seen)}")
    if lost:
        return Check("page dates", FLAG, "; ".join(lost))
    return Check("page dates", PASS, "no provider lost its page date")


def _prices_present(today, prev):
    bad = []
    for r in today["rows"]:
        for col in ("input_usd_per_1m", "output_usd_per_1m"):
            if _price(r.get(col)) is None:
                bad.append(f"{_key(r)} {col}={r.get(col)!r}")
    return _result("prices present", bad, "every row has an input and an output price")


def _labels(today, prev):
    bad = []
    for r in today["rows"]:
        if not (r.get("label") or "").startswith("published by "):
            bad.append(f"{_key(r)} label={r.get('label')!r}")
        if not (r.get("source_url") or "").startswith("https://"):
            bad.append(f"{_key(r)} source_url={r.get('source_url')!r}")
    return _result("labels", bad, "every label starts with 'published by ' and every source is https")


def _price_changes(today, prev):
    old = {_key(r): r for r in prev["rows"]}
    changes = []
    for r in today["rows"]:
        before = old.get(_key(r))
        if before is None or carried_from(r.get("how_read")):
            continue
        for col in ("input_usd_per_1m", "output_usd_per_1m"):
            a, b = _price(before.get(col)), _price(r.get(col))
            if (a, b) == (None, None) and before.get(col) == r.get(col):
                continue
            if a != b:
                changes.append(f"{_key(r)} {col} {before.get(col)} -> {r.get(col)}")
    if changes:
        return Check("price changes", FLAG, "; ".join(changes))
    return Check("price changes", PASS, "no price changed")


# (rule function, sheets it needs)
RULES = [
    (_columns, ("today",)),
    (_read_date, ("today",)),
    (_row_count, ("today", "prev", "changes")),
    (_same_rows, ("today", "prev", "changes")),
    (_prices_present, ("today",)),
    (_labels, ("today",)),
    (_carried_rows, ("today",)),
    (_stale_rows, ("today",)),
    (_page_dates, ("today", "prev")),
    (_price_changes, ("today", "prev")),
]
RULE_NAMES = {_columns: "columns", _read_date: "read date", _row_count: "row count",
              _same_rows: "same rows", _prices_present: "prices present",
              _labels: "labels", _carried_rows: "carried rows", _stale_rows: "stale rows",
              _page_dates: "page dates", _price_changes: "price changes"}


def check_price_sheet(today: Path, previous: Path, row_changes: Path = DEFAULT_ROW_CHANGES) -> list[Check]:
    sheets = {}
    for label, path in (("today", Path(today)), ("prev", Path(previous))):
        header, rows, error = _load(path)
        sheets[label] = {"path": path, "header": header, "rows": rows, "error": error}
    m = FILE_DATE.fullmatch(Path(today).name)
    day = m.group(1) if m else None
    before = FILE_DATE.fullmatch(Path(previous).name)
    accepted, error = _load_row_changes(row_changes, day, before.group(1) if before else None)
    sheets["today"].update(accepted=accepted, accepted_date=day)
    sheets["changes"] = {"error": error}
    checks = []
    for rule, needs in RULES:
        errors = [sheets[n]["error"] for n in needs if sheets[n]["error"]]
        if errors:
            checks.append(Check(RULE_NAMES[rule], FAIL, "; ".join(errors)))
        else:
            checks.append(rule(sheets["today"], sheets["prev"]))
    return checks
