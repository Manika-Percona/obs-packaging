import argparse
import concurrent.futures
import datetime
import json
import difflib
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import osc.conf
import osc.core
import yaml

from .common import (
    BUNDLED_SUBPROJECTS,
    REPO_ROOT,
    _BOLD,
    _DIM,
    _PROFILES_DIR,
    _RED,
    _REPO_DIR,
    _col,
    _ENV_VAR_RE,
    _load_project_config_with_inheritance,
    _print_create,
    _print_ok,
    _print_pending,
    _print_remove,
    apply_env_substitution,
    apply_macro_substitution,
    auto_rootprj_env,
    build_project_meta,
    find_packages,
    find_projects,
    get_default_repository_filter,
    is_package,
    is_project,
    is_shared_source_dir,
    load_macros,
    load_package_yaml,
    load_project_yaml,
    load_yaml,
    logger,
    parse_env_overrides,
    resolve_project_path,
    _print_same,
)
from . import common
from .project_config import (
    RepositoryFilter,
    package_in_slice,
    project_in_slice,
    resolve_project_config,
)
from .cmd_profile import _load_profile, _load_profile_env, _load_profile_filter
from .obs_api import (
    _decode_obs_response,
    _detect_obs_container_info,
    _extract_obs_managed_elements,
    _fetch_all_pkg_archs,
    _fetch_all_pkg_repo_archs,
    _fetch_build_container_packages,
    _fetch_build_containerinfo,
    _fetch_obs_container_images,
    _fetch_obs_download_url,
    _fetch_obs_package_names,
    _fetch_obs_subproject_names,
    _fetch_root_project_managed_elements,
    _inject_obs_managed_elements,
    _obs_project_exists,
)
from .cmd_build import (
    _fetch_build_results,
    _fetch_pkg_versrel,
    _fetch_versrel_from_history,
)
from .cve_scan import (
    ChangedPackage,
    _default_fetcher,
    _default_run_git,
    scan_release_cves,
)
from .image_cves import Fetcher, Finding, fetch_scans, findings_by_repo, image_cve_lines
from .obs_versions import (
    VersionConflict,
    agreed_version,
    first_versrel,
    project_binary_versions,
)
from . import unit_freeze
from .release_scope import (
    bundled_parent,
    has_container_images,
    list_release_units,
    nested_unit_roots,
    release_location,
    release_unit_members,
    tree_has_server_package,
    unit_members_in_slice,
    unit_packages,
)
from .release_record import (
    ReleaseEntry,
    dump_release_entry,
    parse_release_entries,
    release_tags,
)
from .github_api import (
    commit_pull_request,
    last_synced_head_sha,
    repo_slug_from_url,
)
from .services import _git_head_sha, _git_tag_for_sha
from .pkg_version import extract_version_from_service
from .release_changes import (
    PrLookup,
    RunGit,
    classify_change,
    commit_line,
    flavor_list,
    group_image_keys,
    merge_flavor_items,
    packaging_commits,
    split_image_key,
    split_versrel,
)

_YAML_FILENAMES = {"project.yaml", "package.yaml"}
_OBS_FILENAMES = {"_service", "_aggregate", "_link"}


def _render_resolved_yaml(obs_project_name: str, config: dict) -> str:
    """YAML rendering of a resolved project configuration, for ``project config --resolved``."""
    return f"# project {obs_project_name}\n" + yaml.dump(
        config, default_flow_style=False, allow_unicode=True, sort_keys=False, width=100
    )


def _extract_version_from_service(service_file: Path) -> "str | None":
    """Return the upstream version from an obs/_service file, or None.

    Online variant: a commit SHA revision is resolved to its tag through
    ``_git_tag_for_sha`` (``git ls-remote``).  The computed macros use the
    offline function in ``pkg_version`` directly.
    """
    return extract_version_from_service(service_file, resolve_tag=_git_tag_for_sha)


# Matches local aggregate project names: "${OBS_ROOTPRJ}:colon:notation"
_LOCAL_AGGREGATE_RE = re.compile(r"^\$\{OBS_ROOTPRJ\}:(.+)$")


def _resolve_aggregate_source(
    aggregate_file: Path,
) -> "tuple[str, str] | None":
    """Return (local_project_id, pkg_name) for the first resolvable local aggregate.

    Returns None for external aggregates or unparseable files.
    local_project_id uses colon notation (e.g. 'ppg:common:deps:build').
    ``%!{OBS_PROJECT_TIER}`` in the project is the tier of *aggregate_file* as
    given (``<product>/<tier>/…``, see ``common.inject_computed_macros``).
    """
    try:
        root_el = ET.fromstring(aggregate_file.read_text("utf-8"))
    except (ET.ParseError, OSError):
        return None
    try:
        tier = next(iter(aggregate_file.relative_to(REPO_ROOT).parts[1:2]), None)
    except ValueError:
        tier = None

    for agg in root_el.findall("aggregate"):
        project_attr = (agg.get("project") or "").strip()
        pkg_el = agg.find("package")
        if pkg_el is None:
            continue
        pkg_name = (pkg_el.text or "").strip()
        if not pkg_name:
            continue

        if tier is not None:
            project_attr = project_attr.replace("%!{OBS_PROJECT_TIER}", tier)
        m = _LOCAL_AGGREGATE_RE.match(project_attr)
        if not m:
            continue  # external aggregate

        local_project = m.group(1)
        target_path = REPO_ROOT.joinpath(*local_project.split(":")) / pkg_name
        if not target_path.is_dir():
            continue

        return local_project, pkg_name

    return None


def _follow_aggregate(aggregate_file: Path) -> "str | None":
    """Follow an _aggregate pointer to its source package and return its version.

    Only local aggregates (project="${OBS_ROOTPRJ}:local:path") are followed.
    External aggregates return None.
    """
    src = _resolve_aggregate_source(aggregate_file)
    if src is None:
        return None
    local_project, pkg_name = src
    service_file = (
        REPO_ROOT.joinpath(*local_project.split(":")) / pkg_name / "obs" / "_service"
    )
    if service_file.is_file():
        return _extract_version_from_service(service_file)
    return None


def _package_project_id(package_path: Path) -> str:
    """Return colon-notation project id for a package path (e.g. 'ppg:17')."""
    rel = package_path.parent.relative_to(REPO_ROOT)
    if str(rel) == ".":
        return ""
    return ":".join(rel.parts)


def _is_under_release_project(path: Path) -> bool:
    """True when *path* itself or any ancestor up to REPO_ROOT contains release.yaml."""
    p = path
    while p != common.REPO_ROOT:
        if (p / "release.yaml").is_file():
            return True
        if p.parent == p:
            break
        p = p.parent
    return False


def _apply_containerinfo(record: "dict[str, object]", ci: dict) -> None:
    """Enrich an image record in-place with data from a .containerinfo dict.

    Sets ``version`` from the containerinfo version field (already a versrel
    string such as '18.3-1.1').  Sets ``tags`` to the list of tag-only strings
    (the image-name prefix is stripped because ``image`` is a separate field).
    Removes the stale ``tag`` field (raw Dockerfile template value).
    """
    record["version"] = ci.get("version") or None
    raw_tags: list[str] = ci.get("tags") or []
    record["tags"] = [t.rsplit(":", 1)[1] if ":" in t else t for t in raw_tags]
    record.pop("tag", None)


def _fill_release_online_records(
    args: "argparse.Namespace",
    apiurl: str,
    scope_path: Path,
    records: "list[dict[str, object]]",
) -> None:
    """Populate *records* in-place for an OBS release project.

    Queries OBS for the package list and their built versrels.  Handles the
    main release project and each subproject directory (when args.recursive is True).
    """

    def _repo_arch_pairs_from_yaml(project_path: Path) -> list[tuple[str, str]]:
        """Return [(repo, arch), ...] from a local project.yaml as fallback."""
        data = _load_project_config_with_inheritance(project_path)
        pairs: list[tuple[str, str]] = []
        for repo in data.get("repositories", []):
            name = repo.get("name", "")
            for arch in repo.get("archs", []):
                if name and arch:
                    pairs.append((name, arch))
        return pairs

    def _versrel(obs_proj: str, repo: str, arch: str, pkg: str) -> "str | None":
        """Try binary listing first (RPM/DEB), then build history (containers)."""
        v = _fetch_pkg_versrel(apiurl, obs_proj, repo, arch, pkg)
        if v is None:
            v = _fetch_versrel_from_history(apiurl, obs_proj, repo, arch, pkg)
        return v

    def _collect(proj_id: str, project_path: Path) -> None:
        obs_proj = f"{args.rootprj}:{proj_id}" if proj_id else args.rootprj
        pkg_names = sorted(_fetch_obs_package_names(apiurl, obs_proj))
        if not pkg_names:
            return
        # Image rows need a (repo, arch); package rows do not, so the lookup
        # is made on first use.
        archs: dict[str, "tuple[str, str]"] | None = None
        fallback_pairs: "list[tuple[str, str]] | None" = None
        for pkg_name in pkg_names:
            repo_arch: "tuple[str, str] | None" = None
            version: str | None = None
            container_info = _detect_obs_container_info(apiurl, obs_proj, pkg_name)
            if container_info is None:
                version = _online_versrel(apiurl, obs_proj, pkg_name)
            else:
                if archs is None:
                    archs = _fetch_all_pkg_archs(apiurl, obs_proj)
                    fallback_pairs = _repo_arch_pairs_from_yaml(project_path)
                repo_arch = archs.get(pkg_name)
                if repo_arch:
                    repo, arch = repo_arch
                    version = _versrel(obs_proj, repo, arch, pkg_name)
                else:
                    for repo, arch in fallback_pairs or []:
                        version = _versrel(obs_proj, repo, arch, pkg_name)
                        if version is not None:
                            break
            base: dict[str, object] = {"name": pkg_name, "project": proj_id}
            if container_info is not None:
                image, tag = container_info
                rec: dict[str, object] = {
                    **base,
                    "type": "image",
                    "image": image,
                    "tag": tag,
                    "version": version,
                }
                if repo_arch:
                    ci = _fetch_build_containerinfo(
                        apiurl, obs_proj, repo_arch[0], repo_arch[1], pkg_name
                    )
                    if ci is not None:
                        _apply_containerinfo(rec, ci)
                    pkgs = _fetch_build_container_packages(
                        apiurl,
                        obs_proj,
                        repo_arch[0],
                        repo_arch[1],
                        pkg_name,
                        args.rootprj,
                    )
                    if pkgs is not None:
                        rec["packages"] = pkgs
                records.append(rec)
            else:
                records.append({**base, "type": "package", "version": version})

    _collect(args.project or "", scope_path)

    if getattr(args, "recursive", True):
        for sub_obs_id, sub_path in find_projects(scope_path, args.project or ""):
            if sub_path == scope_path:
                continue  # root already processed above
            _collect(sub_obs_id, sub_path)


def _detect_container_info(
    obs_path: Path,
) -> "tuple[str | None, str | None] | None":
    """Return (image_name, tag) if obs_path contains a container definition, else None.

    Checks for a Dockerfile first, then a *.kiwi file.
    Returns (None, None) when a container file is found but name/tag cannot be parsed.
    Returns None (not a tuple) when no container definition is found.
    """
    # --- Dockerfile ---
    dockerfile = obs_path / "Dockerfile"
    if dockerfile.is_file():
        for line in dockerfile.read_text("utf-8").splitlines():
            line = line.strip()
            if line.startswith("#!BuildTag:"):
                tag_value = line[len("#!BuildTag:") :].strip()
                if ":" in tag_value:
                    image, tag = tag_value.rsplit(":", 1)
                    return image.strip(), tag.strip()
                return tag_value, None
        return None, None  # Dockerfile present but no BuildTag

    # --- KIWI ---
    kiwi_files = sorted(obs_path.glob("*.kiwi"))
    if kiwi_files:
        try:
            root_el = ET.fromstring(kiwi_files[0].read_text("utf-8"))
            cc = root_el.find(".//containerconfig")
            if cc is not None:
                return cc.get("name"), cc.get("tag")
        except ET.ParseError:
            pass
        return None, None  # KIWI present but unparseable

    return None  # not a container image


def _project_yaml_files(root: Path) -> "list[Path]":
    """All project.yaml files under *root* that describe a project.

    Files inside a ``_shared/`` library directory are templates that the
    per-major projects symlink to (see root/README.md); they render only
    through the link's directory, so they are skipped here just as
    ``find_projects`` skips ``_shared/`` itself.
    """
    return sorted(
        p
        for p in root.rglob("project.yaml")
        if not any(is_shared_source_dir(parent) for parent in p.parents)
    )


def _validate_subproject_refs(root: Path) -> list[tuple[Path, str]]:
    """Check all subproject: references in project.yaml files under ``root``.

    Returns a list of (yaml_path, error_message) for each invalid reference.
    Only validates subproject: entries (relative to rootprj); project: entries
    reference external OBS projects and cannot be validated locally.

    References are validated on the *resolved* configuration, so a bad
    `subproject:` inherited from an ancestor `project.yaml` or
    `subprojects.yaml` is reported against every project that inherits it.
    """
    errors: list[tuple[Path, str]] = []
    for yaml_path in _project_yaml_files(root):
        config = _load_project_config_with_inheritance(yaml_path.parent)
        for repo in config.get("repositories", []):
            for path_info in repo.get("paths", []):
                subproject = path_info.get("subproject")
                if subproject is None:
                    continue
                # subproject uses colon notation: "builddep" → root/builddep/,
                # "ppg:17.9" → root/ppg/17.9/
                target = REPO_ROOT.joinpath(*subproject.split(":"))
                if not target.is_dir():
                    errors.append(
                        (
                            yaml_path,
                            f"subproject '{subproject}' not found "
                            f"(expected {target.relative_to(REPO_ROOT.parent)})",
                        )
                    )
    return errors


def _validate_repo_path_refs(
    root: Path, env_vars: dict[str, str] | None
) -> list[tuple[Path, str]]:
    """Check that kept repositories path into repositories the slice carries.

    For every in-slice project and every kept repository, each ``subproject:``
    path that names a project in the tree must name a project that is in
    slice and a repository that project keeps.  Unfiltered this is plain
    repo-level reference validation.  Paths with ``${VAR}`` in the subproject
    name and paths to directories that do not exist are skipped (the latter
    is reported by ``_validate_subproject_refs``).  Projects under a release
    tree are skipped: release snapshots are frozen and may reference
    repositories the live tree no longer defines.
    """
    errors: list[tuple[Path, str]] = []
    repo_filter = get_default_repository_filter()
    configs: dict[Path, dict] = {}
    slice_cache: dict[Path, bool] = {}

    def cfg(p: Path) -> dict:
        if p not in configs:
            configs[p] = _load_project_config_with_inheritance(p, env_vars, repo_filter)
        return configs[p]

    for yaml_path in _project_yaml_files(root):
        proj = yaml_path.parent
        if _is_under_release_project(proj):
            continue
        if not project_in_slice(proj, env_vars, repo_filter, cfg(proj), slice_cache):
            continue
        for repo in cfg(proj).get("repositories", []):
            for path_info in repo.get("paths", []):
                sub = path_info.get("subproject")
                if sub is None or _ENV_VAR_RE.search(str(sub)):
                    continue
                target = common.REPO_ROOT.joinpath(*str(sub).split(":"))
                if not target.is_dir():
                    continue
                if not project_in_slice(
                    target, env_vars, repo_filter, cfg(target), slice_cache
                ):
                    errors.append(
                        (
                            yaml_path,
                            f"repository '{repo['name']}' paths to subproject '{sub}', "
                            "which is out of slice",
                        )
                    )
                    continue
                kept = {r["name"] for r in cfg(target).get("repositories", [])}
                ref = path_info.get("repository")
                if ref not in kept:
                    errors.append(
                        (
                            yaml_path,
                            f"repository '{repo['name']}' paths to '{sub}/{ref}', "
                            "which that subproject does not define",
                        )
                    )
    return errors


