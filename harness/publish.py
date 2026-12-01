"""Publish the day's data: commit it in a temporary worktree of the harness repo, build the site branch,
run every check, push the harness commit only if no check failed, then open a pull request on the site repo.

The owner's checkout, branch and index are never committed to. The only change to them is a fast-forward
of local main after a push, and only when the checkout is on main and has no other copy of the day's files.

Every git, gh, curl, npm and osascript call goes through one injectable runner. The module never
merges a branch, never force-pushes and never deploys.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import NamedTuple

from harness.checks import FAIL, FLAG, PASS, Check, is_draft, render_markdown
from harness.daily_types import PriceResult, PublishResult, is_dry_run
from harness.scrub import private_hits, scrub
from harness.price_table import (CARRIED_NOTE, STEP_ROW, DEFAULT_MAIN_MODELS, build_table, carried_notes, change_text,
                                 fmt_day, load_main_models, read_sheet, split_steps, step_note)
from harness.price_table import join_words as _join

AUTHOR = ["-c", "user.name=esteban657", "-c", "user.email=344872025+esteban657@users.noreply.github.com"]
FF_MERGE = ["git", "merge", "--ff-only", "origin/main"]
NOT_PUSHED = "Data was not pushed to the public repository because checks failed."
LONG_COMMANDS = (["npm", "ci"], ["npm", "test"])
SCRIPT_READS_FROM = date(2026, 10, 28)
DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SITE_COMMIT = "Daily price pages:"
TRACKER_KEY = "research/llm-api-prices"
DEFAULT_MAJOR_MODELS = Path(__file__).resolve().parent.parent / "prices" / "major-models.json"
REFRESH_WEEKDAY = 0  # Monday
# Each pattern is case-insensitive. "ssh" needs word edges so "hash" style text does not hit.
PRIVACY_PATTERNS = {
    "/data/": r"/data/",
    "/home/": r"/home/",
    "/Users/": r"/Users/",
    "ssh": r"\bssh\b",
    "@": r"@",
    "IPv4 address": r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])",
}
COVER_NOT_MADE = "The cover image for the new price page is not made here."
NUMBER_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}
DEFAULT_NOTES = (
    "- Hosts that resell a model can charge more than the maker. Each row names the provider that published its price.\n"
    "- If a price here is wrong, tell us through the [corrections log](/research/corrections/)."
)
# A merge, a force or an auto-merge in any command is a bug in this module, so the runner wrapper refuses it.
# The fast-forward of local main and the removal of the job's own temporary worktree are the two exceptions.
FORBIDDEN_TOKENS = {"merge", "--auto", "--auto-merge", "--admin", "--force", "-f", "--force-with-lease"}


def _allowed(argv):
    return argv == FF_MERGE or (argv[:4] == ["git", "worktree", "remove", "--force"] and len(argv) == 5)


def harness_push_argv(day):
    return ["git", "push", "origin", f"{data_branch(day)}:main"]


def data_branch(day):
    return f"daily-data-{day.isoformat()}"


class PublishError(RuntimeError):
    pass


def run_command(argv, cwd=None, env=None, timeout=None):
    # UPDATE_GOLDEN refuses to run when CI is set, so CI never reaches the child.
    child_env = {k: v for k, v in os.environ.items() if k != "CI"}
    child_env.update(env or {})
    if timeout is None:
        timeout = 1800 if list(argv[:2]) in LONG_COMMANDS else 900
    try:
        return subprocess.run(argv, cwd=cwd, env=child_env, capture_output=True, text=True, errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout} s")


REMOTE_GIT = {"clone", "fetch", "push", "ls-remote", "pull"}


def git_credential_env(env):
    """Env for a git command that talks to a remote. It uses the gh login in HARNESS_GH_CONFIG_DIR, never argv."""
    return {"GH_CONFIG_DIR": env.get("HARNESS_GH_CONFIG_DIR", ""),
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": "!gh auth git-credential",
            "GIT_TERMINAL_PROMPT": "0"}


def _with_git_credentials(runner, env):
    # One place for every remote-facing git call, so a new call cannot forget the login.
    creds = git_credential_env(env)

    def run(argv, cwd=None, env=None, **kw):
        if len(argv) > 1 and argv[0] == "git" and argv[1] in REMOTE_GIT:
            env = {**creds, **(env or {})}
        return runner(argv, cwd=cwd, env=env, **kw)
    return run


def _sh(runner, argv, cwd=None, env=None, check=True):
    if (FORBIDDEN_TOKENS & set(argv) and not _allowed(argv)) or (
            argv[:2] == ["git", "push"] and any(a.startswith("+") for a in argv)):
        raise PublishError(f"refused command: {argv[0]} {argv[1] if len(argv) > 1 else ''}")
    result = runner(argv, cwd=cwd, env=env)
    if check and result.returncode != 0:
        raise PublishError(f"{' '.join(argv[:3])} failed: {_tail(result.stderr or result.stdout)}")
    return result


def _tail(text, limit=300):
    """Last lines of tool output, with local paths removed so they never reach a public PR."""
    text = re.sub(r"/(?:Users|home|private|tmp|var)/\S+", "<path>", (text or "").strip())
    return text[-limit:].replace("\n", " ")


def _require(env, key):
    if not env.get(key):
        raise PublishError(f"env {key} is not set")
    return env[key]


def _github_slug(url):
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------------------------
# Price page: template, readback comparison
# ---------------------------------------------------------------------------------------------

def price_changes(today_sheet, previous_sheet):
    """One text per model whose price differs from the earlier read. A model added to or gone from the sheet is
    not a price change; see model_changes."""
    _, today_rows = read_sheet(today_sheet)
    _, prev_rows = read_sheet(previous_sheet)
    today, _ = split_steps(today_rows, str(today_sheet))
    prev, _ = split_steps(prev_rows, str(previous_sheet))
    before = {(r["provider"], r["model"]): r for r in prev}
    return [f"{r['provider']} {r['model']}: {c}" for r in today if not r["carried_from"]
            and (r["provider"], r["model"]) in before
            and (c := change_text(r, before[(r["provider"], r["model"])])) != "no change"]


def model_changes(today_sheet, previous_sheet):
    """(added, removed): the models that are new in today's sheet and those that left it, as "Provider model"."""
    names = []
    for sheet in (today_sheet, previous_sheet):
        models, _ = split_steps(read_sheet(sheet)[1], str(sheet))
        names.append([f"{r['provider']} {r['model']}" for r in models])
    today, prev = names
    return [n for n in today if n not in prev], [n for n in prev if n not in today]


def sheet_changed(today_sheet, previous_sheet):
    """True when a price changed or a row was added or removed. Carried-forward rows count as unchanged."""
    keys = lambda sheet: Counter((r["provider"], r["model"]) for r in read_sheet(sheet)[1])
    return bool(price_changes(today_sheet, previous_sheet)) or keys(today_sheet) != keys(previous_sheet)


