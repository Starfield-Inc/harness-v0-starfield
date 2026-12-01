import copy
import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from harness import price_reader as pr

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures" / "price_reader"
SHEET_1020 = ROOT / "data" / "prices" / "price-sheet-2026-10-20.csv"
COLUMNS = [
    "read_date", "provider", "model", "input_usd_per_1m", "output_usd_per_1m", "unit",
    "source_url", "page_date_if_shown", "how_read", "label",
]
URL = "https://example.test/prices"
MISTRAL_HTML = "https://docs.mistral.ai/inference/pricing"
CARRIED_HOW_READ = "Carried forward from the 2026-10-30 read, no longer on the provider's page"
TABLE = r"\|\s*\$(?P<input>[\d.]+)\s*\|\s*\$[\d.]+\s*\|\s*\$(?P<output>[\d.]+)"
STEP_VALUE = (r"\$[\d.]+ through [A-Za-z]+ \d+, \d{4}\.\s*"
              r"\$(?P<value>[\d.]+) starting (?P<date>[A-Za-z]+ \d+, \d{4})")


def config():
    return {"pages": [{
        "provider": "Acme",
        "url": URL,
        "unit": "usd_per_1m",
        "unit_check": "(?i)per 1M tokens",
        "page_date": r"Last updated (?P<date>\d{4}-\d{2}-\d{2}) UTC",
        "models": [
            {"model": "alpha-1", "mode": "text", "anchor": "alpha-1 |", "row": TABLE},
            {"model": "gemma-9 (Standard)", "mode": "text", "anchor": "gemma-9",
             "input": r"Input price[^$]*\$(?P<value>[\d.]+)",
             "output": r"Output price[^$]*\$(?P<value>[\d.]+)",
             "step": {"input": r"Input price[^$]*" + STEP_VALUE,
                      "output": r"Output price[^$]*" + STEP_VALUE}},
            {"model": "beta-2", "mode": "html", "anchor": '{"name":"beta-2"',
             "unit": "usd_per_1m_x10000",
             "input": r'"in":"(?P<value>\d+)"', "output": r'"out":"(?P<value>\d+)"'},
        ],
    }]}


def page(name):
    return (FIX / f"{name}.html").read_text(encoding="utf-8")


def fetcher(pages):
    calls = []

    def fetch(url):
        calls.append(url)
        value = pages[url]
        if isinstance(value, Exception):
            raise value
        return value

    fetch.calls = calls
    return fetch


def NOW():
    return datetime(2026, 10, 28, 9, 30, tzinfo=timezone.utc)


def read(cfg=None, html=None, last_rows=None, report=None):
    fetch = fetcher({URL: html if html is not None else page("good")})
    return pr.read_prices(cfg or config(), fetch, NOW, last_rows, report), fetch


def last_row(model, price_in="1", price_out="2", read_date="2026-10-27", how_read="Script: page text", provider="Acme"):
    return {"read_date": read_date, "provider": provider, "model": model, "input_usd_per_1m": price_in,
            "output_usd_per_1m": price_out, "unit": pr.UNIT_TEXT, "source_url": URL,
            "page_date_if_shown": "2026-10-20", "how_read": how_read, "label": f"published by {provider}"}