class ObsAuthError(SystemExit):
    """Raised when the live OBS path check cannot authenticate."""


def _validate_project_path_refs(
    root: Path,
    env_vars: dict[str, str] | None,
    apiurl: str,
    rootprj: str | None = None,
) -> list[tuple[Path, str]]:
    """Validate project: path entries in project.yaml files against the live OBS.

    For each ``project:`` entry (after env var substitution) of every in-slice
    project and kept repository, verifies that:
    1. The referenced OBS project exists on the server.
    2. The referenced repository name exists in that project.

    Every resolvable reference is checked, including interconnect references
    such as ``openSUSE.org:Debian:12``: OBS serves the meta of a remote
    project through the local instance, so a 404 means the name is wrong on
    *this* instance.  Out-of-slice projects and repositories are skipped (the
    instance never creates them), as are entries whose ``project:`` or
    ``repository:`` value contains unresolvable ``${VAR}`` tokens.

    Returns a list of (yaml_path, error_message) for each invalid reference.
    The OBS project meta is fetched at most once per unique project name.
    Raises :class:`ObsAuthError` on a 401/403 so that a missing credential is
    reported once rather than as one false "not found" per project.
    """
    errors: list[tuple[Path, str]] = []
    repo_filter = get_default_repository_filter()
    configs: dict[Path, dict] = {}
    slice_cache: dict[Path, bool] = {}

    def cfg(p: Path) -> dict:
        if p not in configs:
            configs[p] = _load_project_config_with_inheritance(p, env_vars, repo_filter)
        return configs[p]

    def resolve(raw: str) -> str | None:
        tokens = _ENV_VAR_RE.findall(raw)
        if not tokens:
            return raw
        if env_vars is None or any(t not in env_vars for t in tokens):
            return None
        resolved = env_vars
        return _ENV_VAR_RE.sub(lambda m: resolved[m.group(1)], raw)

    # Collect (yaml_path, repo_name, resolved_project, resolved_repository).
    refs: list[tuple[Path, str, str, str]] = []
    for yaml_path in _project_yaml_files(root):
        proj = yaml_path.parent
        if not project_in_slice(proj, env_vars, repo_filter, cfg(proj), slice_cache):
            continue
        for repo in cfg(proj).get("repositories", []):
            for path_info in repo.get("paths", []):
                raw_project = path_info.get("project")
                if raw_project is None:
                    continue  # subproject: entry, validated by _validate_subproject_refs
                project = resolve(str(raw_project))
                repository = resolve(str(path_info.get("repository", "")))
                if project is None or repository is None:
                    continue
                refs.append((yaml_path, str(repo.get("name", "")), project, repository))

    # Fetch each project's meta once.  project_repos[project] is the set of
    # repository names, or an error string when the meta could not be read.
    project_repos: dict[str, set[str] | str] = {}

    def fetch(project: str) -> set[str] | str:
        try:
            raw = osc.core.show_project_meta(apiurl, project)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ObsAuthError(
                    f"error: OBS {apiurl} refused the project meta request for "
                    f"{project!r} (HTTP {e.code}) — the live project: path check "
                    "needs valid osc credentials for this instance"
                )
            if e.code == 404:
                return "not found"
            return f"HTTP {e.code} fetching meta"
        except Exception as e:  # network / parse trouble
            return f"could not fetch meta ({e})"
        meta_bytes = raw if isinstance(raw, bytes) else b"".join(raw)
        root_el = ET.fromstring(meta_bytes)
        return {r.get("name", "") for r in root_el.findall("repository")}

    for yaml_path, repo_name, project, repository in refs:
        if project not in project_repos:
            logger.debug(f"checking OBS project meta: {project}")
            project_repos[project] = fetch(project)
        repos = project_repos[project]
        if isinstance(repos, str):
            # One line per (repository, project): several paths into the same
            # missing project (e.g. appstream + baseos) share the cause.
            err = (
                yaml_path,
                f"repository '{repo_name}' paths to OBS project {project!r}: "
                f"{repos} on {apiurl}",
            )
            if err not in errors:
                errors.append(err)
        elif repository not in repos:
            errors.append(
                (
                    yaml_path,
                    f"repository '{repo_name}' paths to {project}/{repository}, "
                    f"but that OBS project defines no repository {repository!r}",
                )
            )

    return errors


