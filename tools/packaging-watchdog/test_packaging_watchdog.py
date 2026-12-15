"""Tests for packaging_watchdog. Run: python -m pytest tools/packaging-watchdog -q"""

import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
import packaging_watchdog as uw  # noqa: E402

FIX = Path(__file__).parent / "fixtures"


def _track(major=18, kind="deb"):
    cfg = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text())
    return next(t for t in uw.expand_tracks(cfg) if t.major == major and t.id == kind)


def _tree(tmp_path, ours, files):
    d = tmp_path / ours
    for name, text in files.items():
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)
    return tmp_path


TESTS_CONTROL = """Tests: installcheck
Depends:
 build-essential,
 tzdata-legacy | tzdata (<< 2023c-8),
 @,
Restrictions: allow-stderr
"""


def test_real_salsa_commit_pending(tmp_path):
    """salsa 07c7162f 'Test-depend on libicu-dev' is not in our tests/control."""
    t = _track()
    root = _tree(tmp_path, t.ours, {"tests/control": TESTS_CONTROL, "changelog": "x"})
    files = uw.analyse_commit((FIX / "salsa-07c7162f.diff").read_text(), t, root, ["changelog"])
    by = {f["upstream_file"]: f for f in files}
    assert by["changelog"]["status"] == "ignored"
    assert by["tests/control"]["status"] == "pending"
    assert uw.aggregate(files)[0] == "pending"


def test_real_salsa_commit_applied(tmp_path):
    t = _track()
    applied = TESTS_CONTROL.replace(" build-essential,\n", " build-essential,\n libicu-dev,\n")
    root = _tree(tmp_path, t.ours, {"tests/control": applied})
    files = uw.analyse_commit((FIX / "salsa-07c7162f.diff").read_text(), t, root, ["changelog"])
    assert uw.aggregate(files)[0] == "applied"


def test_real_pgrpms_multi_version_commit_only_counts_own_major(tmp_path):
    """pgrpms 2b695df touches several majors' specs; the 18 track must only see the 18 spec."""
    t = _track(18, "rpm")
    root = _tree(tmp_path, t.ours, {"percona-postgresql.spec": "Name: x\n"})
    files = uw.analyse_commit((FIX / "pgrpms-2b695df.diff").read_text(), t, root, [])
    assert [f["upstream_file"] for f in files] == ["postgresql-18.spec"]
    assert files[0]["ours_file"] == "percona-postgresql.spec"
    assert files[0]["status"] == "pending"


def test_rpm_rename_for_old_majors(tmp_path):
    t = _track(15, "rpm")
    d = tmp_path / t.ours
    d.mkdir(parents=True)
    for n in ("postgresql-setup", "postgresql-15-libs.conf", "percona-postgresql.spec"):
        (d / n).write_text("")
    assert uw.map_filename("postgresql-15-setup", t.rename, d) == ("postgresql-setup", True)
    assert uw.map_filename("postgresql-15-libs.conf", t.rename, d) == ("postgresql-15-libs.conf", True)
    assert uw.map_filename("postgresql-15.spec", t.rename, d) == ("percona-postgresql.spec", True)
    assert uw.map_filename("postgresql-15.pam", t.rename, d)[1] is False


def test_deb_rename_and_percona_prefix_normalised(tmp_path):
    t = _track()
    root = _tree(tmp_path, t.ours, {"percona-postgresql-18.postinst": "configure_version percona-postgresql-18\n"})
    diff = """diff --git a/debian/postgresql-18.postinst b/debian/postgresql-18.postinst
--- a/debian/postgresql-18.postinst
+++ b/debian/postgresql-18.postinst
@@ -1,1 +1,1 @@
-old_line_here
+configure_version postgresql-18
"""
    files = uw.analyse_commit(diff, t, root, [])
    assert files[0]["ours_file"] == "percona-postgresql-18.postinst"
    assert files[0]["status"] == "applied"


