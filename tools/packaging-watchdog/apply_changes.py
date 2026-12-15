#!/usr/bin/env python3
"""Packaging watchdog: apply accepted upstream changes for one PG major.

Run by the "Packaging watchdog apply" workflow when someone in the build team
presses "Create draft PR" in obs-sync's Packaging-Watchdog tab. Input:

  * the report.json the choices were made on (``--report``)
  * the choices, as JSON (``--choices``, or the ``CHOICES`` environment
    variable)::

        {"accepted": ["<change id>", ...],
         "rejected": [{"id": "<change id>", "reason": "...", "by": "..."}, ...]}

For every accepted change, only the lines still missing from our file are
added (and lines upstream removed are dropped). Each upstream hunk is placed
by its context, compared the same way the watchdog compares lines (macros
expanded, ``percona-`` ignored, whitespace normalised). A hunk is applied only
when it fits in exactly one place; if any hunk of a change doesn't, nothing of
that change is applied and it is listed under "Needs manual port" with its
upstream diff. Lines copied from upstream go through the track's ``rewrite``
rules in config.yaml (e.g. ``postgresql-18`` -> ``percona-postgresql-%!{...}``).

Every rejected change is added to skip-list.yaml, keyed by its change ID, so
the watchdog never shows it again.

Writes, into ``--out``: pr-title.txt, pr-body.md, commit-message.txt and
result.json. Exit code 2 means the input was refused (the reason is printed
and written to error.txt); nothing is changed in that case.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import packaging_watchdog as pw  # noqa: E402

HERE = Path(__file__).resolve().parent
OPEN = ("pending", "partial")
MAX_FUZZ = 2
MAX_DIFF_LINES = 150  # per change in the PR body (GitHub caps bodies at 64 KB)


class InputError(Exception):
    """The request can't be carried out; the message says why."""


# --------------------------------------------------------------------------- #
# Choices
# --------------------------------------------------------------------------- #


@dataclass
class Rejection:
    id: str
    reason: str
    by: str


def parse_choices(text: str) -> tuple[list[str], list[Rejection]]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise InputError(f"choices are not valid JSON: {e}") from None
    if not isinstance(data, dict):
        raise InputError("choices must be a JSON object with 'accepted' and 'rejected'")
    accepted = data.get("accepted") or []
    rejected_raw = data.get("rejected") or []
    if not isinstance(accepted, list) or not all(isinstance(x, str) for x in accepted):
        raise InputError("'accepted' must be a list of change IDs")
    if not isinstance(rejected_raw, list):
        raise InputError("'rejected' must be a list of {id, reason, by}")
    rejected = []
    for r in rejected_raw:
        if not isinstance(r, dict) or not isinstance(r.get("id"), str):
            raise InputError("each rejected entry needs an 'id'")
        reason = str(r.get("reason") or "").strip()
        if not reason:
            raise InputError(f"rejected change {r['id']} has no reason")
        rejected.append(Rejection(r["id"], reason, str(r.get("by") or "").strip()))
    if not accepted and not rejected:
        raise InputError("nothing to do: no accepted or rejected changes")
    return accepted, rejected


def check_choices(
    report: dict, major: int, accepted: list[str], rejected: list[Rejection]
) -> dict[str, dict]:
    """Return {id: commit} for every chosen change; refuse anything unexpected."""
    ids = accepted + [r.id for r in rejected]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise InputError(f"chosen more than once: {', '.join(dupes)}")
    by_id = {c.get("id"): c for c in report.get("commits", [])}
    problems = []
    for i in ids:
        c = by_id.get(i)
        if c is None:
            problems.append(f"{i}: not in this report")
        elif c.get("major") != major:
            problems.append(f"{i}: belongs to PG {c.get('major')}, not PG {major}")
        elif c.get("status") not in OPEN:
            problems.append(f"{i}: status is {c.get('status')}, not pending or partial")
    if problems:
        raise InputError("refused:\n  " + "\n  ".join(problems))
    return {i: by_id[i] for i in ids}


# --------------------------------------------------------------------------- #
# Hunk placement
# --------------------------------------------------------------------------- #