def _find_env_var_usages(root: Path) -> dict[str, list[tuple[Path, int]]]:
    """Scan project.yaml, package.yaml, and obs/{_service,_aggregate,_link} files
    under ``root`` for ${VAR} tokens.

    Returns a dict mapping variable name → list of (file_path, line_no).
    """
    usages: dict[str, list[tuple[Path, int]]] = {}

    def _scan(file_path: Path) -> None:
        with file_path.open(encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                for m in _ENV_VAR_RE.finditer(line):
                    usages.setdefault(m.group(1), []).append((file_path, lineno))

    for name in sorted(_YAML_FILENAMES):
        for fp in sorted(root.rglob(name)):
            _scan(fp)
    for name in sorted(_OBS_FILENAMES):
        for fp in sorted(root.rglob(f"obs/{name}")):
            _scan(fp)

    return usages


def _validate_qa_image_refs(
    root: Path, env_vars: "dict[str, str] | None"
) -> list[tuple[Path, str]]:
    """Check that qa: image references name packages/repositories in the tree.

    Loads each project's QA lanes the way `qa show` does (project block plus
    package blocks, `_shared/` reached through the per-major links) and runs
    the static checks of ``qa_images.image_ref_errors``.  Release trees are
    skipped like the other validators.  Loader errors (a malformed block)
    are reported against the project.yaml; unresolved ``${VAR}`` tokens are
    already reported by ``_validate_env_vars`` and are not repeated here.
    """
    from .cmd_qa import _load_qa_lanes  # cmd_qa imports this module
    from .qa_images import image_ref_errors

    errors: list[tuple[Path, str]] = []
    configs: dict[Path, set[str]] = {}

    def repositories_of(pdir: Path) -> set[str]:
        if pdir not in configs:
            # Unfiltered: a sliced profile must not hide repositories the
            # tree defines (the check is about the tree, not one instance).
            cfg = _load_project_config_with_inheritance(
                pdir, env_vars, RepositoryFilter.EMPTY
            )
            configs[pdir] = {r["name"] for r in cfg.get("repositories", []) or []}
        return configs[pdir]

    for yaml_path in _project_yaml_files(root):
        proj = yaml_path.parent
        if _is_under_release_project(proj) or proj == common.REPO_ROOT:
            continue
        project = ":".join(proj.relative_to(common.REPO_ROOT).parts)
        try:
            lanes = _load_qa_lanes(project, env_vars or {})
            for lane in lanes:
                for entry in lane.entries:
                    for msg in image_ref_errors(
                        entry, project, resolve_project_path, repositories_of
                    ):
                        where = f"{lane.package}: " if lane.package else ""
                        errors.append((yaml_path, where + msg))
        except SystemExit as exc:
            msg = str(exc)
            if "undefined variable ${" in msg:
                continue  # reported by _validate_env_vars
            errors.append((yaml_path, msg.removeprefix("error: ")))
    return errors


def _validate_env_vars(
    root: Path,
    env_vars: dict[str, str] | None,
) -> list[tuple[Path, int, str, str]]:
    """Check that every ${VAR} token under ``root`` is resolvable.

    ``env_vars`` is the merged dict of profile env + CLI overrides.  Pass
    ``None`` when no profile is active and no -e flags were given — every
    token found will be reported as an error telling the user to supply a
    profile.

    Returns a list of (file_path, line_no, var_name, error_detail).
    """
    usages = _find_env_var_usages(root)
    if not usages:
        return []

    errors: list[tuple[Path, int, str, str]] = []
    for var_name, locations in sorted(usages.items()):
        if env_vars is None:
            detail = "no profile active — re-run with -P <profile> or -e KEY:VALUE"
        elif var_name not in env_vars:
            detail = "undefined in the active profile/env"
        else:
            continue
        for fp, lineno in locations:
            errors.append((fp, lineno, var_name, detail))

    return errors


def _validate_obs_scm_revisions(
    service_files: Sequence[tuple[Path, "dict[str, str] | None"]],
) -> list[tuple[Path, str, str]]:
    """Check that every obs_scm revision in the given _service files exists remotely.

    *service_files* is a list of ``(path, env_vars)`` pairs — each file is
    substituted with its own env_vars before parsing.  This allows callers to
    pass files from multiple packages (each with package-specific variables) in
    a single call so that identical ``(url, revision)`` pairs are deduplicated
    globally rather than validated once per package.

    Revisions that still contain unresolved ``${VAR}`` tokens after substitution
    are silently skipped.

    Returns a list of (service_file, url, revision) for unresolvable revisions.
    """
    # Collect all (url, revision) pairs with the first service file that uses them.
    seen: dict[tuple[str, str], Path] = {}
    for svc_file, file_env in service_files:
        try:
            text = svc_file.read_text("utf-8")
            if file_env:
                text = apply_env_substitution(text, file_env, source=svc_file)
            root = ET.fromstring(text)
        except (ET.ParseError, OSError, SystemExit):
            continue
        for svc in root.findall("service"):
            if svc.get("name") != "obs_scm":
                continue
            url = next(
                (
                    (p.text or "").strip()
                    for p in svc.findall("param")
                    if p.get("name") == "url"
                ),
                "",
            )
            revision = next(
                (
                    (p.text or "").strip()
                    for p in svc.findall("param")
                    if p.get("name") == "revision"
                ),
                "HEAD",
            )
            if not url:
                continue
            key = (url, revision)
            if key not in seen:
                seen[key] = svc_file

    to_check = [
        (url, revision, svc_file)
        for (url, revision), svc_file in seen.items()
        if revision.upper() != "HEAD" and not _ENV_VAR_RE.search(revision)
    ]

    if not to_check:
        return []

    print(f"  · validating {len(to_check)} obs_scm revision(s)…", flush=True)

    errors: list[tuple[Path, str, str]] = []

    def _check(item: tuple[str, str, Path]) -> tuple[Path, str, str] | None:
        url, revision, svc_file = item
        sha = _git_head_sha(url, revision)
        return None if sha is not None else (svc_file, url, revision)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for result in pool.map(_check, to_check):
            if result is not None:
                errors.append(result)

    return errors


def cmd_project_verify(args) -> None:
    # Resolve scan root from optional project/package scope arguments.
    if args.project:
        scan_root = resolve_project_path(args.project)
        if not scan_root.is_dir():
            print(
                f"error: project '{args.project}' not found "
                f"(expected {scan_root.relative_to(REPO_ROOT.parent)})",
                file=sys.stderr,
            )
            sys.exit(1)
        if getattr(args, "package", None):
            scan_root = scan_root / args.package
            if not scan_root.is_dir():
                print(
                    f"error: package '{args.package}' not found under '{args.project}'",
                    file=sys.stderr,
                )
                sys.exit(1)
    else:
        if getattr(args, "package", None):
            print(
                "error: a project argument is required when specifying a package",
                file=sys.stderr,
            )
            sys.exit(1)
        scan_root = REPO_ROOT

    # Build env_vars from -P profile (if any), then apply -e overrides.
    # Auto-inject OBS_ROOTPRJ / OBS_CONTAINER_REGISTRY_ROOTPRJ when rootprj is known so
    # project.yaml entries that reference them validate without forcing
    # users to declare them in every profile.
    env_vars: dict[str, str] | None = None
    if args.profile:
        env_vars = _load_profile_env(args.profile)
    if args.env_overrides:
        overrides = parse_env_overrides(args.env_overrides)
        env_vars = {**(env_vars or {}), **overrides}
    if args.rootprj:
        env_vars = {**auto_rootprj_env(args.rootprj), **(env_vars or {})}

    ref_errors = _validate_subproject_refs(scan_root)
    repo_path_errors = _validate_repo_path_refs(scan_root, env_vars)
    env_errors = _validate_env_vars(scan_root, env_vars)
    qa_image_errors = _validate_qa_image_refs(scan_root, env_vars)
    # --offline skips the two network-bound checks (git ls-remote per obs_scm
    # revision, and project: path lookups on the live OBS) so the static
    # checks can run without credentials, e.g. in CI.  --no-scm-validate
    # skips only the first, so CI can run the live OBS path check alone.
    offline = getattr(args, "offline", False)
    scm_errors: list[tuple[Path, str, str]] = []
    if not offline and not getattr(args, "no_scm_validate", False):
        service_files = sorted(scan_root.rglob("obs/_service"))
        scm_errors = _validate_obs_scm_revisions([(f, env_vars) for f in service_files])

    # Validate project: path entries against the live OBS instance when a
    # profile is available (provides the apiurl and env var values).
    path_ref_errors: list[tuple[Path, str]] = []
    if args.profile and not offline:
        profile = _load_profile(args.profile)
        apiurl = profile.get("apiurl", "")
        if apiurl:
            osc.conf.get_config(override_apiurl=apiurl)
            path_ref_errors = _validate_project_path_refs(
                scan_root, env_vars, apiurl, rootprj=getattr(args, "rootprj", None)
            )

    for yaml_path, msg in ref_errors:
        rel = yaml_path.relative_to(REPO_ROOT.parent)
        print(f"error: {rel}: {msg}", file=sys.stderr)

    for yaml_path, msg in repo_path_errors:
        rel = yaml_path.relative_to(REPO_ROOT.parent)
        print(f"error: {rel}: {msg}", file=sys.stderr)

    for file_path, lineno, var_name, detail in env_errors:
        rel = file_path.relative_to(REPO_ROOT.parent)
        print(f"error: {rel}:{lineno}: ${{{var_name}}}: {detail}", file=sys.stderr)

    for svc_file, url, revision in scm_errors:
        rel = svc_file.relative_to(REPO_ROOT.parent)
        print(
            f"error: {rel}: obs_scm revision '{revision}' not found in {url}",
            file=sys.stderr,
        )

    for yaml_path, msg in path_ref_errors:
        rel = yaml_path.relative_to(REPO_ROOT.parent)
        print(f"error: {rel}: {msg}", file=sys.stderr)

    for yaml_path, msg in qa_image_errors:
        rel = yaml_path.relative_to(REPO_ROOT.parent)
        print(f"error: {rel}: {msg}", file=sys.stderr)

    if (
        ref_errors
        or repo_path_errors
        or env_errors
        or scm_errors
        or path_ref_errors
        or qa_image_errors
    ):
        sys.exit(1)

    repo_filter = get_default_repository_filter()
    if not repo_filter.is_empty:
        root_obs = load_project_yaml(REPO_ROOT / "project.yaml").get("name") or (
            args.rootprj or "ROOT"
        )
        # One shared slice cache and one resolved config per project: the
        # per-package calls would otherwise re-resolve the project each time.
        summary_cache: dict[Path, bool] = {}
        summary_configs: dict[Path, dict] = {}

        def _summary_cfg(path: Path) -> dict:
            cfg = summary_configs.get(path)
            if cfg is None:
                cfg = summary_configs[path] = _load_project_config_with_inheritance(
                    path, env_vars, repo_filter
                )
            return cfg

        out_projects = [
            name
            for name, path in find_projects(REPO_ROOT, root_obs)
            if not project_in_slice(
                path, env_vars, repo_filter, _summary_cfg(path), summary_cache
            )
        ]
        out_packages = [
            f"{obs}/{path.name}"
            for obs, path in find_packages(REPO_ROOT, root_obs)
            if not package_in_slice(
                path,
                env_vars,
                repo_filter,
                _summary_cfg(path.parent),
                summary_cache,
            )
        ]
        for name in out_projects:
            logger.debug(f"out of slice: project {name}")
        for name in out_packages:
            logger.debug(f"out of slice: package {name}")
        _print_same(
            f"slice: {len(out_projects)} project(s), {len(out_packages)} package(s) out of slice"
        )
    _print_ok("project verify: all checks passed")


def cmd_project_config(args) -> None:
    if not args.rootprj:
        raise SystemExit(
            "error: --rootprj is required for 'project config' "
            "(supply -R/--rootprj or use -P/--profile)"
        )

    # Build env_vars (same precedence as all other commands).
    # None means no substitution — ${VAR} tokens are shown as-is.
    env_vars: dict[str, str] | None = None
    if args.profile:
        env_vars = _load_profile_env(args.profile)
    if args.env_overrides:
        overrides = parse_env_overrides(args.env_overrides)
        env_vars = {**(env_vars or {}), **overrides}
    # `cmd_project_config` requires --rootprj (validated above) so always inject.
    env_vars = {**auto_rootprj_env(args.rootprj), **(env_vars or {})}

    if getattr(args, "diff", False) and getattr(args, "offline", False):
        raise SystemExit("error: --diff and --offline are mutually exclusive")

    # When not in offline mode, initialise osc so we can fetch live project meta.
    apiurl: str | None = None
    if not getattr(args, "offline", False):
        if args.apiurl:
            osc.conf.get_config(override_apiurl=args.apiurl)
            apiurl = osc.conf.config["apiurl"]
        elif args.profile:
            profile = _load_profile(args.profile)
            raw_apiurl = profile.get("apiurl", "")
            if raw_apiurl:
                osc.conf.get_config(override_apiurl=raw_apiurl)
                apiurl = osc.conf.config["apiurl"]

    if getattr(args, "diff", False) and apiurl is None:
        raise SystemExit(
            "error: --diff needs an OBS API URL: pass -P <profile> (with apiurl) or --apiurl"
        )

    # Always resolve the root OBS project name — needed both for the project
    # list and for inheriting person/group into new subprojects.
    root_config = load_project_yaml(REPO_ROOT / "project.yaml")
    root_obs_name = root_config.get("name") or args.rootprj

    # Resolve scope: a single project or the whole tree.
    if args.project:
        scope_path = resolve_project_path(args.project)
        if not scope_path.is_dir():
            raise SystemExit(
                f"error: project '{args.project}' not found "
                f"(expected {scope_path.relative_to(REPO_ROOT.parent)})"
            )
        if not is_project(scope_path):
            raise SystemExit(f"error: '{args.project}' is a package, not a project")
        scope_obs_name = f"{args.rootprj}:{args.project}"
        projects = list(find_projects(scope_path, scope_obs_name))
    else:
        projects = list(find_projects(REPO_ROOT, root_obs_name))

    sep = _col(_DIM, "─" * 60)
    for obs_project_name, project_path in projects:
        if not project_in_slice(project_path, env_vars):
            print(sep)
            print(f"# project {obs_project_name}: out of slice")
            continue
        project_config = _load_project_config_with_inheritance(project_path, env_vars)
        if getattr(args, "resolved", False):
            print(sep)
            print(_render_resolved_yaml(obs_project_name, project_config), end="")
            continue
        meta = build_project_meta(
            obs_project_name,
            project_config.get("title", ""),
            project_config.get("description", ""),
            project_config.get("repositories", []),
            args.rootprj,
            publish=project_config.get("publish"),
            build=project_config.get("build"),
        )
        project_config_str = (project_config.get("project-config") or "").strip()

        # When connected to OBS, merge in the live OBS-managed elements so the
        # output reflects what sync would actually upload.
        if apiurl:
            try:
                current_bytes = _decode_obs_response(
                    osc.core.show_project_meta(apiurl, obs_project_name)
                ).encode()
                managed = _extract_obs_managed_elements(current_bytes)
                if managed:
                    meta = _inject_obs_managed_elements(meta, managed)
            except Exception:
                # Project not on OBS yet.  For subprojects, inherit person/group
                # from the root project — matching what _create_project_skeleton
                # does when it first creates the project.
                if obs_project_name != root_obs_name:
                    inherited = _fetch_root_project_managed_elements(
                        apiurl, root_obs_name
                    )
                    meta = _inject_obs_managed_elements(meta, inherited)

        if getattr(args, "diff", False):
            if apiurl is None:
                continue  # unreachable: guarded by the apiurl check above
            try:
                current_meta = _decode_obs_response(
                    osc.core.show_project_meta(apiurl, obs_project_name)
                )
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                current_meta = ""
            try:
                current_conf = _decode_obs_response(
                    osc.core.show_project_conf(apiurl, obs_project_name)
                ).strip()
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                current_conf = ""
            print(sep)
            print(_col(_BOLD, f"project {obs_project_name}"))
            if current_meta == "" and current_conf == "":
                print(_col(_DIM, "(not on OBS yet)"))
            meta_diff = list(
                difflib.unified_diff(
                    current_meta.strip().splitlines(),
                    meta.strip().splitlines(),
                    "obs/_meta",
                    "local/_meta",
                    lineterm="",
                )
            )
            conf_diff = list(
                difflib.unified_diff(
                    current_conf.splitlines(),
                    project_config_str.splitlines(),
                    "obs/_config",
                    "local/_config",
                    lineterm="",
                )
            )
            if not meta_diff and not conf_diff:
                print(_col(_DIM, "meta and config identical"))
            for line in meta_diff + conf_diff:
                print(line)
            print()
            continue

        print(sep)
        print(_col(_BOLD, f"project meta  {obs_project_name}"))
        print(meta)
        print()
        print(_col(_BOLD, f"project config  {obs_project_name}"))
        print(project_config_str if project_config_str else _col(_DIM, "(empty)"))
        print()


_DEB_REPO_PREFIXES = ("Debian_", "xUbuntu_", "Ubuntu_", "Mint_")
_ZYPPER_REPO_PREFIXES = ("openSUSE_", "SLE_", "SLES_")


def _repo_pkg_manager(
    repo_name: str, image_repos: "frozenset[str] | set[str]" = frozenset()
) -> str:
    """Return 'deb', 'zypper', 'dnf', or 'container' based on the OBS repository name."""
    if repo_name == "images" or repo_name in image_repos:
        return "container"
    if any(repo_name.startswith(p) for p in _DEB_REPO_PREFIXES):
        return "deb"
    if any(repo_name.startswith(p) for p in _ZYPPER_REPO_PREFIXES):
        return "zypper"
    return "dnf"


def _container_registry_prefix(
    obs_project: str,
    rootprj: str,
    env_vars: "dict[str, str] | None",
    repo_name: str,
) -> str:
    """Return the container registry base URL for an OBS project's image repo.

    Old layout:  isv:percona:ppg:releases:17:containers:ubi9 + images
                 → registry.opensuse.org/isv/percona/ppg/releases/17/containers/ubi9/images
    New layout:  isv:percona:ppg:releases:17:containers + ubi9
                 → registry.opensuse.org/isv/percona/ppg/releases/17/containers/ubi9
    """
    registry_rootprj = (env_vars or {}).get(
        "OBS_CONTAINER_REGISTRY_ROOTPRJ",
        rootprj.replace(":", "/").lower(),
    )
    rel = (
        obs_project[len(rootprj) + 1 :]
        if obs_project.startswith(rootprj + ":")
        else obs_project
    )
    return (
        f"registry.opensuse.org/{registry_rootprj}/{rel.replace(':', '/')}/{repo_name}"
    )


def _project_image_repo_names(
    project_path: Path, config: dict, obs_project_name: str = ""
) -> "set[str]":
    """Repo names that host container images for this project's config.

    Old layout: a repo literally named "images".  New layout: a project
    whose every direct-child package is a Dockerfile image names its image
    repos after the flavor (ubi8/ubi9) — in that case all config repos are
    image repos (only applied when no "images" repo exists, so the old
    layout's helper repos are not misclassified).

    Release mirror projects have no local package dirs at all (binaries live
    on OBS only), so the all-children-are-Dockerfile-images rule can't fire.
    For those, fall back to the naming convention used by
    ``.github/scripts/list_qa_matrix.py::qa_project_type``: a project whose
    directory is named "containers" or whose derived OBS path ends in
    ":containers" is a containers project, and all its config repos are
    image repos.
    """
    repo_names = {
        r.get("name", "") for r in config.get("repositories", []) if r.get("name")
    }
    if "images" in repo_names:
        return {"images"}
    pkg_dirs = [
        p
        for p in project_path.iterdir()
        if p.is_dir() and ((p / "obs").is_dir() or (p / "package.yaml").is_file())
    ]
    if pkg_dirs:
        if all((p / "obs" / "Dockerfile").is_file() for p in pkg_dirs):
            return repo_names
        return set()
    if project_path.name == "containers" or obs_project_name.endswith(":containers"):
        return repo_names
    return set()


def _local_container_images(project_path: Path) -> "list[tuple[str, list[str]]]":
    """Return [(image_name, [stable_tags]), ...] from Dockerfiles in direct-child packages.

    Stable tags are #!BuildTag: values with no template variables (< or >).
    %!{VAR} macro tokens are resolved via macros.yaml before the stability check.
    """
    macros = load_macros(project_path)
    results: list[tuple[str, list[str]]] = []
    for child in sorted(project_path.iterdir()):
        dockerfile = child / "obs" / "Dockerfile"
        if not child.is_dir() or not dockerfile.is_file():
            continue
        image_name: str | None = None
        stable_tags: list[str] = []
        for line in dockerfile.read_text("utf-8").splitlines():
            line = line.strip()
            if not line.startswith("#!BuildTag:"):
                continue
            tag_value = line[len("#!BuildTag:") :].strip()
            if "%!{" in tag_value:
                tag_value = apply_macro_substitution(
                    tag_value, macros, source=dockerfile
                )
            if ":" in tag_value:
                img, tag = tag_value.rsplit(":", 1)
                image_name = img.strip()
                if "<" not in tag and ">" not in tag:
                    stable_tags.append(tag.strip())
            elif not image_name:
                image_name = tag_value
        if image_name and stable_tags:
            results.append((image_name, stable_tags))
    return results


def _obs_project_url_path(obs_project: str) -> str:
    """Convert an OBS project name to its download URL path segment.

    "home:a:b:c" -> "home:/a:/b:/c"
    """
    return ":/".join(obs_project.split(":"))


def cmd_project_install(args) -> None:
    """Print repository installation instructions for the packages in scope."""
    if not args.rootprj:
        raise SystemExit(
            "error: --rootprj is required for 'project install' "
            "(supply -R/--rootprj or use -P/--profile)"
        )

    osc.conf.get_config(override_apiurl=args.apiurl)
    apiurl = osc.conf.config["apiurl"]

    download_url = _fetch_obs_download_url(apiurl)
    if not download_url:
        raise SystemExit(
            f"error: could not retrieve download URL from OBS instance ({apiurl})"
        )

    # Build env_vars from profile + -e overrides.
    env_vars: dict[str, str] | None = None
    if args.profile:
        env_vars = _load_profile_env(args.profile)
    if args.env_overrides:
        overrides = parse_env_overrides(args.env_overrides)
        env_vars = {**(env_vars or {}), **overrides}
    if args.rootprj:
        env_vars = {**auto_rootprj_env(args.rootprj), **(env_vars or {})}

    # Resolve scope.
    if args.project:
        scope_path = resolve_project_path(args.project)
        if not scope_path.is_dir():
            raise SystemExit(
                f"error: project '{args.project}' not found "
                f"(expected {scope_path.relative_to(REPO_ROOT.parent)})"
            )
        if not is_project(scope_path):
            raise SystemExit(f"error: '{args.project}' is a package, not a project")
        scope_obs_name = f"{args.rootprj}:{args.project}"
    else:
        scope_path = REPO_ROOT
        root_config = load_project_yaml(REPO_ROOT / "project.yaml")
        scope_obs_name = root_config.get("name") or args.rootprj

    all_projects = list(find_projects(scope_path, scope_obs_name))
    is_release = _is_under_release_project(scope_path)

    # Filter: skip opt-out projects and projects with no direct packages.
    # Release projects have no local packages (binaries live on OBS), so skip
    # the _has_direct_packages check for them.
    def _has_direct_packages(project_path: Path) -> bool:
        return any(c.is_dir() and is_package(c) for c in project_path.iterdir())

    projects = [
        (obs_name, proj_path)
        for obs_name, proj_path in all_projects
        if _load_project_config_with_inheritance(proj_path).get("publish") is not False
        and (
            (proj_path / "project.yaml").is_file()
            if is_release
            else _has_direct_packages(proj_path)
        )
    ]

    if not projects:
        raise SystemExit("error: no installable projects found in scope")

    # Build repo_name -> [obs_project_name, ...] mapping and a path lookup.
    repo_entries: dict[str, list[str]] = {}
    obs_name_to_path: dict[str, Path] = {}
    image_repos_by_project: dict[str, set[str]] = {}
    for obs_project_name, project_path in projects:
        obs_name_to_path[obs_project_name] = project_path
        config = _load_project_config_with_inheritance(project_path, env_vars)
        image_repos_by_project[obs_project_name] = _project_image_repo_names(
            project_path, config, obs_project_name
        )
        publish_config = config.get("publish")
        for repo in config.get("repositories", []):
            repo_name = repo.get("name", "")
            if not repo_name:
                continue
            if args.repo and repo_name != args.repo:
                continue
            if (
                isinstance(publish_config, dict)
                and publish_config.get(repo_name) is False
            ):
                continue
            repo_entries.setdefault(repo_name, [])
            if obs_project_name not in repo_entries[repo_name]:
                repo_entries[repo_name].append(obs_project_name)

    if not repo_entries:
        if args.repo:
            raise SystemExit(f"error: repository '{args.repo}' not found in scope")
        raise SystemExit("error: no repositories found in scope")

    def _is_container_repo(repo_name: str) -> bool:
        return repo_name == "images" or any(
            repo_name in image_repos_by_project.get(p, ())
            for p in repo_entries.get(repo_name, [])
        )

    markdown = getattr(args, "markdown", False)
    if markdown:
        print("# Repository Installation Instructions\n")

    sep = _col(_DIM, "─" * 72)
    ordered_repos = sorted(
        repo_entries, key=lambda r: (1 if _is_container_repo(r) else 0, r)
    )
    for repo_name in ordered_repos:
        if markdown:
            heading = "Container Images" if _is_container_repo(repo_name) else repo_name
            print(f"\n### {heading}\n")
        else:
            print(sep)
            print(_col(_BOLD, repo_name))
            print()
        pkg_mgr = (
            "container"
            if _is_container_repo(repo_name)
            else _repo_pkg_manager(repo_name)
        )
        proj_list = repo_entries[repo_name]

        for i, obs_project in enumerate(proj_list):
            is_last = i == len(proj_list) - 1

            if markdown:
                print(f"**`{obs_project}`**\n")
            else:
                print(f"# {obs_project}")

            if pkg_mgr == "container":
                registry_prefix = _container_registry_prefix(
                    obs_project, args.rootprj, env_vars, repo_name
                )
                proj_path = obs_name_to_path.get(obs_project)
                images = _local_container_images(proj_path) if proj_path else []
                if not images:
                    images = _fetch_obs_container_images(apiurl, obs_project)
                if markdown:
                    for image_name, stable_tags in images:
                        print(f"**`{image_name}`**\n\n```bash")
                        for tag in stable_tags:
                            print(f"docker pull {registry_prefix}/{image_name}:{tag}")
                        print("```\n")
                    if not images:
                        print(
                            f"```bash\ndocker pull {registry_prefix}/<image>:<tag>\n```\n"
                        )
                else:
                    for image_name, stable_tags in images:
                        for tag in stable_tags:
                            print(f"docker pull {registry_prefix}/{image_name}:{tag}")
                    if not images:
                        print(f"docker pull {registry_prefix}/<image>:<tag>")
                    print()
            else:
                url_path = _obs_project_url_path(obs_project)
                repo_url = f"{download_url}/{url_path}/{repo_name}/"

                if markdown:
                    print("```bash")

                if pkg_mgr == "deb":
                    list_file = f"{obs_project}.list"
                    gpg_file = re.sub(r"[:.]+", "_", obs_project) + ".gpg"
                    print(
                        f"echo 'deb {repo_url} /' \\\n"
                        f"  | tee /etc/apt/sources.list.d/{list_file}"
                    )
                    print(
                        f"curl -fsSL {repo_url}Release.key \\\n"
                        f"  | gpg --dearmor"
                        f" | tee /etc/apt/trusted.gpg.d/{gpg_file} > /dev/null"
                    )
                elif pkg_mgr == "zypper":
                    print(
                        f"zypper addrepo \\\n" f"  {repo_url} \\\n" f"  {obs_project}"
                    )
                else:  # dnf
                    repo_file = re.sub(r"[:.]+", "_", obs_project)
                    print(f"rpm --import {repo_url}repodata/repomd.xml.key")
                    print(
                        f"tee /etc/yum.repos.d/{repo_file}.repo << 'EOF'\n"
                        f"[{obs_project}]\n"
                        f"name={obs_project} - {repo_name}\n"
                        f"baseurl={repo_url}\n"
                        f"enabled=1\n"
                        f"gpgcheck=0\n"
                        f"EOF"
                    )

                if markdown and is_last:
                    if pkg_mgr == "deb":
                        print("apt update")
                    elif pkg_mgr == "zypper":
                        print("zypper --gpg-auto-import-keys refresh")

                if markdown:
                    print("```\n")
                else:
                    print()

        if not markdown:
            if pkg_mgr == "deb":
                print("apt update")
                print()
            elif pkg_mgr == "zypper":
                print("zypper --gpg-auto-import-keys refresh")
                print()


def _online_versrel(apiurl: str, obs_project: str, package: str) -> "str | None":
    """versrel of *package* in *obs_project* from the batch binary list:
    the first sorted repository's, with a warning when repositories
    disagree on the upstream version."""
    # Multibuild flavors (``pkg:flavor`` keys) are not looked up: no package
    # in the tree uses _multibuild.
    data = project_binary_versions(apiurl, obs_project, get_default_repository_filter())
    per_repo = (data or {}).get(package) or {}
    if not per_repo:
        return None
    try:
        agreed_version(package, per_repo)
    except VersionConflict as exc:
        logger.warning(str(exc))
    return first_versrel(per_repo)


def cmd_project_versions(args) -> None:
    """List all packages with their upstream version (YAML to stdout)."""
    package_name: str | None = getattr(args, "package", None)

    if package_name and not args.project:
        raise SystemExit(
            "error: a project argument is required when specifying a package"
        )

    if args.project:
        scope_path = resolve_project_path(args.project)
        if not scope_path.is_dir():
            raise SystemExit(
                f"error: project '{args.project}' not found "
                f"(expected {scope_path.relative_to(REPO_ROOT.parent)})"
            )
        if not is_project(scope_path):
            raise SystemExit(f"error: '{args.project}' is a package, not a project")
    else:
        scope_path = REPO_ROOT

    is_release = _is_under_release_project(scope_path)

    if package_name:
        package_path = scope_path / package_name
        if not package_path.is_dir() or not is_package(package_path):
            raise SystemExit(
                f"error: package '{package_name}' not found under '{args.project}'"
            )
        package_paths = [package_path]
    else:
        package_paths = (
            []
            if is_release
            else [p for _, p in find_packages(scope_path, "", recursive=args.recursive)]
        )

    records: list[dict[str, object]] = []
    for package_path in package_paths:
        obs_path = package_path / "obs"
        container_info = _detect_container_info(obs_path) if obs_path.is_dir() else None
        base = {"name": package_path.name, "project": _package_project_id(package_path)}
        if container_info is not None:
            image, tag = container_info
            records.append({**base, "type": "image", "image": image, "tag": tag})
        else:
            service_file = obs_path / "_service"
            aggregate_file = obs_path / "_aggregate"
            version: str | None = None
            if service_file.is_file():
                version = _extract_version_from_service(service_file)
            elif aggregate_file.is_file():
                version = _follow_aggregate(aggregate_file)
                agg_src = _resolve_aggregate_source(aggregate_file)
                if agg_src:
                    base["_agg_src_project"] = agg_src[0]
                    base["_agg_src_pkg"] = agg_src[1]
            records.append({**base, "type": "package", "version": version})

    if getattr(args, "online", False):
        if not args.apiurl or not args.rootprj:
            raise SystemExit(
                "error: --online requires an OBS connection; "
                "supply -P/--profile or both -A/--apiurl and -R/--rootprj"
            )
        osc.conf.get_config(override_apiurl=args.apiurl)
        apiurl = osc.conf.config["apiurl"]

        if is_release and not package_name:
            # Release projects have no local package trees; fetch list and
            # versions directly from OBS (builds are disabled but released
            # binaries are still accessible via the build binary endpoint).
            _fill_release_online_records(args, apiurl, scope_path, records)
        else:
            # Group all records by OBS project to batch _fetch_build_results calls.
            # Aggregate packages are looked up in their source project, not the
            # aggregate project, because the actual build happens in the source.
            obs_project_records: dict[str, list[tuple[dict[str, object], str]]] = {}
            for record in records:
                if "_agg_src_project" in record:
                    src_proj = str(record["_agg_src_project"])
                    src_pkg = str(record["_agg_src_pkg"])
                    obs_proj = f"{args.rootprj}:{src_proj}"
                else:
                    project_id = str(record["project"])
                    obs_proj = (
                        f"{args.rootprj}:{project_id}" if project_id else args.rootprj
                    )
                    src_pkg = str(record["name"])
                obs_project_records.setdefault(obs_proj, []).append((record, src_pkg))

            succeeded_cache: dict[str, dict[str, dict[str, tuple[str, str]]]] = {}

            def succeeded_in(obs_proj: str) -> dict[str, dict[str, tuple[str, str]]]:
                if obs_proj not in succeeded_cache:
                    succeeded_cache[obs_proj] = _fetch_build_results(apiurl, obs_proj)[
                        1
                    ]
                return succeeded_cache[obs_proj]

            for obs_proj, pkg_record_pairs in obs_project_records.items():
                for record, pkg_name in pkg_record_pairs:
                    if record["type"] == "package":
                        searched = [obs_proj]
                        version = _online_versrel(apiurl, obs_proj, pkg_name)
                        if version is None and "_agg_src_project" in record:
                            # An aggregate's binaries are also copied into the
                            # project that aggregates them: look there when the
                            # source project yields nothing (not built there,
                            # not visible, or an API error).
                            project_id = str(record["project"])
                            target = (
                                f"{args.rootprj}:{project_id}"
                                if project_id
                                else args.rootprj
                            )
                            name = str(record["name"])
                            searched.append(target)
                            version = _online_versrel(apiurl, target, name)
                        if version is None:
                            logger.warning(
                                f"{record['name']}: no version found: no "
                                "succeeded build with a readable binary in "
                                + " or ".join(searched)
                            )
                        record["version"] = version
                        continue
                    repo_map = succeeded_in(obs_proj).get(pkg_name)
                    if not repo_map:
                        record["version"] = None
                        continue
                    repo, (arch, _) = next(iter(sorted(repo_map.items())))
                    ci = _fetch_build_containerinfo(
                        apiurl, obs_proj, repo, arch, pkg_name
                    )
                    if ci is not None:
                        _apply_containerinfo(record, ci)
                    else:
                        record["version"] = _fetch_versrel_from_history(
                            apiurl, obs_proj, repo, arch, pkg_name
                        )
                    pkgs = _fetch_build_container_packages(
                        apiurl, obs_proj, repo, arch, pkg_name, args.rootprj
                    )
                    if pkgs is not None:
                        record["packages"] = pkgs

    for record in records:
        record.pop("_agg_src_project", None)
        record.pop("_agg_src_pkg", None)

    if getattr(args, "markdown", False):
        packages = [r for r in records if r["type"] == "package"]
        images = [r for r in records if r["type"] == "image"]
        md_lines: list[str] = []

        if packages:
            md_lines += [
                "## Packages",
                "",
                "| Package | Project | Version |",
                "| ------- | ------- | ------- |",
            ]
            for r in packages:
                ver = r.get("version") or "(none)"
                md_lines.append(f"| {r['name']} | {r['project']} | {ver} |")
            md_lines.append("")

        if images:
            online = getattr(args, "online", False)
            if online:
                md_lines += [
                    "## Container Images",
                    "",
                    "| Package | Project | Image | Version | Tags | Installed packages |",
                    "| ------- | ------- | ----- | ------- | ---- | ------------------ |",
                ]
                for r in images:
                    img = r.get("image") or "(none)"
                    ver = r.get("version") or "(none)"
                    tags: list = r.get("tags") or []  # type: ignore[assignment]
                    if tags:
                        tags_str = " ".join(f"`{t}`" for t in tags)
                    else:
                        fallback = r.get("tag")
                        tags_str = f"`{fallback}`" if fallback else "(none)"
                    pkgs_dict: dict = r.get("packages") or {}  # type: ignore[assignment]
                    pkgs_str = (
                        ", ".join(f"{n} {v}" for n, v in sorted(pkgs_dict.items()))
                        if pkgs_dict
                        else "(none)"
                    )
                    md_lines.append(
                        f"| {r['name']} | {r['project']} | {img} | {ver} | {tags_str} | {pkgs_str} |"
                    )
            else:
                md_lines += [
                    "## Container Images",
                    "",
                    "| Package | Project | Image | Tag |",
                    "| ------- | ------- | ----- | --- |",
                ]
                for r in images:
                    img = r.get("image") or "(none)"
                    tag = r.get("tag") or "(none)"
                    md_lines.append(f"| {r['name']} | {r['project']} | {img} | {tag} |")
            md_lines.append("")

        print("\n".join(md_lines), end="")
    else:
        print(yaml.dump(records, default_flow_style=False, allow_unicode=True), end="")


def _strip_internal_paths(repos: list[dict], project_id: str) -> list[dict]:
    """Drop ``subproject:`` paths from the repositories of a release mirror.

    Release projects never build, so paths into other projects of the same
    root are unused; without them a release project needs no other release
    project to exist.  ``project:`` paths (base distros) stay, in order: OBS
    takes the repository's base configuration and publish type from them.
    """
    result = []
    for repo in repos:
        kept = [p for p in repo.get("paths", []) if "subproject" not in p]
        if not kept:
            raise SystemExit(
                f"error: {project_id}: repository '{repo.get('name')}' has only "
                "subproject: paths; a release mirror needs at least one "
                "project: path (the base distribution)"
            )
        result.append({**repo, "paths": kept})
    return result


def _rewrite_qa_project_refs(
    value: Any, source_project_id: str, release_project_id: str
) -> Any:
    """Deep-copy a loaded ``qa:`` value replacing ``<source>``/``<source>:...``
    project references inside strings with the release project.  Macros are
    already rendered by the loader; ``${VAR}`` tokens are left as they are."""
    if isinstance(value, str):
        if value == source_project_id:
            return release_project_id
        return re.sub(
            rf"(?<![A-Za-z0-9_]){re.escape(source_project_id)}(?=:|$|[^A-Za-z0-9_:])",
            release_project_id,
            value,
        )
    if isinstance(value, list):
        return [
            _rewrite_qa_project_refs(v, source_project_id, release_project_id)
            for v in value
        ]
    if isinstance(value, dict):
        return {
            k: _rewrite_qa_project_refs(v, source_project_id, release_project_id)
            for k, v in value.items()
        }
    return value


def _mirror_qa_entries(
    project_cfg: dict,
    project_path: Path,
    obs_id: str,
    source_project_id: str,
    release_project_id: str,
) -> "list[dict] | None":
    """The ``qa:`` list a release mirror gets for one staging project.

    The project's own entries come first (rewritten to the release project),
    then one entry per ``qa:`` entry of each direct package (``package.yaml``,
    macros rendered from the package's own chain, ``${VAR}`` tokens kept),
    named ``<package>.<segment>`` where segment is the entry's ``name`` or its
    ``pipeline``, and carries ``package: <package>`` so ``qa run`` gives the
    lane only that package's ``EXPECTED_VERSIONS``.  Versions are not baked
    here: ``qa run`` computes them from the pre-release on OBS.  Mirrors have
    no package directories, so package lanes can only reach the pre-release
    as project lanes; the package prefix keeps the check names unique and
    recognisable.  Returns None when there is nothing to carry.  A duplicate
    name is a hard error at cut time.
    """
    entries: list[dict] = []
    own = project_cfg.get("qa")
    if own is not None:
        own = _rewrite_qa_project_refs(own, source_project_id, release_project_id)
        entries.extend(own if isinstance(own, list) else [own])
    for _obs, pkg_path in find_packages(project_path, obs_id, recursive=False):
        pkg_yaml = pkg_path / "package.yaml"
        if not pkg_yaml.is_file():
            continue
        pkg_qa = load_package_yaml(pkg_yaml).get("qa")
        if pkg_qa is None:
            continue
        for entry in pkg_qa if isinstance(pkg_qa, list) else [pkg_qa]:
            if not isinstance(entry, dict):
                raise SystemExit(
                    f"error: {pkg_path.name}/package.yaml: qa entries must be mappings"
                )
            segment = entry.get("name") or entry.get("pipeline") or ""
            copied: dict = _rewrite_qa_project_refs(
                entry, source_project_id, release_project_id
            )
            copied.pop("name", None)
            # name first, for readable mirrors
            entries.append(
                {
                    "name": f"{pkg_path.name}.{segment}",
                    "package": pkg_path.name,
                    **copied,
                }
            )
    if not entries:
        return None
    # local import: cmd_qa imports cmd_project
    from .cmd_qa import _normalise_qa_block

    return _normalise_qa_block(entries, release_project_id)


def _write_release_tree(
    release_dir: Path,
    project_data: dict,
    source_path: Path,
    source_project_id: str,
    release_project: str,
    product: str,
    release_name: str,
) -> "list[str]":
    """(Re)generate the release mirror tree from the staging source tree.

    Writes release_dir/project.yaml and one nested mirror dir per bundled
    child of the unit (containers, tarballs), and deletes stale mirror dirs
    below those children.  Never touches another release unit's directory.  Returns repo-relative paths of files written (deletions
    are staged by the caller via git add -A on release_dir).

    The source subproject is read through the resolver, so a delta-style
    staging subproject produces a fully materialized release mirror.

    Always unfiltered (RepositoryFilter.EMPTY): the release tree is
    instance-agnostic; each instance's `sync release` slices it.
    """
    written: list[str] = []
    release_dir.mkdir(parents=True, exist_ok=True)

    project_file = release_dir / "project.yaml"
    with project_file.open("w") as f:
        yaml.dump(project_data, f, default_flow_style=False, allow_unicode=True)
    _print_create(str(project_file.relative_to(_REPO_DIR)))
    written.append(str(project_file.relative_to(_REPO_DIR)))

    expected_dirs: set[Path] = set()
    for sub_obs_id, sub_path in release_unit_members(source_path, source_project_id)[
        1:
    ]:
        subproject_name = sub_obs_id[len(source_project_id) + 1 :]
        source_sub_config = _load_project_config_with_inheritance(
            sub_path, repo_filter=RepositoryFilter.EMPTY
        )
        rewritten_repos = _strip_internal_paths(
            source_sub_config.get("repositories", []), sub_obs_id
        )
        sub_data: dict = {
            "title": f"{product} releases {release_name} — {subproject_name}",
            "description": (
                f"{subproject_name.capitalize()} subproject for {release_project}.\n"
                "Builds are disabled; binaries are copied via osc release.\n"
            ),
            "build": False,
            "repositories": rewritten_repos,
        }
        for key in ("debuginfo", "publish", "project-config"):
            if key in source_sub_config:
                sub_data[key] = source_sub_config[key]
        mirror_qa = _mirror_qa_entries(
            source_sub_config,
            sub_path,
            sub_obs_id,
            source_project_id,
            release_project,
        )
        if mirror_qa is not None:
            sub_data["qa"] = mirror_qa
        release_sub_dir = release_dir / Path(*subproject_name.split(":"))
        expected_dirs.add(release_sub_dir)
        release_sub_dir.mkdir(parents=True, exist_ok=True)
        release_sub_file = release_sub_dir / "project.yaml"
        with release_sub_file.open("w") as f:
            yaml.dump(sub_data, f, default_flow_style=False, allow_unicode=True)
        _print_create(str(release_sub_file.relative_to(_REPO_DIR)))
        written.append(str(release_sub_file.relative_to(_REPO_DIR)))

    # Stale mirrors live under the bundled children only (a removed
    # tarballs/, the pre-restructure containers/ubi9).  Every other
    # directory below release_dir is another release unit's mirror.
    stale = [
        p.parent
        for name in BUNDLED_SUBPROJECTS
        if (release_dir / name).is_dir()
        for p in sorted((release_dir / name).rglob("project.yaml"))
        if p.parent not in expected_dirs
    ]
    for d in stale:
        if not d.exists():
            continue  # already removed as part of an ancestor's rmtree
        shutil.rmtree(d)
        _print_remove(str(d.relative_to(_REPO_DIR)))
    return written


def _container_flavor_label(obs_project: str, repo: str) -> str:
    """Stable flavor label for a container image's repo.

    Old layout: project ...:containers:<flavor> with repo "images" → <flavor>.
    New layout: project ...:containers with repos ubi8/ubi9 → repo name.
    Both layouts therefore produce the same label for the same flavor, so
    changelog diffs work across the migration release.
    """
    if repo == "images":
        m = re.search(r":containers:([^:]+)$", obs_project)
        if m:
            return m.group(1)
    return repo


def _container_changelog_label(
    obs_project: str,
    repo: str,
    parent_obs_project: "str | None",
) -> str:
    """Changelog label for a container image: "<flavor>" or "<sub>/<flavor>".

    Images of the plain ``containers`` subproject keep the bare flavor label
    (``ubi9``) so entries match across the old ``:containers:<flavor>``
    layout and earlier changelog sections.  Images of any other container
    subproject (e.g. ``extras:containers``) get the subproject path — minus
    its trailing ``containers`` segment — as a prefix (``extras/ubi9``), so
    same-named images in different subprojects never share a key.
    """
    flavor = _container_flavor_label(obs_project, repo)
    if parent_obs_project is None or not obs_project.startswith(
        parent_obs_project + ":"
    ):
        return flavor
    sub = obs_project[len(parent_obs_project) + 1 :]
    if repo == "images" and sub.endswith(f":{flavor}"):
        sub = sub[: -len(flavor) - 1]  # old layout: strip the flavor leaf
    if sub == "containers":
        return flavor
    if sub.endswith(":containers"):
        sub = sub[: -len(":containers")]
    return f"{sub.replace(':', '/')}/{flavor}"


# Threads of the per-package OBS lookups of a release cut.
_FETCH_WORKERS = 8


def _fetch_subproject_container_pkgs(
    apiurl: str,
    obs_project: str,
    rootprj: str,
    parent_obs_project: "str | None" = None,
) -> "dict[str, dict[str, str]]":
    """Return {"<image> (<label>)": {binary_pkg: versrel}} for container images.

    ``parent_obs_project`` (the release or staging OBS project the container
    subproject hangs off) makes the label subproject-aware — see
    ``_container_changelog_label``.
    """
    result: dict[str, dict[str, str]] = {}
    pkg_names = sorted(_fetch_obs_package_names(apiurl, obs_project))
    if not pkg_names:
        return result
    pkg_repo_archs = _fetch_all_pkg_repo_archs(apiurl, obs_project)

    def _image(pkg: str) -> "list[tuple[str, dict[str, str]]]":
        if _detect_obs_container_info(apiurl, obs_project, pkg) is None:
            return []
        found = []
        for repo, arch in pkg_repo_archs.get(pkg, []):
            pkgs = _fetch_build_container_packages(
                apiurl, obs_project, repo, arch, pkg, rootprj
            )
            if pkgs:
                label = _container_changelog_label(
                    obs_project, repo, parent_obs_project
                )
                found.append((f"{pkg} ({label})", pkgs))
        return found

    # One image at a time is a serial chain of requests; map() keeps the
    # package order, so the result does not depend on completion order.
    with concurrent.futures.ThreadPoolExecutor(max_workers=_FETCH_WORKERS) as pool:
        for found in pool.map(_image, pkg_names):
            result.update(found)
    return result


def _merge_container_pkgs(
    into: "dict[str, dict[str, str]]",
    new: "dict[str, dict[str, str]]",
    obs_project: str,
) -> None:
    """Merge per-subproject container dicts, refusing silent key collisions."""
    clash = sorted(set(into) & set(new))
    if clash:
        raise SystemExit(
            f"error: container image keys from {obs_project} collide with "
            f"another subproject: {', '.join(clash)}"
        )
    into.update(new)


def _extract_upstream_info_from_service(
    service_file: Path,
    macros: "dict[str, str] | None" = None,
) -> "tuple[str, str] | None":
    """Return (url, revision) from the upstream obs_scm in an _service file, or None.

    ``%!{VAR}`` tokens in url and revision are resolved with *macros*, or, when
    omitted, with the macro chain of the package directory (the parent of
    ``obs/``; for a symlinked package that is the link's location).  A url
    that still contains an unresolved token is returned as ``""`` so no bogus
    link is built from it.  ``None`` means there is no obs_scm url at all.
    """
    try:
        text = service_file.read_text("utf-8")
        root_el = ET.fromstring(text)
    except (ET.ParseError, OSError):
        return None
    for svc in root_el.findall("service"):
        if svc.get("name") != "obs_scm":
            continue
        params = {p.get("name"): (p.text or "").strip() for p in svc.findall("param")}
        if params.get("filename") in ("debian", "rpm"):
            continue
        if params.get("subdir") in ("debian", "rpm"):
            continue
        url = params.get("url", "")
        revision = params.get("revision", "")
        if url:
            chain = (
                macros
                if macros is not None
                else load_macros(service_file.parent.parent)
            )
            url = apply_macro_substitution(url, chain, strict=False)
            revision = apply_macro_substitution(revision, chain, strict=False)
            if "%!{" in url:
                url = ""
            return url, revision
    return None


def _build_upstream_release_url(
    url: str, revision: str, pkg_version: str
) -> "str | None":
    """Build an upstream release URL from obs_scm url/revision."""
    if not url:
        return None
    if "github.com" in url:
        clean = url.rstrip("/")
        if clean.endswith(".git"):
            clean = clean[:-4]
        if revision:
            return f"{clean}/releases/tag/{revision}"
        return clean
    if "git.postgresql.org" in url:
        parts = pkg_version.split(".")
        if len(parts) >= 2:
            return f"https://www.postgresql.org/docs/release/{parts[0]}.{parts[1]}/"
    return url


def _fetch_project_pkg_versions(apiurl: str, obs_project: str) -> "dict[str, str]":
    """Return {pkg_name: versrel} for all packages in obs_project."""
    pkg_names = sorted(_fetch_obs_package_names(apiurl, obs_project))
    if not pkg_names:
        return {}
    pkg_archs = _fetch_all_pkg_archs(apiurl, obs_project)
    pkg_repo_archs = _fetch_all_pkg_repo_archs(apiurl, obs_project)

    def _versrel(pkg: str) -> "str | None":
        # Preferred (repo, arch) first, then the package's other repos: in a
        # release project every repo is "disabled", so the preferred one may
        # be a repo the package never built in (gdal38 only builds on
        # RockyLinux_8) and holds no binaries.
        preferred = pkg_archs.get(pkg)
        candidates = [preferred] if preferred else []
        candidates += [ra for ra in pkg_repo_archs.get(pkg, []) if ra != preferred]
        for repo, arch in candidates:
            versrel = _fetch_pkg_versrel(apiurl, obs_project, repo, arch, pkg)
            if versrel:
                return versrel
        return None

    # One request per package: serial, a project of 60 packages takes a
    # minute on a distant instance.  The HTTP throttle is shared by the
    # threads, so the request rate stays under its limit.
    with concurrent.futures.ThreadPoolExecutor(max_workers=_FETCH_WORKERS) as pool:
        versrels = list(pool.map(_versrel, pkg_names))
    return {pkg: v for pkg, v in zip(pkg_names, versrels) if v}


def _pkg_service(pkg_dir: Path) -> "Path | None":
    """Return the _service that builds the package in *pkg_dir*.

    A package carried as a local ``_aggregate`` (e.g. a staging package that
    reuses ``ppg:common:deps`` binaries) has no _service of its own; follow
    the aggregate to the source package's.
    """
    service = pkg_dir / "obs" / "_service"
    if service.is_file():
        return service
    aggregate = pkg_dir / "obs" / "_aggregate"
    if aggregate.is_file():
        src = _resolve_aggregate_source(aggregate)
        if src is not None:
            local_project, pkg_name = src
            service = (
                REPO_ROOT.joinpath(*local_project.split(":"))
                / pkg_name
                / "obs"
                / "_service"
            )
            if service.is_file():
                return service
    return None


def _find_pkg_service(source_path: Path, pkg: str) -> "Path | None":
    """Locate the _service of <pkg> under the project or its subprojects."""
    candidates = [source_path / pkg]
    candidates += sorted(source_path.glob(f"*/{pkg}"))
    candidates += sorted(source_path.glob(f"*/*/{pkg}"))
    for cand in candidates:
        service = _pkg_service(cand)
        if service is not None:
            return service
    return None


def _suffix_subproject_versions(
    versions: "dict[str, str]", subproject_name: str
) -> "dict[str, str]":
    """Key subproject package versions as "<pkg> (<subproject>)".

    Same-named packages can exist at the top level and inside a subproject
    (e.g. percona-postgresql vs extras/percona-postgresql); a flat merge
    would silently last-wins overwrite.  The suffix keeps entries distinct
    and stable across releases, mirroring the container "(flavor)" style.
    """
    return {f"{pkg} ({subproject_name})": v for pkg, v in versions.items()}


_CHANGELOG_KEY_RE = re.compile(r"^(?P<pkg>.+?) \((?P<sub>[^()]+)\)$")


def _split_changelog_key(key: str) -> "tuple[str, str | None]":
    """Split "<pkg> (<subproject>)" changelog keys into (pkg, subproject).

    Bare top-level keys return (key, None).  Container image keys also match
    this shape but never reach the service lookup (separate dicts).
    """
    m = _CHANGELOG_KEY_RE.match(key)
    if m:
        return m.group("pkg"), m.group("sub")
    return key, None


def _build_changed_packages(
    source_versions: "dict[str, str]",
    release_versions: "dict[str, str] | None",
    source_path: Path,
) -> "list[ChangedPackage]":
    """Build the CVE scanner's input from the same version dicts the changelog diffs.

    Only packages present in both dicts with a differing upstream version
    part are included (added/removed packages have nothing to diff a CVE
    range against); container-image dicts are never passed in here, so they
    are excluded automatically. Upstream url/revision are resolved the same
    way ``_build_changelog_section`` resolves them for its release-note link.
    """
    changed: list[ChangedPackage] = []
    if not release_versions:
        return changed

    for pkg in sorted(source_versions):
        src_ver = source_versions.get(pkg)
        rel_ver = release_versions.get(pkg)
        if src_ver is None or rel_ver is None:
            continue

        old_version = rel_ver.split("-")[0]
        new_version = src_ver.split("-")[0]
        if old_version == new_version:
            continue

        base_pkg, sub = _split_changelog_key(pkg)
        service_file: "Path | None" = None
        if sub is not None:
            service_file = _pkg_service(source_path / Path(*sub.split(":")) / base_pkg)
        if service_file is None:
            service_file = _find_pkg_service(source_path, base_pkg)

        upstream_url = ""
        revision = ""
        if service_file is not None:
            info = _extract_upstream_info_from_service(service_file)
            if info:
                upstream_url, revision = info

        source_dir = ""
        if service_file is not None:
            pkg_dir = service_file.parent.parent.resolve()
            if pkg_dir.is_relative_to(_REPO_DIR):
                source_dir = pkg_dir.relative_to(_REPO_DIR).as_posix()

        changed.append(
            ChangedPackage(
                key=pkg,
                old_version=old_version,
                new_version=new_version,
                upstream_url=upstream_url,
                revision=revision,
                source_dir=source_dir,
            )
        )

    return changed


def _packaging_changed_keys(
    source_versions: "dict[str, str]",
    release_versions: "dict[str, str] | None",
    version_only_keys: "set[str] | None" = None,
) -> "list[str]":
    """Sorted keys present in both dicts whose change is a packaging update.

    Keys in ``version_only_keys`` are skipped: their revision counters come
    from different OBS instances and are not comparable.
    """
    if not release_versions:
        return []
    skip = version_only_keys or set()
    return sorted(
        pkg
        for pkg, src_ver in source_versions.items()
        if pkg in release_versions
        and pkg not in skip
        and classify_change(release_versions[pkg], src_ver) == "packaging"
    )


def _previous_source_commit(new_entries: "list[ReleaseEntry]") -> "str | None":
    """``source_commit`` of the entry before the one being written, if any."""
    if len(new_entries) < 2:
        return None
    return new_entries[-2].source_commit


def _packaging_notes(
    keys: "list[str]",
    source_path: Path,
    prev_commit: "str | None",
    new_commit: str,
    repo_slug: "str | None",
    *,
    run_git: "RunGit | None" = None,
    pr_lookup: "PrLookup | None" = None,
) -> "dict[str, list[str]] | None":
    """Changelog sub-items (packaging commits) for each packaging-class key.

    Returns None when there is no previous source commit to diff against.
    """
    if not prev_commit:
        return None
    git = run_git or _default_run_git
    lookup: "PrLookup | None" = pr_lookup
    if lookup is None and repo_slug is not None:
        slug = repo_slug

        def default_lookup(sha: str) -> "tuple[int, str] | None":
            return commit_pull_request(slug, sha)

        lookup = default_lookup

    cache: "dict[str, tuple[int, str] | None]" = {}

    def cached_lookup(sha: str) -> "tuple[int, str] | None":
        nonlocal lookup
        if sha not in cache:
            assert lookup is not None
            cache[sha] = lookup(sha)
        return cache[sha]

    def rel(path: Path) -> str:
        try:
            return path.relative_to(_REPO_DIR).as_posix()
        except ValueError:
            return path.resolve().relative_to(_REPO_DIR.resolve()).as_posix()

    notes: "dict[str, list[str]]" = {}
    for key in keys:
        pkg, sub = _split_changelog_key(key)
        pkg_dir = (
            source_path / Path(*sub.split(":")) / pkg
            if sub is not None
            else source_path / pkg
        )
        # The package directory, plus the directory of the package it
        # aggregates (its packaging lives there), each with symlinks resolved.
        dirs = [pkg_dir]
        agg_src = _resolve_aggregate_source(pkg_dir / "obs" / "_aggregate")
        if agg_src is not None:
            dirs.append(REPO_ROOT.joinpath(*agg_src[0].split(":")) / agg_src[1])
        paths: "list[str]" = []
        for d in dirs:
            cands = [d, d.resolve()] if d.exists() else [d]
            for cand in cands:
                try:
                    path = rel(cand)
                except ValueError:
                    continue
                if path not in paths:
                    paths.append(path)
        try:
            commits = packaging_commits(prev_commit, new_commit, paths, git)
        except Exception as exc:
            print(
                f"warning: git log failed: {exc}; "
                "packaging updates are listed without commits",
                file=sys.stderr,
                flush=True,
            )
            break
        if not commits:
            notes[key] = [
                "  - no package-level commits (shared macro or tooling change)"
            ]
            continue
        lines: "list[str]" = []
        for commit in commits:
            try:
                lines.append(
                    commit_line(commit, repo_slug, cached_lookup if lookup else None)
                )
            except (Exception, SystemExit) as exc:
                print(
                    f"warning: pull request lookup failed: {exc}; "
                    "commits are listed without links",
                    file=sys.stderr,
                    flush=True,
                )
                lookup = None
                lines.append(commit_line(commit, repo_slug, None))
        notes[key] = lines
    return notes


def _version_counter(versrel: str) -> str:
    """Render ``<upstream version>-<source-commit counter>`` of a versrel."""
    version, counter = split_versrel(versrel)
    return version if counter is None else f"{version}-{counter}"


def _build_changelog_section(
    release_id: str,
    source_versions: "dict[str, str]",
    release_versions: "dict[str, str] | None",
    source_path: Path,
    *,
    source_container_pkgs: "dict[str, dict[str, str]] | None" = None,
    release_container_pkgs: "dict[str, dict[str, str]] | None" = None,
    prev_release_id: str | None = None,
    security_lines: "list[str] | None" = None,
    packaging_notes: "dict[str, list[str]] | None" = None,
    version_only_keys: "set[str] | None" = None,
) -> str:
    """Build a keep-a-changelog section for a release.

    For package keys in ``version_only_keys`` (previous release on another
    OBS instance) a packaging classification is treated as a rebuild.
    Container image entries list version changes only.
    """
    version_only = version_only_keys or set()
    today = datetime.date.today().isoformat()
    added: list[str] = []
    version_updates: list[str] = []
    packaging_updates: list[str] = []
    removed: list[str] = []

    all_pkgs = set(source_versions.keys())
    if release_versions:
        all_pkgs |= set(release_versions.keys())

    for pkg in sorted(all_pkgs):
        src_ver = source_versions.get(pkg)
        rel_ver = release_versions.get(pkg) if release_versions else None

        if src_ver is None:
            base_pkg, sub = _split_changelog_key(pkg)
            pkg_dir = (
                source_path / Path(*sub.split(":")) / base_pkg
                if sub is not None
                else source_path / base_pkg
            )
            if pkg_dir.is_dir():
                # Another instance may hold this package; never report a
                # package that is still in the tree as removed.
                print(
                    f"warning: {pkg}: not found on any queried OBS instance "
                    "but still in the tree; not reported as removed",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            ver = rel_ver.split("-")[0] if rel_ver else "?"
            removed.append(f"- {pkg}: removed (was {ver})")
            continue

        pkg_version = src_ver.split("-")[0]

        url_str = ""
        base_pkg, sub = _split_changelog_key(pkg)
        service_file: "Path | None" = None
        if sub is not None:
            service_file = _pkg_service(source_path / Path(*sub.split(":")) / base_pkg)
        if service_file is None:
            service_file = _find_pkg_service(source_path, base_pkg)
        if service_file is not None:
            info = _extract_upstream_info_from_service(service_file)
            if info:
                upstream_url, revision = info
                release_url = _build_upstream_release_url(
                    upstream_url, revision, pkg_version
                )
                if release_url:
                    url_str = f" ({release_url})"

        if release_versions is None or rel_ver is None:
            added.append(f"- {pkg}: add upstream version {pkg_version}{url_str}")
        else:
            kind = classify_change(rel_ver, src_ver)
            if kind == "version":
                version_updates.append(
                    f"- {pkg}: update upstream version {pkg_version}{url_str}"
                )
            elif kind == "packaging" and pkg not in version_only:
                entry = (
                    f"- {pkg}: {_version_counter(rel_ver)} → "
                    f"{_version_counter(src_ver)}"
                )
                notes = (packaging_notes or {}).get(pkg, [])
                packaging_updates.append("\n".join([entry, *notes]))

    # Container image entries.
    if source_container_pkgs is not None:
        all_containers = set(source_container_pkgs.keys())
        if release_container_pkgs:
            all_containers |= set(release_container_pkgs.keys())

        # The flavors of an image (ubi8, ubi9, ...) share one entry; each
        # sub-item is tagged with the flavors it applies to.
        prev_ver = prev_release_id or "?"
        for image, image_keys in group_image_keys(all_containers).items():
            removed_flavors: list[str] = []
            added_items: dict[str, list[tuple[str, str]]] = {}
            version_items: dict[str, list[tuple[str, str]]] = {}
            for ctr in image_keys:
                flavor = split_image_key(ctr)[1]
                src_pkgs = source_container_pkgs.get(ctr)
                rel_pkgs = (release_container_pkgs or {}).get(ctr)
                if src_pkgs is None:
                    removed_flavors.append(flavor)
                elif rel_pkgs is None:
                    # Image added: list all installed packages by upstream
                    # version, so a package shared by several flavors merges
                    # into one line (the release carries per-flavor dist tags
                    # and build counters that never match).
                    added_items[flavor] = [
                        (p, f"{p} {split_versrel(v)[0]}")
                        for p, v in sorted(src_pkgs.items())
                    ]
                else:
                    # Image changed: diff installed package lists.  Repackaged
                    # and rebuilt packages are not listed: the top-level
                    # packaging entries carry them, with the reason.
                    items: list[tuple[str, str]] = []
                    for p in sorted(src_pkgs):
                        if p not in rel_pkgs:
                            items.append(
                                (p, f"added: {p} {split_versrel(src_pkgs[p])[0]}")
                            )
                        elif classify_change(rel_pkgs[p], src_pkgs[p]) == "version":
                            old_v = split_versrel(rel_pkgs[p])[0]
                            new_v = split_versrel(src_pkgs[p])[0]
                            items.append((p, f"updated: {p} {old_v} → {new_v}"))
                    for p in sorted(rel_pkgs):
                        if p not in src_pkgs:
                            items.append((p, f"removed: {p}"))
                    if items:
                        version_items[flavor] = items
            if removed_flavors:
                tag = flavor_list(removed_flavors)
                name = f"{image} ({tag})" if tag else image
                removed.append(f"- {name} [container image]: remove image {prev_ver}")
            if added_items:
                header = f"- {image} [container image]: add image {release_id}"
                added.append("\n".join([header, *merge_flavor_items(added_items)]))
            if version_items:
                header = (
                    f"- {image} [container image]: "
                    f"update image {prev_ver} → {release_id}"
                )
                version_updates.append(
                    "\n".join([header, *merge_flavor_items(version_items)])
                )

    # Nothing fetched at all: leave placeholders for a manual write-up.  A
    # container-only unit (e.g. common:upgrade) has no source_versions but
    # its image entries are real data and must not be replaced.
    todo = "<!-- TODO: fill in manually -->"
    no_data = not source_versions and not source_container_pkgs
    if no_data:
        added = [todo]

    lines: list[str] = [f"## [{release_id}] - {today}", ""]
    if added:
        lines += ["### Added"] + added + [""]
    lines += ["### Changed"]
    if no_data:
        lines += [todo, ""]
    elif version_updates or packaging_updates:
        if version_updates:
            lines += ["#### Version updates"] + version_updates + [""]
        if packaging_updates:
            lines += ["#### Packaging updates"] + packaging_updates + [""]
    elif not added and not removed:
        lines += ["- Rebuild only: no version or packaging changes.", ""]
    else:
        lines += [""]
    if removed:
        lines += ["### Removed"] + removed + [""]
    if security_lines:
        lines += ["### Security"] + security_lines + [""]

    return "\n".join(lines)


_CHANGELOG_HEADER = (
    "# Changelog\n\n"
    "All notable changes to this project will be documented in this file.\n\n"
    "The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).\n\n"
)


def _commit_release_paths(
    commit_msg: str, committed_paths: "list[str]", release_dir: Path
) -> None:
    """Stage and commit only the release-relevant paths.

    ``committed_paths`` are repo-relative paths (as strings) explicitly
    written by the release command — e.g. ``release.yaml`` and
    ``CHANGELOG.md`` — all of them inside ``release_dir``. ``release_dir``
    (an absolute path under the repo) is added wholesale so staged deletions
    under it are picked up too. Scoping both ``git add`` and ``git commit``
    to these pathspecs ensures the resulting commit contains only release
    changes, never anything an operator had staged beforehand elsewhere in
    the working tree.
    """
    release_dir_rel = str(release_dir.relative_to(_REPO_DIR))
    pathspecs = [*committed_paths, release_dir_rel]
    subprocess.run(
        ["git", "add", "-A", "--", *pathspecs],
        cwd=_REPO_DIR,
        check=True,
    )
    subprocess.run(
        ["git", "commit", "-s", "-m", commit_msg, "--", *pathspecs],
        cwd=_REPO_DIR,
        check=True,
    )


def _derive_release_id(
    pkg_archs: "dict[str, tuple[str, str]]",
    existing_releases: "list[str]",
    release_name: str,
    versrel_lookup: "Callable[[str, str, str], str | None]",
    *,
    counter_mode: bool = False,
    major: "str | None" = None,
    prefix: str = "",
    parent_releases: "list[str] | None" = None,
) -> str:
    """Return the next release id for a source project.

    PG mode (a ``percona-postgresql[<major>]`` package is built):
    ``<prefix>MAJOR.MINOR-N`` where N is the highest own N of that minor + 1
    (see below for a unit without tags).  Counter mode (no server
    package - no percona-postgresql* package directory anywhere under the source tree, such as ``ppg:staging:common``):
    ``<release_name>-N`` where N is one plus the number of existing releases.
    The major-suffixed server package name uses *major* (the PG major of
    the source project), falling back to *release_name*.

    PG-mode ids carry *prefix* (``"extras-"`` for ``ppg:staging:18:extras``)
    and N is chosen as follows:

    * the unit has own tags of that minor: N = highest own N + 1;
    * the unit has no tag at all and *parent_releases* is given (a nested
      unit whose parent has a record): N continues the parent's count of
      that minor, so no image tag already published with the parent is
      reused;
    * otherwise N = 1.

    Counter mode passes the unit's counter name as *release_name*.
    """
    suffixed = f"percona-postgresql{major or release_name}"
    pg_pkg = "percona-postgresql"
    repo_arch = pkg_archs.get(pg_pkg)
    if not repo_arch:
        pg_pkg = suffixed
        repo_arch = pkg_archs.get(pg_pkg)
    if not repo_arch:
        if counter_mode:
            return f"{release_name}-{len(existing_releases) + 1}"
        raise SystemExit(
            f"error: package percona-postgresql (or {suffixed}) "
            "not found in the source project; use --release-id to specify manually"
        )
    repo, arch = repo_arch
    versrel = versrel_lookup(repo, arch, pg_pkg)
    if not versrel:
        raise SystemExit(
            f"error: could not get built version of {pg_pkg}; "
            "use --release-id to specify manually"
        )
    ver_parts = versrel.split("-")[0].split(".")
    major_minor = ".".join(ver_parts[:2])
    needle = f"/{prefix}{major_minor}-"
    own = [
        int(t.rsplit("-", 1)[1])
        for t in existing_releases
        if needle in t and t.rsplit("-", 1)[1].isdigit()
    ]
    if own:
        n = max(own) + 1
    elif not existing_releases and parent_releases is not None:
        # First release of a unit that shipped bundled with its parent so
        # far: continue the parent's numbering, so no image tag is reused.
        n = sum(1 for t in parent_releases if f"/{major_minor}-" in t) + 1
    else:
        n = 1
    return f"{prefix}{major_minor}-{n}"


def _tag_exists_locally(tag: str) -> bool:
    r = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"],
        capture_output=True,
        cwd=_REPO_DIR,
    )
    return r.returncode == 0


def _tag_exists_on_remote(repo_url: str, tag: str) -> bool:
    """True when *repo_url* has refs/tags/<tag>; a failed lookup warns, returns False."""
    try:
        r = subprocess.run(
            ["git", "ls-remote", "--tags", repo_url, f"refs/tags/{tag}"],
            capture_output=True,
            text=True,
            cwd=_REPO_DIR,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"warning: git ls-remote {repo_url} failed: {e}", flush=True)
        return False
    if r.returncode != 0:
        print(
            f"warning: git ls-remote {repo_url} failed: {r.stderr.strip()}",
            flush=True,
        )
        return False
    return bool(r.stdout.strip())


def _is_ancestor_of_head(sha: str) -> bool:
    r = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, "HEAD"],
        capture_output=True,
        cwd=_REPO_DIR,
    )
    return r.returncode == 0