def load_major_models(path=DEFAULT_MAJOR_MODELS):
    """The (provider, model) pairs of prices/major-models.json."""
    return {(m["provider"], m["model"]) for m in json.loads(Path(path).read_text(encoding="utf-8"))["models"]}


def _major_keys(sheet, major):
    """Provider and model of each row of a major model. A scheduled step row counts with its model."""
    keys = Counter()
    for r in read_sheet(sheet)[1]:
        base = STEP_ROW.match(r["model"])
        if (r["provider"], r["model"]) in major or (base and (r["provider"], base.group(1)) in major):
            keys[(r["provider"], r["model"])] += 1
    return keys


def site_pr_reasons(day, today_sheet, previous_sheet, major):
    """Why a site pull request is needed today. An empty list means the data is only pushed.
    A price changed, a major model row was added or removed, or it is Monday (the weekly refresh that
    keeps the Last checked line fresh)."""
    reasons = []
    changes = price_changes(today_sheet, previous_sheet)
    if changes:
        reasons.append("a price changed: " + "; ".join(changes[:3]) + (f" and {len(changes) - 3} more" if len(changes) > 3 else ""))
    now, before = _major_keys(today_sheet, major), _major_keys(previous_sheet, major)
    if added := sorted((now - before).elements()):
        reasons.append(f"a major model row was added: {_join([f'{p} {m}' for p, m in added])}")
    if gone := sorted((before - now).elements()):
        reasons.append(f"a major model row was removed: {_join([f'{p} {m}' for p, m in gone])}")
    if not reasons and day.weekday() == REFRESH_WEEKDAY:
        reasons.append("the weekly Monday refresh of the Last checked line")
    return reasons


def last_checked_line(read_day, previous_day, changed, page_day, prices_changed=True):
    """changed: the sheet differs. prices_changed: a price differs, not only the list of models."""
    if not changed:
        return f"Last checked: {fmt_day(read_day)}. No price changed since the {fmt_day(previous_day)} read."
    since = f"since the {fmt_day(previous_day)} read"
    what = f"Prices changed {since}" if prices_changed else f"No price changed {since}, but the rows of the sheet did"
    return (f"Last checked: {fmt_day(read_day)}. {what}, "
            f"see [the {fmt_day(page_day)} prices](/research/prices/{page_day.isoformat()}/).")


def change_sentence(previous_day, changes, added=(), removed=()):
    if not changes:
        text = f"No price changed since the {fmt_day(previous_day)} read."
    else:
        text = f"Prices changed since the {fmt_day(previous_day)} read: {'; '.join(changes)}."
    if added:
        text += f" Added to the sheet: {_join(list(added))}."
    if removed:
        text += f" No longer in the sheet: {_join(list(removed))}."
    return text


def _count(n, one, many):
    return f"{n} {one if n == 1 else many}"


def index_line(day, previous_day, changes, added=(), removed=()):
    if not changes:
        tail = f"No price changed since the {fmt_day(previous_day)} read."
    else:
        tail = f"{_count(len(changes), 'price', 'prices')} changed since the {fmt_day(previous_day)} read."
    if added:
        tail += f" {_count(len(added), 'model', 'models')} added."
    if removed:
        tail += f" {_count(len(removed), 'model', 'models')} removed."
    return f"- [Prices read on {fmt_day(day)}](/research/prices/{day.isoformat()}/). {tail}"


def _add_captions(table_text, today_text, prev_text, main_count):
    captions = {
        "## Main models": (f"Table: Prices of the {NUMBER_WORDS.get(main_count, main_count)} main models in Model Watch #1, "
                           f"read on {today_text}, in US dollars per million tokens. Change is against the read on {prev_text}."),
        "## All other models": (f"Table: Prices of all other models, grouped by provider, read on {today_text}, "
                                f"in US dollars per million tokens. Change is against the read on {prev_text}."),
    }
    out, caption, in_table = [], None, False
    for line in table_text.splitlines():
        if line in captions:
            caption = captions[line]
        if in_table and not line.startswith("|"):
            out += ["", caption]
            in_table = False
        in_table = in_table or line.startswith("|")
        out.append(line)
    if in_table:
        out += ["", caption]
    return "\n".join(out)


def _split_cells(line):
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]


def parse_page_tables(page_text):
    """Section heading -> list of data rows (cells) from the page's Markdown tables."""
    sections, current = {}, None
    for line in page_text.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
        elif line.startswith("|") and current:
            cells = _split_cells(line)
            if cells and cells[0] != "Provider" and not set(cells[0]) <= {"-", " "}:
                sections.setdefault(current, []).append(cells)
    return sections


def notes_from_page(page_text):
    m = re.search(r"^## Notes\n\n(.*?)\n\n## Data", page_text, re.S | re.M)
    return m.group(1) if m else None


def removed_models(path):
    """(provider, model) of every row that row-changes.json lists as removed, on any date."""
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {tuple(k) for e in entries.values() if isinstance(e, dict) for k in e.get("removed", [])}


def _notes_with_carried(notes, today_sheet, gone=()):
    """The copied notes with yesterday's carried-forward lines replaced by today's, and without any line that
    names a model that has left the sheet (`gone` holds (provider, model) pairs)."""
    _, rows = read_sheet(today_sheet)
    here = {r["model"] for r in rows}
    left = [model for _, model in gone if model not in here]
    lines = [line for line in notes.split("\n") if not CARRIED_NOTE.fullmatch(line.removeprefix("- "))
             and not any(re.search(rf"(?<![\w.-]){re.escape(m)}(?![\w-]|\.\w)", line) for m in left)]
    return "\n".join(lines + [f"- {note}" for note in carried_notes(rows)])


def render_price_page(today_sheet, previous_sheet, scripted_days, notes, sheet_repo_dir,
                      harness_repo_url, main_models=DEFAULT_MAIN_MODELS, gone=()):
    """The day's price page, in the wording of the 30 Oct 2026 page. Numbers come from the two sheets only."""
    today, _ = read_sheet(today_sheet)
    prev, _ = read_sheet(previous_sheet)
    t, p, iso = fmt_day(today), fmt_day(prev), today.isoformat()
    changes = price_changes(today_sheet, previous_sheet)
    body = build_table(today_sheet, previous_sheet, main_models, with_carried_notes=False).split("\n", 2)[2]
    body = _add_captions(body, t, p, len(load_main_models(main_models))).rstrip("\n")
    tables = parse_page_tables(body)
    n_main, n_other = len(tables.get("Main models", [])), len(tables.get("All other models", []))
    today_name, prev_name = Path(today_sheet).name, Path(previous_sheet).name
    blob = f"{harness_repo_url}/blob/main/{sheet_repo_dir}/{today_name}"
    return f"""---
type: page
path: /research/prices/{iso}/
title: "Model prices, read {t}"
description: "Input and output prices of {n_main} main and {n_other} other AI models, as each provider published them on {t}, with the change since {p}."
date: {iso}
updated: {iso}
author: starfield-research
draft: false
canonical: https://starfield.net/research/prices/{iso}/
---
Prices read on {t}. The Change column compares each price with the read on {p}. {change_sentence(prev, changes, *model_changes(today_sheet, previous_sheet))} Every price is published by its provider. This is not a ranking of models, and a price does not say how good a model is.

We read each price from the provider's own pricing page. We do not use third-party price trackers. [How Model Watch gets its numbers](/research/methodology/) has the full method.

These are standard short-prompt prices only. Prices from different dates never share a table. Each table below is the {t} read.

{body}

## Notes

{_notes_with_carried(notes, today_sheet, gone)}

## Data

The raw sheets are [{today_name}](/assets/research/{today_name}), which this page shows, and [{prev_name}](/assets/research/{prev_name}), the earlier read the Change column compares with. The same files, with the code that reads them, are in the [public repository]({blob}).
"""


