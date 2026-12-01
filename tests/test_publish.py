import csv
import json
import subprocess
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from harness.checks import FAIL, FLAG, PASS, Check
from harness.daily_types import PriceResult
from harness import publish as publish_module
from harness.publish import (build_pr_body, compare_page_to_sheet,
                             index_line, next_variant, notes_from_page, price_changes, publish, render_price_page,
                             run_command, scan_added_lines)
from harness.price_table import COLUMNS
from harness.slack_notify import build_run_message

DAY = date(2026, 10, 30)
PREV = date(2026, 10, 29)
MAIN = [("xAI", "grok-4.7", "2", "6"), ("Anthropic", "Claude Sonnet 5.5", "2", "10"),
        ("OpenAI", "gpt-6.1-sol", "2", "10"), ("Google", "gemini-4-argon (Standard)", "2", "10")]
OTHER = [("Groq", "openai/gpt-oss-20b", "0.075", "0.30"), ("Mistral", "Mistral Small 4", "0.15", "0.60")]
STEP = ("Google", "gemini-4-argon (Standard) from 2026-12-01", "4", "20")
NOTES = "- A note kept from the earlier page.\n- If a price here is wrong, tell us through the [corrections log](/research/corrections/)."
SHA_URL = "https://github.com/Starfield-Inc/harness-v0-starfield"
MAJOR = {"models": [{"provider": p, "model": m} for p, m, *_ in MAIN]}
# DAY is the weekly refresh day unless a test says otherwise, so a day with no price change still opens a PR.
publish_module.REFRESH_WEEKDAY = DAY.weekday()


def write_sheet(path, day, rows):
    with Path(path).open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for provider, model, i, o in rows:
            w.writerow([day.isoformat(), provider, model, i, o, "USD per 1M tokens", "https://example.com/pricing",
                        "none", "Script: page text", f"published by {provider}"])


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x05\x00\x00\x00\x02\xd0\x08\x06\x00\x00\x00\xff\xfe"


def render_cover(clone, key):
    """What `npm run graphics -- heroes <key>` leaves behind: the cover and its line in heroes.json."""
    hero = clone / "assets/research-covers" / key.removeprefix("research/") / "hero.png"
    hero.parent.mkdir(parents=True, exist_ok=True)
    hero.write_bytes(PNG)
    manifest = clone / "assets/news/heroes.json"
    data = json.loads(manifest.read_text())
    data[key] = "fedcba9876543210"
    manifest.write_text(json.dumps(data, indent=2) + "\n")


class Fake:
    """Runs git for real (against local bare repos) and answers gh, curl, npm and node from a table."""

    def __init__(self):
        self.calls = []
        self.pr_list = "[]"
        self.fail_on = set()
        self.git_fail = set()
        self.gh_fail = set()
        self.osascript_raises = False
        self.public = "200"
        self.raise_on = set()
        self.renders = True

    def __call__(self, argv, cwd=None, env=None):
        self.calls.append((list(argv), cwd, env))
        out = lambda text="", rc=0, err="": subprocess.CompletedProcess(argv, rc, text, err)
        if any(" ".join(argv).startswith(r) for r in self.raise_on):
            raise RuntimeError(f"{argv[0]} crashed at /Users/someone/secret/path")
        if argv[0] == "git":
            if " ".join(argv[:2]) in self.git_fail:
                return out("", 128, "fatal: could not read from remote")
            return subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
        if argv[0] == "osascript":
            if self.osascript_raises:
                raise OSError("no osascript here")
            return out("")
        if argv[:2] == ["gh", "pr"] and argv[2] in self.gh_fail:
            return out("", 1, "gh: not logged in to github.com")
        if argv[:3] == ["gh", "pr", "list"]:
            return out(self.pr_list)
        if argv[:3] == ["gh", "pr", "create"]:
            return out("https://github.com/Starfield-Inc/starfield-website/pull/99\n")
        if argv[0] == "curl":
            return out(self.public)
        key = " ".join(argv[:3])
        if any(f in key for f in self.fail_on):
            return out("", 1, f"{key} broke at /Users/someone/secret/path")
        if argv[:5] == ["npm", "run", "graphics", "--", "heroes"] and self.renders:
            render_cover(Path(cwd), argv[5])
        return out("ok")

    def argvs(self):
        return [c[0] for c in self.calls]


SITE_URL = "https://github.com/Starfield-Inc/starfield-website.git"


class GithubFake(Fake):
    """The site URL is a GitHub URL, so the job can ask gh to compare branches. Git still runs against the
    local bare repo, and `gh api .../compare` is answered from that repo's real history."""

    def __init__(self, site_remote):
        super().__init__()
        self.site_remote = str(site_remote)
        self.api_fails = False

    def __call__(self, argv, cwd=None, env=None):
        argv = [self.site_remote if a == SITE_URL else a for a in argv]
        if argv[0] == "git" and any(a.startswith(("https://", "git@")) for a in argv):
            raise AssertionError(f"git would reach GitHub: {argv}")
        if argv[:2] == ["gh", "api"]:
            self.calls.append((list(argv), cwd, env))
            return self.compare(argv)
        return super().__call__(argv, cwd, env)

    def compare(self, argv):
        if self.api_fails:
            return subprocess.CompletedProcess(argv, 1, "", "gh: HTTP 502")
        base, head = argv[2].split("/compare/", 1)[1].split("...")
        behind, ahead = git(self.site_remote, "rev-list", "--left-right", "--count", f"{base}...{head}").split()
        messages = [m.strip() for m in git(self.site_remote, "log", "--reverse", "--format=%B%x00",
                                           f"{base}..{head}").split("\0") if m.strip()]
        body = {"status": "ahead", "ahead_by": int(ahead), "behind_by": int(behind),
                "commits": [{"commit": {"message": m}} for m in messages]}
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")