def _confirm_release(is_first_release: bool, assume_yes: bool) -> None:
    """Ask before writing the release files; *assume_yes* skips the prompt."""
    if assume_yes:
        return
    try:
        answer = (
            input(
                "Create release? [y/N] "
                if is_first_release
                else "Update release? [y/N] "
            )
            .strip()
            .lower()
        )
    except (EOFError, KeyboardInterrupt):
        print()
        raise SystemExit("Aborted.")
    if answer not in ("y", "yes"):
        raise SystemExit("Aborted.")


def _resolve_source_commit(override: "str | None", repo_url: str) -> str:
    """The commit of main whose staging tree the release is cut from.

    Default: head SHA of the last sync-main run with successful sync jobs
    (``gh api``), so the record names what OBS actually holds.  Must be an
    ancestor of HEAD so the release branch contains the tree it claims.
    """
    if override:
        sha = override
    else:
        if not repo_url:
            raise SystemExit(
                "error: PERCONA_OBS_PACKAGING_REPO is not set in the profile; "
                "set it or pass --source-commit"
            )
        sha = last_synced_head_sha(repo_slug_from_url(repo_url))
    if not _is_ancestor_of_head(sha):
        raise SystemExit(
            f"error: source commit {sha} is not an ancestor of HEAD; "
            "rebase the release branch on main (and fetch) first"
        )
    return sha