def test_spec_changelog_and_version_lines_are_noise(tmp_path):
    t = _track(18, "rpm")
    root = _tree(tmp_path, t.ours, {"percona-postgresql.spec": "Version: 1.0\n"})
    diff = """diff --git a/rpm/redhat/main/non-common/postgresql-18/main/postgresql-18.spec b/rpm/redhat/main/non-common/postgresql-18/main/postgresql-18.spec
--- a/x
+++ b/x
@@ -5,2 +5,2 @@
-%global pgminorversion 6
+%global pgminorversion 7
@@ -100,0 +100,2 @@
+* Mon Nov 9 2026 Devrim Gunduz <devrim@gunduz.org> - 18.7-1PGDG
+- Update to 18.7
"""
    files = uw.analyse_commit(diff, t, root, [], lambda p: (99, 99))
    assert files[0]["status"] == "noise"
    assert uw.aggregate(files)[0] == "noise"


def test_new_and_deleted_upstream_files(tmp_path):
    t = _track()
    root = _tree(tmp_path, t.ours, {"old.conf": "a\n"})
    diff = """diff --git a/debian/new.conf b/debian/new.conf
new file mode 100644
--- /dev/null
+++ b/debian/new.conf
@@ -0,0 +1 @@
+something new
diff --git a/debian/old.conf b/debian/old.conf
deleted file mode 100644
--- a/debian/old.conf
+++ /dev/null
@@ -1 +0,0 @@
-a
"""
    files = {f["upstream_file"]: f for f in uw.analyse_commit(diff, t, root, [])}
    assert files["new.conf"]["status"] == "pending"
    assert files["old.conf"]["status"] == "pending"


def test_skip_list_entry():
    skips = {"07c7162f": {"note": "n/a for us"}}
    assert uw.find_skip(skips, "07c7162f9a38", "percona-postgresql/18/deb")["note"] == "n/a for us"
    skips = {"07c7162f": {"track": "percona-postgresql/17/deb"}}
    assert uw.find_skip(skips, "07c7162f9a38", "percona-postgresql/18/deb") is None


def test_skip_list_entry_by_change_id():
    skips = {"07c7162f9a38@percona-postgresql/18/deb": {"note": "not for 18"}}
    assert uw.find_skip(skips, "07c7162f9a38", "percona-postgresql/18/deb")["note"] == "not for 18"
    assert uw.find_skip(skips, "07c7162f9a38", "percona-postgresql/17/deb") is None
    assert uw.find_skip(skips, "07c7162f9a39", "percona-postgresql/18/deb") is None


def test_bad_rewrite_rule_gives_a_plain_error():
    cfg = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text())
    cfg["components"][0]["tracks"][0]["rewrite"] = [["(unclosed", "x"]]
    try:
        uw.validate_config(cfg)
    except uw.ConfigError as e:
        assert "rewrite" in str(e) and "bad pattern" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_skipped_commit_status(tmp_path):
    t = _track()
    root = _tree(tmp_path, t.ours, {"tests/control": TESTS_CONTROL})
    files = uw.analyse_commit((FIX / "salsa-07c7162f.diff").read_text(), t, root, ["changelog"])
    commit = {"sha": "07c7162f9a38", "author": "a", "date": "2026-11-11", "title": "t", "body": ""}
    skips = {"07c7162f": {"note": "not needed", "by": "manika"}}
    c = uw.build_commit(commit, t, {"commit_url": "{sha}"}, files, skips)
    assert c["status"] == "skipped" and c["auto_status"] == "pending"
    assert c["skip"]["note"] == "not needed"


def _git(repo, *a, env=None):
    import os

    subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                   env={**os.environ, **(env or {})})


