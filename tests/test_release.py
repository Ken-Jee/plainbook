"""Exercise publication with no network, registry or release credentials."""
import ast
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())


class Release(unittest.TestCase):
    def test_first_release_and_stale_finish_with_real_checksums(self):
        from tools.release import publish
        image = "example.invalid/test"
        tag = "v1.2.3"
        digest = "sha256:" + "1" * 64
        calls, releases = [], []

        def command(*args):
            calls.append(args)
            if args[:2] == ("gh", "api"):
                return json.dumps([releases])
            if args[:3] == ("gh", "release", "create"):
                self.assertIn("--latest=false", args)
                releases.append(dict(tag_name=tag, draft=False, prerelease=False))
            if args[:3] == ("gh", "release", "download"):
                for file in Path("release").iterdir():
                    (Path(args[-1]) / file.name).write_bytes(file.read_bytes())
            if args[:3] == ("gh", "release", "view"):
                return tag
            if "inspect" in args:
                return "Digest: " + digest

        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.object(publish, "run", command), \
                patch.dict(os.environ, GITHUB_REPOSITORY="local/test", GITHUB_SHA="commit"):
            folder = Path("release")
            folder.mkdir()
            names = [f"plainbook-{i}.tar.gz" for i in range(4)]
            names += ["install.sh", "install.ps1", "compose.yaml", "compose.password.yaml", "IMAGE_DIGEST"]
            checksums = ""
            for name in names:
                content = digest.encode() if name == "IMAGE_DIGEST" else name.encode()
                (folder / name).write_bytes(content)
                checksums += f"{hashlib.sha256(content).hexdigest()}  {name}\n"
            (folder / "SHA256SUMS").write_text(checksums)
            publish.promote(tag, image)
            self.assertIn(("gh", "release", "edit", tag, "--latest"), calls)
            releases.append(dict(tag_name="v1.2.10", draft=False, prerelease=False))
            calls.clear()
            publish.promote(tag, image)
            self.assertEqual([c[-2] for c in calls if "--tag" in c], [image + ":1.2.3"])
            self.assertFalse(any("edit" in c for c in calls))
            calls.clear()
            (folder / "install.sh").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "checksums"):
                publish.promote(tag, image)
            self.assertFalse(any("--tag" in c for c in calls))

    def test_only_the_approved_publisher_can_choose_latest(self):
        jobs = WORKFLOW["jobs"]
        publish = jobs["publish"]
        self.assertNotIn("latest", jobs["check"]["outputs"])
        self.assertEqual(publish["environment"], "release")
        self.assertNotIn("${{", publish["concurrency"]["group"])
        self.assertFalse(publish["concurrency"]["cancel-in-progress"])
        self.assertIn("publish.py promote", publish["steps"][-1]["run"])

    def test_publication_needs_the_full_suite_on_the_same_commit(self):
        jobs = WORKFLOW["jobs"]
        self.assertIn("suite", jobs["publish"]["needs"])
        steps = jobs["suite"]["steps"]
        self.assertIn("actions/checkout@", steps[0]["uses"])
        self.assertNotIn("ref", steps[0]["with"])
        self.assertIn("tools/test-all.sh", [s.get("run") for s in steps])

    def test_native_test_classes_are_in_the_runner(self):
        run = subprocess.run(["bash", "tools/test-all.sh", "native-inventory"], cwd=ROOT,
                             text=True, capture_output=True, check=True)
        for file in (ROOT / "tests").glob("native_*.py"):
            for cls in ast.parse(file.read_text()).body:
                if isinstance(cls, ast.ClassDef) and any(
                    isinstance(m, ast.FunctionDef) and m.name.startswith("test_") for m in cls.body
                ):
                    self.assertIn("tests/" + file.name, run.stdout, cls.name)

    def test_retry_repairs_aliases_without_rebuilding_the_published_version(self):
        from tools.release import publish
        tag = "v1.2.3"
        calls = []
        def command(*args):
            calls.append(args)
            if args[:2] == ("gh", "api"):
                return json.dumps([[dict(tag_name=tag, draft=False, prerelease=False)]])
            if args[:3] == ("gh", "release", "view"):
                return tag
        with patch.dict(os.environ, GITHUB_REPOSITORY="local/test", GITHUB_SHA="commit"), \
                patch.object(publish, "run", command), patch.object(publish, "verify_files", return_value="digest"), \
                patch.object(publish, "check_image"):
            publish.promote(tag, "local/image")
        self.assertFalse(any(c[:3] == ("gh", "release", "create") for c in calls))
        self.assertEqual([c[-2:] for c in calls if "--tag" in c],
                         [(f"local/image:{alias}", "local/image@digest") for alias in ["1.2.3", "1.2", "latest"]])
        self.assertIn(("gh", "release", "edit", tag, "--latest"), calls)

    def test_release_order_and_partial_retry(self):
        from tools.release import publish
        tag = "v1.2.3"
        def stable(version):
            return dict(tag_name=version, draft=False, prerelease=False)
        with patch.object(publish, "run") as run:
            for current, latest in [([], True), ([stable("v1.2.2")], True),
                                    ([stable("v1.2.10")], False), ([stable(tag)], True),
                                    ([dict(stable("v2.0.0-rc.1"), prerelease=True)], True)]:
                run.return_value = json.dumps([current])
                self.assertEqual(publish.decision(tag), (tag in [r["tag_name"] for r in current], latest))
            run.return_value = "[[]]"
            self.assertEqual(publish.decision("v1.3.0-rc.1"), (False, False))
            for invalid in ["", "[]", "[{}]", '[[{"tag_name":"v1.2.3"}]]', '[[null]]',
                            json.dumps([[stable("unknown")]])]:
                run.return_value = invalid
                with self.assertRaises(ValueError):
                    publish.decision(tag)
            run.side_effect = subprocess.CalledProcessError(1, "gh")
            with self.assertRaises(subprocess.CalledProcessError):
                publish.decision(tag)
