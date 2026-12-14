#!/usr/bin/env python3
"""Tests for scripts/vendor_skills.py. Upstream is a local git repo; no network."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import vendor_skills  # noqa: E402


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class Fixture(unittest.TestCase):
    """A toolbox root and an upstream repo with three skills."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.upstream = base / "upstream"
        self.root = base / "toolbox"
        self.upstream.mkdir()
        self.root.mkdir()
        git(self.upstream, "init", "-q", "-b", "main")
        write(self.upstream / "LICENSE", "MIT\n")
        write(self.upstream / "skills/a/grill-me/SKILL.md", 'Call the Skill tool with "grilling".\n')
        write(self.upstream / "skills/b/grilling/SKILL.md", "grill\n")
        write(self.upstream / "skills/b/grilling/agents/openai.yaml", "x: 1\n")
        write(self.upstream / "skills/b/other/SKILL.md", "other\n")
        self.commit_upstream()
        write(self.root / ".agents/skills/local-skill/SKILL.md", "mine\n")
        self.write_manifest({"grill-me": "skills/a/grill-me", "grilling": "skills/b/grilling"})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def commit_upstream(self) -> str:
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-q", "-m", "c")
        return git(self.upstream, "rev-parse", "HEAD")

    def write_manifest(self, skills: dict[str, str]) -> None:
        lines = [
            "[sources.up]",
            f'repo = "{self.upstream.as_uri()}"',
            'ref = "main"',
            'license = "LICENSE"',
            "",
            "[sources.up.skills]",
            *(f'{name} = "{path}"' for name, path in skills.items()),
        ]
        write(self.root / "vendor/skills.toml", "\n".join(lines) + "\n")

    def sync(self, force: bool = False) -> list[str]:
        return vendor_skills.sync(self.root, None, force)

    def skill(self, name: str) -> Path:
        return self.root / ".agents/skills" / name


class ManifestTest(Fixture):
    def test_parses_sources(self) -> None:
        sources = vendor_skills.load_manifest(self.root / "vendor/skills.toml")
        self.assertEqual(list(sources), ["up"])
        self.assertEqual(sources["up"].skills["grilling"], "skills/b/grilling")
        self.assertEqual(sources["up"].license, "LICENSE")

    def test_rejects_bad_skill_name(self) -> None:
        self.write_manifest({"../evil": "skills/a/grill-me"})
        with self.assertRaises(vendor_skills.VendorError):
            vendor_skills.load_manifest(self.root / "vendor/skills.toml")

    def test_rejects_escaping_path(self) -> None:
        self.write_manifest({"grill-me": "../outside"})
        with self.assertRaises(vendor_skills.VendorError):
            vendor_skills.load_manifest(self.root / "vendor/skills.toml")

    def test_rejects_skill_in_two_sources(self) -> None:
        path = self.root / "vendor/skills.toml"
        text = path.read_text()
        text +='\n[sources.two]\nrepo = "x"\nref = "main"\n\n[sources.two.skills]\ngrilling = "p"\n'
        path.write_text(text)
        with self.assertRaises(vendor_skills.VendorError):
            vendor_skills.load_manifest(path)


class TreeHashTest(unittest.TestCase):
    def test_changes_with_content_and_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            write(d / "SKILL.md", "a")
            first = vendor_skills.tree_hash(d)
            self.assertEqual(first, vendor_skills.tree_hash(d))
            write(d / "SKILL.md", "b")
            second = vendor_skills.tree_hash(d)
            self.assertNotEqual(first, second)
            (d / "SKILL.md").rename(d / "OTHER.md")
            self.assertNotEqual(second, vendor_skills.tree_hash(d))


class DependencyHintTest(unittest.TestCase):
    def test_finds_quoted_and_slash_references(self) -> None:
        text = 'Call "grilling" then `domain-modeling`, or /tdd. Do the pr now.'
        found = vendor_skills.referenced_skills(text, {"grilling", "domain-modeling", "tdd", "pr"})
        self.assertEqual(found, {"grilling", "domain-modeling", "tdd"})