def compare_page_to_sheet(page_text, today_sheet, previous_sheet, main_models=DEFAULT_MAIN_MODELS):
    """Read the page back and compare every table cell with the sheet. Returns a list of problems."""
    from harness.price_table import format_price
    _, today_rows = read_sheet(today_sheet)
    _, prev_rows = read_sheet(previous_sheet)
    models, steps = split_steps(today_rows, str(today_sheet))
    prev, _ = split_steps(prev_rows, str(previous_sheet))
    before = {(r["provider"], r["model"]): r for r in prev}
    main_keys = load_main_models(main_models)
    expected = {"Main models": [], "All other models": []}
    for r in models:
        key = (r["provider"], r["model"])
        expected["Main models" if key in main_keys else "All other models"].append(
            [r["provider"], r["model"], format_price(str(r["input"])), format_price(str(r["output"])),
             change_text(r, before.get(key)), r["label"]])
    found = parse_page_tables(page_text)
    problems = []
    for section, want in expected.items():
        got = {tuple(c[:2]): c for c in found.get(section, [])}
        for w in want:
            g = got.pop((w[0], w[1]), None)
            if g is None:
                problems.append(f"{section}: {w[0]} {w[1]} is not on the page")
                continue
            for i, col in enumerate(["provider", "model", "input", "output", "change", "label"]):
                if len(g) != 6 or g[i] != w[i]:
                    problems.append(f"{section}: {w[0]} {w[1]} {col} is '{g[i] if len(g) == 6 else g}' on the page, '{w[i]}' in the sheet")
        problems += [f"{section}: {k[0]} {k[1]} is on the page but not in the sheet" for k in got]
    problems += [f"missing carried-forward note: {n}" for n in carried_notes(models) if n not in page_text]
    for step_list in steps.values():
        problems += [f"missing step note: {step_note(s)}" for s in step_list if step_note(s) not in page_text]
    if not price_changes(today_sheet, previous_sheet) and "No price changed since" not in page_text:
        problems.append("the sheets show no change but the page does not say so")
    return problems


def _private_labels(text):
    """Privacy patterns that match the text. A GitHub link is public, so its text is not scanned."""
    text = re.sub(r"https://github\.com/[^\s)\"]+", "", text)
    return [label for label, pat in PRIVACY_PATTERNS.items() if re.search(pat, text, re.IGNORECASE)]


def scan_added_lines(diff_text, env):
    """Kinds of private text in the added lines: the privacy patterns, the private terms as whole tokens,
    and the scrub's host name and local path rules. The labels never quote the text itself."""
    hits = []
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            hits += _private_labels(line[1:]) + private_hits(line[1:], env)
    return sorted(set(hits))


def _remove_private_lines(text):
    lines = text.split("\n")
    kept = ["<removed>" if _private_labels(line) else line for line in lines]
    return "\n".join(kept), sum(a != b for a, b in zip(lines, kept))


# ---------------------------------------------------------------------------------------------
# PR body and the local report
# ---------------------------------------------------------------------------------------------

def build_pr_body(summary_lines, harness_sha, harness_url, checks, pushed=True):
    lines = [NOT_PUSHED, ""] if not pushed else []
    if is_draft(checks):
        lines += ["**Checks failed. Do not merge until fixed.**", ""]
    lines += [*summary_lines, ""]
    if harness_sha:
        lines += [f"Harness commit: {harness_sha} ({harness_url}/commit/{harness_sha})", ""]
    lines += ["## Checks", "", render_markdown(checks), "", "## Needs your look", ""]
    flags = [c for c in checks if c.status == FLAG]
    lines += [f"- {c.name}: {c.detail}" for c in flags] or ["Nothing flagged."]
    return "\n".join(lines) + "\n"


def safe_pr_body(summary, harness_sha, harness_url, checks, pushed, env, scrubber=scrub):
    """Scrub the body, then blank any line the privacy patterns still match. Returns (body, checks)."""
    body, removed = _remove_private_lines(scrubber(build_pr_body(summary, harness_sha, harness_url, checks, pushed), env))
    if removed:
        checks = [*checks, Check("PR body privacy", FAIL,
                                 f"{removed} lines matched the privacy patterns and were replaced with <removed>")]
        body, _ = _remove_private_lines(scrubber(build_pr_body(summary, harness_sha, harness_url, checks, pushed), env))
    return body, checks


def write_report(day, text, env, runner, message):
    """Keep the scrubbed report on this machine and tell the person at the desk. Returns the scrubbed text."""
    text = scrub(text, env)
    name = f"harness-daily-{day.isoformat()}.log"
    folder = Path(env.get("HARNESS_DAILY_LOG_DIR") or tempfile.gettempdir())
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")
    try:
        runner(["osascript", "-e", f'display notification "{message} The report is in {name}." '
                                   'with title "Harness daily job"'])
    except Exception:
        pass
    return f"{text}\nThe report is in {name} in the log folder (HARNESS_DAILY_LOG_DIR).\n"


def _public_line(pushed_sha):
    return [f"The data is already public: harness commit {pushed_sha} was pushed to main."] if pushed_sha else []


def _report_locally(day, summary, checks, env, runner, pushed_sha=""):
    """No pull request could be opened: keep the report on this machine."""
    text = "\n".join([*summary, *_public_line(pushed_sha), "No pull request was opened.", "", render_markdown(checks), ""])
    text = write_report(day, text, env, runner, f"No pull request was opened for {fmt_day(day)}.")
    return PublishResult(pushed_sha, [], is_draft(checks), text, checks=checks)


def _dry_run_text(day, price_result, checks, env):
    names = [Path(price_result.sheet).name]
    return scrub("\n".join([
        f"Dry run for {fmt_day(day)} (HARNESS_DRY_RUN is set): no commit, no push, no clone and no pull request.",
        "Without the dry run, publish would:",
        f"- commit {_join(names)} on a temporary branch of the harness repository, and push it to main only if no check failed;",
        f"- open a pull request from branch daily-{day.isoformat()} on the site repository.",
        "", render_markdown(checks), ""]), env)


