"""Tests for apply_changes. Run: python -m pytest tools/packaging-watchdog -q"""

import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent))
import apply_changes as ac  # noqa: E402
import packaging_watchdog as pw  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
CFG = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text())

TESTS_CONTROL = """Tests: installcheck
Depends:
 build-essential,
 tzdata-legacy | tzdata (<< 2023c-8),
 @,
Restrictions: allow-stderr
"""

CONTROL_OURS = """Build-Depends:
 liblz4-dev,
 libnuma-dev [linux-any],
 libpam0g-dev | libpam-dev,
 libperl-dev <!noperl>,
 libreadline-dev,
 libselinux1-dev [linux-any],
 libssl-dev,
 perl (>= 5.8),
 pkgconf,
 postgresql-common-dev,
 python3-dev <!nopython>,
 systemtap-sdt-dev [linux-any],
 tcl-dev <!notcl>,
 tzdata <!nocheck>,
 tzdata-legacy <!nocheck> | tzdata (<< 2023c-8) <!nocheck>,
 uuid-dev,

Package: percona-postgresql-doc-%!{PG_MAJOR_VERSION}
Description: documentation for the PostgreSQL database management system
 PostgreSQL is an object-relational SQL database management system.

Package: percona-postgresql-plperl-%!{PG_MAJOR_VERSION}
Architecture: any
Depends:
 perl,
 percona-postgresql-%!{PG_MAJOR_VERSION} (= ${binary:Version}),
Description: PL/Perl procedural language for PostgreSQL %!{PG_MAJOR_VERSION}
 PostgreSQL is an object-relational SQL database management system.

Package: percona-postgresql-plpython3-%!{PG_MAJOR_VERSION}
Architecture: any
Depends:
 percona-postgresql-%!{PG_MAJOR_VERSION} (= ${binary:Version}),
Description: PL/Python 3 procedural language for PostgreSQL %!{PG_MAJOR_VERSION}
 PostgreSQL is an object-relational SQL database management system.

Package: percona-postgresql-pltcl-%!{PG_MAJOR_VERSION}
Architecture: any
Depends:
 percona-postgresql-%!{PG_MAJOR_VERSION} (= ${binary:Version}),
"""

SPEC_OURS = """%check
test_failure=0

# Our postgresql.conf.sample enables the logging collector, but the TAP tests
# (our own wording differs here)
"""


def _track(major=18, kind="deb"):
    return next(t for t in pw.expand_tracks(CFG) if t.major == major and t.id == kind)


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def _commit(root, track, fixture, sha, title, date="2026-11-10"):
    diff = (FIX / fixture).read_text() if fixture.endswith(".diff") else fixture
    files = pw.analyse_commit(diff, track, root, ["changelog"])
    c = {"sha": sha, "author": "a", "date": date, "title": title, "body": ""}
    return pw.build_commit(c, track, {"commit_url": "https://x/{sha}"}, files, {})


def _report(*commits):
    return {"schema_version": 1, "commits": list(commits)}


def _run(tmp_path, report, choices, major=18):
    skip = tmp_path / "skip-list.yaml"
    if not skip.exists():
        skip.write_text("# header comment\n")
    return ac.apply(
        report,
        CFG,
        major,
        json.dumps(choices),
        tmp_path,
        skip,
        "req-1",
        "4242",
        "me/obs-packaging",
        today="2026-12-15",
    )


def test_pending_change_is_applied(tmp_path):
    t = _track()
    _write(tmp_path, f"{t.ours}/tests/control", TESTS_CONTROL)
    c = _commit(tmp_path, t, "salsa-07c7162f.diff", "07c7162f9a38aaaa", "Test-depend on libicu-dev")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    assert res["outcomes"][0]["status"] == "applied"
    text = (tmp_path / t.ours / "tests/control").read_text()
    assert " build-essential,\n libicu-dev,\n tzdata-legacy" in text
    assert res["changed_files"] == [f"{t.ours}/tests/control"]
    # Re-checking our file now says applied.
    again = pw.analyse_commit((FIX / "salsa-07c7162f.diff").read_text(), t, tmp_path, ["changelog"])
    assert pw.aggregate(again)[0] == "applied"