def test_end_to_end_with_local_git_repos(tmp_path):
    """Full run(): fake salsa repo, our tree, empty skip list, outputs."""
    up = tmp_path / "salsa"
    up.mkdir()
    _git(up, "init", "-q", "-b", "18")
    _git(up, "config", "user.email", "t@t")
    _git(up, "config", "user.name", "t")
    (up / "debian").mkdir()
    (up / "debian/rules").write_text("a\n")
    (up / "debian/control").write_text("Source: postgresql-18\n")
    _git(up, "add", ".")
    old = "2026-01-01T00:00:00"
    _git(up, "commit", "-qm", "base", env={"GIT_AUTHOR_DATE": old, "GIT_COMMITTER_DATE": old})
    (up / "debian/rules").write_text("a\nexport DEB_BUILD_MAINT_OPTIONS=hardening=+all\n")
    _git(up, "commit", "-qam", "Enable hardening")
    (up / "debian/control").write_text("Source: postgresql-18\nBuild-Depends: libicu-dev\n")
    _git(up, "commit", "-qam", "Build-depend on libicu-dev")

    ours = tmp_path / "repo/root/ppg/staging/18/percona-postgresql/debian"
    ours.mkdir(parents=True)
    (ours / "rules").write_text("a\nexport DEB_BUILD_MAINT_OPTIONS=hardening=+all\n")
    (ours / "control").write_text("Source: percona-postgresql-18\n")

    cfg = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text())
    cfg["since"] = "2026-01-02"
    cfg["sources"]["salsa-postgresql"]["url"] = str(up)
    cfg["components"][0]["majors"] = [18]
    cfg["components"][0]["tracks"] = [cfg["components"][0]["tracks"][0]]
    report = uw.run(cfg, tmp_path / "repo", tmp_path / "cache", {})
    st = {c["title"]: c["status"] for c in report["commits"]}
    assert st == {"Enable hardening": "applied", "Build-depend on libicu-dev": "pending"}

    md = uw.summary_markdown(report)
    assert "Build-depend on libicu-dev" in md and "Enable hardening" not in md
    tpl = Path(__file__).parent / "dashboard.html"
    uw.write_dashboard(report, tpl, tmp_path / "index.html")
    assert "Build-depend on libicu-dev" in (tmp_path / "index.html").read_text()


CONTROL_OURS = """Build-Depends:
 libperl-dev <!noperl>,
 python3-dev <!nopython>,
 tcl-dev <!notcl>,

Package: percona-postgresql-plperl-%!{PG_MAJOR_VERSION}
Architecture: any
"""


def test_real_salsa_commit_partially_applied(tmp_path):
    """salsa cd08a414: we took the Build-Depends half but not the Build-Profiles lines."""
    t = _track()
    root = _tree(tmp_path, t.ours, {"control": CONTROL_OURS})
    files = uw.analyse_commit((FIX / "salsa-cd08a414.diff").read_text(), t, root, ["changelog"])
    status, score = uw.aggregate(files)
    assert status == "partial" and round(score, 2) == 0.67
    missing = [a["text"] for f in files for a in f["added"] if not a["ok"]]
    assert missing == ["Build-Profiles: <!noperl>", "Build-Profiles: <!nopython>", "Build-Profiles: <!notcl>"]


def test_obs_macros_expanded_before_matching(tmp_path):
    t = _track(17)
    root = _tree(tmp_path, t.ours, {"control": "Package: percona-postgresql-plperl-%!{PG_MAJOR_VERSION}\n"})
    diff = """diff --git a/debian/control b/debian/control
--- a/debian/control
+++ b/debian/control
@@ -1,0 +1,1 @@
+Package: postgresql-plperl-17
"""
    assert uw.aggregate(uw.analyse_commit(diff, t, root, []))[0] == "applied"