# ---------------------------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------------------------

PR_FIELDS = "number,url,isDraft,state,isCrossRepository,headRepositoryOwner,headRefName"


def existing_pr(gh_list_stdout, branch):
    """The job's own pull request for the branch, and the URLs of others with the same branch name.
    A fork can open a pull request from a branch of the same name, so only one from this repository counts.
    A pull request closed without a merge is dropped, so a person can close a bad run and have the job open a new one."""
    own, others = None, []
    for pr in json.loads(gh_list_stdout or "[]"):
        if pr.get("state") == "CLOSED":
            continue
        if pr.get("isCrossRepository") is False and pr.get("headRefName") == branch and own is None:
            own = pr
        else:
            others.append(pr.get("url", ""))
    return own, others


def _branch_data(branch, repo, ctx):
    """The harness commit the site branch pins, and whether origin main holds it (None when unknown)."""
    look = ctx.workdir / f"{branch}-lookup"
    shutil.rmtree(look, ignore_errors=True)
    try:
        cloned = _sh(ctx.runner, ["git", "clone", "-q", "--depth", "1", "--branch", branch, ctx.env["HARNESS_SITE_REPO_URL"],
                                  str(look)], check=False)
        if cloned.returncode != 0:
            return "", None, ""
        harness = json.loads((look / "deploy" / "harness-manifest.json").read_text(encoding="utf-8"))["harness"]
    finally:
        shutil.rmtree(look, ignore_errors=True)
    sha, url = harness.get("commit") or "", "https://github.com/" + (_github_slug(harness.get("repo") or "") or "")
    if _sh(ctx.runner, ["git", "fetch", "origin"], cwd=repo, check=False).returncode != 0:
        return sha, None, url
    on_main = bool(re.fullmatch(r"[0-9a-f]{40}", sha)) and _sh(
        ctx.runner, ["git", "merge-base", "--is-ancestor", sha, "origin/main"], cwd=repo, check=False).returncode == 0
    return sha, on_main, url


def _data_status(sha, pushed):
    if pushed is None:
        return "It is not known whether the harness data was pushed: the site branch's manifest could not be read."
    if pushed:
        return f"Harness data pushed: commit {sha} is on main of the public repository."
    return (f"Harness data not pushed: the commit the site branch pins ({sha[:7] or 'none'}) is not on main of the "
            "public repository. The pull request must stay a draft.")


def _found_pr(pr, branch, repo, ctx, ignored):
    sha, pushed, _ = _branch_data(branch, repo, ctx)
    draft = bool(pr.get("isDraft")) or pushed is not True
    if pushed is not True and not pr.get("isDraft"):
        _sh(ctx.runner, ["gh", "pr", "ready", pr["url"], "--undo", *ctx.repo_args], cwd=ctx.workdir, env=ctx.gh_env,
            check=False)
    text = scrub(" ".join([*ignored, f"Found the existing pull request {pr['url']}.", _data_status(sha, pushed)]) + "\n",
                 ctx.env)
    return PublishResult(sha if pushed else "", [pr["url"]], draft, text, found=True)


def stranded_branch_is_discardable(branch, compare):
    """True when the site branch holds only the job's own site commit on top of main. `compare` is the
    parsed answer of `gh api repos/<slug>/compare/main...<branch>`, or None when gh failed."""
    try:
        commits = compare["commits"]
        return (branch.startswith("daily-") and compare["ahead_by"] == 1 and compare["behind_by"] == 0
                and len(commits) == 1 and commits[0]["commit"]["message"].startswith(SITE_COMMIT))
    except (KeyError, TypeError, IndexError):
        return False


def _discard_stranded(branch, url, repo, ctx):
    """Delete a site branch that an earlier run pushed without a pull request, when nothing else is on it,
    so the run builds it again with every site check. Returns whether the branch was deleted."""
    if not ctx.repo_args:
        return False
    res = _sh(ctx.runner, ["gh", "api", f"repos/{ctx.repo_args[1]}/compare/main...{branch}"], cwd=ctx.workdir,
              env=ctx.gh_env, check=False)
    try:
        compare = json.loads(res.stdout) if res.returncode == 0 else None
    except ValueError:
        compare = None
    if not stranded_branch_is_discardable(branch, compare):
        return False
    return _sh(ctx.runner, ["git", "push", url, "--delete", branch], cwd=repo, check=False).returncode == 0


def _data_groups(day, price_result):
    return [([price_result.sheet], f"Add price sheet read by the script on {fmt_day(day)}")]


def _rel(repo, f):
    return str(Path(f).resolve().relative_to(repo.resolve()))


def _same_as(runner, cwd, file, rev, path):
    want = _sh(runner, ["git", "rev-parse", "--verify", "--quiet", f"{rev}:{path}"], cwd=cwd, check=False).stdout.strip()
    return bool(want) and _sh(runner, ["git", "hash-object", "--", str(file)], cwd=cwd).stdout.strip() == want


def _commit_data(repo, data_dir, groups, runner):
    """Commit each group whose files differ from origin/main, in the temporary worktree.
    Returns (sha of the commit holding the day's data, whether a commit was made, the data paths)."""
    made, all_paths = False, []
    for files, message in groups:
        pairs = [(Path(f), _rel(repo, f)) for f in files]
        all_paths += [p for _, p in pairs]
        if all(_same_as(runner, data_dir, f, "origin/main", p) for f, p in pairs):
            continue
        for f, p in pairs:
            (data_dir / p).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, data_dir / p)
        paths = [p for _, p in pairs]
        _sh(runner, ["git", "add", "--", *paths], cwd=data_dir)
        _sh(runner, ["git", *AUTHOR, "commit", "-q", "-m", message, "--", *paths], cwd=data_dir)
        made = True
    rev = ["git", "rev-parse", "HEAD"] if made else ["git", "rev-list", "-1", "origin/main", "--", *all_paths]
    return _sh(runner, rev, cwd=data_dir).stdout.strip(), made, all_paths


def _remove_data_worktree(repo, data_dir, branch, runner):
    """Remove the temporary worktree and branch. Nothing in them is public unless origin main holds it."""
    _sh(runner, ["git", "worktree", "remove", "--force", str(data_dir)], cwd=repo, check=False)
    shutil.rmtree(data_dir, ignore_errors=True)
    if _sh(runner, ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo, check=False).returncode == 0:
        _sh(runner, ["git", "branch", "-D", branch], cwd=repo, check=False)


def _push_harness(day, data_dir, runner):
    argv = harness_push_argv(day)
    res = _sh(runner, argv, cwd=data_dir, check=False)
    if res.returncode != 0:
        return Check("harness push", FAIL, f"`{' '.join(argv)}` failed (fast-forward only): {_tail(res.stderr or res.stdout)}")
    return Check("harness push", PASS, "data commit pushed to origin main")