def test_partial_change_adds_only_missing_lines(tmp_path):
    """cd08a414: Build-Depends half is ours already; only the 3 Build-Profiles lines are added."""
    t = _track()
    _write(tmp_path, f"{t.ours}/control", CONTROL_OURS)
    c = _commit(tmp_path, t, "salsa-cd08a414.diff", "cd08a414bbbbbbbb", "Add build profiles")
    assert c["status"] == "partial"
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    o = res["outcomes"][0]
    assert o["status"] == "applied", o
    assert o["files"] == [{"path": f"{t.ours}/control", "added": 3, "removed": 0}]
    text = (tmp_path / t.ours / "control").read_text()
    assert (
        "Package: percona-postgresql-plperl-%!{PG_MAJOR_VERSION}\nBuild-Profiles: <!noperl>\n"
        in text
    )
    assert (
        "Package: percona-postgresql-pltcl-%!{PG_MAJOR_VERSION}\nBuild-Profiles: <!notcl>\n" in text
    )
    assert text.count("libperl-dev") == 1


def test_context_not_in_our_file_goes_to_manual_port(tmp_path):
    """pgrpms 2b695df: our spec has no matching context, so nothing is applied."""
    t = _track(18, "rpm")
    spec = f"{t.ours}/percona-postgresql.spec"
    _write(tmp_path, spec, "Name: x\n%check\nmake check\n")
    c = _commit(tmp_path, t, "pgrpms-2b695df.diff", "2b695df62112cccc", "unset MAKELEVEL")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    o = res["outcomes"][0]
    assert o["status"] == "manual" and "context is not in our file" in o["reason"]
    assert (tmp_path / spec).read_text() == "Name: x\n%check\nmake check\n"
    assert "Needs manual port (1)" in res["body"] and "unset MAKELEVEL MAKEFLAGS" in res["body"]


def test_fuzz_tolerates_differing_outer_context(tmp_path):
    t = _track(18, "rpm")
    spec = f"{t.ours}/percona-postgresql.spec"
    _write(tmp_path, spec, SPEC_OURS)
    c = _commit(tmp_path, t, "pgrpms-2b695df.diff", "2b695df62112cccc", "unset MAKELEVEL")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    assert res["outcomes"][0]["status"] == "applied", res["outcomes"]
    text = (tmp_path / spec).read_text()
    assert "test_failure=0\n\n# When rpmbuild is started from make" in text
    assert "unset MAKELEVEL MAKEFLAGS MFLAGS\n\n# Our postgresql.conf.sample" in text


def test_ambiguous_place_goes_to_manual_port(tmp_path):
    t = _track()
    _write(tmp_path, f"{t.ours}/rules", "a\nb\nc\nX\na\nb\nc\n")
    diff = """diff --git a/debian/rules b/debian/rules
--- a/debian/rules
+++ b/debian/rules
@@ -1,3 +1,4 @@
 a
 b
+export FOO=1
 c
"""
    c = _commit(tmp_path, t, diff, "aaaaaaaa1111", "foo")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    assert res["outcomes"][0]["status"] == "manual"
    assert "fits in 2 places" in res["outcomes"][0]["reason"]


def test_one_bad_hunk_means_nothing_of_the_change_is_applied(tmp_path):
    t = _track()
    _write(tmp_path, f"{t.ours}/rules", "a\nb\nc\n")
    _write(tmp_path, f"{t.ours}/control", "Source: percona-postgresql-%!{PG_MAJOR_VERSION}\n")
    diff = """diff --git a/debian/rules b/debian/rules
--- a/debian/rules
+++ b/debian/rules
@@ -1,3 +1,4 @@
 a
 b
+export FOO=1
 c
diff --git a/debian/control b/debian/control
--- a/debian/control
+++ b/debian/control
@@ -5,3 +5,4 @@
 nothing
 like
+Build-Depends: libfoo-dev
 ours
"""
    c = _commit(tmp_path, t, diff, "bbbbbbbb2222", "two files")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    assert res["outcomes"][0]["status"] == "manual"
    assert (tmp_path / t.ours / "rules").read_text() == "a\nb\nc\n"
    assert res["changed_files"] == []


def test_removed_lines_are_dropped(tmp_path):
    t = _track()
    _write(tmp_path, f"{t.ours}/rules", "a\nold-option\nb\n")
    diff = """diff --git a/debian/rules b/debian/rules
--- a/debian/rules
+++ b/debian/rules
@@ -1,3 +1,3 @@
 a
-old-option
+new-option
 b
"""
    c = _commit(tmp_path, t, diff, "cccccccc3333", "swap")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    assert res["outcomes"][0]["files"][0] == {"path": f"{t.ours}/rules", "added": 1, "removed": 1}
    assert (tmp_path / t.ours / "rules").read_text() == "a\nnew-option\nb\n"