@dataclass
class Elem:
    kind: str  # "ctx", "del", "add", "ver" (an upstream version line: any one line)
    text: str
    key: str  # normalised text


def parse_hunks(file_diff: str) -> list[list[tuple[str, str]]]:
    hunks: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] | None = None
    for raw in file_diff.splitlines():
        if raw.startswith("@@"):
            cur = []
            hunks.append(cur)
            continue
        if cur is None or raw.startswith("\\"):
            continue
        if raw.startswith("+"):
            cur.append(("+", raw[1:]))
        elif raw.startswith("-"):
            cur.append(("-", raw[1:]))
        else:
            cur.append((" ", raw[1:] if raw.startswith(" ") else raw))
    return hunks


def to_elems(hunk: list[tuple[str, str]]) -> list[Elem]:
    elems = []
    for sign, text in hunk:
        is_version = bool(pw.VERSION_LINE.search(text.strip()))
        if sign == "+":
            if not is_version:  # we template our own versions
                elems.append(Elem("add", text, pw.norm(text)))
        elif sign == "-":
            elems.append(Elem("ver" if is_version else "del", text, pw.norm(text)))
        else:
            elems.append(Elem("ctx", text, pw.norm(text)))
    return elems


def _match(keys: list[str], ours: list[str], elems: list[Elem], start: int):
    """Match elems against ours from `start`. ctx lines must be there; added
    and removed lines may or may not be (so a half-applied hunk still fits).
    Returns [(elem index, our line index or None)] or None."""
    out: list[tuple[int, int | None]] = []

    def go(e: int, j: int) -> bool:
        if e == len(elems):
            return True
        el = elems[e]
        here = j < len(keys)
        if el.kind == "ctx":
            if here and keys[j] == el.key:
                out.append((e, j))
                if go(e + 1, j + 1):
                    return True
                out.pop()
            return False
        fits = here and (
            pw.VERSION_LINE.search(ours[j].strip()) if el.kind == "ver" else keys[j] == el.key
        )
        if fits:
            out.append((e, j))
            if go(e + 1, j + 1):
                return True
            out.pop()
        out.append((e, None))
        if go(e + 1, j):
            return True
        out.pop()
        return False

    return list(out) if go(0, start) else None


def place(keys: list[str], ours: list[str], elems: list[Elem]):
    """All distinct places where the hunk fits."""
    found: dict[tuple, list] = {}
    for start in range(len(keys) + 1):
        m = _match(keys, ours, elems, start)
        if m is None:
            continue
        used = [j for _, j in m if j is not None]
        if not used or used[0] != start:
            continue
        # Same context lines = same place, whether or not neighbouring lines
        # count as already-added ones; keep the first (it reuses the most).
        anchors = tuple(j for e, j in m if j is not None and elems[e].kind == "ctx")
        found.setdefault(anchors or tuple(used), m)
    return list(found.values())


def trim(elems: list[Elem], lead: int, trail: int) -> list[Elem] | None:
    """Drop `lead` / `trail` context lines from the ends (like patch's fuzz).
    None if there aren't that many context lines at that end."""
    lo, hi = 0, len(elems)
    for _ in range(lead):
        if lo >= hi or elems[lo].kind != "ctx":
            return None
        lo += 1
    for _ in range(trail):
        if hi <= lo or elems[hi - 1].kind != "ctx":
            return None
        hi -= 1
    return elems[lo:hi]


# (lead, trail) pairs, least trimming first.
FUZZ_STEPS = sorted(
    ((lo, tr) for lo in range(MAX_FUZZ + 1) for tr in range(MAX_FUZZ + 1)),
    key=lambda p: (max(p), sum(p)),
)


def rewrite_line(line: str, track: pw.Track) -> tuple[str, str | None]:
    new = line
    for pattern, repl in track.rewrite:
        new = re.sub(pattern, repl, new)
    if new != line and pw.norm(track.expand(new)) != pw.norm(line):
        return (
            line,
            f"rewrite rules changed the meaning of `{line.strip()}`; kept the upstream line",
        )
    return new, None


class NoFit(Exception):
    pass


