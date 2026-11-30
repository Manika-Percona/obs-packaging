"""Unit tests for project release mirror regeneration (percona_obs.cmd_project)."""

import argparse
from pathlib import Path

import pytest
import yaml

import percona_obs.cmd_project as cmd_project
from percona_obs.cmd_project import _strip_internal_paths, _write_release_tree


def _staging_tree(tmp_path: Path) -> Path:
    src = tmp_path / "root/ppg/staging/17"
    (src).mkdir(parents=True)
    (src / "project.yaml").write_text("repositories: []\n")
    (src / "containers").mkdir()
    (src / "containers" / "project.yaml").write_text(
        yaml.dump(
            {
                "repositories": [
                    {
                        "name": "ubi9",
                        "paths": [
                            {"subproject": "ppg:staging:17", "repository": "UBI_9"},
                            {
                                "subproject": "common:containers:ubi9",
                                "repository": "images",
                            },
                            {"project": "RedHat:UBI-9", "repository": "standard"},
                        ],
                        "archs": ["x86_64"],
                    },
                ]
            }
        )
    )
    (src / "tarballs").mkdir()
    (src / "tarballs" / "project.yaml").write_text(
        yaml.dump(
            {
                "publish": {"RockyLinux_9": False},
                "repositories": [
                    {
                        "name": "ssl3",
                        "paths": [
                            {
                                "subproject": "ppg:staging:17:tarballs",
                                "repository": "RockyLinux_9",
                            },
                            {"project": "RockyLinux:9", "repository": "devel"},
                        ],
                        "archs": ["x86_64"],
                    },
                ],
            }
        )
    )
    return src


def test_write_release_tree_creates_all_mirrors_and_deletes_stale(
    tmp_path, monkeypatch
):
    src = _staging_tree(tmp_path)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    rel = tmp_path / "root/ppg/releases/17"
    # simulate the pre-restructure leftover
    (rel / "containers" / "ubi9").mkdir(parents=True)
    (rel / "containers" / "ubi9" / "project.yaml").write_text("build: false\n")

    written = _write_release_tree(
        rel,
        {"build": False, "repositories": []},
        src,
        "ppg:staging:17",
        "ppg:releases:17",
        "ppg",
        "17",
    )
    assert (rel / "project.yaml").is_file()
    assert (rel / "containers" / "project.yaml").is_file()
    assert (rel / "tarballs" / "project.yaml").is_file()
    assert not (rel / "containers" / "ubi9").exists()  # stale dir deleted
    tarballs = yaml.safe_load((rel / "tarballs" / "project.yaml").read_text())
    assert tarballs["build"] is False
    assert tarballs["publish"] == {"RockyLinux_9": False}  # publish carried over
    assert tarballs["repositories"][0]["paths"] == [
        {"project": "RockyLinux:9", "repository": "devel"}
    ]
    assert len(written) == 3


def test_write_release_tree_deletes_nested_stale_dirs_without_crashing(
    tmp_path, monkeypatch
):
    src = _staging_tree(tmp_path)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    rel = tmp_path / "root/ppg/releases/17"
    # multi-level stale branch: both the parent and a nested child carry their
    # own project.yaml, and neither maps to a current source subproject. The
    # child dirname ("zzz_nested") is chosen to sort *after* "project.yaml"
    # so "oldsub/project.yaml" < "oldsub/zzz_nested/project.yaml" — the parent
    # is processed (and rmtree'd) before the child is reached.
    old = rel / "containers" / "oldsub"
    (old / "zzz_nested").mkdir(parents=True)
    (old / "project.yaml").write_text("build: false\n")
    (old / "zzz_nested" / "project.yaml").write_text("build: false\n")

    written = _write_release_tree(
        rel,
        {"build": False, "repositories": []},
        src,
        "ppg:staging:17",
        "ppg:releases:17",
        "ppg",
        "17",
    )

    assert not (rel / "containers" / "oldsub").exists()  # whole stale branch removed
    # expected sibling mirrors survive untouched
    assert (rel / "containers" / "project.yaml").is_file()
    assert (rel / "tarballs" / "project.yaml").is_file()
    assert len(written) == 3


def test_strip_internal_paths_keeps_external_in_order():
    repos = [
        {
            "name": "UBI_9",
            "paths": [
                {"subproject": "ppg:common:deps", "repository": "UBI_9"},
                {"project": "Fedora:EPEL:9", "repository": "standard"},
                {"subproject": "ppg:staging:18", "repository": "UBI_9"},
                {"project": "RedHat:UBI-9", "repository": "standard"},
            ],
            "archs": ["x86_64"],
        }
    ]
    out = _strip_internal_paths(repos, "ppg:staging:18:extras")
    assert out[0]["paths"] == [
        {"project": "Fedora:EPEL:9", "repository": "standard"},
        {"project": "RedHat:UBI-9", "repository": "standard"},
    ]
    assert out[0]["archs"] == ["x86_64"]
    assert "subproject" in repos[0]["paths"][0]  # input not mutated


def test_strip_internal_paths_rejects_pathless_repo():
    repos = [
        {"name": "ssl3", "paths": [{"subproject": "ppg:staging:18", "repository": "x"}]}
    ]
    with pytest.raises(SystemExit, match="ppg:staging:18:tarballs.*ssl3"):
        _strip_internal_paths(repos, "ppg:staging:18:tarballs")


def test_write_release_tree_leaves_nested_unit_mirror_alone(tmp_path, monkeypatch):
    src = _staging_tree(tmp_path)
    (src / "extras" / "containers").mkdir(parents=True)
    (src / "extras" / "project.yaml").write_text("repositories: []\n")
    (src / "extras" / "containers" / "project.yaml").write_text("repositories: []\n")
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    rel = tmp_path / "root/ppg/releases/17"
    (rel / "extras" / "containers").mkdir(parents=True)
    (rel / "extras" / "project.yaml").write_text("keep: me\n")
    (rel / "extras" / "containers" / "project.yaml").write_text("keep: me\n")
    (rel / "containers" / "ubi9").mkdir(parents=True)
    (rel / "containers" / "ubi9" / "project.yaml").write_text("stale: true\n")
    _write_release_tree(
        rel, {"repositories": []}, src, "ppg:staging:17", "ppg:releases:17", "ppg", "17"
    )
    assert (rel / "extras" / "project.yaml").read_text() == "keep: me\n"
    assert (rel / "extras" / "containers" / "project.yaml").read_text() == "keep: me\n"
    assert not (rel / "containers" / "ubi9").exists()
    assert (rel / "containers" / "project.yaml").is_file()
    for name in ("containers", "tarballs"):
        data = yaml.safe_load((rel / name / "project.yaml").read_text())
        for repo in data["repositories"]:
            assert all("subproject" not in p for p in repo["paths"])


def test_write_release_tree_removes_bundled_mirror_whose_source_is_gone(
    tmp_path, monkeypatch
):
    src = _staging_tree(tmp_path)
    import shutil

    shutil.rmtree(src / "tarballs")
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    rel = tmp_path / "root/ppg/releases/17"
    (rel / "tarballs").mkdir(parents=True)
    (rel / "tarballs" / "project.yaml").write_text("stale: true\n")
    _write_release_tree(
        rel, {"repositories": []}, src, "ppg:staging:17", "ppg:releases:17", "ppg", "17"
    )
    assert not (rel / "tarballs").exists()


def test_tier_validation_rejects_devel(monkeypatch):
    args = argparse.Namespace(
        project="ppg:devel:18",
        rootprj="home:Admin",
        apiurl=None,
        release_name=None,
        release_id=None,
    )

    monkeypatch.setattr(cmd_project, "resolve_project_path", lambda pid: Path("/nope"))
    with pytest.raises(SystemExit, match="staging-tier"):
        cmd_project.cmd_project_release(args)


def test_container_flavor_label_old_and_new_layouts():
    assert (
        cmd_project._container_flavor_label(
            "x:ppg:releases:17:containers:ubi9", "images"
        )
        == "ubi9"
    )
    assert (
        cmd_project._container_flavor_label("x:ppg:staging:17:containers", "ubi9")
        == "ubi9"
    )
    assert (
        cmd_project._container_flavor_label("x:ppg:staging:17:containers", "ubi8")
        == "ubi8"
    )


def test_fetch_subproject_container_pkgs_per_flavor(monkeypatch):
    monkeypatch.setattr(cmd_project, "_fetch_obs_package_names", lambda a, p: {"img"})
    monkeypatch.setattr(
        cmd_project,
        "_fetch_all_pkg_repo_archs",
        lambda a, p: {"img": [("ubi8", "x86_64"), ("ubi9", "x86_64")]},
    )
    monkeypatch.setattr(
        cmd_project, "_detect_obs_container_info", lambda a, p, k: {"kind": "docker"}
    )
    monkeypatch.setattr(
        cmd_project,
        "_fetch_build_container_packages",
        lambda a, prj, repo, arch, pkg, root: {"pg": f"17.11-{repo}"},
    )
    out = cmd_project._fetch_subproject_container_pkgs(
        "http://obs", "x:staging:17:containers", "x"
    )
    assert set(out) == {"img (ubi8)", "img (ubi9)"}


def test_fetch_all_pkg_repo_archs_prefers_succeeded(monkeypatch):
    import percona_obs.obs_api as obs_api

    xml = (
        b"<resultlist>"
        b'<result repository="ubi8" arch="x86_64"><status package="img" code="succeeded"/></result>'
        b'<result repository="ubi8" arch="aarch64"><status package="img" code="failed"/></result>'
        b'<result repository="ubi9" arch="x86_64"><status package="img" code="succeeded"/></result>'
        b"</resultlist>"
    )

    class R:  # noqa: N801
        def read(self):
            return xml

    monkeypatch.setattr(obs_api.osc.core, "makeurl", lambda *a: "http://x")
    monkeypatch.setattr(obs_api.osc.connection, "http_GET", lambda u: R())
    out = obs_api._fetch_all_pkg_repo_archs("http://obs", "prj")
    assert out == {"img": [("ubi8", "x86_64"), ("ubi9", "x86_64")]}


def test_find_pkg_service_walks_subprojects(tmp_path):
    src = tmp_path / "staging17"
    (src / "extras" / "percona-rum" / "obs").mkdir(parents=True)
    (src / "extras" / "percona-rum" / "obs" / "_service").write_text("<services/>")
    assert cmd_project._find_pkg_service(src, "percona-rum") is not None
    assert cmd_project._find_pkg_service(src, "nope") is None


def test_find_pkg_service_follows_local_aggregate(tmp_path, monkeypatch):
    root = tmp_path / "root"
    dep = root / "ppg" / "common" / "deps" / "python3-dns" / "obs"
    dep.mkdir(parents=True)
    (dep / "_service").write_text("<services/>")
    pkg = root / "ppg" / "staging" / "18" / "python3-dns" / "obs"
    pkg.mkdir(parents=True)
    (pkg / "_aggregate").write_text(
        '<aggregatelist><aggregate project="${OBS_ROOTPRJ}:ppg:common:deps">'
        "<package>python3-dns</package></aggregate></aggregatelist>"
    )
    monkeypatch.setattr(cmd_project, "REPO_ROOT", root)
    assert (
        cmd_project._find_pkg_service(root / "ppg" / "staging" / "18", "python3-dns")
        == dep / "_service"
    )