def test_rewrite_rules_give_our_names(tmp_path):
    t = _track()
    _write(
        tmp_path,
        f"{t.ours}/control",
        "Package: percona-postgresql-%!{PG_MAJOR_VERSION}\nArchitecture: any\nDepends:\n ${misc:Depends}\n",
    )
    diff = """diff --git a/debian/control b/debian/control
--- a/debian/control
+++ b/debian/control
@@ -1,4 +1,8 @@
 Package: postgresql-18
 Architecture: any
 Depends:
+ postgresql-client-18,
+ postgresql-common (>= 252~),
 ${misc:Depends}
+Provides: postgresql-contrib-18
+Description: server for PostgreSQL 18
"""
    c = _commit(tmp_path, t, diff, "dddddddd4444", "names")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    assert res["outcomes"][0]["status"] == "applied", res["outcomes"]
    text = (tmp_path / t.ours / "control").read_text()
    assert " percona-postgresql-client-%!{PG_MAJOR_VERSION},\n" in text
    assert " postgresql-common (>= 252~),\n" in text  # no major: unchanged
    assert "Provides: postgresql-contrib-%!{PG_MAJOR_VERSION}\n" in text  # upstream name kept
    assert "Description: server for PostgreSQL %!{PG_MAJOR_VERSION}\n" in text


def test_rewrite_that_changes_meaning_is_not_used():
    t = _track()
    t.rewrite = [["libfoo", "libbar"]]
    line, note = ac.rewrite_line(" libfoo-dev,", t)
    assert line == " libfoo-dev," and note and "changed the meaning" in note


def test_new_upstream_file_is_created(tmp_path):
    t = _track()
    diff = """diff --git a/debian/tests/newtest b/debian/tests/newtest
new file mode 100755
--- /dev/null
+++ b/debian/tests/newtest
@@ -0,0 +1,2 @@
+#!/bin/sh
+pg_virtualenv -v 18 true
"""
    c = _commit(tmp_path, t, diff, "eeeeeeee5555", "new test")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    assert res["outcomes"][0]["files"][0]["new_file"]
    assert (
        tmp_path / t.ours / "tests/newtest"
    ).read_text() == "#!/bin/sh\npg_virtualenv -v 18 true\n"


def test_upstream_deleted_file_needs_manual_port(tmp_path):
    t = _track()
    _write(tmp_path, f"{t.ours}/old.conf", "x = 1\n")
    diff = """diff --git a/debian/old.conf b/debian/old.conf
deleted file mode 100644
--- a/debian/old.conf
+++ /dev/null
@@ -1 +0,0 @@
-x = 1
"""
    c = _commit(tmp_path, t, diff, "ffffffff6666", "drop old.conf")
    res = _run(tmp_path, _report(c), {"accepted": [c["id"]]})
    assert res["outcomes"][0]["status"] == "manual" and "deleted" in res["outcomes"][0]["reason"]
    assert (tmp_path / t.ours / "old.conf").exists()


def test_rejections_go_to_skip_list_by_change_id(tmp_path):
    t = _track()
    _write(tmp_path, f"{t.ours}/tests/control", TESTS_CONTROL)
    c = _commit(tmp_path, t, "salsa-07c7162f.diff", "07c7162f9a38aaaa", "Test-depend on libicu-dev")
    res = _run(
        tmp_path,
        _report(c),
        {"rejected": [{"id": c["id"], "reason": "not | needed", "by": "manika"}]},
    )
    text = (tmp_path / "skip-list.yaml").read_text()
    assert text.startswith("# header comment\n")
    skips = yaml.safe_load(text)
    assert skips[c["id"]] == {
        "title": "Test-depend on libicu-dev",
        "note": "not | needed",
        "by": "manika",
        "date": "2026-12-15",
    }
    assert res["skip_list_added"] == [c["id"]]
    assert "not \\| needed" in res["body"]
    # The watchdog now treats it as skipped on that track only.
    assert pw.find_skip(skips, c["sha"], t.key) is not None
    assert pw.find_skip(skips, c["sha"], "percona-postgresql/17/deb") is None
    # Our files are untouched.
    assert (tmp_path / t.ours / "tests/control").read_text() == TESTS_CONTROL