class ParseTests(unittest.TestCase):
    def test_good_parse(self):
        rows, _ = read()
        got = [(r["model"], r["input_usd_per_1m"], r["output_usd_per_1m"]) for r in rows]
        self.assertEqual(got, [
            ("alpha-1", "1.5", "6"),
            ("gemma-9 (Standard)", "2", "10"),
            ("gemma-9 (Standard) from 2026-12-01", "4", "20"),
            ("beta-2", "2", "6"),
        ])
        first = rows[0]
        self.assertEqual(list(first), COLUMNS)
        self.assertEqual(first["read_date"], "2026-10-28")
        self.assertEqual(first["provider"], "Acme")
        self.assertEqual(first["unit"], "USD per 1M tokens")
        self.assertEqual(first["source_url"], URL)
        self.assertEqual(first["page_date_if_shown"], "2026-10-27")
        self.assertEqual(first["how_read"], "Script: page text")
        self.assertEqual(first["label"], "published by Acme")
        self.assertEqual(rows[-1]["how_read"], "Script: raw HTML")

    def test_page_without_page_date_setting_says_none(self):
        cfg = config()
        del cfg["pages"][0]["page_date"]
        rows, _ = read(cfg)
        self.assertEqual(rows[0]["page_date_if_shown"], "none")

    def test_optional_page_date_is_used_when_the_page_shows_it(self):
        cfg = config()
        cfg["pages"][0]["page_date_optional"] = True
        rows, _ = read(cfg)
        self.assertEqual({r["page_date_if_shown"] for r in rows}, {"2026-10-27"})

    def test_optional_page_date_missing_says_none_and_reads_the_prices(self):
        cfg = config()
        cfg["pages"][0]["page_date_optional"] = True
        rows, _ = read(cfg, page("no_page_date"))
        self.assertEqual({r["page_date_if_shown"] for r in rows}, {"none"})
        self.assertEqual([r["model"] for r in rows], [r["model"] for r in read()[0]])

    def test_required_page_date_missing_stops_the_read(self):
        with self.assertRaisesRegex(pr.PriceReadError, "Acme: page date not found"):
            read(html=page("no_page_date"))

    def test_no_step_row_when_page_shows_no_change(self):
        html = page("good")
        html = html.replace(" through November 30, 2026.\n$4.00 starting December 1, 2026.", "")
        html = html.replace(" through November 30, 2026.\n$20.00 starting December 1, 2026.", "")
        rows, _ = read(html=html)
        self.assertEqual([r["model"] for r in rows],
                         ["alpha-1", "gemma-9 (Standard)", "beta-2"])

    def test_non_breaking_space_in_page_text_reads_as_a_space(self):
        self.assertEqual(pr.page_text("<p>$0.30&nbsp;(cached)</p>"), "$0.30 (cached)")

    def test_each_page_is_fetched_once(self):
        _, fetch = read()
        self.assertEqual(fetch.calls, [URL])

    def test_missing_model_names_provider_and_model(self):
        cfg, report = config(), []
        cfg["pages"][0]["models"][0]["anchor"] = "no-such-model |"
        rows, _ = read(cfg, report=report)
        self.assertEqual([r["model"] for r in rows if r["model"].startswith("alpha")], [])
        self.assertEqual(len(report), 1)
        for word in ("Acme", "alpha-1", "not found", "no earlier price to keep"):
            self.assertIn(word, report[0])

    def test_unparsable_price_is_refused(self):
        with self.assertRaises(pr.PriceReadError) as ctx:
            read(html=page("bad_price"))
        self.assertIn("alpha-1", str(ctx.exception))

    def test_zero_price_is_refused(self):
        with self.assertRaises(pr.PriceReadError) as ctx:
            read(html=page("zero_price"))
        self.assertIn("positive", str(ctx.exception))

    def test_input_above_output_is_refused(self):
        with self.assertRaises(pr.PriceReadError) as ctx:
            read(html=page("swapped"))
        self.assertIn("input", str(ctx.exception))
        self.assertIn("alpha-1", str(ctx.exception))

    def test_page_that_says_per_1k_is_refused_when_config_says_per_1m(self):
        with self.assertRaises(pr.PriceReadError) as ctx:
            read(html=page("per_1k"))
        self.assertIn("unit", str(ctx.exception))
        self.assertIn("Acme", str(ctx.exception))

    def test_per_1k_page_is_converted_when_config_says_per_1k(self):
        cfg = config()
        cfg["pages"][0]["unit"] = "usd_per_1k"
        cfg["pages"][0]["unit_check"] = "(?i)per 1K tokens"
        cfg["pages"][0]["models"] = cfg["pages"][0]["models"][:1]
        rows, _ = read(cfg, html=page("per_1k"))
        self.assertEqual((rows[0]["input_usd_per_1m"], rows[0]["output_usd_per_1m"]), ("1.5", "6"))
        self.assertEqual(rows[0]["unit"], "USD per 1M tokens")

    def test_unknown_unit_in_config_is_refused(self):
        cfg = config()
        cfg["pages"][0]["unit"] = "usd_per_token"
        with self.assertRaises(pr.PriceReadError) as ctx:
            read(cfg)
        self.assertIn("usd_per_token", str(ctx.exception))

    def test_step_with_different_dates_is_refused(self):
        html, report = page("good").replace("$20.00 starting December 1", "$20.00 starting December 2"), []
        read(html=html, report=report)
        self.assertEqual(len(report), 1)
        self.assertIn("gemma-9", report[0])

    def test_a_step_whose_date_has_come_is_the_current_price_and_has_no_row_of_its_own(self):
        """The page keeps saying "old through 30 November, new from 1 December" after 1 December."""
        def on(*day):
            rows = pr.read_prices(config(), fetcher({URL: page("good")}),
                                  lambda: datetime(*day, 9, 30, tzinfo=timezone.utc))
            return {r["model"]: (r["input_usd_per_1m"], r["output_usd_per_1m"]) for r in rows
                    if r["model"].startswith("gemma-9")}
        before = on(2026, 11, 30)
        self.assertEqual(sorted(before), ["gemma-9 (Standard)", "gemma-9 (Standard) from 2026-12-01"])
        new_price = before["gemma-9 (Standard) from 2026-12-01"]
        self.assertNotEqual(before["gemma-9 (Standard)"], new_price)
        for day in ((2026, 12, 1), (2026, 12, 2)):
            self.assertEqual(on(*day), {"gemma-9 (Standard)": new_price})

    def test_page_that_cannot_be_fetched_is_refused(self):
        fetch = fetcher({URL: pr.PriceReadError("Acme: could not fetch " + URL)})
        with self.assertRaises(pr.PriceReadError) as ctx:
            pr.read_prices(config(), fetch, NOW)
        self.assertIn("Acme", str(ctx.exception))