def _shipped_tags(
    tags: "list[str]", tag_exists: "Callable[[str], bool]"
) -> "list[str]":
    """*tags* without a trailing open entry (a tag not created yet).

    Only the last entry of a record can be open: ``project release`` refreshes
    it in place until its tag exists."""
    if tags and not tag_exists(tags[-1]):
        return tags[:-1]
    return tags


def _check_first_nested_release_id(
    explicit_id: str,
    prefix: str,
    existing_releases: "list[str]",
    parent_releases: "list[str] | None",
) -> None:
    """Refuse an explicit first id of a nested unit that reuses a number the
    unit already shipped bundled with its parent.

    Applies only to a nested unit (*prefix* set) without own tags whose
    parent has a record, and only to ids shaped ``<prefix><MAJOR.MINOR>-<N>``:
    N must exceed the parent's shipped tags of that minor."""
    if not prefix or existing_releases or parent_releases is None:
        return
    m = re.fullmatch(re.escape(prefix) + r"(\d+\.\d+)-(\d+)", explicit_id)
    if not m:
        return
    major_minor, n = m.group(1), int(m.group(2))
    shipped = sum(1 for t in parent_releases if f"/{major_minor}-" in t)
    if n <= shipped:
        raise SystemExit(
            f"error: --release-id {explicit_id} reuses a number already shipped "
            f"with the parent release; the lowest allowed id is "
            f"{prefix}{major_minor}-{shipped + 1}"
        )


