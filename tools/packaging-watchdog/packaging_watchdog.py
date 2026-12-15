#!/usr/bin/env python3
"""Packaging watchdog.

Lists upstream packaging commits (salsa debian/ trees, pgdg-rpms spec trees)
and checks, file by file, whether each change is already present in our
packaging tree.

Runs are incremental. Given the previous run's report (``--previous``), each
track continues after the upstream commit that report checked up to, and the
changes it still had open (pending or partial) are carried forward and
re-checked against our current files. A change that is now applied, or is on
the skip list, is left out. Without a previous report, for a new track, or
with ``--since``, a track is scanned from the ``since`` date. Produces:

  * report.json        machine-readable results
  * index.html         self-contained dashboard (report embedded)
  * summary.md         markdown summary (shown on the GitHub Actions run page)

The "applied?" check is a heuristic: every meaningful line an upstream commit
adds must exist in our corresponding file, and every line it removes must be
gone. Lines are compared after normalising whitespace and dropping our
``percona-`` prefix. Changelog entries and version bumps are ignored, because
we template those. Changes listed in skip-list.yaml are shown as skipped.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yaml

HERE = Path(__file__).resolve().parent

APPLIED_THRESHOLD = 0.9
PENDING_THRESHOLD = 0.1

TRIVIAL = {
    "fi", "done", "esac", "else", "then", "do", "endif", "%endif", "%else",
    "{", "}", "(", ")", ";;", "#", "\\", "*", "%{nil}", "exit 0",
}

VERSION_LINE = re.compile(
    r"^(Version|Release)\s*:"
    r"|^%(global|define)\s+\S*(version|release|minor|packageversion)\S*\s",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# Diff parsing
# --------------------------------------------------------------------------- #


@dataclass
class DiffLine:
    kind: str  # "+" or "-"
    text: str
    old_no: int | None
    new_no: int | None


@dataclass
class FileDiff:
    old_path: str | None
    new_path: str | None
    lines: list[DiffLine] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""

    @property
    def change(self) -> str:
        if self.old_path is None:
            return "added"
        if self.new_path is None:
            return "deleted"
        return "modified"


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def parse_unified_diff(text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    old_no = new_no = 0
    in_hunk = False
    for raw in text.splitlines():
        if raw.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)$", raw)
            cur = FileDiff(m.group(1) if m else None, m.group(2) if m else None)
            files.append(cur)
            in_hunk = False
            continue
        if cur is None:
            continue
        if raw.startswith("new file mode"):
            cur.old_path = None
            continue
        if raw.startswith("deleted file mode"):
            cur.new_path = None
            continue
        if raw.startswith("--- ") and not in_hunk:
            continue
        if raw.startswith("+++ ") and not in_hunk:
            continue
        if raw.startswith("Binary files"):
            continue
        m = _HUNK.match(raw)
        if m:
            old_no, new_no = int(m.group(1)), int(m.group(2))
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if raw.startswith("+"):
            cur.lines.append(DiffLine("+", raw[1:], None, new_no))
            new_no += 1
        elif raw.startswith("-"):
            cur.lines.append(DiffLine("-", raw[1:], old_no, None))
            old_no += 1
        elif raw.startswith("\\"):
            continue
        else:
            old_no += 1
            new_no += 1
    return files


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #


def norm(line: str) -> str:
    line = line.replace("percona-", "")
    return re.sub(r"\s+", " ", line).strip()


def meaningful(line: str) -> bool:
    n = norm(line)
    return len(n) >= 4 and n not in TRIVIAL


def map_filename(rel: str, rules: list[list[str]], ours_dir: Path) -> tuple[str, bool]:
    """Return (our relative path, exists). First rule whose result exists wins."""
    first: str | None = None
    for pattern, repl in rules:
        if not re.search(pattern, rel.split("/")[-1]):
            continue
        head, _, base = rel.rpartition("/")
        new_base = re.sub(pattern, repl, base, count=1)
        cand = f"{head}/{new_base}" if head else new_base
        if first is None:
            first = cand
        if (ours_dir / cand).is_file():
            return cand, True
    return (first or rel), False


def check_file(
    fd: FileDiff,
    rel: str,
    ours_rel: str,
    ours_text: str | None,
    changelog_bounds: tuple[int | None, int | None],
) -> dict:
    """Compare one upstream file diff against our copy."""
    old_cl, new_cl = changelog_bounds
    ours_lines = (
        {norm(l) for l in ours_text.splitlines()} if ours_text is not None else set()
    )
    added, removed = [], []
    ignored = 0
    for dl in fd.lines:
        if not meaningful(dl.text):
            continue
        in_changelog = (
            dl.kind == "+" and new_cl is not None and dl.new_no is not None and dl.new_no > new_cl
        ) or (
            dl.kind == "-" and old_cl is not None and dl.old_no is not None and dl.old_no > old_cl
        )
        if in_changelog or VERSION_LINE.search(dl.text.strip()):
            ignored += 1
            continue
        n = norm(dl.text)
        if dl.kind == "+":
            added.append({"text": dl.text, "ok": n in ours_lines})
        else:
            # A removed line counts as handled once it's gone from our file.
            removed.append({"text": dl.text, "ok": n not in ours_lines})

    res = {
        "upstream_file": rel,
        "ours_file": ours_rel,
        "ours_exists": ours_text is not None,
        "change": fd.change,
        "added": added,
        "removed": removed,
        "ignored_lines": ignored,
    }

    if fd.change == "deleted":
        res["status"] = "pending" if ours_text is not None else "applied"
        res["note"] = (
            "Upstream deleted this file; we still ship it"
            if ours_text is not None
            else "Upstream deleted this file; we don't ship it"
        )
        res["total"], res["ok"] = 1, (0 if ours_text is not None else 1)
        return res
    if ours_text is None:
        if fd.change == "added":
            res["status"] = "pending"
            res["note"] = "New upstream file; not in our tree"
            res["total"], res["ok"] = 1, 0
        else:
            res["status"] = "n/a"
            res["note"] = "We don't ship this file"
            res["total"], res["ok"] = 0, 0
        return res

    total = len(added) + len(removed)
    ok = sum(1 for x in added if x["ok"]) + sum(1 for x in removed if x["ok"])
    res["total"], res["ok"] = total, ok
    if total == 0:
        res["status"] = "noise"
        res["note"] = "Only changelog / version lines"
    else:
        res["status"] = _status(ok / total)
    return res


def _status(score: float) -> str:
    if score >= APPLIED_THRESHOLD:
        return "applied"
    if score <= PENDING_THRESHOLD:
        return "pending"
    return "partial"


def aggregate(files: list[dict]) -> tuple[str, float | None]:
    relevant = [f for f in files if f["status"] not in ("noise", "n/a", "ignored")]
    if not relevant:
        if any(f["status"] == "n/a" for f in files):
            return "n/a", None
        return "noise", None
    total = sum(f["total"] for f in relevant)
    ok = sum(f["ok"] for f in relevant)
    score = ok / total if total else 1.0
    if any(f["status"] == "pending" for f in relevant) and score >= APPLIED_THRESHOLD:
        return "partial", score
    return _status(score), score


# --------------------------------------------------------------------------- #
# Git access
# --------------------------------------------------------------------------- #


def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        errors="replace",
    )
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip()}")
    return p.stdout if p.returncode == 0 else ""


def ensure_mirror(url: str, cache: Path) -> Path:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", url)
    path = cache / name
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--bare", "--filter=blob:none", "--quiet", url, str(path)],
            check=True,
        )
    else:
        git(path, "fetch", "--quiet", "--prune", "origin", "+refs/heads/*:refs/heads/*")
    return path


SEP_F, SEP_R = "\x1f", "\x1e"


def list_commits(
    repo: Path, ref: str, path: str, since: str | None = None, after: str | None = None
) -> list[dict]:
    """Commits touching path: after a given commit (incremental) or since a date."""
    rev = f"{after}..{ref}" if after else ref
    opts = [] if after else [f"--since={since}"]
    out = git(
        repo, "log", "--no-merges", *opts,
        f"--format=%H{SEP_F}%an{SEP_F}%aI{SEP_F}%s{SEP_F}%b{SEP_R}",
        rev, "--", path,
    )
    commits = []
    for rec in out.split(SEP_R):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, author, date, subject, body = (rec.split(SEP_F) + [""] * 5)[:5]
        commits.append(
            {"sha": sha, "author": author, "date": date, "title": subject, "body": body.strip()}
        )
    return commits


def is_ancestor(repo: Path, sha: str, ref: str) -> bool:
    """True if sha is a commit that is still part of ref's history."""
    if not git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False):
        return False
    p = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, ref], capture_output=True
    )
    return p.returncode == 0


