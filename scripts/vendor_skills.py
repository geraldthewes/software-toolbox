#!/usr/bin/env python3
"""Copy skills from upstream git repos into .agents/skills and keep them in sync.

vendor/skills.toml lists each source repo and the skills taken from it.
vendor/skills.lock.json records the upstream commit and a content hash per
skill, so a later sync can tell an upstream change from a local edit.
Upstream files are copied, never executed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
# git runs with a fixed argv and no shell.
import subprocess  # nosec B404
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

log = logging.getLogger("vendor_skills")

MANIFEST = Path("vendor/skills.toml")
LOCK = Path("vendor/skills.lock.json")
LICENSES = Path("vendor/licenses")
SKILLS = Path(".agents/skills")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class VendorError(Exception):
    """A failure to report and exit on; nothing was changed for that source."""


@dataclass(frozen=True)
class Source:
    name: str
    repo: str
    ref: str
    license: str | None
    skills: dict[str, str]


def _relative(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise VendorError(f"{where}: expected a path string")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise VendorError(f"{where}: path must stay inside the upstream repo: {value}")
    return value


def load_manifest(path: Path) -> dict[str, Source]:
    """Parse the manifest. Names and paths are validated before any copy."""
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise VendorError(f"cannot read {path}: {exc}") from exc
    sources: dict[str, Source] = {}
    owner: dict[str, str] = {}
    for name, raw in data.get("sources", {}).items():
        if not _NAME.match(name):
            raise VendorError(f"bad source name: {name}")
        repo, ref = raw.get("repo"), raw.get("ref", "main")
        if not isinstance(repo, str) or not isinstance(ref, str):
            raise VendorError(f"source {name}: repo and ref must be strings")
        license_ = raw.get("license")
        if license_ is not None:
            license_ = _relative(license_, f"source {name} license")
        skills: dict[str, str] = {}
        for skill, skill_path in raw.get("skills", {}).items():
            if not _NAME.match(skill):
                raise VendorError(f"source {name}: bad skill name: {skill}")
            if skill in owner:
                raise VendorError(f"skill {skill} is listed by {owner[skill]} and {name}")
            owner[skill] = name
            skills[skill] = _relative(skill_path, f"source {name} skill {skill}")
        sources[name] = Source(name, repo, ref, license_, skills)
    return sources


def load_lock(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"sources": {}, "skills": {}}
    try:
        lock: dict[str, Any] = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise VendorError(f"cannot read {path}: {exc}") from exc
    lock.setdefault("sources", {})
    lock.setdefault("skills", {})
    return lock


def write_lock(path: Path, lock: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")


def tree_hash(directory: Path) -> str:
    """sha256 over every file's relative path and bytes, in sorted order."""
    digest = hashlib.sha256()
    for file in sorted(p for p in directory.rglob("*") if p.is_file()):
        digest.update(file.relative_to(directory).as_posix().encode() + b"\0")
        digest.update(file.read_bytes() + b"\0")
    return digest.hexdigest()


def referenced_skills(text: str, names: set[str]) -> set[str]:
    """Skill names that appear quoted, backticked, or as /name in text."""
    found = set()
    for name in names:
        pattern = rf"[\"'`]{re.escape(name)}[\"'`]|(?<![\w/])/{re.escape(name)}\b"
        if re.search(pattern, text):
            found.add(name)
    return found