def test_report_carries_id_and_upstream_diff(tmp_path):
    t = _track()
    root = _tree(tmp_path, t.ours, {"tests/control": TESTS_CONTROL})
    files = uw.analyse_commit((FIX / "salsa-07c7162f.diff").read_text(), t, root, ["changelog"])
    f = next(f for f in files if f["upstream_file"] == "tests/control")
    assert f["upstream_path"] == "debian/tests/control"
    assert f["upstream_diff"].startswith("diff --git a/debian/tests/control")
    assert "+ libicu-dev," in f["upstream_diff"]
    commit = {"sha": "07c7162f9a38", "author": "a", "date": "2026-11-11", "title": "t", "body": ""}
    c = uw.build_commit(commit, t, {"commit_url": "{sha}"}, files, {})
    assert c["id"] == "07c7162f9a38@percona-postgresql/18/deb"


# --------------------------------------------------------------------------- #
# Incremental runs
# --------------------------------------------------------------------------- #


class Upstream:
    """A tiny salsa-like upstream repo (branch 18, debian/) plus our tree."""

    def __init__(self, tmp_path):
        self.up = tmp_path / "salsa"
        self.up.mkdir()
        _git(self.up, "init", "-q", "-b", "18")
        _git(self.up, "config", "user.email", "t@t")
        _git(self.up, "config", "user.name", "t")
        (self.up / "debian").mkdir()
        (self.up / "debian/control").write_text("Source: postgresql-18\n")
        _git(self.up, "add", ".")
        old = "2026-01-01T00:00:00"
        _git(self.up, "commit", "-qm", "base",
             env={"GIT_AUTHOR_DATE": old, "GIT_COMMITTER_DATE": old})
        self.root = tmp_path / "repo"
        self.ours = self.root / "root/ppg/staging/18/percona-postgresql/debian"
        self.ours.mkdir(parents=True)
        (self.ours / "control").write_text("Source: percona-postgresql-18\n")
        self.cache = tmp_path / "cache"
        cfg = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text())
        cfg["since"] = "2026-01-02"
        cfg["sources"]["salsa-postgresql"]["url"] = str(self.up)
        cfg["components"][0]["majors"] = [18]
        cfg["components"][0]["tracks"] = [cfg["components"][0]["tracks"][0]]
        self.cfg = cfg

    def add_line(self, line, title):
        f = self.up / "debian/control"
        f.write_text(f.read_text() + line + "\n")
        _git(self.up, "commit", "-qam", title)

    def apply_to_ours(self, line):
        f = self.ours / "control"
        f.write_text(f.read_text() + line + "\n")

    def run(self, previous=None, run_id="1", rescan=False, skip_list=None):
        return uw.run(self.cfg, self.root, self.cache, skip_list or {},
                      previous=previous, run_id=run_id, rescan=rescan)


def _titles(report):
    return {c["title"]: c for c in report["commits"]}