def _plan_release_entries(
    existing: "list[ReleaseEntry]",
    explicit_id: "str | None",
    derive_id: "Callable[[], str]",
    product: str,
    source_commit: str,
    tag_exists: "Callable[[str], bool]",
) -> "tuple[str, list[ReleaseEntry], str | None]":
    """Decide the release id and the new ``releases:`` list.

    Returns (release_id, entries, prev_release_id).  The last entry whose
    tag is not yet a git tag is *open*: without ``--release-id`` it is
    refreshed in place (same id, new source_commit) and prev_release_id is
    the entry before it.  Otherwise the next id is derived and appended.
    """
    open_entry = existing[-1] if existing and not tag_exists(existing[-1].tag) else None
    if explicit_id:
        tag = f"{product}/{explicit_id}"
        if any(e.tag == tag for e in existing):
            raise SystemExit(
                f"error: release tag {tag} is already present in release.yaml"
            )
        prev = existing[-1].tag.split("/")[-1] if existing else None
        return explicit_id, [*existing, ReleaseEntry(tag, source_commit)], prev
    if open_entry is not None:
        rid = open_entry.tag.split("/")[-1]
        print(
            f"note: {open_entry.tag} has no git tag (local or remote) — treating the release "
            "as still open and refreshing it in place",
            flush=True,
        )
        prev = existing[-2].tag.split("/")[-1] if len(existing) > 1 else None
        return rid, [*existing[:-1], ReleaseEntry(open_entry.tag, source_commit)], prev
    rid = derive_id()
    tag = f"{product}/{rid}"
    if any(e.tag == tag for e in existing):
        raise SystemExit(f"error: release tag {tag} is already present in release.yaml")
    prev = existing[-1].tag.split("/")[-1] if existing else None
    return rid, [*existing, ReleaseEntry(tag, source_commit)], prev