def changelog_line(repo: Path, rev: str, path: str) -> int | None:
    if not path.endswith(".spec"):
        return None
    text = git(repo, "show", f"{rev}:{path}", check=False)
    for i, line in enumerate(text.splitlines(), 1):
        if line.strip().lower().startswith("%changelog"):
            return i
    return None


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


@dataclass
class Track:
    component: str
    major: int
    id: str
    source: str
    ref: str
    upstream_path: str
    ours: str
    rename: list[list[str]]
    macros: dict[str, str] = field(default_factory=dict)
    # Applied to lines the apply step copies from upstream (apply_changes.py).
    rewrite: list[list[str]] = field(default_factory=list)

    def expand(self, text: str) -> str:
        for name, value in self.macros.items():
            text = text.replace(f"%!{{{name}}}", value)
        return text

    @property
    def key(self) -> str:
        return f"{self.component}/{self.major}/{self.id}"


def expand_tracks(cfg: dict) -> list[Track]:
    tracks = []
    for comp in cfg["components"]:
        for major in comp["majors"]:
            for t in comp["tracks"]:
                def fmt(s: str, major: int = major) -> str:
                    return s.replace("{major}", str(major)).replace("{prev_major}", str(major - 1))

                tracks.append(
                    Track(
                        component=comp["name"],
                        major=major,
                        id=t["id"],
                        source=t["source"],
                        ref=fmt(t["ref"]),
                        upstream_path=fmt(t["upstream_path"]).rstrip("/"),
                        ours=fmt(t["ours"]).rstrip("/"),
                        rename=[[fmt(p), r] for p, r in t.get("rename", [])],
                        macros={k: fmt(str(v)) for k, v in comp.get("macros", {}).items()},
                        rewrite=[[fmt(p), fmt(r)] for p, r in t.get("rewrite", [])],
                    )
                )
    return tracks