def fetch(repo: str, ref: str, dest: Path) -> str:
    """Shallow-clone ref of repo into dest and return the commit SHA."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        subprocess.run(  # nosec B603 B607
            ["git", "clone", "--quiet", "--depth", "1", "--branch", ref, repo, str(dest)],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
        return subprocess.run(  # nosec B603 B607
            ["git", "rev-parse", "HEAD"],
            cwd=dest,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise VendorError(f"cannot fetch {repo}@{ref}: {exc.stderr.strip()}") from exc


def _upstream_dir(checkout: Path, relative: str, skill: str) -> Path:
    path = checkout / relative
    if not (path / "SKILL.md").is_file():
        raise VendorError(f"{skill}: no SKILL.md at {relative} upstream")
    links = [p for p in path.rglob("*") if p.is_symlink()]
    if path.is_symlink() or links:
        raise VendorError(f"{skill}: upstream folder contains symlinks; refusing to copy")
    return path


def _guard_local(root: Path, skill: str, lock: dict[str, Any], force: bool) -> None:
    """Refuse to touch a local skill, or a vendored one edited by hand."""
    dest = root / SKILLS / skill
    if not dest.exists():
        return
    entry = lock["skills"].get(skill)
    if entry is None:
        raise VendorError(f"{skill}: {dest} exists and is not vendored; rename one of them")
    if not force and tree_hash(dest) != entry["sha256"]:
        raise VendorError(f"{skill}: vendored copy was edited locally; use --force to discard")


def _upstream_skill_names(checkout: Path) -> set[str]:
    return {p.parent.name for p in checkout.rglob("SKILL.md") if ".git" not in p.parts}


def sync_source(root: Path, source: Source, checkout: Path, commit: str,
                lock: dict[str, Any], force: bool) -> list[str]:
    """Validate every skill of source, then copy them. Returns report lines."""
    stale = [s for s, e in lock["skills"].items()
             if e["source"] == source.name and s not in source.skills]
    planned = {s: _upstream_dir(checkout, p, s) for s, p in source.skills.items()}
    for skill in [*planned, *stale]:
        _guard_local(root, skill, lock, force)
    license_path = checkout / source.license if source.license else None
    if license_path is not None and not license_path.is_file():
        raise VendorError(f"source {source.name}: no licence file {source.license}")

    report = []
    for skill, upstream in planned.items():
        dest = root / SKILLS / skill
        new_hash = tree_hash(upstream)
        old = lock["skills"].get(skill)
        if old and old["sha256"] == new_hash and dest.exists() and tree_hash(dest) == new_hash:
            report.append(f"unchanged {skill}")
        else:
            if dest.exists():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(upstream, dest)
            report.append(f"updated {skill} {old['commit'][:7]} -> {commit[:7]}"
                          if old else f"added {skill} @ {commit[:7]}")
        lock["skills"][skill] = {"source": source.name, "path": source.skills[skill],
                                 "commit": commit, "sha256": new_hash}
    for skill in stale:
        if (root / SKILLS / skill).exists():
            shutil.rmtree(root / SKILLS / skill)
        del lock["skills"][skill]
        report.append(f"removed {skill} (no longer in manifest)")
    if license_path is not None:
        target = root / LICENSES / source.name / PurePosixPath(source.license or "").name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(license_path, target)
    lock["sources"][source.name] = {"repo": source.repo, "ref": source.ref, "commit": commit}

    upstream_names = _upstream_skill_names(checkout)
    vendored = set(lock["skills"])
    for skill in planned:
        text = (root / SKILLS / skill / "SKILL.md").read_text()
        for missing in sorted(referenced_skills(text, upstream_names - {skill}) - vendored):
            report.append(f"warning: {skill} references {missing}, which is not vendored")
    return report


def sync(root: Path, names: list[str] | None, force: bool) -> list[str]:
    """Sync the named sources (all when None). The lock is written per source."""
    sources = load_manifest(root / MANIFEST)
    unknown = [n for n in names or [] if n not in sources]
    if unknown:
        raise VendorError(f"unknown source: {', '.join(unknown)}")
    lock = load_lock(root / LOCK)
    report = []
    for source in (sources[n] for n in (names or list(sources))):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "checkout"
            commit = fetch(source.repo, source.ref, checkout)
            report.append(f"[{source.name}] {source.repo}@{source.ref} {commit[:7]}")
            report.extend(sync_source(root, source, checkout, commit, lock, force))
        write_lock(root / LOCK, lock)
    return report


def check(root: Path) -> list[str]:
    """Offline drift report: skills edited, missing, or not yet synced."""
    sources = load_manifest(root / MANIFEST)
    lock = load_lock(root / LOCK)
    listed = {s for src in sources.values() for s in src.skills}
    problems = []
    for skill in (s for src in sources.values() for s in src.skills):
        entry, dest = lock["skills"].get(skill), root / SKILLS / skill
        if entry is None:
            problems.append(f"{skill}: in manifest but not synced")
        elif not dest.exists():
            problems.append(f"{skill}: missing from {SKILLS}")
        elif tree_hash(dest) != entry["sha256"]:
            problems.append(f"{skill}: modified locally")
    problems.extend(f"{s}: in lock but not in manifest" for s in lock["skills"] if s not in listed)
    return problems


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(prog="vendor_skills.py", description=__doc__.split("\n")[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="toolbox checkout (default: this script's repo)")
    sub = parser.add_subparsers(dest="command", required=True)
    sync_cmd = sub.add_parser("sync", help="fetch upstream and update vendored skills")
    sync_cmd.add_argument("sources", nargs="*", help="source names (default: all)")
    sync_cmd.add_argument("--force", action="store_true", help="discard local edits")
    sub.add_parser("check", help="report vendored skills that differ from the lock")
    args = parser.parse_args(argv)
    try:
        if args.command == "sync":
            for line in sync(args.root, args.sources or None, args.force):
                log.info(line)
            log.info("Review with: git diff -- .agents/skills vendor")
            return 0
        problems = check(args.root)
        for line in problems:
            log.error(line)
        return 1 if problems else 0
    except VendorError as exc:
        log.error("error: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