GOOGLE_URL = "https://ai.google.dev/gemini-api/docs/pricing"
SHEET_1030 = ROOT / "data" / "prices" / "price-sheet-2026-10-30.csv"


def google_config():
    cfg = json.loads((ROOT / "prices" / "sources.json").read_text(encoding="utf-8"))
    return {"pages": [p for p in cfg["pages"] if p["provider"] == "Google"]}


def read_google(html, cfg=None):
    return pr.read_prices(cfg or google_config(), fetcher({GOOGLE_URL: html}), NOW)


def prices(rows):
    return [(r["model"], r["input_usd_per_1m"], r["output_usd_per_1m"]) for r in rows]


class GoogleLayoutTests(unittest.TestCase):
    """The rendered page (22 Oct 2026) and the Markdoc source it became on 2 Nov 2026."""

    def setUp(self):
        with open(SHEET_1030, newline="", encoding="utf-8") as f:
            self.sheet_1030 = prices(r for r in csv.DictReader(f) if r["provider"] == "Google")
        self.assertEqual(len(self.sheet_1030), 6)

    def test_rendered_layout_reads_all_six_rows(self):
        rows = read_google(page("google_pricing_2026-10-22"))
        self.assertEqual(prices(rows), self.sheet_1030)
        self.assertEqual({r["page_date_if_shown"] for r in rows}, {"2026-10-19"})

    def test_markdoc_layout_reads_all_six_rows_with_the_30_oct_values(self):
        rows = read_google(page("google_pricing_2026-11-02"))
        self.assertEqual(prices(rows), self.sheet_1030)
        self.assertEqual({r["page_date_if_shown"] for r in rows}, {"none"})

    def test_each_layout_is_read_by_its_own_anchor(self):
        for keep, html in ((0, "google_pricing_2026-11-02"), (1, "google_pricing_2026-10-22")):
            cfg = google_config()
            for m in cfg["pages"][0]["models"]:
                m["anchors"] = [m["anchors"][keep]]
            with self.assertRaisesRegex(pr.PriceReadError, "model not found"):
                read_google(page(html), cfg)

    def test_neither_layout_fails_and_names_both_anchors(self):
        with self.assertRaises(pr.PriceReadError) as ctx:
            read_google("<p>Paid Tier, per 1M tokens in USD</p>")
        msg = str(ctx.exception)
        self.assertIn("Google / gemini-4-argon (Standard): model not found", msg)
        for anchor in google_config()["pages"][0]["models"][0]["anchors"]:
            self.assertIn(repr(anchor), msg)


def neighbours_config():
    def model(name):
        return {"model": name, "mode": "text", "window": 2500,
                "anchors": [f"{name}\nTry it in Google AI Studio",
                            f'model={name}" variant="ais" %}}\nTry it in Google AI Studio'],
                "input": r"Input price[^$]*\$(?P<value>[\d.]+)",
                "output": r"Output price[^$]*\$(?P<value>[\d.]+)",
                "step": {"input": r"Input price[^$]*" + STEP_VALUE,
                         "output": r"Output price[^$]*" + STEP_VALUE}}
    return {"pages": [{"provider": "Acme", "url": URL, "unit": "usd_per_1m",
                       "models": [model("model-one"), model("model-two")]}]}


