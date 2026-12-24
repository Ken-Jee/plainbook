from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text()
COMPOSE_TEXT = (ROOT / "compose.yaml").read_text()
COMPOSE = yaml.safe_load(COMPOSE_TEXT)
DOCKERIGNORE = [ln.strip() for ln in (ROOT / ".dockerignore").read_text().splitlines() if ln.strip()]


def secret_mode(entry: dict) -> int:
    raw = entry["mode"]
    return int(raw, 8) if isinstance(raw, str) else int(raw)


class Dockerfile(unittest.TestCase):
    def test_it_runs_as_an_unprivileged_user(self):
        users = re.findall(r"(?m)^USER\s+(\S+)", DOCKERFILE)
        self.assertTrue(users)
        for user in users:
            self.assertNotIn(user.lower(), ("root", "0"))
        self.assertRegex(DOCKERFILE, r"useradd\b.*--uid\s+\d{4,}")

    def test_it_declares_a_healthcheck_on_the_health_endpoint(self):
        self.assertRegex(DOCKERFILE, r"(?m)^HEALTHCHECK\b")
        self.assertIn("/api/health", DOCKERFILE)

    def test_it_does_not_write_bytecode_in_the_image(self):
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", DOCKERFILE)

    def test_the_published_image_uses_the_release_binaries(self):
        prebuilt = DOCKERFILE.split("AS prebuilt", 1)[1].split("\nFROM ", 1)[0]
        self.assertIn("COPY --from=dist ${TARGETARCH}/moneyhub /usr/local/bin/moneyhub", prebuilt)
        self.assertIn("NOTICES", prebuilt)
        self.assertRegex(prebuilt, r"(?m)^USER moneyhub$")
        self.assertRegex(DOCKERFILE, r"(?m)^FROM base AS prebuilt$")

    def test_the_static_build_vendors_openssl_and_bundles_sqlite(self):
        static = DOCKERFILE.split("AS static-build", 1)[1].split("\nFROM ", 1)[0]
        self.assertIn("--features workers/bundled,platform/vendored-openssl", static)
        self.assertIn("--notices", static)

    def test_it_starts_the_server(self):
        self.assertRegex(DOCKERFILE, r'CMD\s+\["moneyhub",\s*"serve"\]')

    def test_it_declares_the_data_dir_and_port(self):
        self.assertIn("MONEYHUB_DATA_DIR=/data", DOCKERFILE)
        self.assertRegex(DOCKERFILE, r"(?m)^VOLUME\s+/data")
        self.assertRegex(DOCKERFILE, r"(?m)^EXPOSE\s+8151")

    def test_no_secrets_are_baked_into_the_image(self):
        self.assertNotIn("MONEYHUB_PASSWORD=", DOCKERFILE)
        for line in DOCKERFILE.splitlines():
            if line.startswith("COPY"):
                self.assertNotIn("secret", line.lower())
                self.assertNotIn(".env", line)


