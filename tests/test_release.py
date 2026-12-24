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

    def test_retry_replaces_only_its_own_unfinished_draft(self):
        from tools.release import publish
        tag = "v1.2.3"
        draft = dict(tag_name=tag, id=57, name="Plainbook " + tag, draft=True, prerelease=False,
                     author={"login": "github-actions[bot]"},
                     assets=[{"name": "install.sh"}])
        other = dict(draft, tag_name="v2.0.0", id=58)
        releases = [other, draft]
        commands = []
        def run(*args):
            commands.append(args)
            if args[:2] == ("gh", "api"):
                if "--paginate" in args:
                    return json.dumps([releases])
                self.assertEqual(args[-1], "repos/{owner}/{repo}/releases/57")
                if "DELETE" in args:
                    releases.remove(draft)
                    return ""
                return json.dumps(draft)
            if args[:3] == ("gh", "release", "create"):
                self.assertEqual(releases, [other])
                releases.append(dict(draft, id=59, draft=False))
            if args[:3] == ("gh", "release", "view"):
                return tag

        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.object(publish, "run", run), \
                patch.dict(os.environ, GITHUB_REPOSITORY="local/test", GITHUB_SHA="commit"), \
                patch.object(publish, "verify_files", return_value="digest"), patch.object(publish, "check_image"):
            Path("release").mkdir()
            Path("release/install.sh").touch()
            self.assertEqual(publish.decision(tag), (False, True))
            self.assertFalse(any("DELETE" in cmd for cmd in commands))
            publish.promote(tag, "local/image")
            self.assertEqual(sum("DELETE" in cmd for cmd in commands), 1)
            self.assertEqual(releases[0], other)
            self.assertFalse(releases[1]["draft"])

    def test_reject_conflicting_drafts_and_published_releases(self):
        from tools.release import publish
        tag = "v1.2.3"
        draft = dict(tag_name=tag, id=57, name="Plainbook " + tag, draft=True, prerelease=False,
                     author={"login": "github-actions[bot]"}, assets=[])
        for releases in [[draft, dict(draft, id=58)], [draft, dict(draft, draft=False)],
                         [dict(draft, author={"login": "person"})], [dict(draft, name="Other")], [dict(draft, prerelease=True)]]:
            with self.subTest(releases=releases), patch.object(publish, "run", return_value=json.dumps([releases])) as run:
                with self.assertRaises(ValueError):
                    publish.decision(tag)
                self.assertEqual(run.call_count, 1)

    def test_draft_cleanup_rechecks_the_id_and_rejects_unexpected_assets(self):
        from tools.release import publish
        tag = "v1.2.3"
        draft = dict(tag_name=tag, id=57, name="Plainbook " + tag, draft=True, prerelease=False,
                     author={"login": "github-actions[bot]"}, assets=[])
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.object(publish, "verify_files", return_value="digest"), \
                patch.object(publish, "check_image"):
            Path("release").mkdir()
            for fresh in [dict(draft, draft=False), dict(draft, id=58), dict(draft, tag_name="v2.0.0"),
                          dict(draft, author={"login": "person"}), dict(draft, assets=[{"name": "manual.zip"}])]:
                with self.subTest(fresh=fresh), patch.object(publish, "run", side_effect=[
                        json.dumps([[draft]]), json.dumps(fresh)]) as run:
                    with self.assertRaises(ValueError):
                        publish.promote(tag, "local/image")
                    self.assertFalse(any("DELETE" in cmd.args for cmd in run.call_args_list))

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

    def test_suite_keeps_logs_separate_from_release_archives_even_on_failure(self):
        jobs = WORKFLOW["jobs"]
        steps = jobs["suite"]["steps"]
        test = next(s for s in steps if s.get("run") == "tools/test-all.sh")
        uploads = [s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertEqual(len(uploads), 1)
        upload = uploads[0]
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[a-f0-9]{40}$")
        self.assertEqual(upload["if"], "always()")
        self.assertGreater(steps.index(upload), steps.index(test))
        self.assertEqual(upload["with"]["path"], test["env"]["OUT"])
        self.assertIn("runner.temp", test["env"]["OUT"])
        self.assertTrue(upload["with"]["name"].startswith("suite-logs-"))
        collect = next(s for s in jobs["publish"]["steps"] if s.get("uses", "").startswith("actions/download-artifact@"))
        self.assertEqual(collect["with"]["pattern"], "{linux,macos}-*")

    def test_failed_suite_prints_bounded_unittest_blocks_and_retains_full_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "fake-python"
            fake.write_text("""#!/bin/sh
echo 'unrelated output before the failures'
echo '======================================================================'
echo 'FAIL: test_receipt (Example)'
echo '----------------------------------------------------------------------'
echo 'Traceback (most recent call last):'
echo 'AssertionError: wrong amount'
echo '======================================================================'
echo 'ERROR: test_bill (Example)'
echo '----------------------------------------------------------------------'
echo 'ValueError: missing date'
printf '%060000d\\n' 0
echo 'oversize tail'
echo '======================================================================'
echo 'FAIL: test_plan (Example)'
echo '----------------------------------------------------------------------'
echo 'AssertionError: wrong month'
echo '----------------------------------------------------------------------'
for n in 1 2 3 4 5 6; do
  echo "FAIL: test_large_$n (Example)"
  printf '%06000d\\n' 0
done
echo 'Ran 9 tests in 0.001s'
echo 'FAILED (failures=8, errors=1)'
echo 'unrelated output after the failures'
exit 1
""")
            fake.chmod(0o700)
            run = subprocess.run(["bash", "tools/test-all.sh", "python"], cwd=ROOT,
                                 env=dict(os.environ, PYTHON=str(fake), OUT=tmp), text=True, capture_output=True)
            self.assertNotEqual(run.returncode, 0)
            for detail in ("FAIL: test_receipt", "AssertionError: wrong amount", "ERROR: test_bill",
                           "ValueError: missing date", "FAIL: test_plan", "AssertionError: wrong month", "truncated"):
                self.assertIn(detail, run.stdout)
            self.assertIn("failure details truncated", run.stdout)
            self.assertNotIn("unrelated output", run.stdout)
            self.assertNotIn("oversize tail", run.stdout)
            self.assertLess(len(run.stdout.encode()), 35000)
            self.assertIn("oversize tail", (Path(tmp) / "python-unittest.log").read_text())

    def test_known_faults_in_libraries_are_looked_for_without_stopping_a_release(self):
        import yaml
        flows = {f.name: yaml.safe_load(f.read_text()) for f in (ROOT / ".github/workflows").glob("*.yml")}
        uses = {name: [s["uses"] for j in w["jobs"].values() for s in j.get("steps", []) if "uses" in s] for name, w in flows.items()}
        checks = [name for name, used in uses.items() if any("cargo-deny" in u for u in used)]
        self.assertEqual(checks, ["dependencies.yml"])
        # YAML reads the key `on` as true. No push, pull request or tag starts it, so it cannot fail one.
        self.assertEqual(set(flows["dependencies.yml"][True]), {"schedule", "workflow_dispatch"})
        for name, used in uses.items():
            for action in used:
                self.assertRegex(action, r"@[0-9a-f]{40}$", name)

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
                                    ([stable("latest"), stable("v1.2.10")], False), ([stable("unknown")], True), ([stable(tag)], True),
                                    ([dict(stable("v2.0.0-rc.1"), prerelease=True)], True)]:
                run.return_value = json.dumps([current])
                self.assertEqual(publish.decision(tag), (tag in [r["tag_name"] for r in current], latest))
            run.return_value = "[[]]"
            self.assertEqual(publish.decision("v1.3.0-rc.1"), (False, False))
            for invalid in ["", "[]", "[{}]", '[[{"tag_name":"v1.2.3"}]]', '[[null]]']:
                run.return_value = invalid
                with self.assertRaises(ValueError):
                    publish.decision(tag)
            run.side_effect = subprocess.CalledProcessError(1, "gh")
            with self.assertRaises(subprocess.CalledProcessError):
                publish.decision(tag)