def is_ignored(rel: str, patterns: list[str]) -> bool:
    base = rel.split("/")[-1]
    return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(base, p) for p in patterns)


def split_diff(text: str) -> dict[str, str]:
    """Split a multi-file diff into {upstream path: that file's diff text}."""
    out: dict[str, str] = {}
    for part in re.split(r"(?m)^(?=diff --git )", text):
        m = re.match(r"diff --git a/(\S+) b/(\S+)", part)
        if m:
            out[m.group(2)] = part
    return out


def analyse_commit(
    diff_text: str,
    track: Track,
    repo_root: Path,
    ignore: list[str],
    bounds: Callable[[str], tuple[int | None, int | None]] = lambda p: (None, None),
) -> list[dict]:
    """Analyse one upstream commit's diff (restricted to the track path)."""
    ours_dir = repo_root / track.ours
    results = []
    prefix = track.upstream_path + "/"
    chunks = split_diff(diff_text)
    for fd in parse_unified_diff(diff_text):
        if not fd.path.startswith(prefix):
            continue
        rel = fd.path[len(prefix):]
        if is_ignored(rel, ignore):
            results.append(
                {"upstream_file": rel, "ours_file": None, "status": "ignored",
                 "change": fd.change, "added": [], "removed": [], "total": 0, "ok": 0,
                 "note": "Ignored by config"}
            )
            continue
        ours_rel, exists = map_filename(rel, track.rename, ours_dir)
        ours_text = (
            track.expand((ours_dir / ours_rel).read_text(errors="replace")) if exists else None
        )
        res = check_file(fd, rel, ours_rel, ours_text, bounds(fd.path))
        res["ours_path"] = f"{track.ours}/{ours_rel}"
        res["upstream_path"] = fd.path
        res["upstream_diff"] = chunks.get(fd.path, "")
        results.append(res)
    return results


