# Packaging watchdog

Our PostgreSQL debs and rpms are derived from the PGDG packaging:

| Ours (`root/ppg/staging/<major>/percona-postgresql/`) | Upstream |
|---|---|
| `debian/` | `salsa.debian.org/postgresql/postgresql`, branch `<major>`, `debian/` |
| `rpm/` | `github.com/pgdg-packaging/pgdg-rpms`, branch `master`, `rpm/redhat/main/non-common/postgresql-<major>/main/` |

Instead of diffing those trees by hand before every quarterly minor release,
`packaging-watchdog.yml` runs every Monday (and on demand from the Actions
tab) and:

1. lists the upstream commits that touch each upstream path and are newer than
   the last commit the previous run checked (see "Incremental runs");
2. maps every changed upstream file to our file (`rename` rules: `postgresql-18.spec`
   → `percona-postgresql.spec`, `postgresql-18.postinst` → `percona-postgresql-18.postinst`,
   versionless rpm sources for 15–17, …);
3. checks each added line is in our file and each removed line is gone, after
   expanding `%!{PG_MAJOR_VERSION}` and ignoring the `percona-` prefix,
   whitespace, `debian/changelog`, spec `%changelog` entries and version bumps;
4. labels the commit **applied** (≥90 % of lines match), **partial**, **pending**
   (≤10 %), or **no action** (changelog/version only, or a file we don't ship);
5. carries forward the changes the previous run still had open, re-checks
   them against our current files, and leaves out those now applied or on the
   skip list;
6. writes `report.json`, `summary.md` and a self-contained dashboard `index.html`.
   The summary also appears on the workflow run page.

## Incremental runs

Each run downloads the previous successful run's `report.json` and, per track
(component, PG major, deb/rpm):

- continues after the upstream commit that report checked up to
  (`last_checked`), so every upstream commit is read once;
- carries forward every change that was still **pending** or **partial**,
  however many runs nobody acted on it, and re-checks it against our files.
  It keeps its `first_seen` date and is not marked new;
- leaves out a carried change once it is applied (merged) or on the skip list.

A track is scanned from `since` in `config.yaml` instead when there is no
previous report (first run, or the previous artifact expired after 90 days),
when the track is new or failed last time, or when a run is started by hand
with a `since` date (a full re-scan; changes already known keep their
`first_seen`). If upstream rewrote its history so the last checked commit is
gone, the track is scanned from the previous run's date and a warning is
shown.

The report records all of this: `run_id`, `previous_run_id`, per track
`last_checked`, `checked_from`, `mode` (`incremental`, `full` or `fallback`)
and `since`, and per change `first_seen` and `new` (report `schema_version`
1).

`since` in the report says which upstream changes it covers: on a normal
weekly run it is the previous run's date (last Monday), on a full scan the
date from `config.yaml` or the one given by hand. `since` in `config.yaml`
itself never changes on its own; it is only the starting point for full
scans.

## Weekly routine

Open obs-sync's Packaging-Watchdog tab and go through the **pending** and
**partial** changes of a PG version:

- Accept it: the change goes into that version's draft PR.
- Reject it (with a reason): it goes into `skip-list.yaml` in that PR.
- "Create draft PR" starts `packaging-watchdog-apply.yml` (see "Apply
  workflow"). A build team member reviews the PR and merges it; the next run
  then leaves those changes out.

By hand, without obs-sync: port the change in a PR, or add it to
`skip-list.yaml` with a note saying why.

Only move `since` forward once every change before that date has been
decided: if a run ever has to fall back to a full scan, open changes older
than `since` are not found again.

## Apply workflow

`packaging-watchdog-apply.yml` turns one PG version's choices into one draft
PR. obs-sync starts it (`workflow_dispatch`) with:

| Input | Meaning |
|---|---|
| `major` | PG major, e.g. `18` |
| `report_run_id` | the watchdog run whose `report.json` the choices were made on |
| `choices` | `{"accepted": ["<change id>"], "rejected": [{"id": "<change id>", "reason": "...", "by": "..."}]}` |
| `request_id` | obs-sync's id for this request; shown in the run name and the PR |

It refuses to run while an open PR for that PG version exists (branch
`packaging-watchdog/pg<major>-*`), and refuses unknown change IDs, changes of
another PG version, and changes that are no longer pending or partial.
Otherwise `apply_changes.py`:

- applies every accepted change, adding only the lines still missing from our
  file and dropping lines upstream removed. Each upstream hunk is placed by
  its context, compared like the check above (macros expanded, `percona-`
  ignored), with up to 2 lines of fuzz at each end. A hunk is applied only
  when it fits in exactly one place; if any hunk of a change doesn't fit,
  nothing of that change is applied and the PR lists it under **Needs manual
  port** with the upstream diff. New upstream files are created; files
  upstream deleted are always left for a manual port;
- copies upstream lines through the track's `rewrite` rules in
  `config.yaml` (deb: `postgresql-client-18` in a Depends list becomes
  `percona-postgresql-client-%!{PG_MAJOR_VERSION}`, `PostgreSQL 18` becomes
  `PostgreSQL %!{PG_MAJOR_VERSION}`). A rewritten line must still mean the
  same as the upstream line once macros are expanded and `percona-` is
  ignored; if it doesn't, the upstream line is used and the PR says so;
- adds every rejected change to `skip-list.yaml`, keyed by its change ID.

The workflow commits that on a new branch, signed off by
`github-actions[bot]` (an empty commit if nothing could be applied), and
opens the draft PR `Packaging watchdog: PG <major> (<n> accepted, <m>
rejected)`.

It needs "Allow GitHub Actions to create and approve pull requests"
(Settings → Actions → General → Workflow permissions).

To try it by hand: Actions → Packaging watchdog apply → Run workflow, with
the run id of a watchdog run and change IDs copied from its `report.json`.
Locally:

```sh
python tools/packaging-watchdog/apply_changes.py --report report.json --major 18 \
  --choices '{"accepted": ["<change id>"]}' --out /tmp/apply
git diff   # then look at /tmp/apply/pr-body.md
```

## Setup

1. The tool lives in `tools/packaging-watchdog/` and `.github/workflows/packaging-watchdog.yml`.
2. The workflow runs every week (Mondays). To run it on demand, use
   Actions → Packaging watchdog → Run workflow.
3. The dashboard is shown in obs-sync's Packaging-Watchdog tab, which reads `report.json` from the latest run's `packaging-watchdog-report` artifact.

Local run (needs network to salsa.debian.org and github.com):

```sh
python tools/packaging-watchdog/packaging_watchdog.py --out /tmp/packaging-watchdog && open /tmp/packaging-watchdog/index.html
# continue from an earlier local run instead of scanning from `since`:
python tools/packaging-watchdog/packaging_watchdog.py --previous /tmp/packaging-watchdog/report.json --out /tmp/packaging-watchdog-2
python -m pytest tools/packaging-watchdog -q
```

## Adding more components

Add an entry under `components:` in `config.yaml`. Sketch for pgaudit (check the
exact salsa repo, branch and pgdg-rpms directory names before using it):

```yaml
  - name: percona-pgaudit
    majors: [17, 18]
    tracks:
      - id: deb
        source: salsa-pgaudit           # add under sources: with its git URL
        ref: master
        upstream_path: debian
        ours: root/ppg/staging/{major}/percona-pgaudit/debian
        rename: [["^postgresql-", "percona-postgresql-"], ["^(.*)$", "\\1"]]
      - id: rpm
        source: pgdg-rpms
        ref: HEAD
        upstream_path: rpm/redhat/main/non-common/pgaudit/main
        ours: root/ppg/staging/{major}/percona-pgaudit/rpm
        rename: [["^pgaudit\\.spec$", "percona-pgaudit.spec"], ["^(.*)$", "\\1"]]
```

## Limits

The check is line-based. A change that we applied with different wording shows
as partial/pending, and a generic line (`fi`, `%endif`) is never counted. Use
`skip-list.yaml` to record those calls; they stick across runs.