def _update_local_main(repo, paths, workdir, runner):
    """Fast-forward the owner's main to origin main, only when that cannot lose or change any of their work."""
    not_updated = "The harness checkout on this machine {}, so local main was not updated."
    if _sh(runner, ["git", "branch", "--show-current"], cwd=repo, check=False).stdout.strip() != "main":
        return not_updated.format("is not on main")
    _sh(runner, ["git", "fetch", "origin"], cwd=repo, check=False)
    if _sh(runner, ["git", "merge-base", "--is-ancestor", "HEAD", "origin/main"], cwd=repo, check=False).returncode != 0:
        return not_updated.format("has commits that are not on origin main")
    status = _sh(runner, ["git", "status", "--porcelain", "--untracked-files=all", "--", *paths], cwd=repo).stdout
    copies = []
    for line in status.splitlines():
        path = line[3:]
        if not line.startswith("?? ") or not _same_as(runner, repo, repo / path, "origin/main", path):
            return not_updated.format(f"has its own changes to {path}")
        copies.append(path)
    # The untracked copies would block the fast-forward. Keep them aside until it has worked.
    aside = Path(tempfile.mkdtemp(dir=workdir, prefix="local-copies-"))
    for path in copies:
        (aside / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(repo / path, aside / path)
    res = _sh(runner, FF_MERGE, cwd=repo, check=False)
    if res.returncode != 0:
        for path in copies:
            shutil.move(aside / path, repo / path)
    shutil.rmtree(aside, ignore_errors=True)
    if res.returncode != 0:
        return not_updated.format(f"could not fast-forward ({_tail(res.stderr or res.stdout)})")
    return "Local main was fast-forwarded to origin main."


def _public_check(runner, slug, sha):
    code = _sh(runner, ["curl", "-s", "--max-time", "30", "-o", "/dev/null", "-w", "%{http_code}",
                        f"https://api.github.com/repos/{slug}/commits/{sha}"], check=False).stdout.strip()
    if code == "200":
        return Check("harness commit is public", PASS, f"{sha[:7]} found on the public harness repo")
    return Check("harness commit is public", FAIL, f"{sha[:7]} not found on the public harness repo (HTTP {code or 'none'})")


def _latest_price_page(clone, before):
    pages = sorted(clone.glob("content/research/prices-????-??-??.md"))
    pages = [p for p in pages if date.fromisoformat(p.stem.removeprefix("prices-")) < before]
    return pages[-1] if pages else None


def _scripted_days(repo, day):
    days = [date.fromisoformat(m.group(1)) for p in (repo / "data" / "prices").glob("price-sheet-*.csv")
            if (m := re.fullmatch(r"price-sheet-(\d{4}-\d{2}-\d{2})\.csv", p.name))]
    return sorted(d for d in days if SCRIPT_READS_FROM <= d <= day)


def _step(runner, name, argv, cwd, detail, env=None):
    res = _sh(runner, argv, cwd=cwd, env=env, check=False)
    if res.returncode == 0:
        return Check(name, PASS, detail)
    return Check(name, FAIL, f"`{' '.join(argv[:3])}` failed: {_tail(res.stderr or res.stdout)}")


def _clear_pending_models(clone, sheet):
    """The site's deploy/major-models.json marks a model announced before its first sheet with
    "pending_until_in_sheet": true, and its tests fail once a sheet holds the model while the mark is still
    there. Remove the mark of every model that today's sheet has. Returns the names cleared."""
    path = clone / "deploy" / "major-models.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    present = {(r["provider"], r["model"]) for r in read_sheet(sheet)[1]}
    cleared = []
    for entry in data.get("models", []):
        if entry.get("pending_until_in_sheet") and (entry.get("provider"), entry.get("model")) in present:
            del entry["pending_until_in_sheet"]
            cleared.append(f"{entry['provider']} {entry['model']}")
    if cleared:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return cleared


def _update_manifest(clone, sha, additions):
    path = clone / "deploy" / "harness-manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["harness"]["commit"] = sha
    listed = {e["site"] for e in manifest["files"]}
    manifest["files"] += [{"harness": h, "site": s, "sha256": ""} for h, s in additions if s not in listed]
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest["harness"]["repo"]


def _add_index_line(clone, day, line):
    path = clone / "content" / "research" / "prices.md"
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"^updated: .*$", f"updated: {day.isoformat()}", text, count=1, flags=re.M)
    marker = "## Price pages\n\n"
    if marker not in text:
        raise PublishError("content/research/prices.md has no '## Price pages' list")
    path.write_text(text.replace(marker, marker + line + "\n", 1), encoding="utf-8")


LAST_CHECKED = re.compile(r"^Last checked:.*$", re.M)


def _prices_hub(clone):
    return clone / "content" / "research" / "prices.md"


def _set_last_checked(clone, read_day, line):
    path = _prices_hub(clone)
    text = re.sub(r"^updated: .*$", f"updated: {read_day.isoformat()}", path.read_text(encoding="utf-8"), count=1, flags=re.M)
    path.write_text(LAST_CHECKED.sub(lambda _: line, text, count=1), encoding="utf-8")


def _has_npm_script(clone, name):
    try:
        return name in json.loads((clone / "package.json").read_text(encoding="utf-8")).get("scripts", {})
    except (OSError, ValueError, AttributeError):
        return False


def _add_to_pages_test(clone, day):
    path = clone / "deploy" / "pages.test.mjs"
    text = path.read_text(encoding="utf-8")
    new, n = re.subn(r"(const RESEARCH_FILES = \[[^\]]*?)\];", rf"\1, 'prices-{day.isoformat()}.md'];", text, count=1)
    if n != 1:
        raise PublishError("deploy/pages.test.mjs has no RESEARCH_FILES list")
    path.write_text(new, encoding="utf-8")


def next_variant(previous, count):
    """The previous day's cover variant plus one, so two price pages in a row never share a cover layout."""
    if not (isinstance(previous, int) and 0 <= previous < count):
        return 0
    return (previous + 1) % count


def variant_count(clone):
    m = re.search(r"export const VARIANTS = \[([^\]]*)\]", (clone / "deploy" / "graphics.mjs").read_text(encoding="utf-8"))
    count = len(re.findall(r"'[^']*'", m.group(1))) if m else 0
    if not count:
        raise PublishError("deploy/graphics.mjs has no VARIANTS list")
    return count


def _previous_variant(clone, day):
    specs = [p for p in sorted((clone / "content" / "graphics" / "research").glob("prices-????-??-??.json"))
             if date.fromisoformat(p.stem.removeprefix("prices-")) < day]
    if not specs:
        return None
    return json.loads(specs[-1].read_text(encoding="utf-8")).get("hero", {}).get("variant")