class SyncTest(Fixture):
    def test_first_sync_copies_skills_license_and_lock(self) -> None:
        report = self.sync()
        self.assertEqual((self.skill("grilling") / "agents/openai.yaml").read_text(), "x: 1\n")
        self.assertTrue((self.skill("grill-me") / "SKILL.md").exists())
        self.assertFalse(self.skill("other").exists())
        self.assertEqual((self.root / "vendor/licenses/up/LICENSE").read_text(), "MIT\n")
        lock = json.loads((self.root / "vendor/skills.lock.json").read_text())
        head = git(self.upstream, "rev-parse", "HEAD")
        self.assertEqual(lock["skills"]["grilling"]["commit"], head)
        self.assertEqual(lock["skills"]["grilling"]["source"], "up")
        self.assertTrue(any("added grill-me" in line for line in report))

    def test_second_sync_is_unchanged_then_update_is_reported(self) -> None:
        self.sync()
        self.assertTrue(any("unchanged grilling" in line for line in self.sync()))
        write(self.upstream / "skills/b/grilling/SKILL.md", "grill v2\n")
        self.commit_upstream()
        report = self.sync()
        self.assertTrue(any("updated grilling" in line for line in report))
        self.assertEqual((self.skill("grilling") / "SKILL.md").read_text(), "grill v2\n")

    def test_upstream_file_removal_is_mirrored(self) -> None:
        self.sync()
        (self.upstream / "skills/b/grilling/agents/openai.yaml").unlink()
        self.commit_upstream()
        self.sync()
        self.assertFalse((self.skill("grilling") / "agents").exists())

    def test_local_edit_blocks_sync_unless_forced(self) -> None:
        self.sync()
        write(self.skill("grilling") / "SKILL.md", "hand edit\n")
        with self.assertRaises(vendor_skills.VendorError):
            self.sync()
        self.assertEqual((self.skill("grilling") / "SKILL.md").read_text(), "hand edit\n")
        self.sync(force=True)
        self.assertEqual((self.skill("grilling") / "SKILL.md").read_text(), "grill\n")

    def test_refuses_to_overwrite_local_skill(self) -> None:
        self.write_manifest({"local-skill": "skills/b/grilling"})
        with self.assertRaises(vendor_skills.VendorError):
            self.sync(force=True)
        self.assertEqual((self.skill("local-skill") / "SKILL.md").read_text(), "mine\n")

    def test_missing_upstream_path_fails_without_changes(self) -> None:
        self.write_manifest({"grill-me": "skills/a/grill-me", "gone": "skills/nope"})
        with self.assertRaises(vendor_skills.VendorError):
            self.sync()
        self.assertFalse(self.skill("grill-me").exists())

    def test_skill_dropped_from_manifest_is_removed(self) -> None:
        self.sync()
        self.write_manifest({"grilling": "skills/b/grilling"})
        report = self.sync()
        self.assertFalse(self.skill("grill-me").exists())
        lock = json.loads((self.root / "vendor/skills.lock.json").read_text())
        self.assertNotIn("grill-me", lock["skills"])
        self.assertTrue(any("removed grill-me" in line for line in report))

    def test_warns_about_unvendored_dependency(self) -> None:
        self.write_manifest({"grill-me": "skills/a/grill-me"})
        report = self.sync()
        self.assertTrue(any("grill-me references grilling" in line for line in report))

    def test_unknown_source_name_fails(self) -> None:
        with self.assertRaises(vendor_skills.VendorError):
            vendor_skills.sync(self.root, ["nope"], False)


class CheckTest(Fixture):
    def test_reports_drift_and_missing(self) -> None:
        self.sync()
        self.assertEqual(vendor_skills.check(self.root), [])
        write(self.skill("grilling") / "SKILL.md", "hand edit\n")
        self.assertEqual(vendor_skills.check(self.root), ["grilling: modified locally"])
        self.write_manifest({"grill-me": "skills/a/grill-me", "grilling": "skills/b/grilling", "new": "skills/b/other"})
        self.assertIn("new: in manifest but not synced", vendor_skills.check(self.root))

    def test_main_exit_codes(self) -> None:
        self.assertEqual(vendor_skills.main(["--root", str(self.root), "sync"]), 0)
        self.assertEqual(vendor_skills.main(["--root", str(self.root), "check"]), 0)
        write(self.skill("grilling") / "SKILL.md", "hand edit\n")
        self.assertEqual(vendor_skills.main(["--root", str(self.root), "check"]), 1)
        self.assertEqual(vendor_skills.main(["--root", str(self.root), "sync"]), 1)


if __name__ == "__main__":
    unittest.main()