class NeighbourBoundaryTests(unittest.TestCase):
    """The window is larger than a block, so only the next model's anchor keeps it inside its own block."""

    def setUp(self):
        self.md = (FIX / "neighbours_new_layout.md").read_text(encoding="utf-8")

    def test_price_missing_from_a_block_is_not_taken_from_the_next_model(self):
        report = []
        read(neighbours_config(), self.md, report=report)
        self.assertEqual(len(report), 1)
        self.assertIn("Acme / model-one: output price not found", report[0])

    def test_next_models_scheduled_change_is_not_read_as_this_models(self):
        md = self.md.replace("* $1.00\n---\n", "* $1.00\n---\n* Output price\n* Not available\n* $2.00\n---\n", 1)
        rows, _ = read(neighbours_config(), md)
        self.assertEqual(prices(rows), [
            ("model-one", "1", "2"),
            ("model-two", "3", "9"),
            ("model-two from 2026-12-01", "6", "18"),
        ])


class AnchorConfigTests(unittest.TestCase):
    def test_model_with_both_anchor_and_anchors_is_refused(self):
        cfg = config()
        cfg["pages"][0]["models"][0]["anchors"] = ["alpha-1 |"]
        with self.assertRaisesRegex(pr.PriceReadError, "Acme / alpha-1: give either 'anchor' or 'anchors'"):
            read(cfg)

    def test_model_with_no_anchor_is_refused(self):
        cfg = config()
        del cfg["pages"][0]["models"][2]["anchor"]
        with self.assertRaisesRegex(pr.PriceReadError, "Acme / beta-2: give either 'anchor' or 'anchors'"):
            read(cfg)

    def test_first_anchor_found_is_used(self):
        cfg = config()
        cfg["pages"][0]["models"][0].pop("anchor")
        cfg["pages"][0]["models"][0]["anchors"] = ["no-such-layout |", "alpha-1 |"]
        rows, _ = read(cfg)
        self.assertEqual(prices(rows)[0], ("alpha-1", "1.5", "6"))


def mistral_config():
    cfg = json.loads((ROOT / "prices" / "sources.json").read_text(encoding="utf-8"))
    return {"pages": [p for p in cfg["pages"] if p["provider"] == "Mistral"]}


def mistral_page():
    return (FIX / "mistral_pricing_2026-12-01.html").read_text(encoding="utf-8")


def read_mistral(cfg=None, md=None):
    fetch = fetcher({MISTRAL_HTML: md if md is not None else mistral_page()})
    return pr.read_prices(cfg or mistral_config(), fetch, lambda: datetime(2026, 11, 2, 6, 0, tzinfo=timezone.utc))