def _make_cover(runner, clone, day, env):
    """Write the page's graphics spec and render its cover with the site's own commands. Returns the check."""
    key = f"research/prices-{day.isoformat()}"
    spec = clone / "content" / "graphics" / f"{key}.json"
    hero = clone / "assets" / "research-covers" / f"prices-{day.isoformat()}" / "hero.png"
    heroes = clone / "assets" / "news" / "heroes.json"
    rel = lambda p: str(p.relative_to(clone))

    def rendered():
        try:
            return hero.exists() and key in json.loads(heroes.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False

    if spec.exists() and rendered():
        return Check("cover image", PASS, f"{rel(spec)} and {rel(hero)} are already on the branch")
    chrome = env.get("HARNESS_CHROME") or DEFAULT_CHROME
    if not Path(chrome).exists():
        return Check("cover image", FAIL, f"{COVER_NOT_MADE} Chrome was not found; set HARNESS_CHROME to its path.")
    try:
        if not spec.exists():
            variant = next_variant(_previous_variant(clone, day), variant_count(clone))
            spec.parent.mkdir(parents=True, exist_ok=True)
            spec.write_text(json.dumps({"hero": {"variant": variant}, "blocks": []}, indent=2) + "\n", encoding="utf-8")
        variant = json.loads(spec.read_text(encoding="utf-8"))["hero"]["variant"]
    except (OSError, ValueError, KeyError, TypeError, PublishError) as e:
        return Check("cover image", FAIL, f"{COVER_NOT_MADE} The graphics spec could not be written: {_tail(str(e))}")
    for argv in (["npm", "run", "build"], ["npm", "run", "graphics", "--", "heroes", key]):
        res = _sh(runner, argv, cwd=clone, env={"CHROME": chrome}, check=False)
        if res.returncode != 0:
            return Check("cover image", FAIL, f"{COVER_NOT_MADE} `{' '.join(argv)}` failed: {_tail(res.stderr or res.stdout)}")
    if not rendered():
        return Check("cover image", FAIL, f"{COVER_NOT_MADE} `npm run graphics` wrote no {rel(hero)} or no {key} entry in {rel(heroes)}.")
    return Check("cover image", PASS, f"{rel(spec)} (variant {variant}), {rel(hero)} and {rel(heroes)}")


class _Site(NamedTuple):
    env: dict
    runner: object
    workdir: Path
    repo_args: list
    gh_env: dict


def _open_pr(day, branch, summary, checks, sha, harness_url, pushed, ctx: _Site):
    body, checks = safe_pr_body(summary, sha, harness_url, checks, pushed, ctx.env)
    body_file = ctx.workdir / f"{branch}.pr-body.md"
    body_file.write_text(body, encoding="utf-8")
    # Fixed text and a date: there is nothing to scrub, and a private term that is also a common word would break it.
    title = f"Daily data: prices, {fmt_day(day)}"
    res = _sh(ctx.runner, ["gh", "pr", "create", *ctx.repo_args, "--base", "main", "--head", branch,
                              "--title", title, "--body-file", str(body_file), *(["--draft"] if is_draft(checks) else [])],
              cwd=ctx.workdir, env=ctx.gh_env, check=False)
    if res.returncode != 0:
        failed = Check("pull request", FAIL, f"`gh pr create` failed: {_tail(res.stderr or res.stdout)}")
        return _report_locally(day, summary, [*checks, failed], ctx.env, ctx.runner, sha)
    return PublishResult(sha, [res.stdout.strip().splitlines()[-1]], is_draft(checks), checks=checks)


@dataclass
class _Progress:
    """What has already reached the public harness repo, so a crash report can say so."""
    pushed_sha: str = ""


def publish(day, repo, price_result: PriceResult, env, runner=run_command) -> PublishResult:
    """Never raises. Any error writes the scrubbed report to the local log folder instead of a PR."""
    runner = _with_git_credentials(runner, env)
    progress = _Progress()
    try:
        return _publish(day, Path(repo), price_result, env, runner, progress)
    except Exception as e:
        inputs = list(price_result.checks)
        failed = Check("publish", FAIL, f"{type(e).__name__}: {e}")
        summary = [f"Daily data for {fmt_day(day)}.", "The publish step stopped with an error."]
        return _report_locally(day, summary, [*inputs, failed], env, runner, progress.pushed_sha)


def _publish(day, repo, price_result, env, runner, progress):
    branch = f"daily-{day.isoformat()}"
    inputs = list(price_result.checks)
    if is_dry_run(env):
        return PublishResult("", [], is_draft(inputs), _dry_run_text(day, price_result, inputs, env))

    url, workdir = _require(env, "HARNESS_SITE_REPO_URL"), Path(_require(env, "HARNESS_SITE_WORKDIR"))
    site_slug = _github_slug(url)
    ctx = _Site(env, runner, workdir, ["--repo", site_slug] if site_slug else [],
                {"GH_CONFIG_DIR": _require(env, "HARNESS_GH_CONFIG_DIR")})
    workdir.mkdir(parents=True, exist_ok=True)
    header = [f"Daily data for {fmt_day(day)}."]

    found = _sh(runner, ["gh", "pr", "list", *ctx.repo_args, "--head", branch, "--state", "all",
                         "--json", PR_FIELDS, "--limit", "5"], cwd=workdir, env=ctx.gh_env, check=False)
    if found.returncode != 0:
        failed = Check("pull request lookup", FAIL, f"`gh pr list` failed: {_tail(found.stderr or found.stdout)}")
        return _report_locally(day, header, [*inputs, failed], env, runner)
    existing, others = existing_pr(found.stdout, branch)
    ignored = [f"Ignored the pull request {u} from another repository, which has the same branch name." for u in others]
    header += ignored
    if existing:
        return _found_pr(existing, branch, repo, ctx, ignored)
    if (_sh(runner, ["git", "ls-remote", "--heads", url, branch]).stdout.strip()
            and not _discard_stranded(branch, url, repo, ctx)):
        sha, pushed, harness_url = _branch_data(branch, repo, ctx)
        retry = Check("site checks", FAIL, f"not run again: the pull request is opened from the {branch} branch an earlier run pushed")
        summary = [*header, f"An earlier run pushed the {branch} branch but opened no pull request. "
                            "This pull request is opened from that branch as it is.", _data_status(sha, pushed)]
        return _open_pr(day, branch, summary, [*inputs, retry], sha if pushed else "", harness_url,
                        pushed is not False, ctx)

    missing = [Check(name, FAIL, f"{Path(path).name} does not exist, so no price page can be built")
               for name, path in (("price sheet", price_result.sheet), ("previous price sheet", price_result.previous_sheet))
               if not Path(path).exists()]
    if missing:
        return _report_locally(day, header, [*inputs, *missing], env, runner)

    reasons = site_pr_reasons(day, price_result.sheet, price_result.previous_sheet,
                              load_major_models(repo / "prices" / "major-models.json"))
    if not reasons:
        return _push_data_only(day, repo, price_result, inputs, header, ctx, progress)
    header += [f"This pull request is here because {'; '.join(reasons)}."]
    run_tracker = any(r.startswith(("a price changed", "a major model row")) for r in reasons)

    data_dir = workdir / data_branch(day)
    _remove_data_worktree(repo, data_dir, data_branch(day), runner)
    _sh(runner, ["git", "fetch", "origin"], cwd=repo)
    try:
        _sh(runner, ["git", "worktree", "add", "-q", "-b", data_branch(day), str(data_dir), "origin/main"], cwd=repo)
        sha, committed, data_paths = _commit_data(repo, data_dir, _data_groups(day, price_result), runner)
        return _build_site(day, repo, price_result, inputs, header, sha, committed, data_dir, data_paths,
                           ctx, progress, run_tracker)
    finally:
        _remove_data_worktree(repo, data_dir, data_branch(day), runner)


def _push_data_only(day, repo, price_result, inputs, header, ctx: _Site, progress):
    """A day with no reason for a site pull request: commit the day's price sheet and push it to origin main,
    only when no check failed. No site clone, no site checks."""
    runner, data_dir = ctx.runner, ctx.workdir / data_branch(day)
    _remove_data_worktree(repo, data_dir, data_branch(day), runner)
    _sh(runner, ["git", "fetch", "origin"], cwd=repo)
    own, local_note, pushed = [], [], False
    try:
        _sh(runner, ["git", "worktree", "add", "-q", "-b", data_branch(day), str(data_dir), "origin/main"], cwd=repo)
        sha, committed, data_paths = _commit_data(repo, data_dir, _data_groups(day, price_result), runner)
        sheet_text = Path(price_result.sheet).read_text(encoding="utf-8")
        hits = scan_added_lines("\n".join("+" + line for line in sheet_text.splitlines()), ctx.env)
        own.append(Check("no host details in data files", FAIL if hits else PASS,
                         f"private text matched: {', '.join(hits)}" if hits else "the price sheet was scanned, no private text"))
        if hits:
            own.append(Check("harness push", FLAG, "not pushed: the price sheet holds private text"))
        elif not committed:
            own.append(Check("harness push", PASS, "origin main already holds the day's data, so nothing was committed or pushed"))
            pushed = True
        elif is_draft(inputs):
            own.append(Check("harness push", FLAG, "not pushed: a price check failed"))
        else:
            own.append(_push_harness(day, data_dir, runner))
            pushed = own[-1].status == PASS
    finally:
        _remove_data_worktree(repo, data_dir, data_branch(day), runner)
    if pushed:
        progress.pushed_sha = sha
        slug = _github_slug(_sh(runner, ["git", "remote", "get-url", "origin"], cwd=repo, check=False).stdout.strip())
        own.append(_public_check(runner, slug or "", sha))
        if committed:
            local_note = [_update_local_main(repo, data_paths, ctx.workdir, runner)]
    checks = [*inputs, *own]
    summary = [*header, "No site pull request today: no price changed, no major model row was added or removed, "
                        "and it is not Monday."]
    if is_draft(checks):
        return _report_locally(day, summary, checks, ctx.env, runner, sha if pushed else "")
    return PublishResult(sha if pushed else "", [], False, scrub("\n".join([*summary, *local_note]) + "\n", ctx.env),
                         checks=checks, skipped="no price changed and no major model row was added or removed")


def _build_site(day, repo, price_result, inputs, header, sha, committed, data_dir, data_paths,
                ctx: _Site, progress, run_tracker):
    runner, workdir, url, branch = ctx.runner, ctx.workdir, ctx.env["HARNESS_SITE_REPO_URL"], f"daily-{day.isoformat()}"
    clone = workdir / branch
    if clone.exists():
        shutil.rmtree(clone)
    _sh(runner, ["git", "clone", url, str(clone)])
    _sh(runner, ["git", "checkout", "-b", branch], cwd=clone)

    own, flags_extra = [], []
    assets = clone / "assets" / "research"
    additions = []  # (harness path, site path)

    def bring(src):
        dest = assets / Path(src).name
        if not dest.exists():
            shutil.copyfile(src, dest)
        additions.append((str(Path(src).resolve().relative_to(repo.resolve())), f"assets/research/{dest.name}"))
        return dest

    bring(price_result.sheet)
    bring(price_result.previous_sheet)

    harness_url = "https://github.com/" + (_github_slug(json.loads(
        (clone / "deploy" / "harness-manifest.json").read_text(encoding="utf-8"))["harness"]["repo"]) or "")
    read_day, previous_day = read_sheet(price_result.sheet)[0], read_sheet(price_result.previous_sheet)[0]
    changes = price_changes(price_result.sheet, price_result.previous_sheet)
    changed = sheet_changed(price_result.sheet, price_result.previous_sheet)
    has_last_checked = bool(LAST_CHECKED.search(_prices_hub(clone).read_text(encoding="utf-8")))
    make_page = changed or not has_last_checked
    if not has_last_checked:
        flags_extra.append(Check("price page", FLAG, "the site has no Last checked line in content/research/prices.md "
                                                     "yet, so a price page is made even when no price changed"))
    if make_page:
        check, flags = _write_price_page(clone, day, repo, price_result, previous_day, changes, harness_url,
                                         str(Path(additions[0][0]).parent), check_previous_page=not has_last_checked)
        own.append(check)
        flags_extra += flags
    else:
        own.append(Check("price page", PASS, f"no price change since {fmt_day(previous_day)}, no page"))
    if has_last_checked:
        _set_last_checked(clone, read_day, last_checked_line(read_day, previous_day, changed, day, bool(changes)))
    repo_url = _update_manifest(clone, sha, additions)
    if cleared := _clear_pending_models(clone, price_result.sheet):
        own.append(Check("major list marks", PASS, "removed the pending mark from deploy/major-models.json for "
                                                   + ", ".join(cleared)))
    if changes:
        flags_extra.append(Check("price changes", FLAG, "; ".join(changes)))
    tracker = run_tracker and _has_npm_script(clone, "tracker")
    if run_tracker and not tracker:
        flags_extra.append(Check("tracker page", FLAG, "the site has no tracker script yet"))

    own += _run_site_steps(runner, clone, data_dir, sha, day, ctx.env, make_page, tracker)
    cover = next((c for c in own if c.name == "cover image"), None)

    _sh(runner, ["git", "add", "-A"], cwd=clone)
    diff = _sh(runner, ["git", "diff", "--cached", "-U0", "--", ".", ":!deploy/content.golden.json", ":!*.png"],
               cwd=clone).stdout
    hits = scan_added_lines(diff, ctx.env)
    own.append(Check("no host details in site files", FAIL if hits else PASS,
                     f"private text matched: {', '.join(hits)}" if hits else "added lines scanned, no private text"))
    if hits:
        # The site branch would carry the private text to the site repository, even as a draft.
        shutil.rmtree(clone, ignore_errors=True)
        summary = [*header, "The site files held private text, so the site branch was not pushed and no pull request "
                            "was opened. The job's clone of the site repository was deleted."]
        return _report_locally(day, summary, [*inputs, *own, *flags_extra], ctx.env, runner, "" if committed else sha)

    pushed, local_note = False, []
    if not committed:
        own.append(Check("harness push", PASS, "origin main already holds the day's data, so nothing was committed or pushed"))
        pushed = True
    elif not is_draft([*inputs, *own]):
        own.append(_push_harness(day, data_dir, runner))
        pushed = own[-1].status == PASS
    if pushed:
        progress.pushed_sha = sha
        own.append(_public_check(runner, _github_slug(repo_url) or "", sha))
        if committed or not is_draft([*inputs, *own]):
            local_note = [_update_local_main(repo, data_paths, workdir, runner)]

    checks = [*inputs, *own, *flags_extra]
    hub = " The prices hub shows the new Last checked line." if has_last_checked else ""
    if make_page:
        summary = [*header, f"Adds the {fmt_day(day)} price page and lists it on the prices index. "
                            f"{change_sentence(previous_day, changes, *model_changes(price_result.sheet, price_result.previous_sheet))}{hub}"]
    else:
        summary = [*header, f"No price changed since the {fmt_day(previous_day)} read, so no price page was made.{hub}"]
    if cover:
        summary.append("Adds the cover image for the new price page, made with `npm run graphics`." if cover.status == PASS else
                       f"{COVER_NOT_MADE} It needs `npm run graphics` on a machine with Chrome; the `cover image` check says why.")
    summary += local_note

    _sh(runner, ["git", *AUTHOR, "commit", "-m", f"{SITE_COMMIT} prices read {fmt_day(day)}"], cwd=clone)
    _sh(runner, ["git", "push", "-u", "origin", branch], cwd=clone)
    result = _open_pr(day, branch, summary, checks, sha if pushed else "", harness_url, pushed, ctx)
    if local_note and result.pr_urls:
        result = replace(result, text=scrub("\n".join(local_note) + "\n", ctx.env))
    return result


def _write_price_page(clone, day, repo, price_result, previous_day, changes, harness_url, sheet_dir,
                      check_previous_page):
    """Write the day's price page, its index line and its pages.test entry. Returns (check, flags)."""
    flags = []
    previous_page = _latest_price_page(clone, day)
    notes = notes_from_page(previous_page.read_text(encoding="utf-8")) if previous_page else None
    if previous_page is None or notes is None:
        flags.append(Check("page notes", FLAG, "No earlier price page to copy the Notes from; the default notes are used."))
    else:
        flags.append(Check("page notes", FLAG, f"The Notes section is copied from {previous_page.name}. Check each line still holds."))
        # With pages only on a change, the newest page is often older than the previous sheet, so that is no news.
        if check_previous_page and previous_page.stem.removeprefix("prices-") != previous_day.isoformat():
            flags.append(Check("previous page", FLAG,
                               f"The newest earlier page is {previous_page.name}, but the Change column compares with the {fmt_day(previous_day)} sheet."))
    page_text = render_price_page(price_result.sheet, price_result.previous_sheet, _scripted_days(repo, day),
                                  notes or DEFAULT_NOTES, sheet_dir, harness_url,
                                  gone=removed_models(repo / "prices" / "row-changes.json"))
    (clone / "content" / "research" / f"prices-{day.isoformat()}.md").write_text(page_text, encoding="utf-8")
    _add_index_line(clone, day, index_line(day, previous_day, changes,
                                           *model_changes(price_result.sheet, price_result.previous_sheet)))
    _add_to_pages_test(clone, day)
    problems = compare_page_to_sheet(page_text, price_result.sheet, price_result.previous_sheet)
    check = Check("price page matches sheet", FAIL if problems else PASS,
                  "; ".join(problems[:5]) if problems else
                  f"{sum(len(v) for v in parse_page_tables(page_text).values())} rows compared cell for cell")
    return check, flags


def _tracker_cover(runner, clone, env):
    """The tracker page's cover prints its description, which carries the read date, so it is drawn again after
    `npm run tracker`. The site's tests fail on an out of date cover."""
    chrome = env.get("HARNESS_CHROME") or DEFAULT_CHROME
    if not Path(chrome).exists():
        return Check("tracker cover", FAIL, "Chrome was not found; set HARNESS_CHROME to its path.")
    for argv in (["npm", "run", "build"], ["npm", "run", "graphics", "--", "heroes", TRACKER_KEY]):
        res = _sh(runner, argv, cwd=clone, env={"CHROME": chrome}, check=False)
        if res.returncode != 0:
            return Check("tracker cover", FAIL, f"`{' '.join(argv)}` failed: {_tail(res.stderr or res.stdout)}")
    return Check("tracker cover", PASS, "the tracker page's cover was drawn again with npm run graphics")


def _run_site_steps(runner, clone, harness_dir, sha, day, env, make_page, tracker):
    def step(name, argv, detail, extra_env=None):
        return name, lambda: _step(runner, name, argv, clone, detail, extra_env)

    steps = []
    if not (clone / "node_modules").exists():
        steps.append(step("site dependencies", ["npm", "ci"], "installed with npm ci"))
    steps += [
        step("site manifest sync", ["npm", "run", "sync:harness", "--", str(harness_dir), "--commit", sha, "--write"],
             "pins and file hashes written by the site's own command"),
        step("site manifest check", ["npm", "run", "harness:check"], "every file in assets/research matches the manifest"),
    ]
    if make_page:
        # The build checks the manifest, and the golden file and the tests read the cover, so it goes between them.
        steps.append(("cover image", lambda: _make_cover(runner, clone, day, env)))
    if tracker:
        steps.append(step("tracker page", ["npm", "run", "tracker"],
                          "the price tracker page regenerated with npm run tracker"))
        steps.append(("tracker cover", lambda: _tracker_cover(runner, clone, env)))
    steps += [
        step("site golden file", ["node", "--test", "deploy/content.golden.test.mjs"],
             "golden file regenerated with UPDATE_GOLDEN=1", {"UPDATE_GOLDEN": "1"}),
        step("site tests", ["npm", "test"], "npm test passed"),
        step("site content check", ["npm", "run", "content:check"], "content and guard checks passed"),
        step("site SEO check", ["npm", "run", "seo:check", "--", "--published"], "SEO check passed"),
    ]
    out = []
    for i, (name, run) in enumerate(steps):
        out.append(run())
        # A missing cover fails two site tests but stops nothing else, so the draft lists every other result.
        if out[-1].status == FAIL and name not in ("cover image", "tracker cover"):
            later = [n for n, _ in steps[i + 1:]]
            out += [Check(n, FAIL, f"not run because {name} failed") for n in ("cover image", "site tests") if n in later]
            break
    return out