def apply_hunk(lines: list[str], elems: list[Elem], track: pw.Track, notes: list[str]):
    """Return (new lines, added, removed). Raises NoFit."""
    if not any(e.kind in ("add", "del") for e in elems):
        return lines, 0, 0
    keys = [pw.norm(track.expand(l)) for l in lines]
    for lead, trail in FUZZ_STEPS:
        trimmed = trim(elems, lead, trail)
        if trimmed is None or not any(e.kind in ("ctx", "del", "ver") for e in trimmed):
            continue
        places = place(keys, lines, trimmed)
        if len(places) > 1:
            raise NoFit(f"the context fits in {len(places)} places")
        if not places:
            continue
        m = places[0]
        used = [j for _, j in m if j is not None]
        first, last = used[0], used[-1]
        region: list[str] = []
        added = removed = 0
        for e, j in m:
            el = trimmed[e]
            if el.kind == "del":
                removed += j is not None
            elif j is not None:
                region.append(lines[j])
            elif el.kind == "add":
                text, note = rewrite_line(el.text, track)
                if note:
                    notes.append(note)
                region.append(text)
                added += 1
        return lines[:first] + region + lines[last + 1 :], added, removed
    raise NoFit("its context is not in our file")


# --------------------------------------------------------------------------- #
# Applying changes
# --------------------------------------------------------------------------- #


@dataclass
class Outcome:
    commit: dict
    status: str = "applied"  # applied, already, manual
    reason: str = ""
    files: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class Tree:
    """Our files, read once, changed in memory, written at the end."""

    def __init__(self, root: Path):
        self.root = root
        self.text: dict[str, str | None] = {}
        self.changed: set[str] = set()

    def get(self, rel: str) -> str | None:
        if rel not in self.text:
            p = self.root / rel
            self.text[rel] = p.read_text() if p.is_file() else None
        return self.text[rel]

    def write_all(self) -> list[str]:
        for rel in sorted(self.changed):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(self.text[rel] or "")
        return sorted(self.changed)


def _split(text: str) -> tuple[list[str], bool]:
    return text.splitlines(), text.endswith("\n")


def _join(lines: list[str], nl: bool) -> str:
    return "\n".join(lines) + ("\n" if nl and lines else "")


def apply_change(commit: dict, track: pw.Track, tree: Tree) -> Outcome:
    out = Outcome(commit)
    staged: dict[str, str] = {}
    for f in commit.get("files", []):
        if f.get("status") not in OPEN:
            continue
        rel = f.get("ours_path")
        if not rel:
            continue
        diff = f.get("upstream_diff") or ""
        ours = staged.get(rel, tree.get(rel))
        if f.get("change") == "deleted":
            out.status, out.reason = "manual", f"upstream deleted {f['upstream_file']}"
            return out
        if f.get("change") == "added" and ours is None:
            new = []
            for sign, text in [x for h in parse_hunks(diff) for x in h]:
                if sign == "+":
                    line, note = rewrite_line(text, track)
                    if note:
                        out.notes.append(note)
                    new.append(line)
            staged[rel] = _join(new, True)
            out.files.append({"path": rel, "added": len(new), "removed": 0, "new_file": True})
            continue
        if ours is None:
            out.status, out.reason = "manual", f"we have no {rel}"
            return out
        lines, nl = _split(ours)
        added = removed = 0
        for i, hunk in enumerate(parse_hunks(diff), 1):
            try:
                lines, a, r = apply_hunk(lines, to_elems(hunk), track, out.notes)
            except NoFit as e:
                out.status = "manual"
                out.reason = f"{f['upstream_file']}, hunk {i}: {e}"
                out.notes.clear()
                return out
            added, removed = added + a, removed + r
        if added or removed:
            staged[rel] = _join(lines, nl)
            out.files.append({"path": rel, "added": added, "removed": removed})
    if not out.files:
        out.status = "already"
    for rel, text in staged.items():
        tree.text[rel] = text
        tree.changed.add(rel)
    return out


# --------------------------------------------------------------------------- #
# Skip list
# --------------------------------------------------------------------------- #


