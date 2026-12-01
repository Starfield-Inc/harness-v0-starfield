import csv
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from harness import daily_prices
from harness.checks import FLAG, PASS
from harness.checks.prices import COLUMNS

DAY = date(2026, 12, 1)


def write(path, day, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(COLUMNS)
        for model, how, label in rows:
            w.writerow([day, "A", model, "1", "2", "USD per 1M tokens", "https://x.test", "none", how, label])


class UnreadableRowsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        (self.repo / "data" / "prices").mkdir(parents=True)
        (self.repo / "prices").mkdir()
        (self.repo / "prices" / "row-changes.json").write_text("{}")
        write(self.repo / "data/prices/price-sheet-2026-11-30.csv", "2026-11-30",
              [("m1", "RAW", "published by A"), ("m2", "RAW", "published by A")])

    def reader(self, lines):
        def read(argv):
            out = Path(argv[argv.index("--out-dir") + 1])
            write(out / "price-sheet-2026-12-01.csv", "2026-12-01", [
                ("m1", "RAW", "published by A"),
                ("m2", "Kept from the 2026-11-30 read, page not readable on 2026-12-01",
                 "published by A, last read on 2026-11-30, not readable on 2026-12-01")])
            for line in lines:
                print(line, file=sys.stderr)
            return 0
        return read

    def test_each_not_readable_line_becomes_one_flag(self):
        res = daily_prices.run(DAY, self.repo, self.reader(["NOT READABLE: A / m2: page changed"]))
        by_name = {c.name: c for c in res.checks}
        self.assertEqual(by_name["price read"].status, PASS)
        self.assertEqual(by_name["unreadable rows"].status, FLAG)
        self.assertEqual(by_name["unreadable rows"].detail, "last price kept: A / m2: page changed")
        self.assertEqual(by_name["carried rows"].status, FLAG)
        self.assertEqual(by_name["price changes"].status, PASS)

    def test_no_such_line_means_no_such_check(self):
        res = daily_prices.run(DAY, self.repo, self.reader([]))
        self.assertNotIn("unreadable rows", [c.name for c in res.checks])


if __name__ == "__main__":
    unittest.main()