def load_skip_list(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def find_skip(skip_list: dict, sha: str, track_key: str) -> dict | None:
    """Return the skip-list entry for this commit on this track, if any.

    A key is either a change ID (``<sha>@<track>``, written by the apply
    workflow; it skips the commit on that one track) or a commit SHA (full or
    >= 8 chars; it skips the commit on every track, or on the entry's
    ``track:`` if given).
    """
    for k, v in skip_list.items():
        if not isinstance(v, dict):
            v = {}
        sha_part, _, key_track = str(k).partition("@")
        if len(sha_part) < 8 or not sha.startswith(sha_part):
            continue
        if key_track:
            if key_track == track_key:
                return v
        elif v.get("track") in (None, track_key):
            return v
    return None


class ConfigError(Exception):
    """config.yaml is not usable; the message says what to fix."""


def validate_config(cfg: dict) -> None:
    """Fail early, in plain words, on mistakes a KeyError would hide."""
    if not isinstance(cfg, dict):
        raise ConfigError("config.yaml is empty or not a mapping")
    for key in ("since", "sources", "components"):
        if key not in cfg:
            raise ConfigError(f"config.yaml has no '{key}:'")
    sources = cfg["sources"] or {}
    for name, src in sources.items():
        for field_name in ("url", "commit_url"):
            if not isinstance(src, dict) or not src.get(field_name):
                raise ConfigError(f"source '{name}' has no '{field_name}:'")
    for comp in cfg["components"] or []:
        name = comp.get("name", "?")
        if not comp.get("majors"):
            raise ConfigError(f"component '{name}' has no 'majors:'")
        for t in comp.get("tracks") or []:
            tid = t.get("id", "?")
            for field_name in ("id", "source", "ref", "upstream_path", "ours"):
                if not t.get(field_name):
                    raise ConfigError(f"track '{name}/{tid}' has no '{field_name}:'")
            for rule in t.get("rename") or []:
                _check_rule(f"track '{name}/{tid}' rename", rule)
            for rule in t.get("rewrite") or []:
                _check_rule(f"track '{name}/{tid}' rewrite", rule)
            if t["source"] not in sources:
                known = ", ".join(sorted(sources)) or "none"
                raise ConfigError(
                    f"track '{name}/{tid}' uses source '{t['source']}', which is not "
                    f"under 'sources:' in config.yaml (known: {known})"
                )


def _check_rule(where: str, rule: object) -> None:
    if not (isinstance(rule, list) and len(rule) == 2 and all(isinstance(x, str) for x in rule)):
        raise ConfigError(f"{where}: each rule must be [pattern, replacement], got {rule!r}")
    try:
        re.compile(rule[0].replace("{major}", "1").replace("{prev_major}", "0"))
    except re.error as e:
        raise ConfigError(f"{where}: bad pattern {rule[0]!r}: {e}") from None


def recheck_file(f: dict, track: Track, repo_root: Path) -> dict:
    """Re-check a carried-forward file result against our current file.

    Uses the added/removed lines stored in the previous report, so upstream is
    not read again. Ignored, noise and n/a results are returned unchanged.
    """
    if f.get("status") in ("ignored", "noise", "n/a") or not f.get("ours_path"):
        return f
    path = repo_root / f["ours_path"]
    ours_text = track.expand(path.read_text(errors="replace")) if path.is_file() else None
    res = {**f, "ours_exists": ours_text is not None}
    if f.get("change") == "deleted":
        res["status"] = "pending" if ours_text is not None else "applied"
        res["total"], res["ok"] = 1, (0 if ours_text is not None else 1)
        return res
    if ours_text is None:
        res["status"] = "pending" if f.get("change") == "added" else "n/a"
        res["total"], res["ok"] = (1, 0) if f.get("change") == "added" else (0, 0)
        return res
    ours_lines = {norm(l) for l in ours_text.splitlines()}
    res["added"] = [{**x, "ok": norm(x["text"]) in ours_lines} for x in f.get("added", [])]
    res["removed"] = [{**x, "ok": norm(x["text"]) not in ours_lines} for x in f.get("removed", [])]
    total = len(res["added"]) + len(res["removed"])
    ok = sum(1 for x in res["added"] if x["ok"]) + sum(1 for x in res["removed"] if x["ok"])
    res["total"], res["ok"] = total, ok
    res["status"] = "noise" if total == 0 else _status(ok / total)
    return res


def carry_forward(prev: dict, track: Track, repo_root: Path, skip_list: dict) -> dict | None:
    """Re-check an open change from the previous report; None if it is resolved."""
    if find_skip(skip_list, prev["sha"], track.key):
        return None
    files = [recheck_file(f, track, repo_root) for f in prev.get("files", [])]
    auto, score = aggregate(files)
    if auto not in ACTION:
        return None
    return {
        **prev,
        "auto_status": auto,
        "status": auto,
        "score": None if score is None else round(score, 3),
        "skip": None,
        "files": files,
        "new": False,
        "carried": True,
    }


def usable_previous(previous: dict | None) -> dict | None:
    if not previous:
        return None
    if previous.get("schema_version") != SCHEMA_VERSION:
        print(
            f"previous report has schema_version {previous.get('schema_version')}, "
            f"expected {SCHEMA_VERSION}; scanning every track from 'since'",
            file=sys.stderr,
        )
        return None
    return previous


def run(
    cfg: dict,
    repo_root: Path,
    cache: Path,
    skip_list: dict,
    previous: dict | None = None,
    run_id: str | None = None,
    rescan: bool = False,
) -> dict:
    """Check every track and build the report.

    previous: the last successful run's report, for incremental checking.
    rescan:   scan every track from 'since' (a manual --since), but still keep
              first_seen and the open changes the previous report had.
    """
    validate_config(cfg)
    previous = usable_previous(previous)
    since = str(cfg["since"])
    ignore = cfg.get("ignore_files", [])
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    this_run = {"run_id": run_id, "date": now}
    # The date a continuing track covers changes from: the previous run's date.
    prev_date = str((previous or {}).get("generated_at") or "")[:10] or None
    prev_tracks = {t["key"]: t for t in (previous or {}).get("tracks", [])}
    prev_commits = (previous or {}).get("commits", [])
    prev_by_id = {c["id"]: c for c in prev_commits}
    mirrors: dict[str, Path] = {}
    tracks_out, commits_out = [], []

    for track in expand_tracks(cfg):
        src = cfg["sources"][track.source]
        tinfo: dict = {
            "key": track.key, "component": track.component, "major": track.major,
            "id": track.id, "source": track.source, "ref": track.ref,
            "upstream_path": track.upstream_path, "ours": track.ours,
            "last_checked": None, "checked_from": None,
        }
        tracks_out.append(tinfo)
        found: list[dict] = []
        try:
            if not (repo_root / track.ours).is_dir():
                raise RuntimeError(f"our tree {track.ours} does not exist")
            if track.source not in mirrors:
                mirrors[track.source] = ensure_mirror(src["url"], cache)
            repo = mirrors[track.source]
            if not git(repo, "rev-parse", "--verify", "--quiet", track.ref, check=False):
                raise RuntimeError(f"upstream ref '{track.ref}' not found")

            # Where to start: after the last checked commit, or from a date.
            pt = prev_tracks.get(track.key)
            last = None if rescan or not pt or pt.get("error") else pt.get("last_checked")
            if last and is_ancestor(repo, last, track.ref):
                tinfo["mode"] = "incremental"
                tinfo["checked_from"] = last
                tinfo["since"] = prev_date
                commits = list_commits(repo, track.ref, track.upstream_path, after=last)
            elif last:
                start = str((previous or {}).get("generated_at") or since)
                tinfo["mode"] = "fallback"
                tinfo["since"] = start[:10]
                tinfo["warning"] = (
                    f"last checked commit {last[:12]} is no longer in upstream history; "
                    f"scanned from the previous run's date {start}"
                )
                print(f"warning: {track.key}: {tinfo['warning']}", file=sys.stderr)
                commits = list_commits(repo, track.ref, track.upstream_path, since=start)
            else:
                tinfo["mode"] = "full"
                tinfo["since"] = since
                commits = list_commits(repo, track.ref, track.upstream_path, since=since)

            for c in commits:
                diff = git(repo, "show", "--format=", "--no-color", "-U3", "--no-renames",
                           c["sha"], "--", track.upstream_path)

                def bounds(p: str, sha: str = c["sha"]) -> tuple[int | None, int | None]:
                    return changelog_line(repo, f"{sha}^", p), changelog_line(repo, sha, p)

                files = analyse_commit(diff, track, repo_root, ignore, bounds)
                found.append(build_commit(c, track, src, files, skip_list))
            tinfo["last_checked"] = git(repo, "rev-parse", track.ref).strip()
        except Exception as e:  # network, missing tree, ...: report it, keep going
            tinfo["error"] = str(e)

        # New in this run, unless the previous report already had it (a re-scan).
        for c in found:
            seen = prev_by_id.get(c["id"])
            c["first_seen"] = seen.get("first_seen", this_run) if seen else this_run
            c["new"] = seen is None
            c["carried"] = False
        found_ids = {c["id"] for c in found}

        # Open changes from the previous report are never dropped unless resolved.
        carried = 0
        for prev in prev_commits:
            if prev.get("track") != track.key or prev["id"] in found_ids:
                continue
            if prev.get("status") not in ACTION:
                continue
            kept = carry_forward(prev, track, repo_root, skip_list)
            if kept:
                found.append(kept)
                carried += 1

        tinfo["commits"] = len(found)
        tinfo["new"] = sum(1 for c in found if c["new"])
        tinfo["carried"] = carried
        commits_out.extend(found)

    # The report covers upstream changes since the earliest date any track used:
    # the previous run's date on a normal weekly run, the config or manual date
    # on a full scan.
    dates = [t["since"] for t in tracks_out if t.get("since")]
    covers = min(dates) if dates else (since if rescan or not prev_date else prev_date)
    commits_out.sort(key=lambda c: c["date"], reverse=True)
    return make_report(cfg, tracks_out, commits_out, now, run_id, previous, covers)


def build_commit(c: dict, track: Track, src: dict, files: list[dict], skip_list: dict) -> dict:
    auto, score = aggregate(files)
    skip = find_skip(skip_list, c["sha"], track.key)
    status = "skipped" if skip else auto
    return {
        **c,
        "id": f"{c['sha']}@{track.key}",
        "short": c["sha"][:10],
        "track": track.key,
        "component": track.component,
        "major": track.major,
        "kind": track.id,
        "source": track.source,
        "url": src["commit_url"].format(sha=c["sha"]),
        "auto_status": auto,
        "status": status,
        "score": None if score is None else round(score, 3),
        "skip": skip,
        "files": files,
    }


SCHEMA_VERSION = 1


def make_report(
    cfg: dict,
    tracks: list[dict],
    commits: list[dict],
    generated_at: str | None = None,
    run_id: str | None = None,
    previous: dict | None = None,
    since: str | None = None,
) -> dict:
    counts: dict[str, int] = {}
    for c in commits:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    counts["new"] = sum(1 for c in commits if c.get("new"))
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at
        or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "run_id": run_id,
        "previous_run_id": (previous or {}).get("run_id"),
        "since": since or str(cfg["since"]),
        "ours_url": cfg.get("ours_url", ""),
        "tracks": tracks,
        "counts": counts,
        "commits": commits,
    }