class Setup:
    def __init__(self, root, changed=False):
        root = Path(root)
        self.harness_remote, self.site_remote = root / "harness.git", root / "site.git"
        for r in (self.harness_remote, self.site_remote):
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(r)], check=True)
        self.repo = root / "harness"
        subprocess.run(["git", "clone", "-q", str(self.harness_remote), str(self.repo)], check=True, capture_output=True)
        git(self.repo, "checkout", "-q", "-b", "main")
        (self.repo / "data/prices").mkdir(parents=True)
        (self.repo / "prices").mkdir()
        (self.repo / "prices/major-models.json").write_text(json.dumps(MAJOR), encoding="utf-8")
        self.prev_sheet = self.repo / "data/prices/price-sheet-2026-10-29.csv"
        write_sheet(self.prev_sheet, PREV, MAIN + OTHER + [STEP])
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "first")
        git(self.repo, "push", "-q", "origin", "main")
        today = [(p, m, i, "7" if changed and m == "grok-4.7" else o) for p, m, i, o in MAIN] + OTHER + [STEP]
        self.sheet = self.repo / "data/prices/price-sheet-2026-10-30.csv"
        write_sheet(self.sheet, DAY, today)

        seed = root / "seed"
        subprocess.run(["git", "clone", "-q", str(self.site_remote), str(seed)], check=True, capture_output=True)
        git(seed, "checkout", "-q", "-b", "main")
        for d in ("assets/research", "assets/news", "content/research", "content/graphics/research", "deploy"):
            (seed / d).mkdir(parents=True)
        (seed / "deploy/graphics.mjs").write_text(
            "export const VARIANTS = ['orbits', 'horizon', 'band', 'rings', 'twin', 'eclipse', 'scan', 'bokeh'];\n")
        (seed / "content/graphics/research/prices-2026-10-28.json").write_text('{"hero": {"variant": 7}, "blocks": []}\n')
        (seed / "content/graphics/research/prices-2026-10-29.json").write_text('{"hero": {"variant": 6}, "blocks": []}\n')
        (seed / "assets/news/heroes.json").write_text('{\n  "research/prices-2026-10-29": "0123456789abcdef"\n}\n')
        (seed / "assets/research/price-sheet-2026-10-29.csv").write_text(self.prev_sheet.read_text())
        (seed / "content/research/prices-2026-10-29.md").write_text(
            f"---\ntitle: x\n---\nbody\n\n## Notes\n\n{NOTES}\n\n## Data\n\nraw\n")
        (seed / "content/research/prices.md").write_text(
            "---\nupdated: 2026-10-29\n---\nintro\n\n## Price pages\n\n- [Prices read on 29 Oct 2026](/x/). No price changed since the 28 Oct 2026 read.\n")
        (seed / "deploy/pages.test.mjs").write_text("const RESEARCH_FILES = ['prices.md', 'prices-2026-10-29.md'];\n")
        (seed / "deploy/harness-manifest.json").write_text(json.dumps({
            "harness": {"repo": SHA_URL + ".git", "commit": "0" * 40, "commitVerified": True},
            "files": [{"harness": "data/prices/price-sheet-2026-10-29.csv",
                       "site": "assets/research/price-sheet-2026-10-29.csv", "sha256": "ab"}]}, indent=2) + "\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "site")
        git(seed, "push", "-q", "origin", "main")

        self.env = {"HARNESS_SITE_REPO_URL": str(self.site_remote), "HARNESS_SITE_WORKDIR": str(root / "work"),
                    "HARNESS_GH_CONFIG_DIR": str(root / "gh"), "HARNESS_CHROME": str(root / "chrome")}
        (root / "chrome").write_text("")
        self.price = PriceResult(DAY, self.sheet, self.prev_sheet, [Check("prices ok", PASS, "fine")])


def owner_state(repo):
    return (git(repo, "rev-parse", "HEAD"), git(repo, "branch", "--show-current"), git(repo, "diff", "--cached"))


def temp_refs(repo):
    """Leftovers of the job in the owner's repository: daily-data branches and extra worktrees."""
    return git(repo, "branch", "--list", "daily-data-*"), len(git(repo, "worktree", "list").splitlines())


DATA_PUSH = ["git", "push", "origin", "daily-data-2026-10-30:main"]
PR_URL = "https://github.com/Starfield-Inc/starfield-website/pull/99"


def own_pr(url, draft, fork=False, state="OPEN"):
    """One entry of `gh pr list --json`, as gh prints it."""
    return {"number": int(url.rsplit("/", 1)[1]), "url": url, "isDraft": draft, "state": state, "isCrossRepository": fork,
            "headRepositoryOwner": {"login": "someone" if fork else "Starfield-Inc"}, "headRefName": "daily-2026-10-30"}


class PageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def page(self, changed):
        s = Setup(self.tmp.name, changed)
        text = render_price_page(s.sheet, s.prev_sheet, [PREV, DAY], NOTES, "data/prices", SHA_URL)
        return s, text

    def test_no_change_page_follows_the_existing_wording(self):
        s, text = self.page(False)
        self.assertIn('title: "Model prices, read 30 Oct 2026"', text)
        self.assertIn("No price changed since the 29 Oct 2026 read.", text)
        self.assertIn("Input and output prices of 4 main and 2 other AI models", text)
        self.assertIn("Table: Prices of the four main models in Model Watch #1, read on 30 Oct 2026", text)
        self.assertIn("Google gemini-4-argon (Standard) from 2026-12-01: input $4, output $20.", text)
        self.assertIn("We read each price from the provider's own pricing page. We do not use third-party price trackers.", text)
        self.assertNotIn("read by script", text)
        self.assertNotIn("archived copy", text)
        self.assertIn("| Groq | openai/gpt-oss-20b | $0.075 | $0.30 | no change | published by Groq |", text)
        self.assertEqual(notes_from_page(text), NOTES)
        self.assertEqual(price_changes(s.sheet, s.prev_sheet), [])
        self.assertEqual(index_line(DAY, PREV, []),
                         "- [Prices read on 30 Oct 2026](/research/prices/2026-10-30/). No price changed since the 29 Oct 2026 read.")

    def test_change_page_lists_the_change(self):
        s, text = self.page(True)
        changes = price_changes(s.sheet, s.prev_sheet)
        self.assertEqual(changes, ["xAI grok-4.7: output $6 -> $7"])
        self.assertIn("Prices changed since the 29 Oct 2026 read: xAI grok-4.7: output $6 -> $7.", text)
        self.assertNotIn("No price changed", text)
        self.assertIn("| xAI | grok-4.7 | $2 | $7 | output $6 -> $7 | published by xAI |", text)
        self.assertIn("1 price changed since the 29 Oct 2026 read.", index_line(DAY, PREV, changes))
        self.assertEqual(compare_page_to_sheet(text, s.sheet, s.prev_sheet), [])

    def test_comparison_catches_a_planted_wrong_number(self):
        s, text = self.page(False)
        self.assertEqual(compare_page_to_sheet(text, s.sheet, s.prev_sheet), [])
        bad = text.replace("| Anthropic | Claude Sonnet 5.5 | $2 | $10 |", "| Anthropic | Claude Sonnet 5.5 | $2 | $11 |")
        problems = compare_page_to_sheet(bad, s.sheet, s.prev_sheet)
        self.assertEqual(len(problems), 1)
        self.assertIn("Claude Sonnet 5.5 output is '$11' on the page, '$10' in the sheet", problems[0])
        self.assertTrue(compare_page_to_sheet(text.replace("| Mistral | Mistral Small 4 |", "| Mistral | Mistral Smal 4 |"), s.sheet, s.prev_sheet))
        self.assertTrue(compare_page_to_sheet(text.replace("The price in the table is the price until 2026-12-01.", ""), s.sheet, s.prev_sheet))

    def test_privacy_scan_ignores_github_links_and_catches_paths(self):
        self.assertEqual(scan_added_lines("+see https://github.com/Starfield-Inc/h/blob/main/data/prices/a.csv", {}), [])
        self.assertEqual(scan_added_lines("+++ b/x\n+file at /Users/someone/x", {}), ["/Users/", "local path"])
        self.assertEqual(scan_added_lines(" /Users/context line not added", {}), [])

    def test_privacy_scan_ignores_an_alias_the_job_left_out_as_public(self):
        diff = "+gpu,tok_s\n+Tesla V100-SXM3-32GB,200"
        self.assertEqual(scan_added_lines(diff, {"HARNESS_GPU_SSH": "gpu"}), ["private term"])
        self.assertEqual(scan_added_lines(diff, {"HARNESS_GPU_SSH": "gpu", "HARNESS_PUBLIC_TERMS": "gpu"}), [])


CARRIED_NOTE = ("- Mistral Large 3 and Mistral Medium 3.5 are no longer on Mistral's pricing page. "
                "The prices shown are the ones read on 30 Oct 2026.")


class CarriedPageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.today, self.prev = d / "price-sheet-2026-11-02.csv", d / "price-sheet-2026-10-30.csv"
        carried = [("Mistral Large 3", "0.5", "1.5"), ("Mistral Medium 3.5", "1.5", "7.5")]
        write_sheet(self.prev, DAY, MAIN + OTHER + [("Mistral", m, i, o) for m, i, o in carried])
        write_sheet(self.today, date(2026, 11, 2), MAIN + OTHER)
        with self.today.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for model, i, o in carried:
                w.writerow(["2026-11-02", "Mistral", model, i, o, "USD per 1M tokens",
                            "https://docs.mistral.ai/inference/pricing", "none",
                            "Carried forward from the 2026-10-30 read, no longer on the provider's page",
                            "published by Mistral, not on the page on 2026-11-02"])

    def page(self, notes=NOTES):
        return render_price_page(self.today, self.prev, [DAY], notes, "data/prices", SHA_URL)

    def test_page_shows_carried_rows_and_one_note_line(self):
        text = self.page()
        self.assertIn("| Mistral | Mistral Large 3 | $0.50 | $1.50 | carried forward from 30 Oct 2026 |", text)
        self.assertIn(NOTES + "\n" + CARRIED_NOTE + "\n\n## Data", text)
        self.assertEqual(text.count("no longer on Mistral's pricing page"), 1)
        self.assertIn("No price changed since the 30 Oct 2026 read.", text)
        self.assertEqual(compare_page_to_sheet(text, self.today, self.prev), [])

    def test_notes_copied_from_the_previous_page_do_not_repeat_the_carried_note(self):
        copied = notes_from_page(self.page())
        self.assertEqual(self.page(copied), self.page())

    def test_carried_note_leaves_the_notes_once_the_rows_are_gone(self):
        write_sheet(self.today, date(2026, 11, 2), MAIN + OTHER)
        self.assertNotIn("no longer on", render_price_page(
            self.today, self.prev, [DAY], NOTES + "\n" + CARRIED_NOTE, "data/prices", SHA_URL))

    def test_comparison_catches_a_missing_carried_note(self):
        problems = compare_page_to_sheet(self.page().replace(CARRIED_NOTE, ""), self.today, self.prev)
        self.assertTrue(any("carried-forward note" in p for p in problems), problems)


class BodyTests(unittest.TestCase):
    def test_draft_body_says_so_at_the_top_and_lists_flags(self):
        checks = [Check("a", PASS, "ok"), Check("b", FAIL, "broke"), Check("c", FLAG, "look at this")]
        body = build_pr_body(["Daily data."], "a" * 40, SHA_URL, checks)
        self.assertTrue(body.startswith("**Checks failed. Do not merge until fixed.**"))
        self.assertIn("| b | FAIL | broke |", body)
        self.assertIn("## Needs your look\n\n- c: look at this", body)

    def test_normal_body_has_no_warning(self):
        body = build_pr_body(["Daily data."], "a" * 40, SHA_URL, [Check("a", PASS, "ok")])
        self.assertNotIn("Do not merge", body)
        self.assertIn("Nothing flagged.", body)
        self.assertIn("Harness commit: " + "a" * 40, body)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = Setup(self.tmp.name)
        self.fake = Fake()

    def run_publish(self, s=None):
        s = s or self.s
        return publish(DAY, s.repo, s.price, s.env, runner=self.fake)

    def test_full_run_pushes_harness_then_opens_a_normal_pr(self):
        res = self.run_publish()
        self.assertFalse(res.draft)
        self.assertEqual(res.pr_urls, ["https://github.com/Starfield-Inc/starfield-website/pull/99"])
        remote_log = git(self.s.harness_remote, "log", "--format=%s", "-3").splitlines()
        self.assertEqual(remote_log[:2], ["Add price sheet read by the script on 30 Oct 2026", "first"])
        self.assertEqual(git(self.s.harness_remote, "rev-parse", "main"), res.harness_sha)
        self.assertNotIn("Co-Authored-By", git(self.s.harness_remote, "log", "-2", "--format=%B"))
        self.assertEqual(git(self.s.harness_remote, "log", "-1", "--format=%an <%ae>"),
                         "esteban657 <344872025+esteban657@users.noreply.github.com>")
        tree = git(self.s.harness_remote, "ls-tree", "-r", "--name-only", "main")
        self.assertIn("data/prices/price-sheet-2026-10-30.csv", tree)
        self.assertNotIn("data/speed", tree)

        site = Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30"
        self.assertEqual(git(self.s.site_remote, "rev-parse", "daily-2026-10-30"), git(site, "rev-parse", "HEAD"))
        manifest = json.loads((site / "deploy/harness-manifest.json").read_text())
        self.assertEqual(manifest["harness"]["commit"], res.harness_sha)
        self.assertEqual([f["site"] for f in manifest["files"]],
                         ["assets/research/price-sheet-2026-10-29.csv", "assets/research/price-sheet-2026-10-30.csv"])
        self.assertTrue((site / "content/research/prices-2026-10-30.md").exists())
        self.assertIn("- [Prices read on 30 Oct 2026]", (site / "content/research/prices.md").read_text())
        self.assertIn("updated: 2026-10-30", (site / "content/research/prices.md").read_text())
        self.assertIn("'prices-2026-10-30.md']", (site / "deploy/pages.test.mjs").read_text())

        npm = [a for a in self.fake.argvs() if a[0] in ("npm", "node")]
        self.assertEqual([" ".join(a[:3]) for a in npm],
                         ["npm ci", "npm run sync:harness", "npm run harness:check", "npm run build", "npm run graphics",
                          "node --test deploy/content.golden.test.mjs",
                          "npm test", "npm run content:check", "npm run seo:check"])
        golden = next(c for c in self.fake.calls if c[0][0] == "node")
        self.assertEqual(golden[2], {"UPDATE_GOLDEN": "1"})
        create = next(c for c in self.fake.calls if c[0][:3] == ["gh", "pr", "create"])
        self.assertEqual(create[2], {"GH_CONFIG_DIR": self.s.env["HARNESS_GH_CONFIG_DIR"]})
        self.assertNotIn("--draft", create[0])
        self.assertEqual(create[0][create[0].index("--title") + 1], "Daily data: prices, 30 Oct 2026")
        body = (Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30.pr-body.md").read_text()
        for name in ("prices ok", "price page matches sheet", "harness commit is public", "site tests",
                     "no host details in site files"):
            self.assertIn(f"| {name} |", body)
        self.assertNotIn("speed", body.lower())
        self.assertIn("page notes", body.split("## Needs your look")[1])

    def test_never_merges_forces_or_deploys(self):
        self.run_publish()
        allowed = (["git", "merge", "--ff-only", "origin/main"], ["git", "worktree", "remove", "--force"])
        for argv in self.fake.argvs():
            if argv == allowed[0] or argv[:4] == allowed[1]:
                continue
            self.assertFalse({"merge", "--auto", "--auto-merge", "--force", "-f", "--force-with-lease", "--admin"} & set(argv), argv)
            self.assertNotEqual(argv[:2], ["gh", "run"])
        pushes = [a for a in self.fake.argvs() if a[:2] == ["git", "push"]]
        self.assertEqual(pushes, [DATA_PUSH, ["git", "push", "-u", "origin", "daily-2026-10-30"]])

    def test_remote_git_commands_carry_the_login_in_env_and_local_ones_need_none(self):
        self.run_publish()
        keys = {"GH_CONFIG_DIR", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0",
                "GIT_CONFIG_KEY_1", "GIT_CONFIG_VALUE_1", "GIT_TERMINAL_PROMPT"}
        remote = [(a, e) for a, _, e in self.fake.calls if a[0] == "git" and a[1] in {"clone", "fetch", "push", "ls-remote"}]
        self.assertEqual({a[1] for a, _ in remote}, {"clone", "fetch", "push", "ls-remote"})
        for argv, env in remote:
            self.assertTrue(keys <= set(env or {}), argv)
            self.assertEqual(env["GH_CONFIG_DIR"], self.s.env["HARNESS_GH_CONFIG_DIR"])
            self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
            self.assertEqual((env["GIT_CONFIG_VALUE_0"], env["GIT_CONFIG_VALUE_1"]), ("", "!gh auth git-credential"))
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        for argv, _, env in self.fake.calls:
            if argv[0] == "git" and argv[1] in {"status", "commit", "worktree"}:
                self.assertFalse(env and "GIT_CONFIG_COUNT" in env, argv)
        self.assertEqual([a for a, _ in remote if a[1] == "push"],
                         [DATA_PUSH, ["git", "push", "-u", "origin", "daily-2026-10-30"]])

    def test_the_login_path_is_in_no_command_line_and_no_report(self):
        gh_dir = self.s.env["HARNESS_GH_CONFIG_DIR"]
        logs = Path(self.tmp.name) / "logs"
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(logs)
        self.fake.git_fail = {"git push"}
        self.fake.raise_on = {"git push -u"}
        res = self.run_publish()
        for argv in self.fake.argvs():
            self.assertFalse(any(gh_dir in a for a in argv), argv)
        reports = list(logs.glob("harness-daily-*.log"))
        self.assertTrue(reports)
        for report in reports:
            self.assertNotIn(gh_dir, report.read_text())
        self.assertNotIn(gh_dir, str(res))

    def test_the_guard_still_refuses_merge_force_and_plus_refspecs(self):
        run = publish_module._with_git_credentials(self.fake, self.s.env)
        for argv in (["git", "merge", "x"], ["git", "push", "--force", "origin", "x"],
                     ["gh", "pr", "merge", "--auto"], ["gh", "pr", "merge", "--admin"],
                     ["git", "push", "origin", "+x:main"]):
            with self.assertRaises(publish_module.PublishError):
                publish_module._sh(run, argv)

    def body(self, s=None):
        s = s or self.s
        return (Path(s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30.pr-body.md").read_text()

    def harness_pushes(self, fake=None):
        return [a for a in (fake or self.fake).argvs() if a[:2] == ["git", "push"] and "-u" not in a]

    def test_push_command_from_env_is_ignored(self):
        for i, cmd in enumerate(["git push --force-with-lease=main origin main", "git push -fu origin main",
                                 "git -C . push origin +main", "git push --mirror origin",
                                 "sh -c 'git push -f origin main'"]):
            with self.subTest(cmd=cmd):
                s, fake = Setup(Path(self.tmp.name) / f"cmd{i}"), Fake()
                s.env["HARNESS_PUSH_CMD"] = cmd
                publish(DAY, s.repo, s.price, s.env, runner=fake)
                self.assertEqual(self.harness_pushes(fake), [DATA_PUSH])
                self.assertFalse([a for a in fake.argvs() if a[0] == "sh" or "-C" in a])

    def owner_on_a_branch_with_staged_work(self):
        git(self.s.repo, "checkout", "-q", "-b", "work")
        (self.s.repo / "notes.txt").write_text("owner work\n")
        git(self.s.repo, "add", "notes.txt")
        return owner_state(self.s.repo)

    def test_owner_branch_and_index_are_untouched_by_a_failed_run(self):
        before = self.owner_on_a_branch_with_staged_work()
        self.fake.fail_on = {"npm test"}
        res = self.run_publish()
        self.assertTrue(res.draft)
        self.assertEqual(owner_state(self.s.repo), before)
        self.assertEqual(temp_refs(self.s.repo), ("", 1))
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")

    def test_owner_branch_and_index_are_untouched_by_a_successful_run(self):
        before = self.owner_on_a_branch_with_staged_work()
        res = self.run_publish()
        self.assertFalse(res.draft)
        self.assertEqual(owner_state(self.s.repo), before)
        self.assertEqual(temp_refs(self.s.repo), ("", 1))
        self.assertEqual(git(self.s.harness_remote, "rev-parse", "main"), res.harness_sha)
        self.assertTrue(self.s.sheet.exists())
        self.assertIn("not on main, so local main was not updated", res.text)
        self.assertIn("not on main, so local main was not updated", self.body())
        self.assertNotIn("work", self.body().split("## Checks")[0])

    def test_success_on_main_fast_forwards_local_main_and_keeps_staged_work(self):
        (self.s.repo / "notes.txt").write_text("owner work\n")
        git(self.s.repo, "add", "notes.txt")
        staged = git(self.s.repo, "diff", "--cached")
        res = self.run_publish()
        self.assertEqual(git(self.s.repo, "rev-parse", "HEAD"), res.harness_sha)
        self.assertEqual(git(self.s.repo, "branch", "--show-current"), "main")
        self.assertEqual(git(self.s.repo, "diff", "--cached"), staged)
        self.assertEqual(git(self.s.repo, "status", "--porcelain", "--", "data", "results"), "")
        self.assertIn("Local main was fast-forwarded", res.text)
        self.assertEqual(temp_refs(self.s.repo), ("", 1))

    def test_staged_data_file_on_main_stops_the_fast_forward(self):
        git(self.s.repo, "add", str(self.s.sheet))
        before = owner_state(self.s.repo)
        res = self.run_publish()
        self.assertFalse(res.draft)
        self.assertEqual(owner_state(self.s.repo), before)
        self.assertTrue(self.s.sheet.exists())
        self.assertIn("local main was not updated", res.text)

    def test_exception_after_the_data_commit_leaves_nothing_behind(self):
        before = owner_state(self.s.repo)
        self.fake.raise_on = {"npm test"}
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(Path(self.tmp.name) / "logs")
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        self.assertEqual(owner_state(self.s.repo), before)
        self.assertEqual(temp_refs(self.s.repo), ("", 1))
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")
        self.assertFalse((Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-data-2026-10-30").exists())

        self.fake = Fake()
        self.fake.fail_on = {"npm test"}
        self.run_publish()
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")

    def test_owner_local_commits_are_never_pushed(self):
        (self.s.repo / "notes.txt").write_text("owner work\n")
        git(self.s.repo, "add", "notes.txt")
        git(self.s.repo, "commit", "-q", "-m", "owner work, not for publishing")
        res = self.run_publish()
        self.assertFalse(res.draft)
        log = git(self.s.harness_remote, "log", "--format=%s").splitlines()
        self.assertNotIn("owner work, not for publishing", log)
        self.assertIn("Add price sheet read by the script on 30 Oct 2026", log)
        self.assertEqual(git(self.s.repo, "log", "-1", "--format=%s"), "owner work, not for publishing")
        self.assertIn("local main was not updated", res.text)

    def test_leftover_worktree_and_branch_of_a_crashed_run_are_removed(self):
        leftover = Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-data-2026-10-30"
        git(self.s.repo, "worktree", "add", "-q", "-b", "daily-data-2026-10-30", str(leftover), "HEAD")
        (leftover / "half-copied.csv").write_text("x\n")
        git(leftover, "commit", "-q", "--allow-empty", "-m", "crashed run, never published")
        res = self.run_publish()
        self.assertFalse(res.draft)
        self.assertNotIn("crashed run, never published", git(self.s.harness_remote, "log", "--format=%s"))
        self.assertEqual(temp_refs(self.s.repo), ("", 1))

    def test_push_after_crash_says_the_data_is_public(self):
        self.fake.raise_on = {"git push -u origin daily-2026-10-30"}
        logdir = Path(self.tmp.name) / "logs"
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(logdir)
        res = self.run_publish()
        pushed = git(self.s.harness_remote, "rev-parse", "main")
        self.assertEqual(res.pr_urls, [])
        self.assertEqual(res.harness_sha, pushed)
        self.assertIn(f"The data is already public: harness commit {pushed}", res.text)
        log = (logdir / "harness-daily-2026-10-30.log").read_text()
        self.assertIn(f"The data is already public: harness commit {pushed}", log)
        self.assertIn("RuntimeError", log)
        self.assertNotIn("/Users/someone", log + res.text)
        self.assertTrue([a for a in self.fake.argvs() if a[0] == "osascript"])
        self.assertEqual(temp_refs(self.s.repo), ("", 1))

    def test_pr_create_failure_after_the_push_says_the_data_is_public(self):
        self.fake.gh_fail = {"create"}
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(Path(self.tmp.name) / "logs")
        res = self.run_publish()
        pushed = git(self.s.harness_remote, "rev-parse", "main")
        self.assertIn(f"The data is already public: harness commit {pushed}", res.text)

    def test_missing_env_key_writes_the_report_instead_of_raising(self):
        del self.s.env["HARNESS_GH_CONFIG_DIR"]
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(Path(self.tmp.name) / "logs")
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        self.assertIn("HARNESS_GH_CONFIG_DIR is not set", (Path(self.tmp.name) / "logs/harness-daily-2026-10-30.log").read_text())

    def test_failed_input_check_pushes_nothing_and_opens_a_draft(self):
        self.s.price = PriceResult(DAY, self.s.sheet, self.s.prev_sheet, [Check("prices bad", FAIL, "no")])
        res = self.run_publish()
        self.assertTrue(res.draft)
        self.assertEqual(res.pr_urls, ["https://github.com/Starfield-Inc/starfield-website/pull/99"])
        self.assertEqual(self.harness_pushes(), [])
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")
        self.assertEqual(git(self.s.repo, "log", "--format=%s"), "first")
        self.assertTrue(self.s.sheet.exists())
        body = self.body()
        self.assertTrue(body.startswith("Data was not pushed to the public repository because checks failed"))
        self.assertIn("| prices bad | FAIL |", body)
        self.assertNotIn("Harness commit:", body)
        site = Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30"
        self.assertTrue((site / "content/research/prices-2026-10-30.md").exists())

    def test_missing_public_commit_drafts_after_the_push(self):
        self.fake.public = "404"
        res = self.run_publish()
        self.assertTrue(res.draft)
        self.assertEqual(git(self.s.harness_remote, "rev-parse", "main"), res.harness_sha)
        body = self.body()
        self.assertIn("| harness commit is public | FAIL |", body)
        self.assertFalse(body.startswith("Data was not pushed"))
        curl = next(a for a in self.fake.argvs() if a[0] == "curl")
        self.assertEqual(curl[curl.index("--max-time") + 1], "30")

    def test_failed_check_opens_a_draft_with_the_warning(self):
        self.fake.fail_on = {"npm test"}
        res = self.run_publish()
        self.assertTrue(res.draft)
        create = next(a for a in self.fake.argvs() if a[:3] == ["gh", "pr", "create"])
        self.assertIn("--draft", create)
        body = self.body()
        self.assertTrue(body.startswith("Data was not pushed to the public repository because checks failed"))
        self.assertIn("**Checks failed. Do not merge until fixed.**", body)
        self.assertIn("| site tests | FAIL |", body)
        self.assertNotIn("/Users/someone", body)
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")

    def test_dry_run_does_nothing_for_every_true_value(self):
        for i, value in enumerate(["1", "true", "YES", "On"]):
            with self.subTest(value=value):
                s, fake = Setup(Path(self.tmp.name) / f"dry{i}"), Fake()
                s.env["HARNESS_DRY_RUN"] = value
                s.env["HARNESS_PRIVATE_TERMS"] = "gpu-box-77"
                price = PriceResult(DAY, s.sheet, s.prev_sheet, [
                    Check("dry run", FLAG, "ssh gpu-box-77 at 10.0.0.5 would run /home/me/venv/bin/vllm")])
                res = publish(DAY, s.repo, price, s.env, runner=fake)
                self.assertEqual(res.pr_urls, [])
                self.assertEqual(fake.argvs(), [])
                self.assertIn("dry run", res.text.lower())
                for secret in ("10.0.0.5", "/home/me", "gpu-box-77", str(s.repo)):
                    self.assertNotIn(secret, res.text)
                self.assertEqual(git(s.harness_remote, "log", "--format=%s"), "first")
                self.assertFalse(Path(s.env["HARNESS_SITE_WORKDIR"]).exists())

    def test_pr_body_is_scrubbed_and_scanned(self):
        self.s.env["HARNESS_PRIVATE_TERMS"] = "gpu-box-77"
        self.s.price = PriceResult(DAY, self.s.sheet, self.s.prev_sheet,
                                   [Check("prices bad", FAIL, "copy from 10.1.2.3 on gpu-box-77 failed"),
                                    Check("reader", FLAG, "the ssh session dropped once, files in /data/runs/today")])
        res = self.run_publish()
        body = self.body()
        for secret in ("10.1.2.3", "gpu-box-77", "/data/runs", "ssh"):
            self.assertNotIn(secret, body)
        self.assertIn("<removed>", body)
        self.assertIn("| PR body privacy | FAIL |", body)
        self.assertTrue(res.draft)
        create = next(a for a in self.fake.argvs() if a[:3] == ["gh", "pr", "create"])
        self.assertIn("--draft", create)

    def test_retry_after_the_harness_push_skips_commit_and_push(self):
        git(self.s.repo, "add", "-A")
        git(self.s.repo, "commit", "-q", "-m", "data")
        git(self.s.repo, "push", "-q", "origin", "main")
        pushed = git(self.s.harness_remote, "rev-parse", "main")
        fake = Fake()
        res = publish(DAY, self.s.repo, self.s.price, self.s.env, runner=fake)
        self.assertEqual(res.pr_urls, ["https://github.com/Starfield-Inc/starfield-website/pull/99"])
        self.assertEqual(self.harness_pushes(fake), [])
        site = Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30"
        self.assertFalse([c for c in fake.calls if c[0][:1] == ["git"] and "commit" in c[0] and c[1] != site])
        self.assertIn(["git", "fetch", "origin"], fake.argvs())
        self.assertEqual(git(self.s.harness_remote, "rev-parse", "main"), pushed)
        self.assertEqual(res.harness_sha, pushed)
        self.assertEqual(temp_refs(self.s.repo), ("", 1))

    def test_rerun_with_a_failed_check_after_the_push_does_not_claim_the_data_is_unpushed(self):
        git(self.s.repo, "add", "-A")
        git(self.s.repo, "commit", "-q", "-m", "data")
        git(self.s.repo, "push", "-q", "origin", "main")
        self.fake.fail_on = {"npm test"}
        res = self.run_publish()
        self.assertTrue(res.draft)
        self.assertEqual(res.harness_sha, git(self.s.harness_remote, "rev-parse", "main"))
        self.assertFalse(self.body().startswith("Data was not pushed"))
        self.assertIn("Harness commit: " + res.harness_sha, self.body())

    def test_a_branch_without_a_pr_gets_its_pr(self):
        seed = Path(self.tmp.name) / "seed"
        git(seed, "push", "-q", "origin", "main:daily-2026-10-30")
        res = self.run_publish()
        self.assertEqual(res.pr_urls, ["https://github.com/Starfield-Inc/starfield-website/pull/99"])
        create = next(a for a in self.fake.argvs() if a[:3] == ["gh", "pr", "create"])
        self.assertEqual(create[create.index("--head") + 1], "daily-2026-10-30")
        self.assertIn("--draft", create)
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")
        self.assertFalse([a for a in self.fake.argvs() if a[:2] == ["git", "push"]])
        self.assertIn("Harness data not pushed", self.body())

    def test_gh_failure_writes_the_report_locally(self):
        seed = Path(self.tmp.name) / "seed"
        git(seed, "push", "-q", "origin", "main:daily-2026-10-30")
        self.fake.gh_fail = {"create"}
        logdir = Path(self.tmp.name) / "logs"
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(logdir)
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        log = (logdir / "harness-daily-2026-10-30.log").read_text()
        self.assertIn("| pull request | FAIL |", log)
        self.assertTrue([a for a in self.fake.argvs() if a[0] == "osascript"])

    def test_gh_lookup_failure_writes_the_report_locally(self):
        self.fake.gh_fail = {"list"}
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(Path(self.tmp.name) / "logs")
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        self.assertIn("| pull request lookup | FAIL |",
                      (Path(self.tmp.name) / "logs/harness-daily-2026-10-30.log").read_text())
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")

    def test_missing_sheet_opens_no_pr_and_writes_the_report_locally(self):
        self.s.sheet.unlink()
        self.s.env["HARNESS_PRIVATE_TERMS"] = "gpu-box-77"
        logdir = Path(self.tmp.name) / "logs"
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(logdir)
        self.s.price = PriceResult(DAY, self.s.sheet, self.s.prev_sheet,
                                   [Check("price read", FAIL, "reader failed on gpu-box-77 at /Users/me/x")])
        self.fake.osascript_raises = True
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        self.assertFalse([a for a in self.fake.argvs()
                          if a[:2] in (["git", "push"], ["git", "clone"], ["git", "commit"]) or a[:3] == ["gh", "pr", "create"]])
        log = (logdir / "harness-daily-2026-10-30.log").read_text()
        self.assertIn("| price read | FAIL |", log)
        self.assertNotIn("gpu-box-77", log)
        self.assertNotIn("/Users/me", log)
        self.assertTrue([a for a in self.fake.argvs() if a[0] == "osascript"])
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")

    def test_no_previous_sheet_opens_no_pr(self):
        self.s.prev_sheet.unlink()
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(Path(self.tmp.name) / "logs")
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        self.assertIn("previous price sheet", (Path(self.tmp.name) / "logs/harness-daily-2026-10-30.log").read_text())

    def test_second_call_returns_the_existing_pr_and_changes_nothing(self):
        first = self.run_publish()
        self.fake.pr_list = json.dumps([own_pr(first.pr_urls[0], draft=False)])
        before = len(self.fake.calls)
        remote_before = git(self.s.harness_remote, "rev-parse", "main"), git(self.s.site_remote, "rev-parse", "daily-2026-10-30")
        second = self.run_publish()
        self.assertEqual((second.harness_sha, second.pr_urls, second.draft), (first.harness_sha, first.pr_urls, False))
        self.assertIn(f"Harness data pushed: commit {first.harness_sha}", second.text)
        later = self.fake.argvs()[before:]
        self.assertFalse([a for a in later if a[:2] in (["git", "push"], ["git", "commit"]) or a[:3] == ["gh", "pr", "create"]], later)
        self.assertFalse([a for a in later if a[:3] == ["gh", "pr", "ready"]])
        self.assertEqual(remote_before, (git(self.s.harness_remote, "rev-parse", "main"),
                                         git(self.s.site_remote, "rev-parse", "daily-2026-10-30")))

    def test_existing_pr_whose_data_was_not_pushed_stays_a_draft(self):
        self.fake.fail_on = {"npm test"}
        first = self.run_publish()
        self.assertTrue(first.draft)
        self.fake = Fake()
        url = "https://github.com/Starfield-Inc/starfield-website/pull/99"
        self.fake.pr_list = json.dumps([own_pr(url, draft=False)])
        second = self.run_publish()
        self.assertTrue(second.draft)
        self.assertEqual(second.harness_sha, "")
        self.assertIn("data not pushed", second.text)
        self.assertIn(["gh", "pr", "ready", url, "--undo"], [a[:5] for a in self.fake.argvs()])
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")

    def test_existing_pr_whose_manifest_cannot_be_read_is_turned_back_to_a_draft(self):
        self.fake.pr_list = json.dumps([own_pr(PR_URL, draft=False)])
        res = self.run_publish()
        self.assertTrue(res.draft)
        self.assertIn("It is not known whether the harness data was pushed", res.text)
        self.assertIn(["gh", "pr", "ready", PR_URL, "--undo"], [a[:5] for a in self.fake.argvs()])

    def test_a_fork_pr_with_the_same_branch_name_is_ignored(self):
        fork = "https://github.com/someone/starfield-website/pull/7"
        self.fake.pr_list = json.dumps([own_pr(fork, draft=False, fork=True)])
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [PR_URL])
        self.assertFalse([a for a in self.fake.argvs() if a[:3] == ["gh", "pr", "ready"]])
        listed = next(a for a in self.fake.argvs() if a[:3] == ["gh", "pr", "list"])
        self.assertEqual(listed[listed.index("--json") + 1],
                         "number,url,isDraft,state,isCrossRepository,headRepositoryOwner,headRefName")
        self.assertIn(f"Ignored the pull request {fork} from another repository", self.body())

    def test_a_pull_request_closed_without_a_merge_is_not_the_days_pull_request(self):
        closed = "https://github.com/Starfield-Inc/starfield-website/pull/56"
        self.fake.pr_list = json.dumps([own_pr(closed, draft=True, state="CLOSED")])
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [PR_URL])
        self.assertTrue([a for a in self.fake.argvs() if a[:3] == ["gh", "pr", "create"]])
        self.assertNotIn(closed, self.body())

    def test_a_merged_pull_request_still_counts_as_done(self):
        merged = "https://github.com/Starfield-Inc/starfield-website/pull/57"
        self.fake.pr_list = json.dumps([own_pr(merged, draft=False, state="MERGED")])
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [merged])
        self.assertFalse([a for a in self.fake.argvs() if a[:3] == ["gh", "pr", "create"]])

    def test_private_text_in_site_files_stops_the_site_push(self):
        self.s.env["HARNESS_PRIVATE_TERMS"] = "benchacct"
        logdir = Path(self.tmp.name) / "logs"
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(logdir)
        self.s.sheet.write_text(self.s.sheet.read_text().replace(
            "Script: page text", "benchacct on node7.lab.example.org", 1))
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        self.assertFalse([a for a in self.fake.argvs() if a[:2] == ["git", "push"] or a[:3] == ["gh", "pr", "create"]])
        self.assertEqual(git(self.s.site_remote, "branch", "--list", "daily-2026-10-30"), "")
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s"), "first")
        self.assertFalse((Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30").exists())
        log = (logdir / "harness-daily-2026-10-30.log").read_text()
        self.assertIn("| no host details in site files | FAIL | private text matched: host name, private term |", log)
        self.assertNotIn("benchacct", log)
        self.assertNotIn("node7", log)
        self.assertTrue([a for a in self.fake.argvs() if a[0] == "osascript"])

    def test_local_main_stays_when_this_run_pushed_nothing_and_a_check_failed(self):
        other = Path(self.tmp.name) / "other"
        subprocess.run(["git", "clone", "-q", str(self.s.harness_remote), str(other)], check=True, capture_output=True)
        for f in (self.s.sheet,):
            rel = f.relative_to(self.s.repo)
            (other / rel).parent.mkdir(parents=True, exist_ok=True)
            (other / rel).write_bytes(f.read_bytes())
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "data from another machine")
        git(other, "push", "-q", "origin", "HEAD:main")
        before = git(self.s.repo, "rev-parse", "HEAD")
        self.fake.fail_on = {"npm test"}
        res = self.run_publish()
        self.assertTrue(res.draft)
        self.assertEqual(git(self.s.repo, "rev-parse", "HEAD"), before)
        self.assertNotIn(["git", "merge", "--ff-only", "origin/main"], self.fake.argvs())
        self.assertNotIn("Local main was fast-forwarded", self.body())

    def test_the_result_carries_the_checks_publish_added(self):
        self.fake.fail_on = {"npm test"}
        res = self.run_publish()
        self.assertTrue(res.draft)
        failed = [c for c in res.checks if c.status == FAIL]
        self.assertEqual([c.name for c in failed], ["site tests"])
        self.assertIn(Check("prices ok", PASS, "fine"), res.checks)
        self.assertIn("price page matches sheet", [c.name for c in res.checks])

    def test_a_failed_pr_create_is_in_the_result_checks(self):
        self.fake.gh_fail = {"create"}
        self.s.env["HARNESS_DAILY_LOG_DIR"] = str(Path(self.tmp.name) / "logs")
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        self.assertIn("pull request", [c.name for c in res.checks if c.status == FAIL])

    def test_the_local_main_note_keeps_the_checks_and_found(self):
        res = self.run_publish()
        self.assertIn("Local main was fast-forwarded", res.text)
        self.assertIn(Check("harness push", PASS, "data commit pushed to origin main"), res.checks)
        self.assertFalse(res.found)

    def test_price_change_is_flagged(self):
        s = Setup(Path(self.tmp.name) / "changed", changed=True)
        self.run_publish(s)
        body = (Path(s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30.pr-body.md").read_text()
        self.assertIn("- price changes: xAI grok-4.7: output $6 -> $7", body)


HUB = ("---\nupdated: 2026-10-29\n---\nintro\n\nLast checked: 29 Oct 2026. No price changed since the 28 Oct 2026 read.\n\n"
       "## Price pages\n\n- [Prices read on 29 Oct 2026](/x/). No price changed since the 28 Oct 2026 read.\n")
NO_CHANGE_HUB = HUB.replace("updated: 2026-10-29", "updated: 2026-10-30").replace(
    "Last checked: 29 Oct 2026. No price changed since the 28 Oct 2026 read.",
    "Last checked: 30 Oct 2026. No price changed since the 29 Oct 2026 read.")
CHANGED_LINE = ("Last checked: 30 Oct 2026. Prices changed since the 29 Oct 2026 read, "
                "see [the 30 Oct 2026 prices](/research/prices/2026-10-30/).")
PAGES_TEST = "const RESEARCH_FILES = ['prices.md', 'prices-2026-10-29.md'];\n"
ROWS_ONLY_LINE = ("Last checked: 30 Oct 2026. No price changed since the 29 Oct 2026 read, but the rows of the sheet did, "
                  "see [the 30 Oct 2026 prices](/research/prices/2026-10-30/).")
PAGE = "content/research/prices-2026-10-30.md"
GOLDEN = ["node", "--test", "deploy/content.golden.test.mjs"]


class PricePageOnChangeTests(unittest.TestCase):
    """The site of PR #65 has a Last checked line on the prices hub."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def setup(self, name, today=None, changed=False, hub=True):
        root = Path(self.tmp.name) / name
        root.mkdir()
        s = Setup(root, changed)
        if today is not None:
            write_sheet(s.sheet, DAY, today)
        seed = root / "seed"
        if hub:
            (seed / "content/research/prices.md").write_text(HUB)
        if hub:
            git(seed, "add", "-A")
            git(seed, "commit", "-q", "-m", "site with the new parts")
            git(seed, "push", "-q", "origin", "main")
        return s, Fake()

    def publish(self, s, fake):
        return publish(DAY, s.repo, s.price, s.env, runner=fake)

    def tree(self, s):
        return git(s.site_remote, "ls-tree", "-r", "--name-only", BRANCH).splitlines()

    def show(self, s, path):
        return git(s.site_remote, "show", f"{BRANCH}:{path}") + "\n"

    def body(self, s):
        return (Path(s.env["HARNESS_SITE_WORKDIR"]) / f"{BRANCH}.pr-body.md").read_text()

    def site_commands(self, fake):
        return [" ".join(a[:3]) for a in fake.argvs() if a[0] in ("npm", "node")]

    def test_no_change_day_makes_no_page_and_rewrites_the_last_checked_line(self):
        s, fake = self.setup("same")
        res = self.publish(s, fake)
        self.assertFalse(res.draft)
        tree = self.tree(s)
        for made in (PAGE, "content/graphics/research/prices-2026-10-30.json",
                     "assets/research-covers/prices-2026-10-30/hero.png"):
            self.assertNotIn(made, tree)
        self.assertIn("assets/research/price-sheet-2026-10-30.csv", tree)
        self.assertFalse([f for f in tree if "speed" in f])
        self.assertEqual(self.show(s, "content/research/prices.md"), NO_CHANGE_HUB)
        self.assertEqual(self.show(s, "deploy/pages.test.mjs"), PAGES_TEST)
        manifest = json.loads(self.show(s, "deploy/harness-manifest.json"))
        self.assertEqual(manifest["harness"]["commit"], res.harness_sha)
        self.assertIn("assets/research/price-sheet-2026-10-30.csv", [f["site"] for f in manifest["files"]])
        self.assertEqual(self.site_commands(fake),
                         ["npm ci", "npm run sync:harness", "npm run harness:check",
                          "node --test deploy/content.golden.test.mjs", "npm test", "npm run content:check",
                          "npm run seo:check"])
        self.assertIn(Check("price page", PASS, "no price change since 29 Oct 2026, no page"), res.checks)
        names = [c.name for c in res.checks]
        self.assertNotIn("price page matches sheet", names)
        self.assertNotIn("cover image", names)
        self.assertEqual([c for c in res.checks if c.status != PASS], [])
        body = self.body(s)
        self.assertIn("No price changed since the 29 Oct 2026 read, so no price page was made. "
                      "The prices hub shows the new Last checked line.", body)
        self.assertNotIn("speed", body.lower())
        self.assertNotIn("cover image", body)
        create = next(a for a in fake.argvs() if a[:3] == ["gh", "pr", "create"])
        self.assertEqual(create[create.index("--title") + 1], "Daily data: prices, 30 Oct 2026")

    def test_slack_run_message_on_a_no_change_day_links_no_page(self):
        s, fake = self.setup("slack")
        res = self.publish(s, fake)
        text = build_run_message(DAY, res.checks, s.sheet, s.prev_sheet, res.pr_urls, res.draft)
        self.assertIn("• No price changed since 29 Oct 2026.", text.split("\n"))
        self.assertIn("All checks passed", text)
        self.assertIn(f"<{PR_URL}|PR #99>", text)
        self.assertNotIn("/research/prices/", text)

    def test_each_kind_of_change_makes_the_page_and_the_changed_line(self):
        cases = {"price changed": dict(changed=True),
                 "model added": dict(today=MAIN + OTHER + [STEP, ("Groq", "openai/gpt-oss-120b", "0.15", "0.60")]),
                 "model removed": dict(today=MAIN + OTHER[:1] + [STEP]),
                 "step row removed": dict(today=MAIN + OTHER)}
        for i, (case, kw) in enumerate(cases.items()):
            with self.subTest(case=case):
                s, fake = self.setup(f"change{i}", **kw)
                res = self.publish(s, fake)
                self.assertFalse(res.draft, [c for c in res.checks if c.status == FAIL])
                tree = self.tree(s)
                self.assertIn(PAGE, tree)
                self.assertIn("content/graphics/research/prices-2026-10-30.json", tree)
                hub = self.show(s, "content/research/prices.md")
                self.assertIn("updated: 2026-10-30\n", hub)
                self.assertIn("\n" + (CHANGED_LINE if case == "price changed" else ROWS_ONLY_LINE) + "\n", hub)
                tail = {"price changed": "1 price changed since the 29 Oct 2026 read.",
                        "model added": "No price changed since the 29 Oct 2026 read. 1 model added.",
                        "model removed": "No price changed since the 29 Oct 2026 read. 1 model removed.",
                        "step row removed": "No price changed since the 29 Oct 2026 read."}[case]
                self.assertIn(f"(/research/prices/2026-10-30/). {tail}\n", hub)
                self.assertEqual(hub.count("Last checked:"), 1)
                self.assertIn("## Price pages\n\n- [Prices read on 30 Oct 2026](/research/prices/2026-10-30/).", hub)
                self.assertIn("'prices-2026-10-30.md']", self.show(s, "deploy/pages.test.mjs"))
                passed = {c.name for c in res.checks if c.status == PASS}
                self.assertLessEqual({"price page matches sheet", "cover image"}, passed)
                self.assertNotIn("price page", passed)
                self.assertEqual(fake.argvs().count(GOLDEN), 1)
                self.assertIn("Adds the 30 Oct 2026 price page and lists it on the prices index.", self.body(s))

    def test_carried_forward_rows_alone_are_no_change(self):
        s, fake = self.setup("carried", today=MAIN + OTHER[:1] + [STEP])
        with s.sheet.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([DAY.isoformat(), "Mistral", "Mistral Small 4", "0.10", "0.50", "USD per 1M tokens",
                                    "https://example.com/pricing", "none",
                                    "Carried forward from the 2026-10-28 read, no longer on the provider's page",
                                    "published by Mistral, not on the page on 2026-10-30"])
        res = self.publish(s, fake)
        self.assertNotIn(PAGE, self.tree(s))
        self.assertEqual(self.show(s, "content/research/prices.md"), NO_CHANGE_HUB)
        self.assertIn(Check("price page", PASS, "no price change since 29 Oct 2026, no page"), res.checks)

    def test_site_without_the_line_keeps_the_old_behaviour(self):
        old_line = Check("price page", FLAG, "the site has no Last checked line in content/research/prices.md yet, "
                                             "so a price page is made even when no price changed")
        s, fake = self.setup("no-line", hub=False)
        res = self.publish(s, fake)
        self.assertFalse(res.draft, [c for c in res.checks if c.status == FAIL])
        self.assertIn(PAGE, self.tree(s))
        self.assertIn(old_line, res.checks)
        self.assertEqual(fake.argvs().count(GOLDEN), 1)
        self.assertNotIn("Last checked", self.show(s, "content/research/prices.md"))
        self.assertIn("- price page: the site has no Last checked line", self.body(s))


BRANCH = "daily-2026-10-30"
JOB_COMMIT = "Daily price pages: prices read 30 Oct 2026"


class ModelChangeTests(unittest.TestCase):
    """A model that joins or leaves the sheet is reported as that, never as a price change."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.prev, self.now = d / "prev.csv", d / "now.csv"
        write_sheet(self.prev, PREV, MAIN + OTHER + [STEP])
        newer = ("Anthropic", "Claude Fable 5.2", "8", "40")
        write_sheet(self.now, DAY, MAIN + [OTHER[1], newer, STEP])

    def test_added_and_removed_models_are_not_price_changes(self):
        self.assertEqual(price_changes(self.now, self.prev), [])
        self.assertEqual(publish_module.model_changes(self.now, self.prev),
                         (["Anthropic Claude Fable 5.2"], ["Groq openai/gpt-oss-20b"]))

    def test_the_sentence_and_the_index_line_name_them_apart_from_prices(self):
        added, removed = publish_module.model_changes(self.now, self.prev)
        self.assertEqual(publish_module.change_sentence(PREV, [], added, removed),
                         "No price changed since the 29 Oct 2026 read. Added to the sheet: Anthropic Claude Fable 5.2. "
                         "No longer in the sheet: Groq openai/gpt-oss-20b.")
        self.assertTrue(index_line(DAY, PREV, ["x: input $1 -> $2"], added, removed).endswith(
            "1 price changed since the 29 Oct 2026 read. 1 model added. 1 model removed."))

    def test_the_slack_lines_name_them(self):
        from harness.slack_notify import price_lines
        self.assertEqual(price_lines(self.now, self.prev), [
            "• No price changed since 29 Oct 2026.", "• Added to the sheet: Anthropic Claude Fable 5.2",
            "• No longer in the sheet: Groq openai/gpt-oss-20b"])

    def test_a_note_about_a_model_that_has_left_is_not_copied(self):
        notes = ("- For xAI grok-4.7 and grok-build-0.1, a caveat.\n- A note about openai/gpt-oss-20b-mini stays.\n"
                 "- A note about Mistral Small 4 stays.")
        gone = {("xAI", "grok-build-0.1"), ("Groq", "openai/gpt-oss-20b"), ("Mistral", "Mistral Small 4")}
        out = publish_module._notes_with_carried(notes, self.now, gone)
        self.assertEqual(out.split("\n"), ["- A note about openai/gpt-oss-20b-mini stays.",
                                           "- A note about Mistral Small 4 stays."])


class SitePrReasonTests(unittest.TestCase):
    """site_pr_reasons: when a site pull request is needed at all."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.major = {(p, m) for p, m, *_ in MAIN}
        self.not_refresh_day = mock.patch.object(publish_module, "REFRESH_WEEKDAY", (DAY.weekday() + 1) % 7)
        self.not_refresh_day.start()
        self.addCleanup(self.not_refresh_day.stop)

    def sheets(self, today):
        prev = self.dir / "prev.csv"
        now = self.dir / "now.csv"
        write_sheet(prev, PREV, MAIN + OTHER + [STEP])
        write_sheet(now, DAY, today)
        return now, prev

    def reasons(self, today, day=DAY):
        now, prev = self.sheets(today)
        return publish_module.site_pr_reasons(day, now, prev, self.major)

    def test_no_change_on_an_ordinary_day_needs_no_pull_request(self):
        self.assertEqual(self.reasons(MAIN + OTHER + [STEP]), [])

    def test_the_weekly_refresh_day_needs_one_when_nothing_changed(self):
        with mock.patch.object(publish_module, "REFRESH_WEEKDAY", DAY.weekday()):
            got = self.reasons(MAIN + OTHER + [STEP])
        self.assertEqual(len(got), 1)
        self.assertIn("Monday", got[0])

    def test_a_price_change_needs_one_even_for_a_model_that_is_not_major(self):
        other = [(p, m, i, "9") if m == "openai/gpt-oss-20b" else (p, m, i, o) for p, m, i, o in OTHER]
        got = self.reasons(MAIN + other + [STEP])
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].startswith("a price changed: Groq openai/gpt-oss-20b"))

    def test_a_major_row_removed_or_added_needs_one(self):
        removed = self.reasons([r for r in MAIN if r[1] != "gpt-6.1-sol"] + OTHER + [STEP])
        self.assertTrue(any(r.startswith("a major model row was removed: OpenAI gpt-6.1-sol") for r in removed), removed)
        newer = ("OpenAI", "gpt-6.2-sol", "3", "12")
        self.major.add(newer[:2])
        added = self.reasons(MAIN + [newer] + OTHER + [STEP])
        self.assertTrue(any(r.startswith("a major model row was added: OpenAI gpt-6.2-sol") for r in added), added)

    def test_a_new_step_row_of_a_major_model_counts_as_an_added_row(self):
        step = ("OpenAI", "gpt-6.1-sol from 2027-01-01", "3", "12")
        got = self.reasons(MAIN + OTHER + [STEP, step])
        self.assertTrue(any("a major model row was added" in r and "gpt-6.1-sol from 2027-01-01" in r for r in got), got)

    def test_a_non_major_row_that_is_gone_needs_no_pull_request(self):
        self.assertEqual(self.reasons(MAIN + [OTHER[1]] + [STEP]), [])

    def test_only_the_first_three_price_changes_are_named(self):
        got = self.reasons([(p, m, i, str(int(o) + 1)) for p, m, i, o in MAIN] + OTHER + [STEP])
        self.assertIn("and 1 more", got[0])

    def test_the_real_major_list_is_valid_and_names_rows_of_the_last_sheet(self):
        major = publish_module.load_major_models()
        self.assertGreater(len(major), 10)
        with open(Path(__file__).resolve().parent.parent / "prices" / "sources.json", encoding="utf-8") as f:
            cfg = json.load(f)
        read = {(page["provider"], m["model"]) for page in cfg["pages"] for m in page["models"]}
        self.assertEqual(sorted(major - read), [])


class DataOnlyDayTests(unittest.TestCase):
    """A day with no reason for a site pull request pushes the data and opens nothing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(publish_module, "REFRESH_WEEKDAY", (DAY.weekday() + 1) % 7)
        patch.start()
        self.addCleanup(patch.stop)
        self.s, self.fake = Setup(self.tmp.name), Fake()

    def run_publish(self, price=None):
        return publish(DAY, self.s.repo, price or self.s.price, self.s.env, runner=self.fake)

    def test_the_data_is_pushed_and_no_site_work_is_done(self):
        res = self.run_publish()
        self.assertEqual((res.pr_urls, res.draft), ([], False))
        self.assertIn("no price changed", res.skipped)
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s", "-2").splitlines(),
                         ["Add price sheet read by the script on 30 Oct 2026", "first"])
        self.assertEqual(res.harness_sha, git(self.s.harness_remote, "rev-parse", "main"))
        self.assertEqual(git(self.s.site_remote, "branch", "--list", BRANCH), "")
        used = [a[0] for a in self.fake.argvs()]
        self.assertNotIn("npm", used)
        self.assertNotIn(["gh", "pr", "create"], [a[:3] for a in self.fake.argvs()])
        self.assertIn("No site pull request today", res.text)
        self.assertEqual(temp_refs(self.s.repo), ("", 1))

    def test_a_second_run_finds_the_data_already_public(self):
        self.run_publish()
        res = self.run_publish()
        self.assertEqual(res.pr_urls, [])
        self.assertIn(Check("harness push", PASS, "origin main already holds the day's data, so nothing was committed or pushed"),
                      res.checks)

    def test_a_sheet_with_private_text_is_not_pushed(self):
        self.s.sheet.write_text(self.s.sheet.read_text().replace(
            "Script: page text", "ssh node7.lab.example.org", 1))
        res = self.run_publish()
        self.assertEqual((res.pr_urls, res.skipped), ([], ""))
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s", "-3").splitlines(), ["first"])
        scan = next(c for c in res.checks if c.name == "no host details in data files")
        self.assertEqual(scan.status, FAIL)
        self.assertNotIn("node7", scan.detail)

    def test_a_failed_check_pushes_nothing_and_keeps_a_local_report(self):
        bad = PriceResult(DAY, self.s.sheet, self.s.prev_sheet, [Check("price read", FAIL, "page down")])
        res = self.run_publish(bad)
        self.assertEqual((res.pr_urls, res.skipped), ([], ""))
        self.assertEqual(git(self.s.harness_remote, "log", "--format=%s", "-3").splitlines(), ["first"])
        self.assertIn("No pull request was opened.", res.text)
        self.assertTrue(any(c.name == "harness push" and c.status == FLAG for c in res.checks))


class TrackerStepTests(PricePageOnChangeTests):
    """npm run tracker runs when a price or a major row changed, and only when the site has the script."""

    def with_tracker(self, s, name):
        seed = Path(self.tmp.name) / name / "seed"
        (seed / "package.json").write_text(json.dumps({"scripts": {"tracker": "node deploy/tracker.mjs"}}))
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "site with a tracker script")
        git(seed, "push", "-q", "origin", "main")

    def test_tracker_runs_on_a_price_change_when_the_site_has_the_script(self):
        s, fake = self.setup("t1", changed=True)
        self.with_tracker(s, "t1")
        res = self.publish(s, fake)
        self.assertIn("npm run tracker", self.site_commands(fake))
        self.assertIn(Check("tracker page", PASS, "the price tracker page regenerated with npm run tracker"), res.checks)
        ran = [" ".join(a) for a in fake.argvs() if a[0] in ("npm", "node")]
        cover = "npm run graphics -- heroes research/llm-api-prices"
        self.assertLess(ran.index("npm run tracker"), ran.index(cover))
        self.assertLess(ran.index(cover), ran.index("npm test"))
        self.assertIn("tracker cover", [c.name for c in res.checks if c.status == PASS])

    def test_a_site_without_the_script_gets_a_flag_not_a_failure(self):
        s, fake = self.setup("t2", changed=True)
        res = self.publish(s, fake)
        self.assertNotIn("npm run tracker", self.site_commands(fake))
        self.assertIn(Check("tracker page", FLAG, "the site has no tracker script yet"), res.checks)
        self.assertFalse(res.draft)

    def test_a_tracker_cover_that_cannot_be_drawn_drafts_the_pr_and_the_other_checks_still_run(self):
        s, fake = self.setup("t4", changed=True)
        self.with_tracker(s, "t4")
        fake.fail_on.add("npm run graphics")
        res = self.publish(s, fake)
        self.assertTrue(res.draft)
        by_name = {c.name: c.status for c in res.checks}
        self.assertEqual(by_name["tracker cover"], FAIL)
        self.assertIn("site SEO check", by_name)

    def test_the_pending_mark_of_a_model_the_sheet_now_has_is_removed_and_other_marks_stay(self):
        s, fake = self.setup("t5", changed=True)
        self.with_tracker(s, "t5")
        seed = Path(self.tmp.name) / "t5" / "seed"
        listed = {"note": "n", "models": [{"provider": "xAI", "model": "grok-4.7", "pending_until_in_sheet": True},
                                          {"provider": "Acme", "model": "next-1", "pending_until_in_sheet": True},
                                          {"provider": "OpenAI", "model": "gpt-6.1-sol"}]}
        (seed / "deploy").mkdir(exist_ok=True)
        (seed / "deploy/major-models.json").write_text(json.dumps(listed, indent=2) + "\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "site with a pending mark")
        git(seed, "push", "-q", "origin", "main")
        res = self.publish(s, fake)
        after = json.loads(self.show(s, "deploy/major-models.json"))
        self.assertEqual(after["models"], [{"provider": "xAI", "model": "grok-4.7"},
                                           {"provider": "Acme", "model": "next-1", "pending_until_in_sheet": True},
                                           {"provider": "OpenAI", "model": "gpt-6.1-sol"}])
        self.assertEqual(after["note"], "n")
        self.assertIn(Check("major list marks", PASS,
                            "removed the pending mark from deploy/major-models.json for xAI grok-4.7"), res.checks)

    def test_tracker_does_not_run_on_a_weekly_refresh_alone(self):
        s, fake = self.setup("t3")
        self.with_tracker(s, "t3")
        res = self.publish(s, fake)
        self.assertNotIn("npm run tracker", self.site_commands(fake))
        self.assertNotIn("tracker page", [c.name for c in res.checks])


class StrandedBranchTests(unittest.TestCase):
    """An earlier run pushed the site branch but `gh pr create` failed, so the branch has no pull request."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def setup(self, name, messages=(JOB_COMMIT,), behind=False):
        root = Path(self.tmp.name) / name
        root.mkdir()
        s = Setup(root)
        s.env["HARNESS_SITE_REPO_URL"] = SITE_URL
        seed = root / "seed"
        git(seed, "checkout", "-q", "-b", BRANCH)
        for i, message in enumerate(messages):
            (seed / f"part-{i}.txt").write_text("x\n")
            git(seed, "add", "-A")
            git(seed, "commit", "-q", "-m", message)
        git(seed, "push", "-q", "origin", BRANCH)
        git(seed, "checkout", "-q", "main")
        if behind:
            (seed / "later.txt").write_text("x\n")
            git(seed, "add", "-A")
            git(seed, "commit", "-q", "-m", "a later site change")
            git(seed, "push", "-q", "origin", "main")
        return s, GithubFake(s.site_remote), git(s.site_remote, "rev-parse", BRANCH)

    def body(self, s):
        return (Path(s.env["HARNESS_SITE_WORKDIR"]) / f"{BRANCH}.pr-body.md").read_text()

    def create(self, fake):
        return next(a for a in fake.argvs() if a[:3] == ["gh", "pr", "create"])

    def test_a_branch_of_one_job_commit_is_deleted_and_built_again(self):
        s, fake, old = self.setup("safe")
        res = publish(DAY, s.repo, s.price, s.env, runner=fake)
        self.assertFalse(res.draft)
        self.assertEqual(res.pr_urls, [PR_URL])
        compare = [a for a in fake.argvs() if a[:2] == ["gh", "api"]]
        self.assertEqual(compare, [["gh", "api", f"repos/Starfield-Inc/starfield-website/compare/main...{BRANCH}"]])
        pushes = [a for a in fake.argvs() if a[:2] == ["git", "push"]]
        self.assertEqual(pushes, [["git", "push", str(s.site_remote), "--delete", BRANCH], DATA_PUSH,
                                  ["git", "push", "-u", "origin", BRANCH]])
        for argv in pushes:
            self.assertFalse({"--force", "-f", "--force-with-lease"} & set(argv), argv)
            self.assertFalse([a for a in argv if a.startswith("+")], argv)
        self.assertIn("npm test", [" ".join(a[:2]) for a in fake.argvs()])
        self.assertNotIn("--draft", self.create(fake))
        self.assertNotIn("not run again", self.body(s))
        new = git(s.site_remote, "rev-parse", BRANCH)
        self.assertNotEqual(new, old)
        self.assertEqual(git(s.site_remote, "rev-parse", f"{BRANCH}^"), git(s.site_remote, "rev-parse", "main"))
        self.assertEqual(git(s.site_remote, "log", "-1", "--format=%s", BRANCH), JOB_COMMIT)

    def test_a_branch_that_is_not_only_the_job_commit_is_opened_as_it_is(self):
        cases = {"two commits ahead": dict(messages=(JOB_COMMIT, JOB_COMMIT)),
                 "wrong message": dict(messages=("Fix a typo by hand",)),
                 "behind main": dict(behind=True),
                 "gh failure": dict()}
        for i, (case, kw) in enumerate(cases.items()):
            with self.subTest(case=case):
                s, fake, old = self.setup(f"case{i}", **kw)
                fake.api_fails = case == "gh failure"
                res = publish(DAY, s.repo, s.price, s.env, runner=fake)
                self.assertTrue(res.draft)
                self.assertEqual(res.pr_urls, [PR_URL])
                self.assertTrue([a for a in fake.argvs() if a[:2] == ["gh", "api"]], "the branch was compared")
                self.assertFalse([a for a in fake.argvs() if a[:2] == ["git", "push"]])
                self.assertEqual(git(s.site_remote, "rev-parse", BRANCH), old)
                self.assertFalse([a for a in fake.argvs() if a[0] == "npm"])
                self.assertIn("--draft", self.create(fake))
                self.assertIn("not run again", self.body(s))
                self.assertIn(Check("site checks", FAIL, f"not run again: the pull request is opened from the {BRANCH} "
                                                         "branch an earlier run pushed"), res.checks)

    def test_only_a_daily_branch_can_be_discarded(self):
        compare = {"ahead_by": 1, "behind_by": 0, "commits": [{"commit": {"message": JOB_COMMIT}}]}
        self.assertTrue(publish_module.stranded_branch_is_discardable(BRANCH, compare))
        for name in ("main", "release-2026-10-30", "x-daily-2026-10-30"):
            self.assertFalse(publish_module.stranded_branch_is_discardable(name, compare), name)
        for bad in (None, {}, {"ahead_by": 1, "behind_by": 0, "commits": []}, {"ahead_by": "1", "commits": "x"}):
            self.assertFalse(publish_module.stranded_branch_is_discardable(BRANCH, bad), bad)


class CoverTests(unittest.TestCase):
    KEY = "research/prices-2026-10-30"
    SPEC = "content/graphics/research/prices-2026-10-30.json"
    HERO = "assets/research-covers/prices-2026-10-30/hero.png"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = Setup(self.tmp.name)
        self.fake = Fake()

    def run_publish(self):
        return publish(DAY, self.s.repo, self.s.price, self.s.env, runner=self.fake)

    def site_branch(self, path):
        return git(self.s.site_remote, "show", f"daily-2026-10-30:{path}")

    def body(self):
        return (Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30.pr-body.md").read_text()

    def cover_calls(self):
        return [c for c in self.fake.calls if c[0][:3] in (["npm", "run", "build"], ["npm", "run", "graphics"])]

    def seed_site(self, files):
        seed = Path(self.tmp.name) / "seed"
        git(seed, "pull", "-q", "origin", "main")
        for rel, data in files.items():
            (seed / rel).parent.mkdir(parents=True, exist_ok=True)
            (seed / rel).write_bytes(data)
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "cover by hand")
        git(seed, "push", "-q", "origin", "main")

    def test_variant_is_the_previous_one_plus_one_and_wraps(self):
        self.assertEqual(next_variant(6, 8), 7)
        self.assertEqual(next_variant(7, 8), 0)
        self.assertEqual(next_variant(1, 8), 2)
        for missing in (None, 8, -1, "3", 2.0):
            self.assertEqual(next_variant(missing, 8), 0, missing)

    def test_cover_is_made_after_the_page_and_before_the_site_tests(self):
        res = self.run_publish()
        self.assertFalse(res.draft)
        self.assertEqual(json.loads(self.site_branch(self.SPEC)), {"hero": {"variant": 7}, "blocks": []})
        self.assertEqual(git(self.s.site_remote, "cat-file", "-s", f"daily-2026-10-30:{self.HERO}"), str(len(PNG)))
        self.assertIn(self.KEY, json.loads(self.site_branch("assets/news/heroes.json")))
        clone = str(Path(self.s.env["HARNESS_SITE_WORKDIR"]) / "daily-2026-10-30")
        self.assertEqual([(c[0], str(c[1]), c[2]) for c in self.cover_calls()],
                         [(["npm", "run", "build"], clone, {"CHROME": self.s.env["HARNESS_CHROME"]}),
                          (["npm", "run", "graphics", "--", "heroes", self.KEY], clone, {"CHROME": self.s.env["HARNESS_CHROME"]})])
        order = [" ".join(a[:3]) for a in self.fake.argvs()]
        self.assertLess(order.index("npm run harness:check"), order.index("npm run build"))
        self.assertLess(order.index("npm run graphics"), order.index("node --test deploy/content.golden.test.mjs"))
        body = self.body()
        self.assertIn(f"| cover image | pass | {self.SPEC} (variant 7), {self.HERO} and assets/news/heroes.json |", body)
        self.assertNotIn("is not made here", body)
        self.assertIn("Adds the cover image for the new price page", body)

    def test_missing_chrome_fails_the_cover_and_drafts_the_pr(self):
        self.s.env["HARNESS_CHROME"] = str(Path(self.tmp.name) / "no-chrome")
        res = self.run_publish()
        self.assertTrue(res.draft)
        self.assertEqual(self.cover_calls(), [])
        self.assertIn("npm test", [" ".join(a[:2]) for a in self.fake.argvs()])
        create = next(c for c in self.fake.calls if c[0][:3] == ["gh", "pr", "create"])
        self.assertIn("--draft", create[0])
        body = self.body()
        self.assertIn("| cover image | FAIL | The cover image for the new price page is not made here. Chrome was not found; "
                      "set HARNESS_CHROME to its path. |", body)
        self.assertIn("The cover image for the new price page is not made here. It needs `npm run graphics`", body)
        self.assertNotIn("no-chrome", body)

    def test_failed_graphics_command_is_listed_without_local_paths(self):
        self.fake.fail_on = {"npm run graphics"}
        res = self.run_publish()
        self.assertTrue(res.draft)
        body = self.body()
        self.assertIn("| cover image | FAIL | The cover image for the new price page is not made here. "
                      "`npm run graphics -- heroes research/prices-2026-10-30` failed:", body)
        self.assertNotIn("/Users/someone", body)
        self.assertIn("| site tests |", body)

    def test_graphics_that_writes_no_cover_fails(self):
        self.fake.renders = False
        self.assertTrue(self.run_publish().draft)
        self.assertIn("`npm run graphics` wrote no assets/research-covers/prices-2026-10-30/hero.png", self.body())

    def test_cover_is_not_made_when_an_earlier_step_failed(self):
        self.fake.fail_on = {"npm run harness:check"}
        self.run_publish()
        self.assertEqual(self.cover_calls(), [])
        self.assertIn("| cover image | FAIL | not run because site manifest check failed |", self.body())

    def test_binary_cover_is_not_scanned_as_text(self):
        noisy = PNG + b"\n/Users/someone/secret root@10.1.2.3 ssh\n\xff\xfe\x00"
        with mock.patch(f"{__name__}.PNG", noisy):
            res = self.run_publish()
        self.assertFalse(res.draft)
        self.assertIn("| no host details in site files | pass |", self.body())
        self.assertEqual(git(self.s.site_remote, "cat-file", "-s", f"daily-2026-10-30:{self.HERO}"), str(len(noisy)))

    def test_scan_skips_binary_diff_lines(self):
        diff = ("diff --git a/x.png b/x.png\nnew file mode 100644\nindex 0000000..1234567\n"
                "Binary files /dev/null and b/x.png differ\n+++ b/heroes.json\n+  \"research/prices-2026-10-30\": \"fedcba98\"\n")
        self.assertEqual(scan_added_lines(diff, {}), [])

    def test_cover_already_on_main_is_not_made_again(self):
        self.seed_site({self.SPEC: b'{"hero": {"variant": 2}, "blocks": []}\n', self.HERO: PNG,
                        "assets/news/heroes.json": json.dumps({self.KEY: "0123456789abcdef"}).encode()})
        res = self.run_publish()
        self.assertFalse(res.draft)
        self.assertEqual(self.cover_calls(), [])
        self.assertEqual(json.loads(self.site_branch(self.SPEC))["hero"]["variant"], 2)
        self.assertIn(f"| cover image | pass | {self.SPEC} and {self.HERO} are already on the branch |", self.body())

    def test_existing_spec_keeps_its_variant_when_the_image_is_missing(self):
        self.seed_site({self.SPEC: b'{"hero": {"variant": 2}, "blocks": []}\n'})
        self.run_publish()
        self.assertEqual(len(self.cover_calls()), 2)
        self.assertEqual(json.loads(self.site_branch(self.SPEC))["hero"]["variant"], 2)

    def test_second_run_makes_no_cover(self):
        first = self.run_publish()
        self.fake.pr_list = json.dumps([own_pr(first.pr_urls[0], draft=False)])
        before = len(self.cover_calls())
        self.run_publish()
        self.assertEqual(len(self.cover_calls()), before)


class RunCommandTests(unittest.TestCase):
    def test_a_hung_command_is_stopped(self):
        start = time.monotonic()
        res = run_command(["sleep", "5"], timeout=0.3)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("timed out", res.stderr)
        self.assertLess(time.monotonic() - start, 3)

    def test_npm_install_and_tests_get_longer(self):
        seen = {}

        def fake_run(argv, **kw):
            seen[" ".join(argv)] = kw["timeout"]
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(publish_module.subprocess, "run", fake_run):
            for argv in (["npm", "ci"], ["npm", "test"], ["git", "status"], ["npm", "run", "content:check"]):
                run_command(argv)
        self.assertEqual(seen, {"npm ci": 1800, "npm test": 1800, "git status": 900, "npm run content:check": 900})


if __name__ == "__main__":
    unittest.main()