def test_registry_prefix_old_and_new_layouts():
    old = cmd_project._container_registry_prefix(
        "isv:percona:ppg:releases:17:containers:ubi9", "isv:percona", None, "images"
    )
    assert (
        old
        == "registry.opensuse.org/isv/percona/ppg/releases/17/containers/ubi9/images"
    )
    new = cmd_project._container_registry_prefix(
        "isv:percona:ppg:releases:17:containers", "isv:percona", None, "ubi9"
    )
    assert new == "registry.opensuse.org/isv/percona/ppg/releases/17/containers/ubi9"


def test_project_image_repo_names_new_layout(tmp_path):
    proj = tmp_path / "containers"
    (proj / "img-a" / "obs").mkdir(parents=True)
    (proj / "img-a" / "obs" / "Dockerfile").write_text("FROM x\n")
    config = {"repositories": [{"name": "ubi8"}, {"name": "ubi9"}]}
    assert cmd_project._project_image_repo_names(proj, config) == {"ubi8", "ubi9"}


def test_project_image_repo_names_old_layout_keeps_helper_repos(tmp_path):
    proj = tmp_path / "containers-ubi9"
    (proj / "img-a" / "obs").mkdir(parents=True)
    (proj / "img-a" / "obs" / "Dockerfile").write_text("FROM x\n")
    config = {"repositories": [{"name": "RockyLinux_9"}, {"name": "images"}]}
    assert cmd_project._project_image_repo_names(proj, config) == {"images"}


def test_project_image_repo_names_mixed_project_is_not_images(tmp_path):
    proj = tmp_path / "tarballs"
    (proj / "percona-psql" / "obs").mkdir(parents=True)
    (proj / "percona-psql" / "obs" / "_service").write_text("<services/>")
    config = {"repositories": [{"name": "ssl3"}, {"name": "RockyLinux_9"}]}
    assert cmd_project._project_image_repo_names(proj, config) == set()


def test_project_image_repo_names_packageless_containers_dir(tmp_path):
    # Release mirror project: only project.yaml, no local package dirs.
    proj = tmp_path / "containers"
    proj.mkdir()
    config = {"repositories": [{"name": "ubi8"}, {"name": "ubi9"}]}
    assert cmd_project._project_image_repo_names(
        proj, config, "isv:percona:ppg:releases:17:containers"
    ) == {"ubi8", "ubi9"}


def test_project_image_repo_names_packageless_non_containers_dir(tmp_path):
    proj = tmp_path / "tarballs"
    proj.mkdir()
    config = {"repositories": [{"name": "ssl1.1"}, {"name": "ssl3"}]}
    assert (
        cmd_project._project_image_repo_names(
            proj, config, "isv:percona:ppg:releases:17:tarballs"
        )
        == set()
    )


def test_commit_release_paths_scopes_add_and_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    release_dir = tmp_path / "root" / "ppg" / "releases" / "17.9"
    release_dir.mkdir(parents=True)

    calls = []

    def fake_run(cmd, cwd=None, check=None):
        calls.append(cmd)

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(cmd_project.subprocess, "run", fake_run)

    committed_paths = ["root/ppg/staging/macros.yaml"]
    cmd_project._commit_release_paths("release: 17.9", committed_paths, release_dir)

    assert len(calls) == 2
    add_cmd, commit_cmd = calls
    release_dir_rel = "root/ppg/releases/17.9"
    assert add_cmd[:3] == ["git", "add", "-A"]
    assert add_cmd[4:] == [*committed_paths, release_dir_rel]
    assert commit_cmd[:5] == ["git", "commit", "-s", "-m", "release: 17.9"]
    assert commit_cmd[6:] == [*committed_paths, release_dir_rel]
    # An unrelated file staged beforehand elsewhere must not be part of the
    # pathspec list passed to either git add or git commit.
    assert "unrelated/file.txt" not in add_cmd
    assert "unrelated/file.txt" not in commit_cmd


def test_project_image_repo_names_packageless_containers_with_images_repo(tmp_path):
    proj = tmp_path / "containers"
    proj.mkdir()
    config = {"repositories": [{"name": "RockyLinux_9"}, {"name": "images"}]}
    assert cmd_project._project_image_repo_names(
        proj, config, "isv:percona:ppg:releases:17:containers"
    ) == {"images"}


def test_suffix_subproject_versions():
    out = cmd_project._suffix_subproject_versions(
        {"percona-postgresql": "3.5-1"}, "extras"
    )
    assert out == {"percona-postgresql (extras)": "3.5-1"}


def test_split_changelog_key():
    assert cmd_project._split_changelog_key("percona-postgresql (extras)") == (
        "percona-postgresql",
        "extras",
    )
    assert cmd_project._split_changelog_key("percona-postgresql") == (
        "percona-postgresql",
        None,
    )
    assert cmd_project._split_changelog_key("x (extras:containers)") == (
        "x",
        "extras:containers",
    )


def _write_obs_service(path: Path, url: str, revision: str = "v1.0") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "<services>\n"
        '  <service name="obs_scm">\n'
        f'    <param name="url">{url}</param>\n'
        f'    <param name="revision">{revision}</param>\n'
        "  </service>\n"
        "</services>\n"
    )


def test_changelog_distinguishes_colliding_package_names(tmp_path):
    src = tmp_path / "staging17"
    _write_obs_service(
        src / "percona-postgresql" / "obs" / "_service",
        "https://github.com/percona/toplevel.git",
    )
    _write_obs_service(
        src / "extras" / "percona-postgresql" / "obs" / "_service",
        "https://github.com/percona/extras.git",
    )

    source_versions = {
        "percona-postgresql": "17.11-1",
        "percona-postgresql (extras)": "3.5-1",
    }
    release_versions = {
        "percona-postgresql": "17.10-1",
        "percona-postgresql (extras)": "3.5-1",
    }

    section = cmd_project._build_changelog_section(
        "17.11-1", source_versions, release_versions, src
    )

    assert "- percona-postgresql: update upstream version 17.11" in section
    assert "percona/toplevel" in section
    assert "percona-postgresql (extras)" not in section
    assert "percona/extras" not in section


def test_changelog_distinguishes_colliding_package_names_extras_changed(tmp_path):
    src = tmp_path / "staging17"
    _write_obs_service(
        src / "percona-postgresql" / "obs" / "_service",
        "https://github.com/percona/toplevel.git",
    )
    _write_obs_service(
        src / "extras" / "percona-postgresql" / "obs" / "_service",
        "https://github.com/percona/extras.git",
    )

    source_versions = {
        "percona-postgresql": "17.10-1",
        "percona-postgresql (extras)": "3.6-1",
    }
    release_versions = {
        "percona-postgresql": "17.10-1",
        "percona-postgresql (extras)": "3.5-1",
    }

    section = cmd_project._build_changelog_section(
        "17.11-1", source_versions, release_versions, src
    )

    assert "- percona-postgresql (extras): update upstream version 3.6" in section
    assert "percona/extras" in section
    assert "percona/toplevel" not in section
    assert "- percona-postgresql: update upstream version" not in section


def test_container_changelog_label_keeps_bare_flavor_for_containers():
    lbl = cmd_project._container_changelog_label
    parent = "x:ppg:staging:17"
    assert lbl("x:ppg:staging:17:containers", "ubi9", parent) == "ubi9"
    # old layout (release project) maps onto the same key as the new layout
    assert (
        lbl("x:ppg:releases:17:containers:ubi9", "images", "x:ppg:releases:17")
        == "ubi9"
    )
    # no parent → legacy behaviour
    assert lbl("x:ppg:staging:17:containers", "ubi8", None) == "ubi8"


def test_container_changelog_label_prefixes_other_subprojects():
    lbl = cmd_project._container_changelog_label
    parent = "x:ppg:staging:17"
    assert lbl("x:ppg:staging:17:extras:containers", "ubi9", parent) == "extras/ubi9"
    assert (
        lbl("x:ppg:releases:17:extras:containers:ubi9", "images", "x:ppg:releases:17")
        == "extras/ubi9"
    )


def test_fetch_subproject_container_pkgs_distinct_keys_across_subprojects(monkeypatch):
    monkeypatch.setattr(cmd_project, "_fetch_obs_package_names", lambda a, p: {"img"})
    monkeypatch.setattr(
        cmd_project,
        "_fetch_all_pkg_repo_archs",
        lambda a, p: {"img": [("ubi9", "x86_64")]},
    )
    monkeypatch.setattr(
        cmd_project, "_detect_obs_container_info", lambda a, p, k: {"kind": "docker"}
    )
    monkeypatch.setattr(
        cmd_project,
        "_fetch_build_container_packages",
        lambda a, prj, repo, arch, pkg, root: {"pg": prj},
    )
    parent = "x:ppg:staging:17"
    std = cmd_project._fetch_subproject_container_pkgs(
        "http://obs", f"{parent}:containers", "x", parent
    )
    extras = cmd_project._fetch_subproject_container_pkgs(
        "http://obs", f"{parent}:extras:containers", "x", parent
    )
    assert set(std) == {"img (ubi9)"}
    assert set(extras) == {"img (extras/ubi9)"}
    merged: dict = {}
    cmd_project._merge_container_pkgs(merged, std, f"{parent}:containers")
    cmd_project._merge_container_pkgs(merged, extras, f"{parent}:extras:containers")
    assert len(merged) == 2
    with pytest.raises(SystemExit, match="collide"):
        cmd_project._merge_container_pkgs(merged, std, f"{parent}:containers")


def test_changelog_emits_removed_section(tmp_path):
    src = tmp_path / "staging18"
    src.mkdir()
    section = cmd_project._build_changelog_section(
        "18.6-1",
        {"percona-postgresql": "18.6-1"},
        {"percona-postgresql": "18.4-1", "percona-old-ext": "1.0-1"},
        src,
        source_container_pkgs={"img (ubi9)": {"pg": "18.6-1"}},
        release_container_pkgs={
            "img (ubi9)": {"pg": "18.4-1"},
            "percona-distribution-postgresql-upgrade (ubi9)": {"pg": "18.4-1"},
        },
        prev_release_id="18.4-1",
    )
    assert "### Removed" in section
    assert "- percona-old-ext: removed (was 1.0)" in section
    assert (
        "- percona-distribution-postgresql-upgrade (ubi9) [container image]: "
        "remove image 18.4-1"
    ) in section
    # ordering: Added, Changed, Removed
    assert section.index("### Changed") < section.index("### Removed")


def test_changelog_container_only_unit_lists_images(tmp_path):
    """A unit with only container packages (no source_versions) still gets
    its image entries instead of the TODO placeholders."""
    src = tmp_path / "upgrade"
    src.mkdir()
    section = cmd_project._build_changelog_section(
        "common-upgrade-4",
        {},
        {},
        src,
        source_container_pkgs={
            "img (ubi9)": {"pg": "18.7-1"},
            "img-18 (ubi9)": {"pg": "18.7-1"},
        },
        release_container_pkgs={"img (ubi9)": {"pg": "18.6-1"}},
        prev_release_id="common-upgrade-3",
    )
    assert "TODO" not in section
    assert "- img-18 [container image]: add image common-upgrade-4" in section
    assert (
        "- img [container image]: update image common-upgrade-3 → common-upgrade-4"
    ) in section