def add_rejections(
    path: Path, rejected: list[Rejection], commits: dict[str, dict], today: str
) -> list[str]:
    """Append rejections to skip-list.yaml (keeping its comments). Returns ids added."""
    text = path.read_text() if path.exists() else ""
    existing = yaml.safe_load(text) or {}
    added = []
    for r in rejected:
        if r.id in existing:
            continue
        entry = {"title": commits[r.id].get("title", ""), "note": r.reason}
        if r.by:
            entry["by"] = r.by
        entry["date"] = today
        block = yaml.safe_dump({r.id: entry}, sort_keys=False, allow_unicode=True, width=1000)
        if text and not text.endswith("\n"):
            text += "\n"
        text += "\n" + block
        added.append(r.id)
    if added:
        path.write_text(text)
    return added


# --------------------------------------------------------------------------- #
# PR text
# --------------------------------------------------------------------------- #


def _cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def _commit_link(c: dict) -> str:
    return f"[`{c.get('short') or c['sha'][:10]}`]({c.get('url', '')})"


def pr_texts(
    major: int,
    outcomes: list[Outcome],
    rejected: list[Rejection],
    commits: dict[str, dict],
    report_run_id: str,
    request_id: str,
    repo: str | None,
) -> tuple[str, str, str]:
    title = f"Packaging watchdog: PG {major} ({len(outcomes)} accepted, {len(rejected)} rejected)"
    applied = [o for o in outcomes if o.status == "applied"]
    manual = [o for o in outcomes if o.status == "manual"]
    already = [o for o in outcomes if o.status == "already"]
    b = [
        f"Upstream packaging changes for **PG {major}**, chosen in obs-sync's "
        "Packaging-Watchdog tab. Please review before marking ready.",
        "",
    ]
    run = (
        f"[{report_run_id}](https://github.com/{repo}/actions/runs/{report_run_id})"
        if repo
        else report_run_id
    )
    b += [f"- Report run: {run}", f"- Request: `{request_id}`", ""]
    if applied:
        b += [f"### Applied ({len(applied)})", "", "| Change | Upstream | Files |", "|---|---|---|"]
        for o in applied:
            files = "<br>".join(
                f"`{f['path']}` (+{f['added']} −{f['removed']}{', new file' if f.get('new_file') else ''})"
                for f in o.files
            )
            b.append(
                f"| {_cell(o.commit.get('title', ''))} | {_commit_link(o.commit)} "
                f"({o.commit['kind']}) | {files} |"
            )
        b.append("")
    if manual:
        b += [
            f"### Needs manual port ({len(manual)})",
            "",
            "Nothing of these was applied; port them by hand in this branch, or close "
            "the PR and reject them.",
            "",
        ]
        for o in manual:
            b.append(
                f"- **{o.commit.get('title', '')}** {_commit_link(o.commit)} "
                f"({o.commit['kind']}): {o.reason}"
            )
            diffs = "\n".join(
                f.get("upstream_diff", "").rstrip()
                for f in o.commit.get("files", [])
                if f.get("status") in OPEN
            )
            b += ["  <details><summary>Upstream diff</summary>", "", "  ```diff"]
            dl = diffs.splitlines()
            b += ["  " + l for l in dl[:MAX_DIFF_LINES]]
            if len(dl) > MAX_DIFF_LINES:
                b.append(f"  ... {len(dl) - MAX_DIFF_LINES} more lines; see the upstream commit")
            b += ["  ```", "  </details>"]
        b.append("")
    if already:
        b += [f"### Already in our files ({len(already)})", ""]
        b += [f"- {o.commit.get('title', '')} {_commit_link(o.commit)}" for o in already]
        b.append("")
    if rejected:
        b += [
            f"### Rejected ({len(rejected)}), added to skip-list.yaml",
            "",
            "| Change | Upstream | Reason | By |",
            "|---|---|---|---|",
        ]
        for r in rejected:
            c = commits[r.id]
            b.append(
                f"| {_cell(c.get('title', ''))} | {_commit_link(c)} ({c['kind']}) | "
                f"{_cell(r.reason)} | {_cell(r.by)} |"
            )
        b.append("")
    notes = sorted({n for o in outcomes for n in o.notes})
    if notes:
        b += ["### Notes", ""] + [f"- {n}" for n in notes] + [""]
    msg = [title, ""]
    msg += [
        f"Apply {o.commit['sha'][:10]} ({o.commit['kind']}): {o.commit.get('title', '')}"
        for o in applied
    ]
    msg += [
        f"Reject {commits[r.id]['sha'][:10]} ({commits[r.id]['kind']}): {r.reason}"
        for r in rejected
    ]
    if manual:
        msg += [f"Needs manual port: {o.commit['sha'][:10]} ({o.commit['kind']})" for o in manual]
    msg += ["", f"Packaging watchdog request {request_id}, report run {report_run_id}."]
    return title, "\n".join(b), "\n".join(msg) + "\n"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def apply(
    report: dict,
    cfg: dict,
    major: int,
    choices: str,
    repo_root: Path,
    skip_list: Path,
    request_id: str,
    report_run_id: str,
    repo: str | None = None,
    today: str | None = None,
) -> dict:
    accepted, rejected = parse_choices(choices)
    commits = check_choices(report, major, accepted, rejected)
    tracks = {t.key: t for t in pw.expand_tracks(cfg)}
    missing = sorted({commits[i]["track"] for i in accepted} - set(tracks))
    if missing:
        raise InputError(f"tracks not in config.yaml: {', '.join(missing)}")

    tree = Tree(repo_root)
    order = sorted(accepted, key=lambda i: (commits[i].get("date", ""), i))
    outcomes = [apply_change(commits[i], tracks[commits[i]["track"]], tree) for i in order]
    written = tree.write_all()
    today = today or dt.date.today().isoformat()
    skipped = add_rejections(skip_list, rejected, commits, today)
    title, body, msg = pr_texts(major, outcomes, rejected, commits, report_run_id, request_id, repo)
    return {
        "title": title,
        "body": body,
        "commit_message": msg,
        "changed_files": written,
        "skip_list_added": skipped,
        "outcomes": [
            {
                "id": o.commit["id"],
                "status": o.status,
                "reason": o.reason,
                "files": o.files,
                "notes": o.notes,
            }
            for o in outcomes
        ],
        "rejected": [r.id for r in rejected],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Packaging watchdog: apply accepted upstream changes for one PG major."
    )
    ap.add_argument("--report", type=Path, required=True)
    ap.add_argument("--major", type=int, required=True)
    ap.add_argument("--choices", help="choices JSON (default: $CHOICES)")
    ap.add_argument("--request-id", default="manual")
    ap.add_argument("--report-run-id", default="")
    ap.add_argument("--config", type=Path, default=HERE / "config.yaml")
    ap.add_argument("--skip-list", type=Path, default=HERE / "skip-list.yaml")
    ap.add_argument("--repo-root", type=Path, default=HERE.parent.parent)
    ap.add_argument("--out", type=Path, default=Path("packaging-watchdog-apply"))
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    args = ap.parse_args(argv)

    args.out.mkdir(parents=True, exist_ok=True)
    try:
        if not args.report.is_file():
            raise InputError(f"no report at {args.report}")
        report = json.loads(args.report.read_text())
        if report.get("schema_version") != pw.SCHEMA_VERSION:
            raise InputError(
                f"report schema_version {report.get('schema_version')} "
                f"is not {pw.SCHEMA_VERSION}"
            )
        cfg = yaml.safe_load(args.config.read_text())
        pw.validate_config(cfg)
        choices = args.choices if args.choices is not None else os.environ.get("CHOICES", "")
        res = apply(
            report,
            cfg,
            args.major,
            choices,
            args.repo_root.resolve(),
            args.skip_list,
            args.request_id,
            args.report_run_id,
            args.repo,
        )
    except (InputError, pw.ConfigError) as e:
        print(f"packaging watchdog apply: {e}", file=sys.stderr)
        (args.out / "error.txt").write_text(f"{e}\n")
        return 2

    (args.out / "pr-title.txt").write_text(res["title"] + "\n")
    (args.out / "pr-body.md").write_text(res["body"])
    (args.out / "commit-message.txt").write_text(res["commit_message"])
    (args.out / "result.json").write_text(
        json.dumps({k: v for k, v in res.items() if k not in ("body", "commit_message")}, indent=1)
    )
    print(res["body"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