def test_texts_title_and_commit_message(tmp_path):
    t = _track()
    _write(tmp_path, f"{t.ours}/tests/control", TESTS_CONTROL)
    _write(tmp_path, f"{t.ours}/control", CONTROL_OURS)
    a = _commit(tmp_path, t, "salsa-07c7162f.diff", "07c7162f9a38aaaa", "Test-depend on libicu-dev")
    b = _commit(tmp_path, t, "salsa-cd08a414.diff", "cd08a414bbbbbbbb", "Add build profiles")
    res = _run(
        tmp_path,
        _report(a, b),
        {"accepted": [a["id"]], "rejected": [{"id": b["id"], "reason": "no", "by": "x"}]},
    )
    assert res["title"] == "Packaging watchdog: PG 18 (1 accepted, 1 rejected)"
    assert "Apply 07c7162f9a (deb): Test-depend on libicu-dev" in res["commit_message"]
    assert "Reject cd08a414bb (deb): no" in res["commit_message"]
    assert "https://github.com/me/obs-packaging/actions/runs/4242" in res["body"]


@pytest.mark.parametrize(
    "choices,msg",
    [
        ({"accepted": []}, "nothing to do"),
        ({"accepted": ["nope@x/18/deb"]}, "not in this report"),
        ({"rejected": [{"id": "ID", "reason": ""}]}, "has no reason"),
        ({"accepted": ["ID"], "rejected": [{"id": "ID", "reason": "r"}]}, "more than once"),
    ],
)
def test_bad_choices_are_refused(tmp_path, choices, msg):
    t = _track()
    _write(tmp_path, f"{t.ours}/tests/control", TESTS_CONTROL)
    c = _commit(tmp_path, t, "salsa-07c7162f.diff", "07c7162f9a38aaaa", "x")
    choices = json.loads(json.dumps(choices).replace('"ID"', json.dumps(c["id"])))
    with pytest.raises(ac.InputError, match=msg):
        _run(tmp_path, _report(c), choices)
    assert (tmp_path / t.ours / "tests/control").read_text() == TESTS_CONTROL


def test_wrong_major_and_closed_status_are_refused(tmp_path):
    t = _track()
    _write(tmp_path, f"{t.ours}/tests/control", TESTS_CONTROL)
    c = _commit(tmp_path, t, "salsa-07c7162f.diff", "07c7162f9a38aaaa", "x")
    with pytest.raises(ac.InputError, match="belongs to PG 18"):
        _run(tmp_path, _report(c), {"accepted": [c["id"]]}, major=17)
    c["status"] = "skipped"
    with pytest.raises(ac.InputError, match="status is skipped"):
        _run(tmp_path, _report(c), {"accepted": [c["id"]]})


def test_main_writes_outputs_and_exit_codes(tmp_path):
    t = _track()
    repo = tmp_path / "repo"
    _write(repo, f"{t.ours}/tests/control", TESTS_CONTROL)
    c = _commit(repo, t, "salsa-07c7162f.diff", "07c7162f9a38aaaa", "x")
    rep = tmp_path / "report.json"
    rep.write_text(json.dumps(_report(c)))
    skip = tmp_path / "skip.yaml"
    out = tmp_path / "out"
    base = [
        "--report",
        str(rep),
        "--major",
        "18",
        "--repo-root",
        str(repo),
        "--skip-list",
        str(skip),
        "--out",
        str(out),
        "--request-id",
        "r1",
    ]
    assert ac.main(base + ["--choices", '{"accepted": []}']) == 2
    assert "nothing to do" in (out / "error.txt").read_text()
    assert ac.main(base + ["--choices", json.dumps({"accepted": [c["id"]]})]) == 0
    assert (out / "pr-title.txt").read_text().startswith("Packaging watchdog: PG 18 (1 accepted")
    assert json.loads((out / "result.json").read_text())["outcomes"][0]["status"] == "applied"


def test_real_percona_files_if_present():
    """Smoke test against our real PG 18 files (skipped outside a full checkout)."""
    root = Path(__file__).resolve().parents[2]
    t = _track()
    if not (root / t.ours / "control").is_file():
        pytest.skip("no packaging tree")
    lines = (root / t.ours / "control").read_text().splitlines()
    keys = [pw.norm(t.expand(l)) for l in lines]
    hunk = ac.to_elems(
        [
            (" ", "Package: postgresql-plperl-18"),
            ("+", "Build-Profiles: <!noperl>"),
            (" ", "Architecture: any"),
        ]
    )
    assert len(ac.place(keys, lines, hunk)) == 1