# --------------------------------------------------------------------------- #
# Outputs
# --------------------------------------------------------------------------- #

ACTION = ("pending", "partial")


def summary_markdown(report: dict, dashboard_url: str | None = None) -> str:
    c = report["counts"]
    out = [
        "## Packaging watchdog",
        "",
        f"Covers upstream changes since **{report['since']}**"
        + (f" (continues from run {report['previous_run_id']})"
           if any(t.get("mode") == "incremental" for t in report["tracks"]) else "")
        + f" · generated {report['generated_at']}",
        "",
        f"**{c.get('pending', 0)} pending** · {c.get('partial', 0)} partial · "
        f"{c.get('new', 0)} new in this run · {c.get('applied', 0)} applied · "
        f"{c.get('skipped', 0)} skipped · "
        f"{c.get('noise', 0) + c.get('n/a', 0)} no action needed",
        "",
    ]
    if dashboard_url:
        out += [f"Dashboard: {dashboard_url}", ""]
    errs = [t for t in report["tracks"] if t.get("error")]
    if errs:
        out += ["**Track errors:**", ""]
        out += [f"- `{t['key']}`: {t['error']}" for t in errs]
        out.append("")
    warns = [t for t in report["tracks"] if t.get("warning")]
    if warns:
        out += ["**Warnings:**", ""]
        out += [f"- `{t['key']}`: {t['warning']}" for t in warns]
        out.append("")
    todo = [x for x in report["commits"] if x["status"] in ACTION]
    if todo:
        out += [
            "| Track | Date | Commit | Status | New | Files needing a look |",
            "|---|---|---|---|---|---|",
        ]
        for x in todo:
            files = ", ".join(
                f"`{f['upstream_file']}`" for f in x["files"] if f["status"] in ACTION
            )
            title = x["title"].replace("|", "\\|")[:90]
            out.append(
                f"| {x['track']} | {x['date'][:10]} | [{x['short']}]({x['url']}) {title} "
                f"| {x['status']} | {'yes' if x.get('new') else ''} | {files} |"
            )
    else:
        out.append("Nothing to apply. Our packaging is in sync with upstream. 🎉")
    return "\n".join(out) + "\n"


