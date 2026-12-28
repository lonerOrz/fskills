from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / ".github" / "scripts" / "source.py"


def load_source_module():
    spec = importlib.util.spec_from_file_location("fskills_source", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class SourceCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.source = load_source_module()
        self.temp = tempfile.TemporaryDirectory(prefix="fskills-test-")
        self.root = Path(self.temp.name)
        self.source.PROJECT_ROOT = self.root
        self.source.SOURCE_FILE = self.root / "source.toml"
        self.source.LOCK_FILE = self.root / "source.lock.toml"
        self.root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_config(self, text: str) -> None:
        self.source.SOURCE_FILE.write_text(text, encoding="utf-8")

    def run_command(self, func, *args, **kwargs) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = func(*args, **kwargs)
        return code, output.getvalue()


    def make_snapshot(self, paths: tuple[str, ...]):
        files = frozenset(self.source.PurePosixPath(path) for path in paths)
        directories: set = set()
        for path in files:
            for parent in path.parents:
                if parent != self.source.PurePosixPath("."):
                    directories.add(parent)
        return self.source.RepositorySnapshot(
            branch="main",
            commit="a" * 40,
            files=files,
            directories=frozenset(directories),
        )

    def test_selectors_exclude_without_listing_includes(self) -> None:
        snapshot = self.make_snapshot(
            (
                "skills/keep/SKILL.md",
                "skills/drop/SKILL.md",
                "skills/drop-extra/SKILL.md",
            )
        )
        packages = self.source.resolve_packages(
            snapshot,
            ("skills/*", "!skills/drop", "!skills/not-upstream"),
        )
        self.assertEqual(
            [package.name for package in packages], ["drop-extra", "keep"]
        )

        # Upstream additions are picked up without touching the exclusion list.
        snapshot = self.make_snapshot(
            (
                "skills/keep/SKILL.md",
                "skills/drop/SKILL.md",
                "skills/new/SKILL.md",
            )
        )
        packages = self.source.resolve_packages(snapshot, ("skills/*", "!skills/drop"))
        self.assertEqual([package.name for package in packages], ["keep", "new"])

    def test_selector_validation_requires_include_and_accepts_exclusions(self) -> None:
        self.source.validate_selector("!skills/duplicate")
        self.source.validate_selector("!skills/*")
        with self.assertRaises(self.source.SourceError):
            self.source.validate_selector("!")
        with self.assertRaises(self.source.SourceError):
            self.source.validate_selector("!!skills/duplicate")

        self.write_config(
            '[[sources]]\n'
            'repo = "owner/foo"\n'
            'skills = ["!skills/duplicate"]\n'
        )
        with self.assertRaises(self.source.SourceError):
            self.source.parse_sources()


    def test_star_selector_wraps_root_skill_or_falls_back_to_all(self) -> None:
        root = self.make_snapshot(("SKILL.md",))
        packages = self.source.resolve_packages(root, ("*",), "repo-leaf")
        self.assertEqual(
            [(package.name, package.source_path.as_posix()) for package in packages],
            [("repo-leaf", ".")],
        )

        nested = self.make_snapshot(
            ("pkg/skill/SKILL.md", "other/SKILL.md")
        )
        packages = self.source.resolve_packages(
            nested, ("*", "!other"), "repo-leaf"
        )
        self.assertEqual(
            [package.name for package in packages],
            ["pkg"],
        )

    def test_add_uses_candidate_validation_and_renders_block(self) -> None:
        self.write_config("")
        code, _ = self.run_command(
            self.source.cmd_add,
            "owner/repo",
            target="skills/custom",
            skills=("skills/a", "skills/b"),
        )
        self.assertEqual(code, 0)
        specs = self.source.parse_sources()
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].repo, "owner/repo")
        self.assertEqual(specs[0].target, Path("skills/custom"))
        self.assertEqual(specs[0].selectors, ("skills/a", "skills/b"))

        code, output = self.run_command(self.source.cmd_add, "owner/repo")
        self.assertEqual(code, 1)
        self.assertIn("already configured", output)

    def test_remove_prunes_config_target_and_lock_only(self) -> None:
        self.write_config(
            '[[sources]]\n'
            'repo = "owner/foo"\n'
            'target = "skills/foo"\n'
            'skills = ["skills/*"]\n'
            '\n'
            '# keep this comment with bar\n'
            '[[sources]]\n'
            'repo = "owner/bar"\n'
            'target = "skills/bar"\n'
            'skills = ["skills/*"]\n'
        )
        foo_target = self.root / "skills" / "foo"
        bar_target = self.root / "skills" / "bar"
        (foo_target / "pkg").mkdir(parents=True)
        (bar_target / "pkg").mkdir(parents=True)
        (foo_target / "pkg" / "SKILL.md").write_text("foo", encoding="utf-8")
        self.source.write_lock_atomic(
            {
                "owner/foo": "a" * 40,
                "owner/bar": "b" * 40,
            }
        )

        code, output = self.run_command(self.source.cmd_remove, "https://github.com/owner/foo")
        self.assertEqual(code, 0, output)
        self.assertFalse(foo_target.exists())
        self.assertTrue(bar_target.exists())
        self.assertEqual(self.source.load_lock(), {"owner/bar": "b" * 40})
        text = self.source.SOURCE_FILE.read_text(encoding="utf-8")
        self.assertNotIn("owner/foo", text)
        self.assertIn("# keep this comment with bar", text)
        specs = self.source.parse_sources()
        self.assertEqual([spec.identifier for spec in specs], ["owner/bar"])

    def test_remove_local_source_keeps_source_directory(self) -> None:
        self.write_config(
            '[[sources]]\n'
            'path = "skills/loner"\n'
            'skills = ["*"]\n'
        )
        local_dir = self.root / "skills" / "loner"
        local_dir.mkdir(parents=True)
        (local_dir / "SKILL.md").write_text("local", encoding="utf-8")

        code, output = self.run_command(self.source.cmd_remove, "skills/loner")
        self.assertEqual(code, 0, output)
        self.assertTrue(local_dir.exists())
        self.assertEqual(self.source.parse_sources(), ())

    def test_edit_updates_fields_and_prunes_old_target(self) -> None:
        self.write_config(
            '[[sources]]\n'
            'repo = "owner/foo"\n'
            'target = "skills/foo"\n'
            'skills = ["skills/*"]\n'
            '\n'
            '# comment for bar\n'
            '[[sources]]\n'
            'repo = "owner/bar"\n'
            'target = "skills/bar"\n'
            'skills = ["skills/*"]\n'
        )
        old_target = self.root / "skills" / "foo"
        (old_target / "pkg").mkdir(parents=True)
        self.source.write_lock_atomic({"owner/foo": "a" * 40})

        code, output = self.run_command(
            self.source.cmd_edit,
            "owner/foo",
            target="skills/renamed",
            skills=("skills/a", "skills/b"),
            branch="dev",
        )
        self.assertEqual(code, 0, output)
        self.assertFalse(old_target.exists())
        text = self.source.SOURCE_FILE.read_text(encoding="utf-8")
        self.assertIn("# comment for bar", text)
        specs = self.source.parse_sources()
        self.assertEqual(specs[0].target, Path("skills/renamed"))
        self.assertEqual(specs[0].selectors, ("skills/a", "skills/b"))
        self.assertEqual(specs[0].branch, "dev")
        self.assertEqual(self.source.load_lock(), {"owner/foo": "a" * 40})

    def test_edit_invalid_change_leaves_config_untouched(self) -> None:
        original = (
            '[[sources]]\n'
            'repo = "owner/foo"\n'
            'target = "skills/foo"\n'
            'skills = ["skills/*"]\n'
            '\n'
            '[[sources]]\n'
            'repo = "owner/bar"\n'
            'target = "skills/bar"\n'
            'skills = ["skills/*"]\n'
        )
        self.write_config(original)

        code, output = self.run_command(
            self.source.cmd_edit,
            "owner/foo",
            target="skills/bar",
        )
        self.assertEqual(code, 1)
        self.assertIn("multiple sources use the same target", output)
        self.assertEqual(self.source.SOURCE_FILE.read_text(encoding="utf-8"), original)

    def test_edit_local_rejects_remote_only_options(self) -> None:
        original = (
            '[[sources]]\n'
            'path = "skills/loner"\n'
            'skills = ["*"]\n'
        )
        self.write_config(original)
        code, output = self.run_command(
            self.source.cmd_edit,
            "skills/loner",
            branch="main",
        )
        self.assertEqual(code, 1)
        self.assertIn("local source cannot specify", output)
        self.assertEqual(self.source.SOURCE_FILE.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