class KeptRowTests(unittest.TestCase):
    """Which earlier rows a model that cannot be read today keeps."""

    def kept(self, last_rows, today="2026-12-01"):
        import datetime
        now = lambda: datetime.datetime.fromisoformat(today + "T09:00:00+00:00")
        cfg = config()
        cfg["pages"][0]["models"] = cfg["pages"][0]["models"][:1]
        cfg["pages"].append({**copy.deepcopy(cfg["pages"][0]), "provider": "Other", "url": "https://example.test/other"})
        fetch = fetcher({URL: page("good"), "https://example.test/other": OSError("down")})
        rows = pr.read_prices(cfg, fetch, now, {(r["provider"], r["model"]): r for r in last_rows})
        return {r["model"]: r for r in rows if r["provider"] == "Other"}

    def test_a_step_row_from_an_older_sheet_does_not_come_back(self):
        got = self.kept([last_row("alpha-1", provider="Other", read_date="2026-11-30"),
                         last_row("alpha-1 from 2026-11-15", "4", "8", provider="Other", read_date="2026-11-01")])
        self.assertEqual(list(got), ["alpha-1"])

    def test_a_step_that_is_still_ahead_is_kept_with_its_model(self):
        got = self.kept([last_row("alpha-1", provider="Other", read_date="2026-11-30"),
                         last_row("alpha-1 from 2027-01-01", "4", "8", provider="Other", read_date="2026-11-30")])
        self.assertEqual(list(got), ["alpha-1", "alpha-1 from 2027-01-01"])

    def test_a_step_that_has_come_replaces_the_base_price_and_is_not_kept_as_a_row(self):
        got = self.kept([last_row("alpha-1", "1", "2", provider="Other", read_date="2026-11-30"),
                         last_row("alpha-1 from 2026-12-01", "4", "8", provider="Other", read_date="2026-11-30")])
        self.assertEqual(list(got), ["alpha-1"])
        self.assertEqual((got["alpha-1"]["input_usd_per_1m"], got["alpha-1"]["output_usd_per_1m"]), ("4", "8"))

    def test_each_kind_of_unreadable_row_is_kept_and_named_while_the_rest_is_read(self):
        """One readable model stays on the page, so these cases keep the last price instead of stopping the run."""
        cases = {
            "model not found": lambda c: c["models"][0].update(anchor="no-such-model |"),
            "price not a number": lambda c: c["models"][0].update(row=r"\|\s*(?P<input>[a-z]+)\s*\|\s*(?P<output>[a-z]+)"),
            "wrong unit": lambda c: c.update(unit_check="per 1K tokens only"),
            "required page date missing": lambda c: c.update(page_date=r"Updated on (?P<date>\d{4}-\d{2}-\d{2})"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                cfg = config()
                other = copy.deepcopy(cfg["pages"][0])
                other.update(provider="Other", url="https://example.test/other")
                other["models"] = other["models"][:1]
                change(other)
                cfg["pages"].append(other)
                report = []
                rows = pr.read_prices(cfg, fetcher({URL: page("good"), other["url"]: page("good")}), NOW,
                                      {("Other", "alpha-1"): last_row("alpha-1", provider="Other")}, report)
                self.assertEqual(len(report), 1)
                self.assertTrue(report[0].startswith("Other / alpha-1:"), report)
                kept = [r for r in rows if r["provider"] == "Other"]
                self.assertEqual([r["how_read"].split(" from")[0] for r in kept], ["Kept"])
                self.assertEqual(len([r for r in rows if r["provider"] == "Acme"]), 4)


class MistralPageTests(unittest.TestCase):
    """The Mistral block of prices/sources.json against the page saved on 1 Dec 2026."""

    def test_reads_small_4_and_large_4_from_the_page_text(self):
        rows = {r["model"]: r for r in read_mistral()}
        self.assertEqual((rows["Mistral Small 4"]["input_usd_per_1m"], rows["Mistral Small 4"]["output_usd_per_1m"]),
                         ("0.15", "0.6"))
        self.assertEqual((rows["Mistral Large 4"]["input_usd_per_1m"], rows["Mistral Large 4"]["output_usd_per_1m"]),
                         ("0.7", "2.1"))
        for name in ("Mistral Small 4", "Mistral Large 4"):
            self.assertEqual(rows[name]["how_read"], "Script: page text")
            self.assertEqual(rows[name]["source_url"], MISTRAL_HTML)
            self.assertEqual(rows[name]["label"], "published by Mistral")

    def test_missing_anchor_stops_the_read(self):
        md, report = mistral_page().replace("<td>Mistral Large 4</td>", "<td>Mistral Large 4.1</td>"), []
        rows = pr.read_prices(mistral_config(), fetcher({MISTRAL_HTML: md}), NOW, report=report)
        self.assertNotIn("Mistral Large 4", [r["model"] for r in rows])
        self.assertEqual(len(report), 1)
        self.assertIn("Mistral Large 4", report[0])
        self.assertIn("not found", report[0])

    def test_unparsable_price_stops_the_read(self):
        md, report = mistral_page().replace("<td>$0.7</td>", "<td>$ask</td>"), []
        pr.read_prices(mistral_config(), fetcher({MISTRAL_HTML: md}), NOW, report=report)
        self.assertEqual(len(report), 1)
        self.assertIn("Mistral Large 4", report[0])

    def test_carried_rows_keep_the_last_read_price_and_say_so(self):
        rows = {r["model"]: r for r in read_mistral()}
        self.assertEqual((rows["Mistral Large 3"]["input_usd_per_1m"], rows["Mistral Large 3"]["output_usd_per_1m"]),
                         ("0.5", "1.5"))
        self.assertEqual((rows["Mistral Medium 3.5"]["input_usd_per_1m"],
                          rows["Mistral Medium 3.5"]["output_usd_per_1m"]), ("1.5", "7.5"))
        for name in ("Mistral Large 3", "Mistral Medium 3.5"):
            row = rows[name]
            self.assertEqual(list(row), COLUMNS)
            self.assertEqual(row["how_read"], CARRIED_HOW_READ)
            self.assertEqual(row["label"], "published by Mistral, not on the page on 2026-11-02")
            self.assertEqual(row["page_date_if_shown"], "none")
            self.assertEqual(row["source_url"], MISTRAL_HTML)
            self.assertEqual(row["read_date"], "2026-11-02")
            self.assertEqual(pr.carried_from(row["how_read"]), "2026-10-30")
        self.assertIsNone(pr.carried_from(rows["Mistral Small 4"]["how_read"]))

    def test_a_carried_model_named_only_in_the_side_menu_is_still_carried(self):
        rows = {r["model"]: r for r in read_mistral()}
        self.assertEqual(rows["Mistral Large 3"]["how_read"], CARRIED_HOW_READ)

    def test_carried_model_back_on_the_page_stops_the_read(self):
        md = mistral_page().replace("<tr><td>Ministral 3 (14B)", "<tr><td>Mistral Large 3</td><td>$0.5</td><td>-</td><td>$1.5</td></tr><tr><td>Ministral 3 (14B)")
        with self.assertRaises(pr.PriceReadError) as ctx:
            read_mistral(md=md)
        self.assertIn("Mistral Large 3", str(ctx.exception))
        self.assertIn("Remove its 'carried' entry", str(ctx.exception))

    def test_carried_entry_without_a_date_stops_the_read(self):
        cfg = mistral_config()
        del cfg["pages"][0]["carried"][0]["carried_from"]
        with self.assertRaises(pr.PriceReadError) as ctx:
            read_mistral(cfg)
        self.assertIn("Mistral Large 3", str(ctx.exception))
        self.assertIn("carried_from", str(ctx.exception))


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.cfg_path = base / "sources.json"
        self.cfg_path.write_text(json.dumps(config()), encoding="utf-8")
        self.sheets = base / "sheets"
        self.sheets.mkdir()

    def run_reader(self, pages, now=NOW):
        import contextlib, io
        self.stderr = io.StringIO()
        with contextlib.redirect_stderr(self.stderr):
            return pr.run(self.cfg_path, self.sheets, fetch=fetcher(pages), now=now)

    def test_writes_dated_file_with_header_and_rows(self):
        path = self.run_reader({URL: page("good")})
        self.assertEqual(path.name, "price-sheet-2026-10-28.csv")
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        self.assertEqual(reader.fieldnames, COLUMNS)
        self.assertEqual(len(rows), 4)
        self.assertEqual({r["read_date"] for r in rows}, {"2026-10-28"})

    def two_pages(self):
        cfg = config()
        second = copy.deepcopy(cfg["pages"][0])
        second["provider"] = "Other"
        second["url"] = "https://example.test/other"
        cfg["pages"].append(second)
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        return second["url"]

    def earlier_sheet(self, day, rows):
        with open(self.sheets / f"price-sheet-{day}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS, lineterminator="\n")
            w.writeheader()
            w.writerows(rows)

    def test_nothing_is_written_when_no_page_can_be_read(self):
        html = page("good").replace("alpha-1", "alpha-9")
        cfg = config()
        cfg["pages"][0]["models"] = cfg["pages"][0]["models"][:1]
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        with self.assertRaises(pr.PriceReadError) as ctx:
            self.run_reader({URL: html})
        self.assertIn("no price could be read", str(ctx.exception))
        self.assertEqual(list(self.sheets.iterdir()), [])

    def test_a_page_that_fails_keeps_its_last_prices_and_the_sheet_is_still_written(self):
        other = self.two_pages()
        self.earlier_sheet("2026-10-27", [
            last_row("alpha-1", "9", "10", provider="Other", read_date="2026-10-20"),
            last_row("alpha-1", "1", "2", read_date="2026-10-27")])
        path = self.run_reader({URL: page("good"), other: pr.PriceReadError("Other: could not fetch")})
        with open(path, newline="", encoding="utf-8") as f:
            rows = {(r["provider"], r["model"]): r for r in csv.DictReader(f)}
        kept = rows[("Other", "alpha-1")]
        self.assertEqual((kept["input_usd_per_1m"], kept["output_usd_per_1m"]), ("9", "10"))
        self.assertEqual(kept["read_date"], "2026-10-28")
        self.assertEqual(kept["label"], "published by Other, last read on 2026-10-20, not readable on 2026-10-28")
        self.assertEqual(kept["how_read"], "Kept from the 2026-10-20 read, page not readable on 2026-10-28")
        self.assertEqual(list(kept), COLUMNS)
        self.assertEqual(rows[("Acme", "alpha-1")]["how_read"], "Script: page text")

    def test_a_row_kept_for_days_keeps_the_date_of_its_last_real_read(self):
        other = self.two_pages()
        self.earlier_sheet("2026-10-27", [
            last_row("alpha-1", "9", "10", provider="Other", read_date="2026-10-27",
                     how_read="Kept from the 2026-10-20 read, page not readable on 2026-10-27")])
        path = self.run_reader({URL: page("good"), other: pr.PriceReadError("x")})
        with open(path, newline="", encoding="utf-8") as f:
            kept = next(r for r in csv.DictReader(f) if r["provider"] == "Other" and r["model"] == "alpha-1")
        self.assertIn("last read on 2026-10-20, not readable on 2026-10-28", kept["label"])

    def test_the_reason_is_printed_for_each_unreadable_row(self):
        other = self.two_pages()
        self.run_reader({URL: page("good"), other: pr.PriceReadError("Other: could not fetch")})
        lines = self.stderr.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(line.startswith("NOT READABLE: Other / ") for line in lines))

    def test_two_read_dates_in_one_file_are_refused(self):
        rows, _ = read()
        rows[1]["read_date"] = "2026-10-29"
        with self.assertRaises(pr.PriceReadError) as ctx:
            pr.write_sheet(rows, self.sheets)
        self.assertIn("read date", str(ctx.exception))
        self.assertEqual(list(self.sheets.iterdir()), [])

    def test_run_that_crosses_midnight_utc_is_refused(self):
        times = iter([datetime(2026, 10, 28, 23, 59, 59, tzinfo=timezone.utc),
                      datetime(2026, 10, 29, 0, 0, 3, tzinfo=timezone.utc)])
        with self.assertRaises(pr.PriceReadError) as ctx:
            self.run_reader({URL: page("good")}, now=lambda: next(times))
        self.assertIn("midnight", str(ctx.exception))
        self.assertEqual(list(self.sheets.iterdir()), [])

    def test_existing_sheet_for_the_day_is_kept_and_no_request_is_made(self):
        existing = self.sheets / "price-sheet-2026-10-28.csv"
        existing.write_text("keep me", encoding="utf-8")
        fetch = fetcher({URL: page("good")})
        with self.assertRaises(pr.PriceReadError):
            pr.run(self.cfg_path, self.sheets, fetch=fetch, now=NOW)
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(fetch.calls, [])


class RepoConfigTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "prices" / "sources.json").read_text(encoding="utf-8"))

    def test_sources_cover_the_models_of_the_20_oct_sheet(self):
        with open(SHEET_1020, newline="", encoding="utf-8") as f:
            sheet = list(csv.DictReader(f))
        self.assertEqual(len(sheet), 31)
        want = [(r["provider"], r["model"], r["source_url"]) for r in sheet]
        # On 2 Nov 2026 Mistral added Large 4 and dropped two models. On 1 Dec 2026 its table was read from the
        # page text again, and xAI no longer listed grok-build-0.1.
        want = [(p, m, MISTRAL_HTML if m == "Mistral Small 4" else u) for p, m, u in want
                if m != "grok-build-0.1" and p != "Fireworks"]  # Fireworks terms do not allow the read
        want.append(("Mistral", "Mistral Large 4", MISTRAL_HTML))
        # Claude Fable 5.2 was added on 1 Dec 2026, for the reads from 2 Dec 2026 on.
        want.append(("Anthropic", "Claude Fable 5.2", "https://claude.com/pricing"))
        got = [(p["provider"], m["model"], p["url"]) for p in self.cfg["pages"] for m in p["models"]]
        got += [(p["provider"], c["model"], c["source_url"])
                for p in self.cfg["pages"] for c in p.get("carried", [])]
        self.assertEqual(sorted(got), sorted(want))

    def test_every_model_has_a_way_to_read_both_prices(self):
        for p in self.cfg["pages"]:
            for m in p["models"]:
                self.assertTrue("anchor" in m or m.get("anchors"), m["model"])
                self.assertTrue("row" in m or ("input" in m and "output" in m), m["model"])


if __name__ == "__main__":
    unittest.main()