def _replace_changelog_section(text: str, release_id: str, section: str) -> str:
    """Replace the ``## [release_id]`` section (up to the next ``## [``) or,
    when absent, prepend *section* above the first section."""
    pattern = re.compile(
        r"## \[" + re.escape(release_id) + r"\].*?(?=\n## \[|\Z)", re.DOTALL
    )
    if pattern.search(text):
        return pattern.sub(lambda _m: section.rstrip("\n") + "\n", text, count=1)
    m = re.search(r"\n(## \[)", text)
    if m:
        pos = m.start() + 1
        return text[:pos] + section.rstrip("\n") + "\n\n" + text[pos:]
    return text.rstrip() + "\n\n" + section.rstrip("\n") + "\n"


@dataclass
class _ReleaseObsData:
    """Package versions and container image lists fetched from one OBS instance."""

    source_versions: dict[str, str]
    # None when the release project does not exist on that instance.
    release_versions: "dict[str, str] | None"
    source_container_pkgs: dict[str, dict[str, str]]
    release_container_pkgs: dict[str, dict[str, str]]
    # Keys whose previous release came from another instance than their source.
    cross_instance_versions: "set[str]" = field(default_factory=set)


def _collect_release_obs_data(
    apiurl: str,
    rootprj: str,
    source_project_id: str,
    release_project_id: str,
    noncontainer_subs: "list[str]",
    container_subs: "list[str]",
) -> _ReleaseObsData:
    """Fetch the CHANGELOG inputs of a release from one OBS instance.

    *noncontainer_subs* / *container_subs* are subproject names relative to
    *source_project_id*, classified from the tree (instance-independent).
    """
    source_obs_project = f"{rootprj}:{source_project_id}"
    release_obs_project = f"{rootprj}:{release_project_id}"

    source_versions: dict[str, str] = _fetch_project_pkg_versions(
        apiurl, source_obs_project
    )
    for subproject_name in noncontainer_subs:
        source_versions.update(
            _suffix_subproject_versions(
                _fetch_project_pkg_versions(
                    apiurl, f"{source_obs_project}:{subproject_name}"
                ),
                subproject_name,
            )
        )

    release_versions: dict[str, str] | None = None
    if _obs_project_exists(apiurl, release_obs_project):
        release_versions = _fetch_project_pkg_versions(apiurl, release_obs_project)
        for subproject_name in noncontainer_subs:
            rel_sub = f"{release_obs_project}:{subproject_name}"
            if _obs_project_exists(apiurl, rel_sub):
                release_versions.update(
                    _suffix_subproject_versions(
                        _fetch_project_pkg_versions(apiurl, rel_sub),
                        subproject_name,
                    )
                )

    # Fetch container image package lists for each container subproject.
    _print_pending("fetching container image package lists for CHANGELOG")
    source_container_pkgs: dict[str, dict[str, str]] = {}
    release_container_pkgs: dict[str, dict[str, str]] = {}
    for subproject_name in container_subs:
        sub_full = f"{source_obs_project}:{subproject_name}"
        _merge_container_pkgs(
            source_container_pkgs,
            _fetch_subproject_container_pkgs(
                apiurl, sub_full, rootprj, source_obs_project
            ),
            sub_full,
        )
    if release_versions is not None:
        # Diff against the unit's release subprojects that exist on OBS —
        # this is what makes the ubi9 old-layout → new-layout migration diff
        # correctly instead of dumping every image as "add".  Subprojects
        # outside the bundled children belong to other release units.
        prefix_len = len(release_obs_project) + 1
        for rel_sub in sorted(_fetch_obs_subproject_names(apiurl, release_obs_project)):
            if rel_sub[prefix_len:].split(":", 1)[0] not in BUNDLED_SUBPROJECTS:
                continue
            _merge_container_pkgs(
                release_container_pkgs,
                _fetch_subproject_container_pkgs(
                    apiurl, rel_sub, rootprj, release_obs_project
                ),
                rel_sub,
            )

    return _ReleaseObsData(
        source_versions=source_versions,
        release_versions=release_versions,
        source_container_pkgs=source_container_pkgs,
        release_container_pkgs=release_container_pkgs,
    )


def _collect_release_obs_data_all(
    instances: "list[tuple[str, str]]",
    source_project_id: str,
    release_project_id: str,
    noncontainer_subs: "list[str]",
    container_subs: "list[str]",
) -> "list[_ReleaseObsData]":
    """``_collect_release_obs_data`` of every (apiurl, rootprj), the instances
    queried at the same time; the result keeps the order of *instances*."""
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, len(instances))
    ) as pool:
        return list(
            pool.map(
                lambda inst: _collect_release_obs_data(
                    inst[0],
                    inst[1],
                    source_project_id,
                    release_project_id,
                    noncontainer_subs,
                    container_subs,
                ),
                instances,
            )
        )


def _merge_release_obs_data(parts: "list[_ReleaseObsData]") -> _ReleaseObsData:
    """Union per-instance CHANGELOG inputs.

    A key's source value comes from the first part that has it; its release
    value comes from that same part when it has one (so a stale copy elsewhere
    never shadows the owner's), otherwise from the first part that has it: the
    previous release of a slice may live on another instance (labs holds
    staging for the UBI slice while the previous release was cut from
    build.opensuse.org).  Keys no part has on the source side (removal
    candidates) take the first part's release value that has them.  Instances
    hold disjoint slices of a release, so an
    image present on two instances is the same image and is not an error
    (unlike the within-instance ``_merge_container_pkgs`` check).
    ``release_versions`` stays ``None`` only when no instance has the release
    project.

    The revision counter counts source commits on one instance, so counters
    from two instances are not comparable.  Package keys whose release value
    did not come from the owner instance are returned in
    ``cross_instance_versions`` so the changelog reports only their version
    changes (container image entries never compare counters).
    """

    def _paired(
        sources: "list[dict[str, Any]]", releases: "list[dict[str, Any] | None]"
    ) -> "tuple[dict[str, Any], dict[str, Any], set[str]]":
        merged_src: dict[str, Any] = {}
        owner: dict[str, int] = {}
        for i, src in enumerate(sources):
            for k, v in src.items():
                if k not in merged_src:
                    merged_src[k] = v
                    owner[k] = i
        merged_rel: dict[str, Any] = {}
        for rel in releases:
            for k, v in (rel or {}).items():
                merged_rel.setdefault(k, v)
        cross: set[str] = set()
        for k, i in owner.items():
            owner_rel = releases[i]
            if owner_rel is not None and k in owner_rel:
                merged_rel[k] = owner_rel[k]
            elif k in merged_rel:
                cross.add(k)
        return merged_src, merged_rel, cross

    source_versions, release_versions, cross_versions = _paired(
        [p.source_versions for p in parts], [p.release_versions for p in parts]
    )
    source_container_pkgs, release_container_pkgs, _ = _paired(
        [p.source_container_pkgs for p in parts],
        [p.release_container_pkgs for p in parts],
    )
    all_none = all(p.release_versions is None for p in parts)
    return _ReleaseObsData(
        source_versions=source_versions,
        release_versions=None if all_none else release_versions,
        source_container_pkgs=source_container_pkgs,
        release_container_pkgs=release_container_pkgs,
        cross_instance_versions=cross_versions,
    )


def _image_cve_security_lines(
    source_project: str,
    release_project: str,
    container_subs: "list[str]",
    source_container_pkgs: "dict[str, dict[str, str]]",
    release_container_pkgs: "dict[str, dict[str, str]]",
    dashboard_url: "str | None",
    *,
    fetcher: "Fetcher | None" = None,
) -> "list[str]":
    """Security entries for container images, from obs-dashboard CVE scans.

    Projects are named without the instance root.  Only images present on
    both sides are compared.  Any dashboard failure yields a single
    "not scanned" line instead of raising.
    """
    keys = sorted(set(source_container_pkgs) & set(release_container_pkgs))
    if not keys:
        return []
    if not dashboard_url:
        return ["- Container image CVEs not scanned (OBS_DASHBOARD_URL not set)."]
    fetch = fetcher or _default_fetcher
    image_pkgs = sorted({k.rsplit(" (", 1)[0] for k in keys})

    def collect(project: str, announce: bool) -> "dict[str, set[Finding]]":
        found: "dict[str, set[Finding]]" = {}
        for sub in container_subs:
            sub_project = f"{project}:{sub}"
            for pkg in image_pkgs:
                rows = fetch_scans(dashboard_url, sub_project, pkg, fetch)
                for repo, findings in findings_by_repo(rows).items():
                    label = _container_changelog_label(sub_project, repo, project)
                    found.setdefault(f"{pkg} ({label})", set()).update(findings)
                if announce:
                    for row in rows:
                        label = _container_changelog_label(
                            sub_project, row.get("repo", ""), project
                        )
                        print(
                            f"  scan: {pkg} ({label}) {row.get('arch', '')} "
                            f"scanned_at {row.get('scanned_at', '')}",
                            flush=True,
                        )
        return found

    try:
        previous = collect(release_project, False)
        candidate = collect(source_project, True)
    except Exception as exc:
        print(f"warning: container image CVE scan failed: {exc}", file=sys.stderr)
        return [f"- Container image CVEs not scanned (dashboard error: {exc})"]
    return image_cve_lines(keys, previous, candidate, source_container_pkgs)


def cmd_project_release_units(args: argparse.Namespace) -> None:
    """Print every releasable staging unit as JSON (git tree only)."""
    sys.stdout.write(json.dumps(list_release_units(), indent=2) + "\n")


def _server_package_instance(
    instances: "list[tuple[str, str]]", project: str, major: str
) -> "tuple[str, str, dict[str, tuple[str, str]]]":
    """(apiurl, obs_project, pkg_archs) of the instance the release id is
    derived from.

    The server package of a unit lives on the instance whose slice holds it
    (``ppg:staging:18:extras`` builds only for UBI): the first instance that
    has it wins, the ``-P`` one first.  None has it (counter mode): the first
    instance, with no package archs.
    """
    server_pkgs = ("percona-postgresql", f"percona-postgresql{major}")
    for inst_apiurl, inst_rootprj in instances:
        inst_project = f"{inst_rootprj}:{project}"
        inst_archs = _fetch_all_pkg_archs(inst_apiurl, inst_project)
        if any(pkg in inst_archs for pkg in server_pkgs):
            return inst_apiurl, inst_project, inst_archs
    first_apiurl, first_rootprj = instances[0]
    return first_apiurl, f"{first_rootprj}:{project}", {}