def write_dashboard(report: dict, template: Path, dest: Path) -> None:
    payload = json.dumps(report, ensure_ascii=False).replace("</", "<\\/")
    html = template.read_text().replace("/*__REPORT__*/null", payload)
    dest.write_text(html)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", type=Path, default=HERE / "config.yaml")
    ap.add_argument("--skip-list", type=Path, default=HERE / "skip-list.yaml")
    ap.add_argument("--repo-root", type=Path, default=HERE.parent.parent)
    ap.add_argument("--cache", type=Path, default=Path(".cache/packaging-watchdog"))
    ap.add_argument("--out", type=Path, default=Path("packaging-watchdog-out"))
    ap.add_argument(
        "--since",
        help="full re-scan of every track from this date (YYYY-MM-DD) instead of "
        "continuing from the previous report",
    )
    ap.add_argument("--previous", type=Path, help="previous run's report.json")
    ap.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID"),
                    help="id of this run (default: $GITHUB_RUN_ID)")
    ap.add_argument("--dashboard-url")
    args = ap.parse_args(argv)

    cfg = yaml.safe_load(args.config.read_text())
    if args.since:
        cfg["since"] = args.since
    previous = None
    if args.previous and args.previous.is_file():
        previous = json.loads(args.previous.read_text())
    elif args.previous:
        print(f"no previous report at {args.previous}; scanning from 'since'", file=sys.stderr)
    try:
        report = run(
            cfg, args.repo_root.resolve(), args.cache, load_skip_list(args.skip_list),
            previous=previous, run_id=args.run_id, rescan=bool(args.since),
        )
    except ConfigError as e:
        print(f"config.yaml: {e}", file=sys.stderr)
        return 2

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False))
    md = summary_markdown(report, args.dashboard_url)
    (args.out / "summary.md").write_text(md)
    write_dashboard(report, HERE / "dashboard.html", args.out / "index.html")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(md)

    print(md)
    return 1 if all(t.get("error") for t in report["tracks"]) else 0


if __name__ == "__main__":
    sys.exit(main())