def test_changelog_no_data_keeps_todo_placeholders(tmp_path):
    section = cmd_project._build_changelog_section("x-1", {}, None, tmp_path)
    assert section.count("<!-- TODO: fill in manually -->") == 2


def test_changelog_omits_removed_section_when_nothing_removed(tmp_path):
    src = tmp_path / "staging18"
    src.mkdir()
    section = cmd_project._build_changelog_section(
        "18.6-1",
        {"percona-postgresql": "18.6-1"},
        {"percona-postgresql": "18.4-1"},
        src,
    )
    assert "### Removed" not in section


def test_release_no_longer_touches_macros():
    """The PPG_RELEASE bump is gone: the value is computed from release.yaml.

    A release commit that also rewrote a staging macros.yaml would stop being
    release-only, which is what obs-pr-cleanup keys its tag-and-dispatch on.
    """
    source = Path(cmd_project.__file__).read_text("utf-8")
    assert "PPG_RELEASE" not in source
    assert "release_counter" not in source


def test_write_release_tree_materializes_delta_source(tmp_path, monkeypatch):
    """A staging subproject that only patches its parent's subprojects.yaml still yields a full mirror."""
    import percona_obs.common as common

    root = tmp_path / "root"
    (root / "ppg/staging/17/containers").mkdir(parents=True)
    (root / "macros.yaml").write_text("- X: 1\n")
    (root / "project.yaml").write_text(
        yaml.dump(
            {
                "repositories": [
                    {
                        "name": "UBI_9",
                        "paths": [{"project": "ext:UBI-9", "repository": "standard"}],
                        "archs": ["x86_64"],
                    }
                ]
            }
        )
    )
    (root / "ppg/staging/17/subprojects.yaml").write_text(
        yaml.dump(
            {
                "repositories": [
                    {
                        "name": "UBI_9",
                        "paths": [
                            {"subproject": "ppg:common:deps", "repository": "UBI_9"}
                        ],
                    }
                ],
                "project-config": "Prefer: shared\n",
            }
        )
    )
    (root / "ppg/staging/17/project.yaml").write_text("title: S17\n")
    (root / "ppg/staging/17/containers/project.yaml").write_text(
        yaml.dump(
            {
                "repositories": [
                    {
                        "name": "UBI_9",
                        "paths": [
                            {"subproject": "ppg:staging:17", "repository": "UBI_9"}
                        ],
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(common, "REPO_ROOT", root)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    rel = root / "ppg/releases/17"
    _write_release_tree(
        rel,
        {"build": False, "repositories": []},
        root / "ppg/staging/17",
        "ppg:staging:17",
        "ppg:releases:17",
        "ppg",
        "17",
    )
    containers = yaml.safe_load((rel / "containers" / "project.yaml").read_text())
    paths = [
        (p.get("subproject") or p.get("project"), p["repository"])
        for p in containers["repositories"][0]["paths"]
    ]
    assert paths == [("ext:UBI-9", "standard")]
    assert containers["repositories"][0]["archs"] == ["x86_64"]
    assert "Prefer: shared" in containers["project-config"]


def test_write_release_tree_ignores_the_process_default_filter(tmp_path, monkeypatch):
    """Release mirrors are instance-agnostic: a labs/boo default filter must not slice them."""
    import percona_obs.common as common
    from percona_obs.project_config import RepositoryFilter

    root = tmp_path / "root"
    (root / "ppg/staging/17/containers").mkdir(parents=True)
    (root / "macros.yaml").write_text("- X: 1\n")
    (root / "project.yaml").write_text(
        yaml.dump(
            {
                "repositories": [
                    {
                        "name": "UBI_9",
                        "paths": [{"project": "ext:UBI-9", "repository": "standard"}],
                        "archs": ["x86_64"],
                    },
                    {
                        "name": "RockyLinux_9",
                        "paths": [{"project": "ext:Rocky-9", "repository": "standard"}],
                        "archs": ["x86_64"],
                    },
                ]
            }
        )
    )
    (root / "ppg/staging/17/project.yaml").write_text("title: S17\n")
    (root / "ppg/staging/17/containers/project.yaml").write_text("title: E\n")
    monkeypatch.setattr(common, "REPO_ROOT", root)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    common.set_default_repository_filter(RepositoryFilter(exclude_repos=("UBI_*",)))
    try:
        rel = root / "ppg/releases/17"
        _write_release_tree(
            rel,
            {"build": False, "repositories": []},
            root / "ppg/staging/17",
            "ppg:staging:17",
            "ppg:releases:17",
            "ppg",
            "17",
        )
    finally:
        common.set_default_repository_filter(None)
    containers = yaml.safe_load((rel / "containers" / "project.yaml").read_text())
    assert [r["name"] for r in containers["repositories"]] == ["UBI_9", "RockyLinux_9"]


def test_derive_release_id_pg_mode():
    rid = cmd_project._derive_release_id(
        pkg_archs={"percona-postgresql": ("RockyLinux_9", "x86_64")},
        existing_releases=["ppg/17.10-1", "ppg/17.11-1"],
        release_name="17",
        versrel_lookup=lambda repo, arch, pkg: "17.11.1-2.1",
    )
    assert rid == "17.11-2"


def test_derive_release_id_major_suffixed_package():
    rid = cmd_project._derive_release_id(
        pkg_archs={"percona-postgresql18": ("RockyLinux_9", "x86_64")},
        existing_releases=[],
        release_name="18",
        versrel_lookup=lambda repo, arch, pkg: "18.6-1.1",
    )
    assert rid == "18.6-1"


def test_derive_release_id_pg_mode_uses_major_not_release_name():
    seen = []

    def _lookup(repo, arch, pkg):
        seen.append(pkg)
        return "17.11.1-2.1"

    rid = cmd_project._derive_release_id(
        pkg_archs={"percona-postgresql17": ("RockyLinux_9", "x86_64")},
        existing_releases=["ppg/17.11-1"],
        release_name="foo",
        versrel_lookup=_lookup,
        major="17",
    )
    assert rid == "17.11-2"
    assert seen == ["percona-postgresql17"]


def test_derive_release_id_counter_mode_without_server_package():
    def _fail(repo, arch, pkg):
        raise AssertionError("not called")

    rid = cmd_project._derive_release_id(
        pkg_archs={"percona-pgbouncer": ("ubi9", "x86_64")},
        existing_releases=["ppg/common-1", "ppg/common-2"],
        release_name="common",
        versrel_lookup=_fail,
        counter_mode=True,
    )
    assert rid == "common-3"


def test_derive_release_id_counter_mode_first_release():
    rid = cmd_project._derive_release_id(
        pkg_archs={},
        existing_releases=[],
        release_name="containers",
        versrel_lookup=lambda repo, arch, pkg: None,
        counter_mode=True,
    )
    assert rid == "containers-1"


def test_derive_release_id_without_server_package_errors_unless_counter_mode():
    with pytest.raises(SystemExit, match="percona-postgresql"):
        cmd_project._derive_release_id(
            pkg_archs={},
            existing_releases=[],
            release_name="17",
            versrel_lookup=lambda repo, arch, pkg: None,
        )


def test_rewrite_qa_project_refs_recurses_and_keeps_env_tokens():
    from percona_obs.cmd_project import _rewrite_qa_project_refs

    qa = [
        {
            "pipeline": "p",
            "parameters": {
                "OBS_PROJECT": "${OBS_ROOTPRJ}:ppg:staging:17:containers",
                "PLATFORMS": ["ppg:staging:17", "other"],
            },
        }
    ]
    out = _rewrite_qa_project_refs(qa, "ppg:staging:17", "ppg:releases:17")
    assert (
        out[0]["parameters"]["OBS_PROJECT"]
        == "${OBS_ROOTPRJ}:ppg:releases:17:containers"
    )
    assert out[0]["parameters"]["PLATFORMS"] == ["ppg:releases:17", "other"]
    assert qa[0]["parameters"]["PLATFORMS"][0] == "ppg:staging:17"  # input untouched


def test_write_release_tree_carries_rendered_qa_blocks(tmp_path, monkeypatch):
    import percona_obs.common as common

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    (tmp_path / "root/macros.yaml").write_text("- PG_VERSION: 17.11\n")
    (src / "containers" / "project.yaml").write_text(
        (src / "containers" / "project.yaml").read_text()
        + "qa:\n  - pipeline: p\n    parameters:\n"
        "      OBS_PROJECT: ${OBS_ROOTPRJ}:ppg:staging:17:containers\n"
        "      VERSION: ppg-%!{PG_VERSION}\n"
    )
    rel = tmp_path / "root/ppg/releases/17"
    _write_release_tree(
        rel,
        {"build": False, "repositories": []},
        src,
        "ppg:staging:17",
        "ppg:releases:17",
        "ppg",
        "17",
    )
    containers = yaml.safe_load((rel / "containers" / "project.yaml").read_text())
    assert containers["qa"][0]["parameters"] == {
        "OBS_PROJECT": "${OBS_ROOTPRJ}:ppg:releases:17:containers",
        "VERSION": "ppg-17.11",
    }
    tarballs = yaml.safe_load((rel / "tarballs" / "project.yaml").read_text())
    assert "qa" not in tarballs


def _service_xml(version: str) -> str:
    return (
        '<services><service name="obs_scm"><param name="url">https://x</param>'
        f'<param name="version">{version}</param></service></services>\n'
    )


def _pkg_with_qa(project_dir, name, qa_yaml, version=None):
    pkg = project_dir / name
    (pkg / "obs").mkdir(parents=True)
    (pkg / "obs" / "_service").write_text(
        _service_xml(version) if version else "<services/>\n"
    )
    (pkg / "package.yaml").write_text(qa_yaml)
    return pkg


_AUDIT_QA = "qa:\n  - pipeline: audit\n    parameters:\n      X: 1\n"


def test_mirror_qa_entries_appends_package_lanes(tmp_path, monkeypatch):
    import percona_obs.common as common
    from percona_obs.cmd_project import _mirror_qa_entries

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    (tmp_path / "root/macros.yaml").write_text("- PG_VERSION: 17.11\n")
    _pkg_with_qa(
        src,
        "percona-pg_tde",
        "qa:\n  - name: pg_tde\n    pipeline: tde-core-parallel\n    parameters:\n"
        "      OBS_PROJECT: ${OBS_ROOTPRJ}:ppg:staging:17\n      VERSION: ppg-%!{PG_VERSION}\n",
    )
    _pkg_with_qa(src, "percona-pgaudit", _AUDIT_QA)
    _pkg_with_qa(src, "percona-haproxy", "build:\n  RockyLinux_9: true\n")
    cfg = {
        "qa": [
            {"name": "server", "pipeline": "p", "parameters": {"A": "ppg:staging:17"}}
        ]
    }
    out = _mirror_qa_entries(
        cfg, src, "ppg:staging:17", "ppg:staging:17", "ppg:releases:17"
    )
    assert [e["name"] for e in out] == [
        "server",
        "percona-pg_tde.pg_tde",
        "percona-pgaudit.audit",
    ]
    assert out[0]["parameters"]["A"] == "ppg:releases:17"
    assert out[1]["parameters"] == {
        "OBS_PROJECT": "${OBS_ROOTPRJ}:ppg:releases:17",
        "VERSION": "ppg-17.11",
    }
    assert out[1]["pipeline"] == "tde-core-parallel"
    assert "package" not in out[0]
    assert out[1]["package"] == "percona-pg_tde"
    assert out[2]["package"] == "percona-pgaudit"


def test_mirror_qa_entries_none_when_nothing_and_package_only(tmp_path, monkeypatch):
    import percona_obs.common as common
    from percona_obs.cmd_project import _mirror_qa_entries

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    ids = ("ppg:staging:17", "ppg:staging:17", "ppg:releases:17")
    assert _mirror_qa_entries({}, src, *ids) is None
    _pkg_with_qa(src, "percona-pgaudit", _AUDIT_QA)
    out = _mirror_qa_entries({}, src, *ids)
    assert [e["name"] for e in out] == ["percona-pgaudit.audit"]


def test_mirror_qa_entries_rejects_duplicate_names(tmp_path, monkeypatch):
    import percona_obs.common as common
    from percona_obs.cmd_project import _mirror_qa_entries

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    _pkg_with_qa(src, "percona-pgaudit", _AUDIT_QA)
    cfg = {
        "qa": [
            {"name": "percona-pgaudit.audit", "pipeline": "p", "parameters": {"A": 1}}
        ]
    }
    with pytest.raises(SystemExit, match="percona-pgaudit.audit"):
        _mirror_qa_entries(
            cfg, src, "ppg:staging:17", "ppg:staging:17", "ppg:releases:17"
        )


def test_mirror_qa_entries_rejects_entry_without_name_or_pipeline(
    tmp_path, monkeypatch
):
    import percona_obs.common as common
    from percona_obs.cmd_project import _mirror_qa_entries

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    _pkg_with_qa(src, "percona-pgaudit", "qa:\n  - parameters:\n      X: 1\n")
    with pytest.raises(SystemExit):
        _mirror_qa_entries(
            {}, src, "ppg:staging:17", "ppg:staging:17", "ppg:releases:17"
        )


def test_mirror_qa_entries_follows_shared_symlinks(tmp_path, monkeypatch):
    import percona_obs.common as common
    from percona_obs.cmd_project import _mirror_qa_entries

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    shared = tmp_path / "root/ppg/staging/_shared"
    shared.mkdir(parents=True)
    _pkg_with_qa(shared, "percona-pgaudit", _AUDIT_QA)
    (src / "percona-pgaudit").symlink_to("../_shared/percona-pgaudit")
    out = _mirror_qa_entries(
        {}, src, "ppg:staging:17", "ppg:staging:17", "ppg:releases:17"
    )
    assert [e["name"] for e in out] == ["percona-pgaudit.audit"]


def test_write_release_tree_carries_package_lanes_into_subproject_mirror(
    tmp_path, monkeypatch
):
    import percona_obs.common as common

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    (tmp_path / "root/macros.yaml").write_text("- PG_VERSION: 17.11\n")
    _pkg_with_qa(
        src / "containers",
        "percona-postgresql-image",
        "qa:\n  - name: img\n    pipeline: img-p\n    parameters:\n"
        "      OBS_PROJECT: ${OBS_ROOTPRJ}:ppg:staging:17:containers\n",
    )
    rel = tmp_path / "root/ppg/releases/17"
    _write_release_tree(
        rel,
        {"build": False, "repositories": []},
        src,
        "ppg:staging:17",
        "ppg:releases:17",
        "ppg",
        "17",
    )
    containers = yaml.safe_load((rel / "containers" / "project.yaml").read_text())
    assert containers["qa"] == [
        {
            "name": "percona-postgresql-image.img",
            "package": "percona-postgresql-image",
            "pipeline": "img-p",
            "parameters": {"OBS_PROJECT": "${OBS_ROOTPRJ}:ppg:releases:17:containers"},
        }
    ]


def test_replace_changelog_section():
    from percona_obs.cmd_project import _replace_changelog_section

    text = "# Changelog\n\n## [18.6-1] - 2026-01-01\n\n### Added\n- a\n\n## [18.4-1] - 2025-12-01\n\n### Added\n- b\n"
    out = _replace_changelog_section(
        text, "18.6-1", "## [18.6-1] - 2026-02-02\n\n### Added\n- c\n"
    )
    assert "- a" not in out and "- c" in out and "- b" in out
    assert out.index("[18.6-1]") < out.index("[18.4-1]")
    # absent -> prepended above the first section
    out2 = _replace_changelog_section(text, "18.7-1", "## [18.7-1] - x\n")
    assert out2.index("[18.7-1]") < out2.index("[18.6-1]")


def test_resolve_source_commit_override_and_ancestor(monkeypatch):
    from percona_obs import cmd_project as cp

    monkeypatch.setattr(cp, "_is_ancestor_of_head", lambda sha: sha == "good")
    assert cp._resolve_source_commit("good", "https://github.com/o/r.git") == "good"
    with pytest.raises(SystemExit, match="not an ancestor of HEAD"):
        cp._resolve_source_commit("bad", "https://github.com/o/r.git")
    monkeypatch.setattr(cp, "last_synced_head_sha", lambda slug: "good")
    assert cp._resolve_source_commit(None, "https://github.com/o/r.git") == "good"
    with pytest.raises(SystemExit, match="PERCONA_OBS_PACKAGING_REPO"):
        cp._resolve_source_commit(None, "")


def test_open_release_is_refreshed_in_place(monkeypatch):
    from percona_obs import cmd_project as cp
    from percona_obs.release_record import ReleaseEntry

    entries = [ReleaseEntry("ppg/18.4-1"), ReleaseEntry("ppg/18.6-1", "old")]
    rid, new_entries, prev = cp._plan_release_entries(
        entries, None, lambda: "18.6-2", "ppg", "newsha", lambda t: False
    )
    assert rid == "18.6-1"
    assert new_entries == [
        ReleaseEntry("ppg/18.4-1"),
        ReleaseEntry("ppg/18.6-1", "newsha"),
    ]
    assert prev == "18.4-1"


def test_shipped_release_appends_next_id(monkeypatch):
    from percona_obs import cmd_project as cp
    from percona_obs.release_record import ReleaseEntry

    entries = [ReleaseEntry("ppg/18.6-1", "old")]
    rid, new_entries, prev = cp._plan_release_entries(
        entries, None, lambda: "18.6-2", "ppg", "newsha", lambda t: True
    )
    assert rid == "18.6-2"
    assert new_entries == [
        ReleaseEntry("ppg/18.6-1", "old"),
        ReleaseEntry("ppg/18.6-2", "newsha"),
    ]
    assert prev == "18.6-1"


def test_explicit_release_id_wins_over_refresh(monkeypatch):
    from percona_obs import cmd_project as cp
    from percona_obs.release_record import ReleaseEntry

    entries = [ReleaseEntry("ppg/18.6-1")]
    with pytest.raises(SystemExit, match="already present"):
        cp._plan_release_entries(
            entries, "18.6-1", lambda: "x", "ppg", "s", lambda t: False
        )
    rid, new_entries, _ = cp._plan_release_entries(
        entries, "18.6-9", lambda: "x", "ppg", "s", lambda t: False
    )
    assert rid == "18.6-9" and new_entries[-1] == ReleaseEntry("ppg/18.6-9", "s")


def test_tag_exists_on_remote(monkeypatch):
    from types import SimpleNamespace

    from percona_obs import cmd_project as cp

    monkeypatch.setattr(
        cp.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="abc\trefs/tags/t\n"),
    )
    assert cp._tag_exists_on_remote("u", "t") is True
    monkeypatch.setattr(
        cp.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=""),
    )
    assert cp._tag_exists_on_remote("u", "t") is False
    monkeypatch.setattr(
        cp.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )
    assert cp._tag_exists_on_remote("u", "t") is False


def test_mirror_qa_entries_do_not_bake_expected_versions(tmp_path, monkeypatch):
    import percona_obs.common as common
    from percona_obs.cmd_project import _mirror_qa_entries

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    _pkg_with_qa(
        src,
        "percona-pg_tde",
        "qa:\n  - name: pg_tde\n    pipeline: p\n    parameters:\n      A: 1\n",
    )
    cfg = {"qa": [{"name": "server", "pipeline": "p", "parameters": {"A": "x"}}]}
    out = _mirror_qa_entries(
        cfg, src, "ppg:staging:17", "ppg:staging:17", "ppg:releases:17"
    )
    assert all("EXPECTED_VERSIONS" not in e["parameters"] for e in out)
    assert "package" not in out[0]
    assert out[1]["name"] == "percona-pg_tde.pg_tde"
    assert out[1]["package"] == "percona-pg_tde"


def test_mirror_qa_entries_keep_explicit_expected_versions(tmp_path, monkeypatch):
    import percona_obs.common as common
    from percona_obs.cmd_project import _mirror_qa_entries

    src = _staging_tree(tmp_path)
    monkeypatch.setattr(common, "REPO_ROOT", tmp_path / "root")
    _pkg_with_qa(src, "percona-pgaudit", "build: {}\n", version="1.7.1")
    cfg = {
        "qa": [
            {
                "name": "server",
                "pipeline": "p",
                "parameters": {"EXPECTED_VERSIONS": "mine=1"},
            }
        ]
    }
    out = _mirror_qa_entries(
        cfg, src, "ppg:staging:17", "ppg:staging:17", "ppg:releases:17"
    )
    assert out[0]["parameters"]["EXPECTED_VERSIONS"] == "mine=1"


# ---------------------------------------------------------------------------
# _extract_upstream_info_from_service: macro-ised url/revision
# ---------------------------------------------------------------------------

_MACRO_SERVICE = """<services>
  <service name="obs_scm">
    <param name="scm">git</param>
    <param name="url">%!{PG_SOURCE_GIT_URL}</param>
    <param name="revision">%!{PG_SOURCE_GIT_REVISION}</param>
  </service>
</services>
"""

_PG_MACROS = """- PG_SOURCE_GIT_URL: https://github.com/percona/postgres.git
- PG_VERSION: 18.6
- PERCONA_PG_PATCH_VERSION: 1
- PG_SOURCE_GIT_REVISION: PSP-%!{PG_VERSION}.%!{PERCONA_PG_PATCH_VERSION}
"""


def _macro_service(tmp_path: Path, monkeypatch, with_macros: bool = True) -> Path:
    from percona_obs import common

    root = tmp_path / "root"
    major = root / "ppg" / "staging" / "18"
    obs = major / "percona-postgresql" / "obs"
    obs.mkdir(parents=True)
    service = obs / "_service"
    service.write_text(_MACRO_SERVICE, "utf-8")
    if with_macros:
        (major / "macros.yaml").write_text(_PG_MACROS, "utf-8")
    monkeypatch.setattr(common, "REPO_ROOT", root)
    return service


def test_extract_upstream_info_resolves_url_and_revision_macros(tmp_path, monkeypatch):
    service = _macro_service(tmp_path, monkeypatch)
    info = cmd_project._extract_upstream_info_from_service(service)
    assert info == ("https://github.com/percona/postgres.git", "PSP-18.6.1")
    assert info is not None
    assert (
        cmd_project._build_upstream_release_url(*info, "18.6.1")
        == "https://github.com/percona/postgres/releases/tag/PSP-18.6.1"
    )


def test_extract_upstream_info_unresolvable_url_macro_is_empty(tmp_path, monkeypatch):
    service = _macro_service(tmp_path, monkeypatch, with_macros=False)
    info = cmd_project._extract_upstream_info_from_service(service)
    assert info is not None
    assert info[0] == ""
    assert cmd_project._build_upstream_release_url(*info, "18.6.1") is None


def test_extract_upstream_info_explicit_macros_win(tmp_path, monkeypatch):
    service = _macro_service(tmp_path, monkeypatch)
    info = cmd_project._extract_upstream_info_from_service(
        service,
        {
            "PG_SOURCE_GIT_URL": "https://example.com/x.git",
            "PG_SOURCE_GIT_REVISION": "r1",
        },
    )
    assert info == ("https://example.com/x.git", "r1")


def test_extract_upstream_info_plain_service_unchanged(tmp_path):
    service = tmp_path / "_service"
    service.write_text(
        '<services><service name="obs_scm">'
        '<param name="url">https://github.com/o/r.git</param>'
        '<param name="revision">v1.0</param></service></services>',
        "utf-8",
    )
    assert cmd_project._extract_upstream_info_from_service(service) == (
        "https://github.com/o/r.git",
        "v1.0",
    )


# --- multi-instance CHANGELOG inputs (--also-profile) -----------------------


def _obs_data(**kw):
    base = dict(
        source_versions={},
        release_versions=None,
        source_container_pkgs={},
        release_container_pkgs={},
    )
    base.update(kw)
    return cmd_project._ReleaseObsData(**base)


def test_merge_release_obs_data_union_source_first_wins():
    boo = _obs_data(
        source_versions={"percona-postgresql": "18.6-1", "shared": "1.0-1"},
        release_versions={"percona-postgresql": "18.4-1", "h3 (extras)": "4.5.0-1"},
        source_container_pkgs={"img (ubi9)": {"pg": "18.6-1"}},
        release_container_pkgs={"img (ubi9)": {"pg": "18.4-1"}},
    )
    labs = _obs_data(
        source_versions={"h3 (extras)": "4.6.0-1", "shared": "9.9-1"},
        release_versions={"h3 (extras)": "9.9.9-1", "labs-only": "2.0-1"},
        source_container_pkgs={
            "img (ubi9)": {"pg": "other"},
            "img (ubi8)": {"pg": "18.6-1"},
        },
        release_container_pkgs={
            "img (ubi9)": {"pg": "other"},
            "img (ubi8)": {"pg": "18.4-1"},
        },
    )
    merged = cmd_project._merge_release_obs_data([boo, labs])
    assert merged.source_versions == {
        "percona-postgresql": "18.6-1",
        "shared": "1.0-1",
        "h3 (extras)": "4.6.0-1",
    }
    # h3's source comes from labs, so its release version does too.
    assert merged.release_versions == {
        "percona-postgresql": "18.4-1",
        "h3 (extras)": "9.9.9-1",
        "labs-only": "2.0-1",
    }
    # Same image on both instances: no clash error, first wins.
    assert merged.source_container_pkgs == {
        "img (ubi9)": {"pg": "18.6-1"},
        "img (ubi8)": {"pg": "18.6-1"},
    }
    assert merged.release_container_pkgs == {
        "img (ubi9)": {"pg": "18.4-1"},
        "img (ubi8)": {"pg": "18.4-1"},
    }


def test_merge_release_obs_data_release_versions_none_rules():
    assert (
        cmd_project._merge_release_obs_data([_obs_data(), _obs_data()]).release_versions
        is None
    )
    merged = cmd_project._merge_release_obs_data(
        [_obs_data(), _obs_data(release_versions={"a": "1-1"})]
    )
    assert merged.release_versions == {"a": "1-1"}
    merged = cmd_project._merge_release_obs_data(
        [_obs_data(release_versions={}), _obs_data()]
    )
    assert merged.release_versions == {}


def test_changelog_skips_removed_when_pkg_still_in_tree(tmp_path, capsys):
    src = tmp_path / "staging18"
    _write_obs_service(
        src / "extras" / "h3" / "obs" / "_service",
        "https://github.com/uber/h3.git",
    )
    section = cmd_project._build_changelog_section(
        "18.6-1",
        {"percona-postgresql": "18.6-1"},
        {"percona-postgresql": "18.4-1", "h3 (extras)": "4.5.0-1"},
        src,
    )
    assert "### Removed" not in section
    assert "h3 (extras)" not in section
    err = capsys.readouterr().err
    assert (
        "warning: h3 (extras): not found on any queried OBS instance but still "
        "in the tree; not reported as removed"
    ) in err


def test_changelog_reports_removed_when_pkg_gone_from_tree(tmp_path, capsys):
    src = tmp_path / "staging18"
    (src / "extras").mkdir(parents=True)
    section = cmd_project._build_changelog_section(
        "18.6-1",
        {"percona-postgresql": "18.6-1"},
        {"percona-postgresql": "18.4-1", "h3 (extras)": "4.5.0-1"},
        src,
    )
    assert "### Removed" in section
    assert "- h3 (extras): removed (was 4.5.0)" in section
    assert "not reported as removed" not in capsys.readouterr().err


def test_collect_release_obs_data_single_instance(tmp_path, monkeypatch):
    src = _staging_tree(tmp_path)
    versions = {
        "R:ppg:staging:17": {"percona-postgresql17": "17.11-1"},
        "R:ppg:staging:17:tarballs": {"tarball": "17.11-1"},
        "R:ppg:releases:17": {"percona-postgresql17": "17.10-1"},
        "R:ppg:releases:17:tarballs": {"tarball": "17.10-1"},
    }
    calls: list = []

    def fake_versions(apiurl, prj):
        calls.append((apiurl, prj))
        return dict(versions.get(prj, {}))

    monkeypatch.setattr(cmd_project, "_fetch_project_pkg_versions", fake_versions)
    monkeypatch.setattr(cmd_project, "_obs_project_exists", lambda a, p: True)
    monkeypatch.setattr(
        cmd_project,
        "_fetch_subproject_container_pkgs",
        lambda a, sub, root, parent: {f"img ({sub.rsplit(':', 1)[-1]})": {"pg": sub}},
    )
    monkeypatch.setattr(
        cmd_project,
        "_fetch_obs_subproject_names",
        lambda a, p: {f"{p}:containers"},
    )

    data = cmd_project._collect_release_obs_data(
        "http://obs",
        "R",
        "ppg:staging:17",
        "ppg:releases:17",
        ["tarballs"],
        ["containers"],
    )
    assert data.source_versions == {
        "percona-postgresql17": "17.11-1",
        "tarball (tarballs)": "17.11-1",
    }
    assert data.release_versions == {
        "percona-postgresql17": "17.10-1",
        "tarball (tarballs)": "17.10-1",
    }
    assert data.source_container_pkgs == {
        "img (containers)": {"pg": "R:ppg:staging:17:containers"}
    }
    assert data.release_container_pkgs == {
        "img (containers)": {"pg": "R:ppg:releases:17:containers"}
    }
    assert all(a == "http://obs" for a, _ in calls)


def test_collect_release_obs_data_release_project_missing(tmp_path, monkeypatch):
    src = _staging_tree(tmp_path)
    monkeypatch.setattr(
        cmd_project, "_fetch_project_pkg_versions", lambda a, p: {"x": "1-1"}
    )
    monkeypatch.setattr(cmd_project, "_obs_project_exists", lambda a, p: False)
    monkeypatch.setattr(
        cmd_project, "_fetch_subproject_container_pkgs", lambda a, s, r, p: {}
    )
    monkeypatch.setattr(cmd_project, "_fetch_obs_subproject_names", lambda a, p: set())
    data = cmd_project._collect_release_obs_data(
        "http://obs",
        "R",
        "ppg:staging:17",
        "ppg:releases:17",
        [],
        ["containers"],
    )
    assert data.release_versions is None
    assert data.source_versions == {"x": "1-1"}


def test_also_profile_cli_option():
    from percona_obs.cli import build_parser

    args = build_parser().parse_args(
        [
            "project",
            "release",
            "ppg:staging:18",
            "--also-profile",
            "labsmain",
            "--also-profile",
            "other",
        ]
    )
    assert args.also_profiles == ["labsmain", "other"]
    args = build_parser().parse_args(["project", "release", "ppg:staging:18"])
    assert args.also_profiles == []


def test_merge_release_obs_data_pairs_release_with_source_instance(tmp_path):
    # Real h3 shape: boo's release project holds a stale copy, the source
    # (and the current release) live on labs only.
    boo = _obs_data(source_versions={}, release_versions={"h3 (extras)": "4.4.0-1"})
    labs = _obs_data(
        source_versions={"h3 (extras)": "4.5.0-1"},
        release_versions={"h3 (extras)": "4.5.0-1"},
    )
    merged = cmd_project._merge_release_obs_data([boo, labs])
    assert merged.source_versions == {"h3 (extras)": "4.5.0-1"}
    assert merged.release_versions == {"h3 (extras)": "4.5.0-1"}
    src = tmp_path / "staging18"
    src.mkdir()
    section = cmd_project._build_changelog_section(
        "18.6-1", merged.source_versions, merged.release_versions, src
    )
    assert "h3 (extras)" not in section


def test_merge_release_obs_data_source_owner_falls_back_to_other_instance():
    # The owning instance has no release entry: the previous release lives on
    # another instance, so its value is used.
    boo = _obs_data(source_versions={}, release_versions={"h3 (extras)": "4.4.0-1"})
    labs = _obs_data(source_versions={"h3 (extras)": "4.5.0-1"}, release_versions={})
    merged = cmd_project._merge_release_obs_data([boo, labs])
    assert merged.release_versions == {"h3 (extras)": "4.4.0-1"}


def test_merge_release_obs_data_fallback_yields_update_line(tmp_path):
    boo = _obs_data(source_versions={}, release_versions={"h3 (extras)": "4.4.0-1"})
    labs = _obs_data(source_versions={"h3 (extras)": "4.5.0-1"}, release_versions=None)
    merged = cmd_project._merge_release_obs_data([boo, labs])
    section = cmd_project._build_changelog_section(
        "17.11-2", merged.source_versions, merged.release_versions, tmp_path
    )
    assert "- h3 (extras): update upstream version 4.5.0" in section


def test_merge_release_obs_data_removal_candidate_first_wins():
    a = _obs_data(release_versions={"gone": "1.0-1"})
    b = _obs_data(release_versions={"gone": "2.0-1"})
    merged = cmd_project._merge_release_obs_data([a, b])
    assert merged.source_versions == {}
    assert merged.release_versions == {"gone": "1.0-1"}


def test_merge_release_obs_data_pairs_container_lists():
    boo = _obs_data(release_container_pkgs={"img (ubi9)": {"pg": "stale"}})
    labs = _obs_data(
        source_container_pkgs={"img (ubi9)": {"pg": "18.6-1"}},
        release_container_pkgs={"img (ubi9)": {"pg": "18.4-1"}},
    )
    other = _obs_data(release_container_pkgs={"old (ubi8)": {"pg": "1"}})
    merged = cmd_project._merge_release_obs_data([boo, labs, other])
    assert merged.source_container_pkgs == {"img (ubi9)": {"pg": "18.6-1"}}
    assert merged.release_container_pkgs == {
        "img (ubi9)": {"pg": "18.4-1"},
        "old (ubi8)": {"pg": "1"},
    }


def test_fetch_project_pkg_versions_skips_repos_without_binaries(monkeypatch):
    # Release projects report every repo "disabled", so the preferred
    # (repo, arch) can be a repo the package never built in.
    monkeypatch.setattr(
        cmd_project, "_fetch_obs_package_names", lambda a, p: {"gdal38", "pg"}
    )
    monkeypatch.setattr(
        cmd_project,
        "_fetch_all_pkg_archs",
        lambda a, p: {"gdal38": ("Debian_13", "x86_64"), "pg": ("Debian_13", "x86_64")},
    )
    monkeypatch.setattr(
        cmd_project,
        "_fetch_all_pkg_repo_archs",
        lambda a, p: {
            "gdal38": [("Debian_13", "x86_64"), ("RockyLinux_8", "x86_64")],
            "pg": [("Debian_13", "x86_64"), ("RockyLinux_8", "x86_64")],
        },
    )
    binaries = {
        ("RockyLinux_8", "gdal38"): "3.8.5-1.3",
        ("Debian_13", "pg"): "17.11-1.1",
        ("RockyLinux_8", "pg"): "17.11-9.9",
    }
    monkeypatch.setattr(
        cmd_project,
        "_fetch_pkg_versrel",
        lambda a, p, repo, arch, pkg: binaries.get((repo, pkg)),
    )
    assert cmd_project._fetch_project_pkg_versions("http://obs", "prj") == {
        "gdal38": "3.8.5-1.3",
        "pg": "17.11-1.1",
    }


def test_derive_release_id_nested_counts_own_tags():
    rid = cmd_project._derive_release_id(
        pkg_archs={"percona-postgresql": ("UBI_9", "x86_64")},
        existing_releases=[
            "ppg/extras-18.6-6",
            "ppg/extras-18.6-7",
            "ppg/extras-18.5-2",
        ],
        release_name="18-extras",
        versrel_lookup=lambda repo, arch, pkg: "18.6-1.1",
        major="18",
        prefix="extras-",
        parent_releases=["ppg/18.6-1", "ppg/18.6-2"],
    )
    assert rid == "extras-18.6-8"


def test_derive_release_id_nested_first_release_continues_parent():
    rid = cmd_project._derive_release_id(
        pkg_archs={"percona-postgresql": ("UBI_9", "x86_64")},
        existing_releases=[],
        release_name="18-extras",
        versrel_lookup=lambda repo, arch, pkg: "18.6-1.1",
        major="18",
        prefix="extras-",
        parent_releases=["ppg/18.5-1", "ppg/18.6-1", "ppg/18.6-2"],
    )
    assert rid == "extras-18.6-3"


def test_derive_release_id_nested_new_minor_starts_at_one():
    rid = cmd_project._derive_release_id(
        pkg_archs={"percona-postgresql": ("UBI_9", "x86_64")},
        existing_releases=["ppg/extras-18.6-6"],
        release_name="18-extras",
        versrel_lookup=lambda repo, arch, pkg: "18.7-1.1",
        major="18",
        prefix="extras-",
        parent_releases=["ppg/18.7-1"],
    )
    assert rid == "extras-18.7-1"


def test_derive_release_id_nested_without_parent_record():
    rid = cmd_project._derive_release_id(
        pkg_archs={"percona-postgresql": ("UBI_9", "x86_64")},
        existing_releases=[],
        release_name="16-tde",
        versrel_lookup=lambda repo, arch, pkg: "16.15-1.1",
        major="16",
        prefix="tde-",
        parent_releases=None,
    )
    assert rid == "tde-16.15-1"


def test_derive_release_id_counter_mode_uses_counter_name():
    rid = cmd_project._derive_release_id(
        pkg_archs={},
        existing_releases=["ppg/common-upgrade-1"],
        release_name="common-upgrade",
        versrel_lookup=lambda repo, arch, pkg: None,
        counter_mode=True,
        prefix="upgrade-",
    )
    assert rid == "common-upgrade-2"


def _release_args(project):
    return argparse.Namespace(
        project=project,
        rootprj="R",
        apiurl="http://obs",
        release_name=None,
        release_id=None,
        env_overrides=None,
        source_commit=None,
        also_profiles=None,
        no_cve_scan=True,
    )


def test_project_release_refuses_bundled_child(tmp_path, monkeypatch):
    _staging_tree(tmp_path)
    monkeypatch.setattr(cmd_project, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(
        cmd_project,
        "resolve_project_path",
        lambda pid: tmp_path / "root" / Path(*pid.split(":")),
    )
    with pytest.raises(SystemExit, match="part of release unit ppg:staging:17"):
        cmd_project.cmd_project_release(_release_args("ppg:staging:17:containers"))


def test_project_release_refuses_empty_unit(tmp_path, monkeypatch):
    root = tmp_path / "root"
    common_dir = root / "ppg/staging/common"
    (common_dir / "tools" / "percona-haproxy" / "obs").mkdir(parents=True)
    (common_dir / "project.yaml").write_text("title: c\n")
    (common_dir / "tools" / "project.yaml").write_text("title: t\n")
    monkeypatch.setattr(cmd_project, "REPO_ROOT", root)
    monkeypatch.setattr(
        cmd_project, "resolve_project_path", lambda pid: root / Path(*pid.split(":"))
    )
    with pytest.raises(
        SystemExit, match="nothing to release.*ppg:staging:common:tools"
    ):
        cmd_project.cmd_project_release(_release_args("ppg:staging:common"))


def test_shipped_tags_drops_open_last_entry():
    tags = ["ppg/18.6-1", "ppg/18.6-2"]
    assert cmd_project._shipped_tags(tags, lambda t: t != "ppg/18.6-2") == [
        "ppg/18.6-1"
    ]


def test_shipped_tags_keeps_existing_last_entry():
    tags = ["ppg/18.6-1", "ppg/18.6-2"]
    assert cmd_project._shipped_tags(tags, lambda t: True) == tags


def test_shipped_tags_empty():
    assert cmd_project._shipped_tags([], lambda t: pytest.fail("no lookup")) == []


_PARENT = ["ppg/18.5-1", "ppg/18.6-1", "ppg/18.6-2"]


def test_first_nested_id_allowed_above_parent_count():
    cmd_project._check_first_nested_release_id("extras-18.6-3", "extras-", [], _PARENT)


def test_first_nested_id_refused_when_reusing_parent_number():
    with pytest.raises(SystemExit, match="lowest allowed id is extras-18.6-3"):
        cmd_project._check_first_nested_release_id(
            "extras-18.6-2", "extras-", [], _PARENT
        )


def test_first_nested_id_other_shape_left_alone():
    cmd_project._check_first_nested_release_id("extras-hotfix", "extras-", [], _PARENT)
    cmd_project._check_first_nested_release_id("18.6-1", "extras-", [], _PARENT)


def test_first_nested_id_without_parent_record_or_with_own_tags():
    cmd_project._check_first_nested_release_id("extras-18.6-1", "extras-", [], None)
    cmd_project._check_first_nested_release_id(
        "extras-18.6-1", "extras-", ["ppg/extras-18.5-1"], _PARENT
    )
    cmd_project._check_first_nested_release_id("18.6-1", "", [], _PARENT)


def test_confirm_release_yes_never_prompts(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("input() must not be called with --yes")

    monkeypatch.setattr("builtins.input", boom)
    cmd_project._confirm_release(True, True)


def test_confirm_release_prompts_without_yes(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    cmd_project._confirm_release(False, False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    with pytest.raises(SystemExit, match="Aborted"):
        cmd_project._confirm_release(False, False)


def test_release_parser_accepts_yes():
    from percona_obs.cli import build_parser

    ns = build_parser().parse_args(["project", "release", "ppg:staging:18", "--yes"])
    assert ns.yes is True


# --- --also-profile instance selection --------------------------------------


def _also_setup(tmp_path, monkeypatch, in_slice, existing):
    """Patch the profile, slice and OBS lookups of ``_also_instance``.

    *in_slice*: directory names of the unit members with a package in the
    profile's slice;
    *existing*: OBS project names that exist on the instance.
    """
    queried: list[str] = []
    monkeypatch.setattr(
        cmd_project,
        "_load_profile",
        lambda name: {"apiurl": "http://labs", "rootprj": "L"},
    )
    monkeypatch.setattr(cmd_project, "_load_profile_env", lambda name: {})
    monkeypatch.setattr(cmd_project, "_load_profile_filter", lambda name: "FILTER")

    def fake_members(source_path, project, env, repo_filter=None):
        assert repo_filter == "FILTER"
        return [
            m
            for m, path in cmd_project.release_unit_members(source_path, project)
            if path.name in in_slice
        ]

    def fake_exists(apiurl, project):
        queried.append(project)
        return project in existing

    monkeypatch.setattr(cmd_project, "unit_members_in_slice", fake_members)
    monkeypatch.setattr(cmd_project, "_obs_project_exists", fake_exists)
    return queried


def test_also_instance_skipped_when_unit_out_of_slice(tmp_path, monkeypatch, capsys):
    _staging_tree(tmp_path)
    queried = _also_setup(tmp_path, monkeypatch, in_slice=set(), existing=set())
    src = tmp_path / "root/ppg/staging/17"
    assert cmd_project._also_instance("labs", src, "ppg:staging:17") is None
    assert queried == []
    assert "also: labs skipped" in capsys.readouterr().out


def test_also_instance_in_slice_and_present(tmp_path, monkeypatch):
    _staging_tree(tmp_path)
    queried = _also_setup(
        tmp_path,
        monkeypatch,
        in_slice={"17", "containers"},
        existing={"L:ppg:staging:17"},
    )
    src = tmp_path / "root/ppg/staging/17"
    assert cmd_project._also_instance("labs", src, "ppg:staging:17") == (
        "http://labs",
        "L",
    )
    assert queried == ["L:ppg:staging:17"]


def test_also_instance_in_slice_but_missing_is_an_error(tmp_path, monkeypatch):
    _staging_tree(tmp_path)
    _also_setup(tmp_path, monkeypatch, in_slice={"17"}, existing=set())
    src = tmp_path / "root/ppg/staging/17"
    with pytest.raises(SystemExit, match="L:ppg:staging:17 not found on http://labs"):
        cmd_project._also_instance("labs", src, "ppg:staging:17")


def test_also_instance_only_bundled_child_in_slice(tmp_path, monkeypatch):
    _staging_tree(tmp_path)
    queried = _also_setup(
        tmp_path,
        monkeypatch,
        in_slice={"containers"},
        existing={"L:ppg:staging:17:containers"},
    )
    src = tmp_path / "root/ppg/staging/17"
    assert cmd_project._also_instance("labs", src, "ppg:staging:17") == (
        "http://labs",
        "L",
    )
    assert queried == ["L:ppg:staging:17:containers"]


def test_server_package_instance_takes_first_instance_with_the_server(monkeypatch):
    archs = {
        "B:ppg:staging:18:extras": {},
        "L:ppg:staging:18:extras": {"percona-postgresql": ("UBI_9", "x86_64")},
    }
    monkeypatch.setattr(
        cmd_project, "_fetch_all_pkg_archs", lambda apiurl, prj: archs[prj]
    )
    got = cmd_project._server_package_instance(
        [("http://boo", "B"), ("http://labs", "L")], "ppg:staging:18:extras", "18"
    )
    assert got == (
        "http://labs",
        "L:ppg:staging:18:extras",
        {"percona-postgresql": ("UBI_9", "x86_64")},
    )


def test_server_package_instance_prefers_the_main_instance(monkeypatch):
    monkeypatch.setattr(
        cmd_project,
        "_fetch_all_pkg_archs",
        lambda apiurl, prj: {"percona-postgresql18": (apiurl, "x86_64")},
    )
    got = cmd_project._server_package_instance(
        [("http://boo", "B"), ("http://labs", "L")], "ppg:staging:18", "18"
    )
    assert got[:2] == ("http://boo", "B:ppg:staging:18")


def test_server_package_instance_without_server_is_the_main_instance(monkeypatch):
    monkeypatch.setattr(cmd_project, "_fetch_all_pkg_archs", lambda apiurl, prj: {})
    got = cmd_project._server_package_instance(
        [("http://boo", "B"), ("http://labs", "L")],
        "ppg:staging:common:upgrade",
        "common",
    )
    assert got == ("http://boo", "B:ppg:staging:common:upgrade", {})


# --- concurrent CHANGELOG lookups -------------------------------------------


def test_fetch_project_pkg_versions_independent_of_completion_order(monkeypatch):
    import time

    names = [f"pkg{i:02d}" for i in range(20)]
    monkeypatch.setattr(
        cmd_project, "_fetch_obs_package_names", lambda a, p: set(names)
    )
    monkeypatch.setattr(
        cmd_project,
        "_fetch_all_pkg_archs",
        lambda a, p: {n: ("R", "x86_64") for n in names},
    )
    monkeypatch.setattr(cmd_project, "_fetch_all_pkg_repo_archs", lambda a, p: {})

    def versrel(a, p, repo, arch, pkg):
        # the first packages answer last
        time.sleep(0.002 * (20 - int(pkg[3:])))
        return None if pkg == "pkg07" else f"1.{int(pkg[3:])}-1"

    monkeypatch.setattr(cmd_project, "_fetch_pkg_versrel", versrel)
    got = cmd_project._fetch_project_pkg_versions("http://obs", "prj")
    assert list(got) == [n for n in names if n != "pkg07"]
    assert got["pkg19"] == "1.19-1" and "pkg07" not in got


def test_fetch_subproject_container_pkgs_keeps_package_order(monkeypatch):
    import time

    monkeypatch.setattr(
        cmd_project,
        "_fetch_obs_package_names",
        lambda a, p: {"img-a", "img-b", "notimg"},
    )
    monkeypatch.setattr(
        cmd_project,
        "_fetch_all_pkg_repo_archs",
        lambda a, p: {n: [("ubi9", "x86_64")] for n in ("img-a", "img-b", "notimg")},
    )
    monkeypatch.setattr(
        cmd_project,
        "_detect_obs_container_info",
        lambda a, p, pkg: None if pkg == "notimg" else object(),
    )

    def packages(a, p, repo, arch, pkg, rootprj):
        time.sleep(0.02 if pkg == "img-a" else 0)
        return {"pg": pkg}

    monkeypatch.setattr(cmd_project, "_fetch_build_container_packages", packages)
    monkeypatch.setattr(
        cmd_project, "_container_changelog_label", lambda prj, repo, parent: repo
    )
    got = cmd_project._fetch_subproject_container_pkgs("http://obs", "prj", "R")
    assert list(got.items()) == [
        ("img-a (ubi9)", {"pg": "img-a"}),
        ("img-b (ubi9)", {"pg": "img-b"}),
    ]


def test_collect_release_obs_data_all_keeps_instance_order(monkeypatch):
    import time

    def collect(apiurl, rootprj, *a):
        time.sleep(0.03 if apiurl == "http://boo" else 0)
        return _obs_data(source_versions={"from": apiurl})

    monkeypatch.setattr(cmd_project, "_collect_release_obs_data", collect)
    parts = cmd_project._collect_release_obs_data_all(
        [("http://boo", "B"), ("http://labs", "L")], "p", "r", [], []
    )
    assert [p.source_versions["from"] for p in parts] == ["http://boo", "http://labs"]


def test_collect_release_obs_data_all_propagates_a_failure(monkeypatch):
    def collect(apiurl, rootprj, *a):
        if apiurl == "http://labs":
            raise SystemExit("error: container image keys collide")
        return _obs_data()

    monkeypatch.setattr(cmd_project, "_collect_release_obs_data", collect)
    with pytest.raises(SystemExit, match="collide"):
        cmd_project._collect_release_obs_data_all(
            [("http://boo", "B"), ("http://labs", "L")], "p", "r", [], []
        )


def test_changelog_splits_version_and_packaging_updates(tmp_path):
    section = cmd_project._build_changelog_section(
        "17.12-2",
        {
            "percona-credcheck": "6.0-1.2",
            "percona-pgaudit": "17.2-2.1",
            "etcd": "3.5.35-4.2",
        },
        {
            "percona-credcheck": "5.0-5.1",
            "percona-pgaudit": "17.2-1.4",
            "etcd": "3.5.35-4.1",
        },
        tmp_path,
        packaging_notes={
            "percona-pgaudit": ["  - PG-2955 fix ([#310](https://x/pull/310))"]
        },
    )
    changed = section.split("### Changed")[1]
    assert changed.index("#### Version updates") < changed.index(
        "#### Packaging updates"
    )
    assert "- percona-credcheck: update upstream version 6.0" in changed
    assert (
        "- percona-pgaudit: 17.2-1 → 17.2-2\n"
        "  - PG-2955 fix ([#310](https://x/pull/310))"
    ) in changed
    assert "etcd" not in section


def test_changelog_packaging_line_without_notes(tmp_path):
    section = cmd_project._build_changelog_section(
        "17.12-2", {"etcd": "3.5.35-5.1"}, {"etcd": "3.5.35-4.9"}, tmp_path
    )
    assert "#### Version updates" not in section
    assert "#### Packaging updates\n- etcd: 3.5.35-4 → 3.5.35-5\n" in section


def test_changelog_rebuild_only(tmp_path):
    section = cmd_project._build_changelog_section(
        "17.11-4",
        {"etcd": "3.5.35-4.2"},
        {"etcd": "3.5.35-4.1"},
        tmp_path,
        source_container_pkgs={"img (ubi9)": {"gosu": "1.19-4.4.el9"}},
        release_container_pkgs={"img (ubi9)": {"gosu": "1.19-4.3.el9"}},
        prev_release_id="17.11-3",
    )
    assert "### Changed\n- Rebuild only: no version or packaging changes.\n" in section
    assert "### Added" not in section
    assert "img (ubi9)" not in section
    assert "####" not in section


def test_changelog_container_entries_list_version_items_only(tmp_path):
    section = cmd_project._build_changelog_section(
        "17.12-1",
        {"percona-postgresql": "17.12-1.1"},
        {"percona-postgresql": "17.11-8.3"},
        tmp_path,
        source_container_pkgs={
            "img (ubi9)": {
                "percona-credcheck17": "6.0-1.3.el9",
                "percona-pgaudit17": "17.1-6.3.el9",
                "gosu": "1.19-5.4.el9",
                "curl": "8.23.0-3.1.el9",
            }
        },
        release_container_pkgs={
            "img (ubi9)": {
                "percona-credcheck17": "5.0-5.1.el9",
                "percona-pgaudit17": "17.1-5.7.el9",
                "gosu": "1.19-5.3.el9",
                "llvm": "21.1.8-1.6.el9",
            }
        },
        prev_release_id="17.11-5",
    )
    header = "- img [container image]: update image 17.11-5 → 17.12-1"
    assert section.count(header) == 1
    assert "  - [ubi9] added: curl 8.23.0" in section
    assert "  - [ubi9] updated: percona-credcheck17 5.0 → 6.0" in section
    assert "  - [ubi9] removed: llvm" in section
    # A repackaged or rebuilt package of an image is not listed.
    assert "percona-pgaudit17" not in section
    assert "gosu" not in section
    assert "repackaged" not in section
    assert "#### Packaging updates" not in section


def test_packaging_changed_keys():
    assert cmd_project._packaging_changed_keys(
        {"a": "1.0-2.1", "b": "2.0-1.1", "c": "1.0-1.2", "new": "1.0-1.1"},
        {"a": "1.0-1.9", "b": "1.0-1.1", "c": "1.0-1.1"},
    ) == ["a"]
    assert cmd_project._packaging_changed_keys({"a": "1.0-2.1"}, None) == []


def test_changelog_no_rebuild_only_line_when_packages_added(tmp_path):
    section = cmd_project._build_changelog_section(
        "17.12-1", {"newpkg": "1.0-1.1"}, {}, tmp_path
    )
    assert "- newpkg: add upstream version 1.0" in section
    assert "Rebuild only" not in section
    assert section.rstrip("\n").endswith("### Changed")


def _notes_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(cmd_project, "_REPO_DIR", tmp_path)
    src = tmp_path / "root" / "ppg" / "staging" / "17"
    (tmp_path / "root" / "ppg" / "_shared" / "percona-pgaudit").mkdir(parents=True)
    src.mkdir(parents=True)
    (src / "percona-pgaudit").symlink_to("../../_shared/percona-pgaudit")
    (src / "extras" / "h3").mkdir(parents=True)
    return src


def test_packaging_notes_paths_and_lines(tmp_path, monkeypatch):
    src = _notes_tree(tmp_path, monkeypatch)
    calls = []

    def run_git(args):
        calls.append(args)
        return (
            ("a" * 40 + "\x00fix it\x1e")
            if "root/ppg/_shared/percona-pgaudit" in args
            else ""
        )

    notes = cmd_project._packaging_notes(
        ["h3 (extras)", "percona-pgaudit"],
        src,
        "PREV",
        "NEW",
        "o/r",
        run_git=run_git,
        pr_lookup=lambda sha: (5, "https://github.com/o/r/pull/5"),
    )
    assert notes == {
        "h3 (extras)": [
            "  - no package-level commits (shared macro or tooling change)"
        ],
        "percona-pgaudit": ["  - fix it ([#5](https://github.com/o/r/pull/5))"],
    }
    assert calls[0][-2:] == ["--", "root/ppg/staging/17/extras/h3"]
    assert calls[1][-3:] == [
        "--",
        "root/ppg/staging/17/percona-pgaudit",
        "root/ppg/_shared/percona-pgaudit",
    ]
    assert calls[0][4] == "PREV..NEW"


def test_packaging_notes_follows_local_aggregate(tmp_path, monkeypatch):
    src = _notes_tree(tmp_path, monkeypatch)
    root = tmp_path / "root"
    monkeypatch.setattr(cmd_project, "REPO_ROOT", root)
    (root / "ppg" / "staging" / "common" / "tools" / "percona-patroni").mkdir(
        parents=True
    )
    shared = root / "ppg" / "staging" / "_shared" / "percona-patroni" / "obs"
    shared.mkdir(parents=True)
    (shared / "_aggregate").write_text(
        "<aggregatelist>"
        '<aggregate project="${OBS_ROOTPRJ}:ppg:%!{OBS_PROJECT_TIER}:common:tools">'
        "<package>percona-patroni</package></aggregate></aggregatelist>"
    )
    (src / "percona-patroni").symlink_to("../_shared/percona-patroni")
    calls = []

    def run_git(args):
        calls.append(args[args.index("--") + 1 :])
        return ""

    cmd_project._packaging_notes(
        ["percona-patroni"], src, "PREV", "NEW", "o/r", run_git=run_git
    )
    assert calls == [
        [
            "root/ppg/staging/17/percona-patroni",
            "root/ppg/staging/_shared/percona-patroni",
            "root/ppg/staging/common/tools/percona-patroni",
        ]
    ]


def test_packaging_notes_none_without_previous_commit(tmp_path, monkeypatch):
    src = _notes_tree(tmp_path, monkeypatch)
    assert (
        cmd_project._packaging_notes(["percona-pgaudit"], src, None, "NEW", "o/r")
        is None
    )


def test_packaging_notes_lookup_failure_warns_once(tmp_path, monkeypatch, capsys):
    src = _notes_tree(tmp_path, monkeypatch)
    lookups = []

    def boom(sha):
        lookups.append(sha)
        raise SystemExit("error: gh api failed")

    notes = cmd_project._packaging_notes(
        ["percona-pgaudit"],
        src,
        "PREV",
        "NEW",
        "o/r",
        run_git=lambda args: "a" * 40 + "\x00one\x1e" + "b" * 40 + "\x00two\x1e",
        pr_lookup=boom,
    )
    assert notes == {"percona-pgaudit": ["  - one", "  - two"]}
    assert len(lookups) == 1
    assert capsys.readouterr().err.count("warning:") == 1


def test_previous_source_commit_on_refresh():
    from percona_obs.release_record import ReleaseEntry

    entries = [
        ReleaseEntry("ppg/17.12-1", "aaa"),
        ReleaseEntry("ppg/17.12-2", "bbb"),  # the open entry being refreshed
    ]
    assert cmd_project._previous_source_commit(entries) == "aaa"
    assert cmd_project._previous_source_commit(entries[:1]) is None
    assert (
        cmd_project._previous_source_commit(
            [ReleaseEntry("ppg/17.11-1"), ReleaseEntry("ppg/17.12-1", "ccc")]
        )
        is None
    )


def _dash_fetcher(by_project):
    import json
    from urllib.parse import parse_qs, urlparse

    seen = []

    def fetcher(url):
        q = parse_qs(urlparse(url).query)
        seen.append((q["project"][0], q["package"][0]))
        return json.dumps(by_project.get(q["project"][0], []))

    return fetcher, seen


_FINDING = {
    "id": "CVE-1",
    "pkg": "zlib",
    "installed": "1.2-1.el9",
    "fixed": "",
    "severity": "HIGH",
}
_PKGS = {"img (ubi9)": {"gosu": "1.19-5.4.el9"}}


def test_image_cve_security_lines_diff(capsys):
    fetcher, seen = _dash_fetcher(
        {
            "ppg:releases:17:containers": [
                {"repo": "ubi9", "arch": "x86_64", "findings": [_FINDING]}
            ],
            "ppg:staging:17:containers": [
                {"repo": "ubi9", "arch": "x86_64", "scanned_at": "2026-11-23T11:09:04Z"}
            ],
        }
    )
    lines = cmd_project._image_cve_security_lines(
        "ppg:staging:17",
        "ppg:releases:17",
        ["containers"],
        _PKGS,
        _PKGS,
        "https://dash.example",
        fetcher=fetcher,
    )
    assert lines == [
        "- img [container image]: fixes 1 HIGH CVE\n  - [ubi9] zlib 1.2-1.el9: CVE-1"
    ]
    assert sorted(seen) == [
        ("ppg:releases:17:containers", "img"),
        ("ppg:staging:17:containers", "img"),
    ]
    assert "2026-11-23T11:09:04Z" in capsys.readouterr().out


def test_image_cve_security_lines_url_unset():
    assert cmd_project._image_cve_security_lines(
        "ppg:staging:17", "ppg:releases:17", ["containers"], _PKGS, _PKGS, None
    ) == ["- Container image CVEs not scanned (OBS_DASHBOARD_URL not set)."]


def test_image_cve_security_lines_no_common_images_no_request():
    def fetcher(url):
        raise AssertionError("no request expected")

    assert (
        cmd_project._image_cve_security_lines(
            "ppg:staging:17",
            "ppg:releases:17",
            ["containers"],
            _PKGS,
            {},
            "https://dash.example",
            fetcher=fetcher,
        )
        == []
    )


def test_image_cve_security_lines_dashboard_error(capsys):
    def fetcher(url):
        raise OSError("connection refused")

    lines = cmd_project._image_cve_security_lines(
        "ppg:staging:17",
        "ppg:releases:17",
        ["containers"],
        _PKGS,
        _PKGS,
        "https://dash.example",
        fetcher=fetcher,
    )
    assert lines == [
        "- Container image CVEs not scanned (dashboard error: connection refused)"
    ]
    assert "warning:" in capsys.readouterr().err


def test_merge_release_obs_data_marks_cross_instance_keys():
    boo = cmd_project._ReleaseObsData(
        source_versions={"a": "1.0-2.1"},
        release_versions={"a": "1.0-1.1", "h3": "4.5.0-9.1"},
        source_container_pkgs={},
        release_container_pkgs={"img (ubi9)": {"gosu": "1.19-9.1.el9"}},
    )
    labs = cmd_project._ReleaseObsData(
        source_versions={"h3": "4.5.0-2.1"},
        release_versions=None,
        source_container_pkgs={"img (ubi9)": {"gosu": "1.19-2.1.el9"}},
        release_container_pkgs={},
    )
    merged = cmd_project._merge_release_obs_data([boo, labs])
    assert merged.cross_instance_versions == {"h3"}
    assert not hasattr(merged, "cross_instance_containers")


def test_changelog_version_only_keys_skip_counter_comparison(tmp_path):
    section = cmd_project._build_changelog_section(
        "17.12-2",
        {"h3": "4.5.0-2.1", "etcd": "3.5.36-1.1", "a": "1.0-2.1"},
        {"h3": "4.5.0-9.1", "etcd": "3.5.35-7.1", "a": "1.0-1.1"},
        tmp_path,
        source_container_pkgs={
            "img (ubi9)": {"gosu": "1.19-2.1.el9", "curl": "8.24.0-1.1.el9"}
        },
        release_container_pkgs={
            "img (ubi9)": {"gosu": "1.19-9.1.el9", "curl": "8.23.0-3.1.el9"}
        },
        prev_release_id="17.12-1",
        version_only_keys={"h3", "etcd"},
    )
    assert "- etcd: update upstream version 3.5.36" in section
    assert "h3" not in section
    assert "- a: 1.0-1 → 1.0-2" in section
    assert "  - [ubi9] updated: curl 8.23.0 → 8.24.0" in section
    assert "gosu" not in section
    assert "repackaged" not in section


def test_packaging_changed_keys_excludes_version_only():
    assert cmd_project._packaging_changed_keys(
        {"a": "1.0-2.1", "b": "1.0-2.1"},
        {"a": "1.0-1.1", "b": "1.0-1.1"},
        {"b"},
    ) == ["a"]


def test_packaging_notes_git_failure_warns_once(tmp_path, monkeypatch, capsys):
    src = _notes_tree(tmp_path, monkeypatch)
    calls = []

    def run_git(args):
        calls.append(args)
        raise RuntimeError("bad revision PREV")

    notes = cmd_project._packaging_notes(
        ["h3 (extras)", "percona-pgaudit"],
        src,
        "PREV",
        "NEW",
        "o/r",
        run_git=run_git,
        pr_lookup=lambda sha: None,
    )
    assert notes == {}
    assert len(calls) == 1
    assert capsys.readouterr().err.count("warning:") == 1


def test_changelog_groups_image_flavors_in_one_entry(tmp_path):
    def pkgs(dist, dns=True, pgaudit="17.2-1.1"):
        d = {"pgaudit": f"{pgaudit}.{dist}", "gosu": f"1.19-5.2.{dist}"}
        if dns:
            d["dns"] = f"2.9.2-1.1.{dist}"
        return d

    def old(dist, dns=True):
        d = {"pgaudit": f"17.1-5.1.{dist}", "gosu": f"1.19-5.1.{dist}"}
        if dns:
            d["dns"] = f"2.9.0-3.1.{dist}"
        return d

    section = cmd_project._build_changelog_section(
        "17.12-2",
        {"percona-postgresql": "17.12-1.2"},
        {"percona-postgresql": "17.12-1.1"},
        tmp_path,
        source_container_pkgs={
            "img (ubi10)": pkgs("el10", dns=False),
            "img (ubi8)": pkgs("el8"),
            "img (ubi9)": pkgs("el9"),
            "new (ubi9)": {"a": "1.0-1.1.el9"},
            "new (ubi8)": {"a": "1.0-1.1.el8"},
            "new (ubi10)": {"a": "1.1-1.1.el10"},
        },
        release_container_pkgs={
            "img (ubi10)": old("el10", dns=False),
            "img (ubi8)": old("el8"),
            "img (ubi9)": old("el9"),
            "gone (ubi9)": {"a": "1.0-1.1.el9"},
            "gone (ubi8)": {"a": "1.0-1.1.el8"},
        },
        prev_release_id="17.12-1",
    )
    assert (
        "- img [container image]: update image 17.12-1 → 17.12-2\n"
        "  - [ubi8, ubi9] updated: dns 2.9.0 → 2.9.2\n"
        "  - [ubi8, ubi9, ubi10] updated: pgaudit 17.1 → 17.2\n"
    ) in section
    assert section.count("update image") == 1
    assert (
        "- new [container image]: add image 17.12-2\n"
        "  - [ubi8, ubi9] a 1.0\n"
        "  - [ubi10] a 1.1\n"
    ) in section
    assert "- gone (ubi8, ubi9) [container image]: remove image 17.12-1" in section
    assert section.count("remove image") == 1