class TwoNames(unittest.TestCase):
    """The program is `plainbook`, and `moneyhub` (its old name) keeps working, in every way it ships."""

    def test_both_image_stages_answer_to_plainbook(self):
        for stage in ("AS runtime", "AS prebuilt"):
            body = DOCKERFILE.split(stage, 1)[1].split("\nFROM ", 1)[0]
            self.assertRegex(body, r"for name in plainbook .*; do ln -s moneyhub /usr/local/bin/\$name", stage)

    def test_cargo_install_gets_both_commands(self):
        cargo = (ROOT / "rust/crates/server/Cargo.toml").read_text()
        self.assertIn('name = "moneyhub"', cargo)
        self.assertIn('name = "plainbook"', cargo)

    def test_the_installer_runs_the_program_as_plainbook(self):
        install = (ROOT / "install.sh").read_text()
        self.assertIn('ln -s moneyhub "$next/bin/plainbook"', install)
        self.assertIn('exec "$pb__prog/bin/plainbook" "$@"', install)
        self.assertIn("for f in bin/plainbook bin/moneyhub ", install, "uninstall removes both")

    def test_the_release_checks_every_archive_for_both_names(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text()
        self.assertEqual(workflow.count("tools/release/check-archive.sh"), 2, "the Linux and macOS jobs")

    @unittest.skipUnless(shutil.which("tar") and shutil.which("gzip"), "needs tar and gzip")
    def test_a_packed_archive_holds_both_names(self):
        import tempfile
        version = re.search(r'(?m)^version = "(.*)"', (ROOT / "rust/crates/server/Cargo.toml").read_text())[1]
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            fake = d / "moneyhub"
            fake.write_text(f'#!/bin/sh\necho "$(basename "$0") {version}"\n')
            fake.chmod(0o755)
            (d / "NOTICES").write_text("made-up notices\n")
            target = "x86_64-unknown-linux-musl"
            run = lambda *argv: subprocess.run(argv, capture_output=True, text=True, timeout=60)
            res = run("sh", str(ROOT / "tools/release/pack.sh"), target, str(fake), str(d / "NOTICES"), str(d / "out"))
            self.assertEqual(res.returncode, 0, res.stderr)
            archive = d / "out" / f"plainbook-{target}.tar.gz"
            res = run("sh", str(ROOT / "tools/release/check-archive.sh"), str(archive))
            self.assertEqual(res.returncode, 0, res.stderr)
            (d / "x").mkdir()
            self.assertEqual(run("tar", "-xzf", str(archive), "-C", str(d / "x")).returncode, 0)
            top = d / "x" / f"plainbook-{target}"
            self.assertEqual(run(str(top / "plainbook"), "--version").stdout.strip(), f"plainbook {version}")
            self.assertEqual(run(str(top / "moneyhub"), "--version").stdout.strip(), f"moneyhub {version}")

    def test_the_archive_check_refuses_an_archive_without_plainbook(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            top = Path(d) / "plainbook-x"
            top.mkdir()
            for f in ("moneyhub", "install.sh", "LICENSE", "NOTICES"):
                (top / f).write_text("x\n")
            archive = Path(d) / "plainbook-x.tar.gz"
            subprocess.run(["tar", "-czf", str(archive), "-C", d, "plainbook-x"], check=True)
            res = subprocess.run(["sh", str(ROOT / "tools/release/check-archive.sh"), str(archive)],
                                 capture_output=True, text=True, timeout=60)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("plainbook -> moneyhub", res.stderr)


class Compose(unittest.TestCase):
    def test_the_expected_services_are_there(self):
        services = COMPOSE["services"]
        for name in ("app", "sync", "jobs", "demo"):
            self.assertIn(name, services)
        self.assertEqual(services["demo"].get("profiles"), ["demo"], "the demo stays opt-in")

    def test_the_web_and_worker_services_are_hardened(self):
        for name in ("app", "sync", "jobs"):
            svc = COMPOSE["services"][name]
            self.assertTrue(svc["read_only"], name)
            self.assertTrue(svc["init"], name)
            self.assertEqual(svc["cap_drop"], ["ALL"], name)
            self.assertIn("no-new-privileges:true", svc["security_opt"], name)
            self.assertTrue(svc["tmpfs"], name)
            self.assertEqual(svc["restart"], "unless-stopped", name)

    def test_the_workers_run_the_expected_commands(self):
        self.assertEqual(COMPOSE["services"]["sync"]["command"], ["moneyhub", "sync", "--watch"])
        self.assertEqual(COMPOSE["services"]["jobs"]["command"],
                         ["moneyhub", "schedule", "--jobs", "push,receipts,backup,audit,uploads"])

    def test_only_the_sync_service_syncs(self):
        jobs = COMPOSE["services"]["jobs"]["command"]
        self.assertEqual(jobs[-2:], ["--jobs", "push,receipts,backup,audit,uploads"])
        self.assertNotIn("sync", jobs[-1].split(","))
        self.assertIn("sync", COMPOSE["services"]["sync"]["command"])

    def test_the_published_ports_stay_on_loopback(self):
        for name in ("app", "demo"):
            ports = COMPOSE["services"][name]["ports"]
            for port in ports:
                self.assertTrue(port.startswith("127.0.0.1:"), f"{name} exposes {port}")
                self.assertNotIn("0.0.0.0", port)

    def test_the_time_zone_comes_from_the_same_files_as_every_setting(self):
        """TZ under `environment` would hide the one in a person's own env_file. The demo reads no file."""
        for name, svc in COMPOSE["services"].items():
            self.assertEqual(svc["environment"].get("TZ"), "${TZ:-}" if name == "demo" else None, name)

    def test_the_documented_line_finds_the_time_zone(self):
        """Runs the lines from the guide against a made-up /etc."""
        import tempfile
        guide = (ROOT / "docs/install.md").read_text()
        lines = [[x for x in guide.splitlines() if "/etc/localtime" in x or "TZ=%s" in x]]
        self.assertEqual(len(lines[0]), 2)
        self.assertIn("(docs/install.md#already-use-docker)", (ROOT / "README.md").read_text())
        self.assertRegex(guide, r"(?m)^#+ Already use Docker")
        zone = "/usr/share/zoneinfo/America/New_York"
        for what, link, text, before, want in [
                ("a link", zone, None, "", "TZ=America/New_York"),
                ("a Mac", "/var/db/timezone/zoneinfo/Europe/Paris", None, "", "TZ=Europe/Paris"),
                ("a plain file", "", "Asia/Tokyo\n", "", "TZ=Asia/Tokyo"),
                ("only /etc/timezone", None, "Asia/Tokyo\n", "", "TZ=Asia/Tokyo"),
                ("no answer", "", None, "", ""),
                ("an .env without a last newline", zone, None, "MONEYHUB_PORT=9000", "MONEYHUB_PORT=9000 TZ=America/New_York")]:
            with self.subTest(what), tempfile.TemporaryDirectory() as d:
                etc = Path(d, "etc")
                etc.mkdir()
                if link:
                    (etc / "localtime").symlink_to(link)
                elif link == "":
                    (etc / "localtime").write_bytes(b"TZif2")
                if text:
                    (etc / "timezone").write_text(text)
                env = Path(d, ".env")
                env.write_text(before)
                subprocess.run(["sh", "-c", "\n".join(lines[0]).replace("/etc/", f"{etc}/")], cwd=d, check=True, capture_output=True)
                self.assertEqual(" ".join(env.read_text().split()), want)

    def test_the_documented_lines_keep_env_files_private(self):
        """Every guide block that writes .env or .env.sync, run up to that line in an empty folder."""
        import re
        import tempfile
        blocks = [b for f in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
                  for b in re.findall(r"```sh\n(.*?)```", f.read_text(), re.S) if re.search(r">>? *\.env", b)]
        self.assertGreaterEqual(len(blocks), 4)
        for block in blocks:
            with self.subTest(block), tempfile.TemporaryDirectory() as d:
                stubs = "umask 022; curl() { :; }; docker() { echo MADE_UP=1; }; sudo() { :; }\n"
                subprocess.run(["sh", "-c", stubs + block], cwd=d, capture_output=True, timeout=20)
                made = {f.name: oct(f.stat().st_mode & 0o777) for f in Path(d).glob(".env*")}
                self.assertTrue(made)
                self.assertEqual(set(made.values()), {"0o600"}, made)

    def test_it_starts_from_the_compose_file_alone(self):
        # No secrets folder, no .env, no build: `docker compose up -d` in an empty folder.
        self.assertNotIn("secrets", COMPOSE)
        for name in ("app", "sync", "jobs", "demo"):
            svc = COMPOSE["services"][name]
            self.assertNotIn("secrets", svc, name)
            self.assertEqual(svc["image"], "ghcr.io/ken-jee/plainbook:${PLAINBOOK_VERSION:-latest}", name)
            self.assertEqual(svc["build"], ".", f"{name} keeps the build fallback for a copy of the repository")
            self.assertIsNone(svc.get("environment", {}).get("MONEYHUB_NO_AUTH"), name)

    def test_the_optional_password_file_goes_to_the_app_only(self):
        extra = yaml.safe_load((ROOT / "compose.password.yaml").read_text())
        self.assertEqual(sorted(extra["services"]), ["app"], "no worker needs it")
        for name in ("app",):
            svc = extra["services"][name]
            self.assertEqual(svc["environment"]["MONEYHUB_PASSWORD_FILE"], "/run/secrets/moneyhub_password")
            entry = svc["secrets"][0]
            self.assertEqual((entry["source"], entry["target"]), ("moneyhub_password", "moneyhub_password"))
            self.assertEqual((entry["uid"], entry["gid"]), ("10001", "10001"))
            self.assertEqual(secret_mode(entry), 0o400)
        self.assertEqual(extra["secrets"]["moneyhub_password"]["file"], "./secrets/moneyhub_password")
        self.assertIn("secrets/", (ROOT / ".gitignore").read_text())

    def test_the_sync_worker_gets_no_sign_in_password(self):
        svc = COMPOSE["services"]["sync"]
        self.assertNotIn("secrets", svc)
        self.assertEqual(svc["environment"]["MONEYHUB_PASSWORD_FILE"], "", "one in .env must not reach it either")

    def test_the_optional_bank_key_file_goes_to_the_sync_worker_only(self):
        extra = yaml.safe_load((ROOT / "compose.bank-key.yaml").read_text())
        self.assertEqual(list(extra["services"]), ["sync"])
        sync = extra["services"]["sync"]
        self.assertEqual(sync["environment"]["MONEYHUB_BANK_KEY_FILE"], "/run/secrets/moneyhub_bank_key")
        self.assertEqual(secret_mode(sync["secrets"][0]), 0o400)
        self.assertEqual(extra["secrets"]["moneyhub_bank_key"]["file"], "./secrets/moneyhub_bank_key")

    def test_only_the_sync_worker_mounts_the_bank_key_volume(self):
        self.assertEqual(COMPOSE["services"]["sync"]["environment"]["MONEYHUB_BANK_KEY_FILE"], "/bank-key/bank.key")
        self.assertIn("bank-key:/bank-key", COMPOSE["services"]["sync"]["volumes"])
        for name, svc in COMPOSE["services"].items():
            if name != "sync":
                self.assertFalse(any("bank-key" in v for v in svc.get("volumes", [])), name)
        self.assertEqual(COMPOSE["services"]["sync"]["environment"]["MONEYHUB_SYNC_STATE_DIR"], "/bank-key")
        self.assertIn("chown moneyhub /data /bank-key /helper && chmod 700 /bank-key /helper", (ROOT / "Dockerfile").read_text())

    def test_only_the_sync_worker_can_write_the_helper_volume(self):
        mounts = {name: [v for v in svc.get("volumes", []) if v.split(":")[0] == "helper"]
                  for name, svc in COMPOSE["services"].items()}
        self.assertEqual({n: m for n, m in mounts.items() if m}, {"sync": ["helper:/helper"], "app": ["helper:/helper:ro"]})
        for name in ("sync", "app"):
            self.assertEqual(COMPOSE["services"][name]["environment"]["MONEYHUB_HELPER_DIR"], "/helper")

    def test_plugins_are_never_loaded_in_the_sync_worker(self):
        plugins = yaml.safe_load((ROOT / "compose.plugins.yaml").read_text())
        self.assertNotIn("sync", plugins["services"])

    def test_every_service_may_read_env_and_only_sync_its_own_file(self):
        entries = {name: svc["env_file"] for name, svc in COMPOSE["services"].items() if "env_file" in svc}
        self.assertEqual({n: [e["path"] for e in v] for n, v in entries.items()},
                         {"app": [".env"], "jobs": [".env"], "ocr": [".env"], "sync": [".env", ".env.sync"]}, "the last one wins")
        self.assertFalse(any(e.get("required", True) for v in entries.values() for e in v), "the files are optional")

    def test_each_service_gets_only_the_secrets_it_needs(self):
        """A new secret in the program must be sorted into the lists of compose.yaml too."""
        import re
        text = "\n".join(f.read_text() for f in (ROOT / "rust/crates").glob("*/src/**/*.rs"))
        secrets = set(re.findall(r'\bsecret\(\s*"([A-Z_]+)"', text)) | {"MONEYHUB_AGENT_TOKEN", "MONEYHUB_BANK_KEY", "PLAID_CLIENT_ID", "PLAID_SECRET"}
        bank = {n for n in secrets if re.search("BANK_KEY|SIMPLEFIN|PLAID", n)}
        alerts = {n for n in secrets if re.search("VAPID|PUSH|WEBHOOK", n)}
        self.assertEqual((len(bank), len(alerts)), (5, 3))
        for name, may in (("app", secrets - bank), ("jobs", alerts), ("ocr", set()), ("sync", bank)):
            emptied = {n for n, v in COMPOSE["services"][name]["environment"].items() if v == ""}
            self.assertEqual(emptied, {n + end for n in secrets - may for end in ("", "_FILE")}, name)

    def test_the_sync_env_file_is_ignored_by_git(self):
        ignored = [ln.strip() for ln in (ROOT / ".gitignore").read_text().splitlines()]
        self.assertIn(".env.sync", ignored)

    def test_only_the_web_service_keeps_the_healthcheck(self):
        self.assertNotIn("healthcheck", COMPOSE["services"]["app"])
        for name in ("sync", "jobs"):
            self.assertEqual(COMPOSE["services"][name]["healthcheck"], {"disable": True}, name)

    def test_the_demo_service_is_hardened_too(self):
        svc = COMPOSE["services"]["demo"]
        self.assertTrue(svc["read_only"])
        self.assertTrue(svc["init"])
        self.assertEqual(svc["cap_drop"], ["ALL"])
        self.assertIn("no-new-privileges:true", svc["security_opt"])
        self.assertTrue(any(t.startswith("/data") for t in svc["tmpfs"]), svc["tmpfs"])
        self.assertNotIn("env_file", svc, "the demo reads no env file at all")


class Dockerignore(unittest.TestCase):
    def test_it_keeps_junk_and_secrets_out_of_the_build_context(self):
        for entry in (".git", "tests", "secrets", "data", ".env*", "*.tar.gz", "__pycache__", "*.sqlite*"):
            self.assertIn(entry, DOCKERIGNORE)


@unittest.skipUnless(shutil.which("docker"), "docker is not installed")
class ComposeValidates(unittest.TestCase):
    def run_compose(self, *argv):
        res = subprocess.run(["docker", "compose", *argv], cwd=ROOT, capture_output=True, text=True, timeout=60)
        if res.returncode and "daemon" in (res.stderr or "").lower():
            self.skipTest("no docker daemon")
        return res

    def test_the_file_parses_and_every_published_port_is_loopback(self):
        res = self.run_compose("config")
        self.assertEqual(res.returncode, 0, res.stderr)
        parsed = yaml.safe_load(res.stdout)
        for name, svc in parsed["services"].items():
            for port in svc.get("ports") or []:
                self.assertEqual(port["host_ip"], "127.0.0.1", f"{name} publishes {port}")

    def test_a_full_env_file_goes_on_working(self):
        import json
        import tempfile
        hashed = "scrypt$16384$8$1$c2FsdA$aGFzaA"
        with tempfile.TemporaryDirectory() as d:
            Path(d, "mine.yaml").write_text("services: {app: {env_file: [mine.env]}}\n")
            Path(d, "mine.env").write_text("MONEYHUB_PASSWORD=mine-only\nMONEYHUB_ORIGINS=https://mine.example\nTZ=Asia/Tokyo\n")
            for name in ("compose.yaml", "compose.password.yaml"):
                (Path(d) / name).write_text((ROOT / name).read_text())
            Path(d, ".env").write_text(f"MONEYHUB_PASSWORD_HASH='{hashed}'\nMONEYHUB_VAPID_KEY=vapid\nMONEYHUB_RECEIPTS=0\n"
                                       "MONEYHUB_BANK_SOURCE=plaid\nPLAID_ENV=production\nMONEYHUB_PORT=9000\nTZ=America/Denver\nOTHER_APP_KEY=other\n")
            Path(d, ".env.sync").write_text("MONEYHUB_BANK_SOURCE=simplefin\nPLAID_SECRET=bank\n")
            clean = {k: v for k, v in os.environ.items() if not k.startswith(("MONEYHUB_", "PLAID_")) and k != "TZ"}

            def config(*files, more=()):
                argv = ["docker", "compose", *more, *[x for f in files for x in ("-f", f)], "--profile", "ocr", "config", "--format", "json"]
                res = subprocess.run(argv, cwd=d, env=clean, capture_output=True, text=True, timeout=60)
                self.assertEqual(res.returncode, 0, res.stderr)
                return {n: {k: v.replace("$$", "$") for k, v in s["environment"].items() if v}
                        for n, s in json.loads(res.stdout)["services"].items()}
            env = config("compose.yaml")
            with_file = config("compose.yaml", "compose.password.yaml")
            with_mine = config("compose.yaml", "mine.yaml")
            elsewhere = config("compose.yaml", more=("--env-file", "mine.env"))
        self.assertEqual(env["app"]["MONEYHUB_PASSWORD_HASH"], hashed)
        self.assertEqual({n: e.get("MONEYHUB_VAPID_KEY") for n, e in env.items()},
                         {"app": "vapid", "jobs": "vapid", "sync": None, "ocr": None})
        for name in ("app", "jobs", "ocr"):
            self.assertEqual((env[name]["MONEYHUB_RECEIPTS"], env[name]["MONEYHUB_BANK_SOURCE"]), ("0", "plaid"), name)
            self.assertNotIn("PLAID_SECRET", env[name], name)
        self.assertEqual([with_mine["app"][k] for k in ("MONEYHUB_PASSWORD", "MONEYHUB_ORIGINS", "MONEYHUB_RECEIPTS")],
                         ["mine-only", "https://mine.example", "0"], "a file named in someone's own override still counts")
        self.assertEqual(elsewhere["app"]["MONEYHUB_PASSWORD_HASH"], hashed, "--env-file does not hide .env")
        self.assertEqual({e["TZ"] for e in [*env.values(), *elsewhere.values()]}, {"America/Denver"})
        self.assertEqual(with_mine["app"]["TZ"], "Asia/Tokyo")
        self.assertEqual([env["sync"][k] for k in ("MONEYHUB_BANK_SOURCE", "PLAID_ENV", "PLAID_SECRET", "MONEYHUB_PORT")],
                         ["simplefin", "production", "bank", "8151"], ".env.sync wins")
        self.assertEqual([n for n, e in env.items() if "MONEYHUB_PASSWORD_HASH" in e], ["app"])
        self.assertEqual([n for n, e in with_file.items() if "MONEYHUB_PASSWORD_FILE" in e], ["app"])

    def test_the_demo_profile_brings_in_the_demo_service(self):
        res = self.run_compose("--profile", "demo", "config", "--services")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("demo", res.stdout.split())


class EnvExample(unittest.TestCase):
    def test_a_copied_env_example_loads(self):
        import os
        import tempfile
        from unittest import mock
        from moneyhub_oss.config import Config
        values = dict(ln.split("=", 1) for ln in (ROOT / ".env.example").read_text().splitlines() if "=" in ln)
        with tempfile.TemporaryDirectory() as d:
            values["MONEYHUB_DATA_DIR"] = d
            with mock.patch.dict(os.environ, values, clear=True):
                cfg = Config()
        self.assertEqual((cfg.port, cfg.receipts_min_free_mb, cfg.receipts), (8151, 5120, True))


if __name__ == "__main__":
    unittest.main()