def _also_instance(
    also_name: str, source_path: Path, project: str
) -> "tuple[str, str] | None":
    """(apiurl, rootprj) of an ``--also-profile`` instance, or None to skip it.

    An instance whose slice holds no package of the release unit has nothing
    of it to report (``ppg:staging:16:tde`` has no UBI repository, so the
    UBI-only instance does not carry it): it has nothing for the CHANGELOG
    and is skipped.  A member inside the slice that is missing on OBS is an
    error (wrong profile or missing credentials).
    """
    also_profile = _load_profile(also_name)
    also_apiurl = also_profile.get("apiurl")
    also_rootprj = also_profile.get("rootprj")
    if not also_apiurl or not also_rootprj:
        raise SystemExit(
            f"error: --also-profile {also_name}: profile must set both "
            "apiurl and rootprj"
        )
    also_env = {**_load_profile_env(also_name), **auto_rootprj_env(also_rootprj)}
    also_filter = _load_profile_filter(also_name)
    in_slice = unit_members_in_slice(
        source_path, project, also_env, repo_filter=also_filter
    )
    if not in_slice:
        _print_same(
            f"also: {also_name} skipped ({project} has no package in its slice)"
        )
        return None
    if not _obs_project_exists(also_apiurl, f"{also_rootprj}:{in_slice[0]}"):
        raise SystemExit(
            f"error: --also-profile {also_name}: project "
            f"{also_rootprj}:{in_slice[0]} not found on {also_apiurl} "
            "(missing credentials in oscrc, or wrong profile)"
        )
    _print_same(f"also: {also_name} ({also_apiurl})")
    return also_apiurl, also_rootprj


def cmd_project_release(args: argparse.Namespace) -> None:
    """Create or update a release: release.yaml, CHANGELOG.md, project.yaml, commit, and open a PR."""
    parts = args.project.split(":")
    if len(parts) < 3 or parts[1] != "staging":
        raise SystemExit(
            "error: project release requires a staging-tier source "
            f"(<product>:staging:<version>[:<unit>]), got: {args.project}"
        )
    unit_root = bundled_parent(args.project)
    if unit_root and len(parts) > 3:
        raise SystemExit(
            f"error: {args.project} is part of release unit {unit_root}; "
            f"release that instead"
        )

    source_path = resolve_project_path(args.project)
    if not source_path.is_dir():
        raise SystemExit(
            f"error: source project directory does not exist: {source_path}"
        )
    if not any(unit_packages(source_path, args.project)):
        below = ", ".join(nested_unit_roots(source_path, args.project)) or "none"
        raise SystemExit(
            f"error: {args.project} has nothing to release (no packages in the "
            f"project or its containers/tarballs); release units below it: {below}"
        )

    if not args.rootprj:
        raise SystemExit(
            "error: rootprj is required for 'project release': "
            "supply -R/--rootprj or -P/--profile"
        )
    osc.conf.get_config(override_apiurl=args.apiurl)
    apiurl: str = osc.conf.config["apiurl"]

    loc = release_location(args.project, args.release_name)
    product, major = loc.product, loc.major
    release_name = loc.counter_name
    release_dir = loc.release_dir
    release_project = loc.release_project
    source_obs_project = f"{args.rootprj}:{args.project}"

    # A nested unit's directory may already exist as a mirror written by a
    # bundled release: only the record makes it a release of its own.
    is_first_release = not (release_dir / "release.yaml").is_file()
    parent_releases: "list[str] | None" = None
    if loc.unit_path:
        parent_record = REPO_ROOT / product / "releases" / loc.top / "release.yaml"
        if parent_record.is_file():
            parent_releases = release_tags(load_yaml(parent_record))

    # Load existing release list if updating.
    existing_entries: list[ReleaseEntry] = []
    if not is_first_release:
        existing_entries = parse_release_entries(
            load_yaml(release_dir / "release.yaml")
        )
    existing_releases: list[str] = [e.tag for e in existing_entries]

    release_env: dict[str, str] = {
        **(parse_env_overrides(args.env_overrides) if args.env_overrides else {}),
        **auto_rootprj_env(args.rootprj),
    }
    source_commit = _resolve_source_commit(
        getattr(args, "source_commit", None),
        release_env.get("PERCONA_OBS_PACKAGING_REPO", ""),
    )

    instances: list[tuple[str, str]] = [(apiurl, args.rootprj)]
    for also_name in getattr(args, "also_profiles", None) or []:
        also_instance = _also_instance(also_name, source_path, args.project)
        if also_instance:
            instances.append(also_instance)

    def _derive() -> str:
        id_apiurl, id_project, pkg_archs = _server_package_instance(
            instances, args.project, major
        )
        return _derive_release_id(
            pkg_archs,
            existing_releases,
            release_name,
            lambda repo, arch, pkg: _fetch_pkg_versrel(
                id_apiurl, id_project, repo, arch, pkg
            ),
            counter_mode=not tree_has_server_package(source_path),
            major=major,
            prefix=loc.id_prefix,
            parent_releases=parent_releases,
        )

    repo_url = release_env.get("PERCONA_OBS_PACKAGING_REPO", "")

    def tag_exists(t: str) -> bool:
        return _tag_exists_locally(t) or (
            bool(repo_url) and _tag_exists_on_remote(repo_url, t)
        )

    if parent_releases is not None:
        # The parent may have been cut on this branch first: its open entry
        # is not shipped yet and must not count (staging images number from main).
        parent_releases = _shipped_tags(parent_releases, tag_exists)
    if args.release_id:
        _check_first_nested_release_id(
            args.release_id, loc.id_prefix, existing_releases, parent_releases
        )
    release_id, new_entries, prev_release_id = _plan_release_entries(
        existing_entries,
        args.release_id or None,
        _derive,
        product,
        source_commit,
        tag_exists,
    )
    tag = f"{product}/{release_id}"
    is_refresh = bool(existing_entries) and existing_entries[-1].tag == tag

    # Source project topology comes from the tree, unfiltered: the release
    # snapshot is instance-agnostic and each instance's `sync release` slices
    # it (spec Section 4).  Env vars follow the same precedence as sync.
    source_cfg = resolve_project_config(
        source_path, release_env, repo_filter=RepositoryFilter.EMPTY
    )
    source_repos = source_cfg.get("repositories", [])
    source_debuginfo = source_cfg.get("debuginfo")
    source_prjconf = (source_cfg.get("project-config") or "").strip()

    # Build CHANGELOG section by diffing source vs release OBS package versions.
    _print_pending("fetching package versions for CHANGELOG")

    noncontainer_subs: list[str] = []
    container_subs: list[str] = []
    for sub_obs_id, sub_path in release_unit_members(source_path, args.project)[1:]:
        subproject_name = sub_obs_id[len(args.project) + 1 :]
        if has_container_images(sub_path):
            container_subs.append(subproject_name)
        else:
            noncontainer_subs.append(subproject_name)

    obs_data = _merge_release_obs_data(
        _collect_release_obs_data_all(
            instances, args.project, release_project, noncontainer_subs, container_subs
        )
    )
    source_versions = obs_data.source_versions
    release_versions = obs_data.release_versions
    source_container_pkgs = obs_data.source_container_pkgs
    release_container_pkgs = obs_data.release_container_pkgs

    security_lines: list[str] | None = None
    if not getattr(args, "no_cve_scan", False):
        _print_pending("scanning upstream release notes for CVE fixes")
        prev_tag_for_scan = f"{product}/{prev_release_id}" if prev_release_id else None
        try:
            changed_pkgs = _build_changed_packages(
                source_versions, release_versions, source_path
            )
            scan_result = scan_release_cves(
                changed_pkgs, source_path, prev_tag_for_scan
            )
            security_lines = scan_result.lines or None
        except Exception as exc:  # belt and braces: the scan must never kill a cut
            print(f"warning: CVE scan failed: {exc}", flush=True)
        _print_pending("scanning container images for fixed CVEs")
        try:
            image_lines = _image_cve_security_lines(
                args.project,
                release_project,
                container_subs,
                source_container_pkgs,
                release_container_pkgs,
                release_env.get("OBS_DASHBOARD_URL")
                or os.environ.get("OBS_DASHBOARD_URL"),
            )
        except Exception as exc:  # belt and braces: the scan must never kill a cut
            print(f"warning: container image CVE scan failed: {exc}", flush=True)
            image_lines = []
        security_lines = [*(security_lines or []), *image_lines] or None

    _print_pending("collecting packaging commits for CHANGELOG")
    version_only_keys = obs_data.cross_instance_versions
    if version_only_keys:
        print(
            f"warning: {len(version_only_keys)} package(s) have their "
            "previous release on another OBS instance; revision counters are "
            "not comparable there, only version changes are reported for them",
            file=sys.stderr,
            flush=True,
        )
    repo_slug: "str | None" = None
    if repo_url:
        try:
            repo_slug = repo_slug_from_url(repo_url)
        except SystemExit:
            repo_slug = None
    try:
        packaging_notes = _packaging_notes(
            _packaging_changed_keys(
                source_versions, release_versions, version_only_keys
            ),
            source_path,
            _previous_source_commit(new_entries),
            source_commit,
            repo_slug,
        )
    except Exception as exc:  # belt and braces: notes must never kill a cut
        print(
            f"warning: packaging commit lookup failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        packaging_notes = None
    changelog_section = _build_changelog_section(
        release_id,
        source_versions,
        release_versions,
        source_path,
        source_container_pkgs=source_container_pkgs or None,
        release_container_pkgs=release_container_pkgs or None,
        prev_release_id=prev_release_id,
        security_lines=security_lines,
        packaging_notes=packaging_notes,
        version_only_keys=version_only_keys,
    )

    # Build release.yaml content.
    release_data: dict = {
        "repository": "${PERCONA_OBS_PACKAGING_REPO}",
        "project": args.project,
        "releases": [dump_release_entry(e) for e in new_entries],
    }

    # Build project.yaml for the release directory.
    release_title_name = ":".join((loc.top, *loc.unit_path))
    project_data: dict = {
        "title": f"{product} releases {release_title_name}",
        "description": (
            f"Release project for {args.project} (OBS project {release_project}).\n"
            "Binaries are populated by osc release and builds are disabled.\n"
            "This project is read-only — do not add or edit packages directly.\n"
        ),
        "build": False,
        "repositories": _strip_internal_paths(source_repos, args.project),
    }
    if source_debuginfo:
        project_data["debuginfo"] = source_debuginfo
    if source_prjconf:
        project_data["project-config"] = source_prjconf
    top_cfg_no_env = _load_project_config_with_inheritance(
        source_path, repo_filter=RepositoryFilter.EMPTY
    )
    top_qa = _mirror_qa_entries(
        top_cfg_no_env, source_path, args.project, args.project, release_project
    )
    if top_qa is not None:
        project_data["qa"] = top_qa

    if is_first_release:
        commit_msg = f"Release {release_project} ({release_id})"
    elif is_refresh:
        commit_msg = f"Refresh release {release_project} ({release_id})"
    else:
        commit_msg = f"Update release {release_project} ({release_id})"

    # Preview and confirm.
    kind = "First" if is_first_release else "Refresh" if is_refresh else "Update"
    print(f"{kind} release: {release_project}")
    print(f"  Tag:         {tag}")
    print(f"  Directory:   {release_dir.relative_to(_REPO_DIR)}/")
    if not is_first_release:
        print("  Mirrors:     regenerated from staging source (stale dirs removed)")
    print()
    print("  CHANGELOG section preview:")
    for line in changelog_section.splitlines()[:10]:
        print(f"    {line}")
    if changelog_section.count("\n") > 10:
        print("    ...")
    print()
    print(f"  Commit message: {commit_msg}")
    print()

    _confirm_release(is_first_release, bool(getattr(args, "yes", False)))

    # Write files.
    committed_paths: list[str] = []

    if is_first_release:
        release_dir.mkdir(parents=True, exist_ok=True)

        release_file = release_dir / "release.yaml"
        with release_file.open("w") as f:
            yaml.dump(release_data, f, default_flow_style=False, allow_unicode=True)
        _print_create(str(release_file.relative_to(_REPO_DIR)))
        committed_paths.append(str(release_file.relative_to(_REPO_DIR)))

        changelog_file = release_dir / "CHANGELOG.md"
        changelog_file.write_text(
            _CHANGELOG_HEADER + changelog_section + "\n", encoding="utf-8"
        )
        _print_create(str(changelog_file.relative_to(_REPO_DIR)))
        committed_paths.append(str(changelog_file.relative_to(_REPO_DIR)))

        committed_paths += _write_release_tree(
            release_dir,
            project_data,
            source_path,
            args.project,
            release_project,
            product,
            release_title_name,
        )

    else:
        # Update path: append tag to releases list and prepend changelog section.
        release_file = release_dir / "release.yaml"
        with release_file.open("w") as f:
            yaml.dump(release_data, f, default_flow_style=False, allow_unicode=True)
        _print_create(str(release_file.relative_to(_REPO_DIR)))
        committed_paths.append(str(release_file.relative_to(_REPO_DIR)))

        changelog_file = release_dir / "CHANGELOG.md"
        if changelog_file.is_file():
            existing_changelog = changelog_file.read_text("utf-8")
            new_content = _replace_changelog_section(
                existing_changelog, release_id, changelog_section
            )
        else:
            new_content = _CHANGELOG_HEADER + changelog_section + "\n"
        changelog_file.write_text(new_content, encoding="utf-8")
        _print_create(str(changelog_file.relative_to(_REPO_DIR)))
        committed_paths.append(str(changelog_file.relative_to(_REPO_DIR)))

        committed_paths += _write_release_tree(
            release_dir,
            project_data,
            source_path,
            args.project,
            release_project,
            product,
            release_title_name,
        )

    # Commit.
    _commit_release_paths(commit_msg, committed_paths, release_dir)
    _print_ok(commit_msg)


_FREEZE_WORDING = {
    True: {"changed": "frozen", "unchanged": "already frozen"},
    False: {"changed": "unfrozen", "unchanged": "already unfrozen"},
}


def cmd_project_freeze(args: argparse.Namespace) -> None:
    """Freeze or unfreeze release units (``args.frozen``)."""
    projects: "list[str]" = []
    for unit in args.units:
        try:
            projects.extend(unit_freeze.unit_obs_projects(unit, args.rootprj))
        except ValueError as exc:
            sys.exit(f"error: {exc}: {unit}")
    # main() skips osc configuration for the `project` group, so load the
    # credentials here, as the other project subcommands that talk to OBS do.
    osc.conf.get_config(override_apiurl=args.apiurl)
    apiurl = osc.conf.config["apiurl"]
    wording = _FREEZE_WORDING[args.frozen]
    for project, outcome in unit_freeze.apply_freeze(
        apiurl, projects, args.frozen, args.dry_run
    ):
        print(f"{project}  {wording.get(outcome, outcome)}")


def cmd_project_freeze_status(args: argparse.Namespace) -> None:
    """Print release units that are frozen or partially frozen."""
    osc.conf.get_config(override_apiurl=args.apiurl)
    apiurl = osc.conf.config["apiurl"]
    found: "list[str]" = []
    for entry in list_release_units():
        unit = entry["unit"]
        states = unit_freeze.frozen_projects(
            apiurl, unit_freeze.unit_obs_projects(unit, args.rootprj)
        ).values()
        if states and all(s == "frozen" for s in states):
            found.append(unit)
        elif any(s in ("frozen", "partial") for s in states):
            found.append(f"{unit} (partial)")
    for line in found:
        print(line)
    if found and args.github_warning:
        print(f"::warning::Frozen release units: {', '.join(found)}")