def test_first_run_scans_from_since_and_records_last_checked(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r = u.run(run_id="1")
    t = r["tracks"][0]
    assert r["schema_version"] == 1 and r["run_id"] == "1" and r["previous_run_id"] is None
    assert t["mode"] == "full" and t["checked_from"] is None
    head = subprocess.run(["git", "-C", str(u.up), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    assert t["last_checked"] == head
    a = _titles(r)["A"]
    assert a["new"] is True and a["first_seen"]["run_id"] == "1"


def test_second_run_only_reads_newer_commits_and_carries_open_ones(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r1 = u.run(run_id="1")
    u.add_line("Build-Depends: liblz4-dev", "B")
    r2 = u.run(previous=r1, run_id="2")
    t = r2["tracks"][0]
    assert t["mode"] == "incremental" and t["checked_from"] == r1["tracks"][0]["last_checked"]
    assert t["new"] == 1 and t["carried"] == 1
    c = _titles(r2)
    assert c["B"]["new"] is True and c["B"]["first_seen"]["run_id"] == "2"
    assert c["A"]["new"] is False and c["A"]["carried"] is True
    assert c["A"]["first_seen"]["run_id"] == "1" and c["A"]["status"] == "pending"
    assert r2["previous_run_id"] == "1" and r2["counts"]["new"] == 1


def test_open_change_stays_while_nobody_acts(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r = u.run(run_id="1")
    for i in range(2, 5):  # three more runs, nothing new upstream, nobody acts
        r = u.run(previous=r, run_id=str(i))
    c = _titles(r)["A"]
    assert c["status"] == "pending" and c["first_seen"]["run_id"] == "1" and not c["new"]


def test_merged_change_is_left_out_of_next_report(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r1 = u.run(run_id="1")
    u.apply_to_ours("Build-Depends: libicu-dev")  # the PR was merged
    r2 = u.run(previous=r1, run_id="2")
    assert "A" not in _titles(r2)


def test_skip_listed_change_is_left_out_of_next_report(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r1 = u.run(run_id="1")
    sha = _titles(r1)["A"]["sha"]
    r2 = u.run(previous=r1, run_id="2", skip_list={sha: {"note": "not for us"}})
    assert "A" not in _titles(r2)


def test_rewritten_upstream_history_falls_back_to_previous_run_date(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r1 = u.run(run_id="1")
    r1["tracks"][0]["last_checked"] = "0" * 40  # no longer in upstream history
    r1["generated_at"] = "2026-01-02T00:00:00+00:00"
    r2 = u.run(previous=r1, run_id="2")
    t = r2["tracks"][0]
    assert t["mode"] == "fallback" and "no longer in upstream history" in t["warning"]
    assert _titles(r2)["A"]["first_seen"]["run_id"] == "1"  # found again, not new


def test_manual_since_rescans_but_keeps_first_seen(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r1 = u.run(run_id="1")
    r2 = u.run(previous=r1, run_id="2", rescan=True)
    assert r2["tracks"][0]["mode"] == "full"
    a = _titles(r2)["A"]
    assert a["new"] is False and a["first_seen"]["run_id"] == "1"


def test_failed_track_keeps_its_open_changes(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r1 = u.run(run_id="1")
    u.cfg["components"][0]["tracks"][0]["ref"] = "no-such-branch"
    r2 = u.run(previous=r1, run_id="2")
    t = r2["tracks"][0]
    assert "not found" in t["error"] and t["last_checked"] is None
    assert _titles(r2)["A"]["status"] == "pending"


def test_unknown_schema_previous_report_means_full_scan(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r1 = u.run(run_id="1")
    r1["schema_version"] = 99
    r2 = u.run(previous=r1, run_id="2")
    assert r2["tracks"][0]["mode"] == "full" and r2["previous_run_id"] is None


def test_unknown_source_gives_a_plain_error():
    cfg = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text())
    cfg["components"][0]["tracks"][1]["source"] = "pgrpms"
    try:
        uw.validate_config(cfg)
    except uw.ConfigError as e:
        assert "uses source 'pgrpms'" in str(e) and "pgdg-rpms" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_shipped_config_is_valid():
    uw.validate_config(yaml.safe_load((Path(__file__).parent / "config.yaml").read_text()))


def test_since_shows_what_each_report_covers(tmp_path):
    u = Upstream(tmp_path)
    u.add_line("Build-Depends: libicu-dev", "A")
    r1 = u.run(run_id="1")  # first run: from the config date
    assert r1["since"] == "2026-01-02" and r1["tracks"][0]["since"] == "2026-01-02"
    r1["generated_at"] = "2026-12-07T03:17:00+00:00"  # "last Monday"
    r2 = u.run(previous=r1, run_id="2")  # weekly run: since the previous run
    assert r2["since"] == "2026-12-07" and r2["tracks"][0]["since"] == "2026-12-07"
    assert "since **2026-12-07** (continues from run 1)" in uw.summary_markdown(r2)
    r3 = u.run(previous=r2, run_id="3", rescan=True)  # manual date: full re-scan
    assert r3["since"] == "2026-01-02" and r3["tracks"][0]["mode"] == "full"
    assert "continues from run" not in uw.summary_markdown(r3)
