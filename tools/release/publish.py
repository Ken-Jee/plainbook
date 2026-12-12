"""Publish under the release job's cross-tag lock. Reruns finish the original release."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def run(*args):
    return subprocess.check_output(args, text=True)


STABLE = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def version(tag):
    if not STABLE.fullmatch(tag):
        raise ValueError(f"Unexpected stable version {tag!r}")
    return tuple(map(int, tag[1:].split(".")))


def _workflow_draft(release, tag):
    # The publish job uses its built-in token. Leave human drafts alone.
    author = release.get("author")
    return (release.get("draft") is True and release.get("name") == "Plainbook " + tag
            and isinstance(author, dict) and author.get("login") == "github-actions[bot]"
            and type(release.get("id")) is int and release["id"] > 0)


def _lookup(tag):
    # Fail closed on a broken lookup. Only stable version tags compete for latest.
    pages = json.loads(run("gh", "api", "--paginate", "--slurp", "repos/{owner}/{repo}/releases?per_page=100"))
    if not isinstance(pages, list) or not pages or not all(isinstance(p, list) for p in pages):
        raise ValueError("Missing release list")
    current, newest = None, (0, 0, 0)
    for page in pages:
        for release in page:
            if (not isinstance(release, dict) or not isinstance(release.get("tag_name"), str)
                    or not isinstance(release.get("draft"), bool) or not isinstance(release.get("prerelease"), bool)):
                raise ValueError("Incomplete release lookup")
            if release["tag_name"] == tag:
                if current is not None or release["prerelease"] != ("-" in tag):
                    raise ValueError(f"Conflicting releases for {tag}")
                if release["draft"] and not _workflow_draft(release, tag):
                    raise ValueError(f"Unexpected draft for {tag}")
                current = release
            if not release["draft"] and not release["prerelease"] and STABLE.fullmatch(release["tag_name"]):
                newest = max(newest, version(release["tag_name"]))
    return current, "-" not in tag and version(tag) >= newest


def decision(tag):
    release, latest = _lookup(tag)
    return release is not None and not release["draft"], latest


def _replace_draft(draft, files):
    # A failed upload can leave a partial draft. Check the specific release
    # again after local verification. Never delete by tag or touch the git ref.
    path = "repos/{owner}/{repo}/releases/" + str(draft["id"])
    fresh = json.loads(run("gh", "api", path))
    if (not isinstance(fresh, dict) or not _workflow_draft(fresh, draft["tag_name"])
            or fresh["id"] != draft["id"] or fresh.get("tag_name") != draft["tag_name"]
            or fresh.get("prerelease") is not draft["prerelease"]):
        raise ValueError("The draft changed. Check it before retrying.")
    expected = {p.name for p in files}
    assets = fresh.get("assets")
    if not isinstance(assets, list) or any(not isinstance(a, dict) or a.get("name") not in expected for a in assets):
        raise ValueError("The draft has unexpected files. Check it before retrying.")
    run("gh", "api", "--method", "DELETE", path)


def verify_files(folder):
    assets = sorted(p.name for p in Path("release").glob("*.tar.gz"))
    if len(assets) != 4:
        raise ValueError("Expected four release archives")
    assets += ["install.sh", "install.ps1", "compose.yaml", "compose.password.yaml", "IMAGE_DIGEST"]
    def checksum(name):
        return hashlib.sha256((folder / name).read_bytes()).hexdigest()
    expected = "".join(f"{checksum(name)}  {name}\n" for name in assets)
    if (folder / "SHA256SUMS").read_text() != expected:
        raise ValueError("Release checksums do not match")
    digest = (folder / "IMAGE_DIGEST").read_text().strip()
    if not re.fullmatch("sha256:[a-f0-9]{64}", digest):
        raise ValueError("Invalid image digest")
    return digest


def check_image(ref, digest):
    manifest = run("docker", "buildx", "imagetools", "inspect", ref)
    if not re.search(r"^Digest:\s+" + digest + "$", manifest, re.M):
        raise ValueError(f"Unexpected image at {ref}")


def promote(tag, image):
    release, _ = _lookup(tag)
    if release is None or release["draft"]:
        digest = verify_files(Path("release"))
        check_image(f"{image}@{digest}", digest)
        files = sorted(Path("release").iterdir())
        if release is not None:
            _replace_draft(release, files)
        flags = ["--prerelease"] if "-" in tag else []
        run("gh", "release", "create", tag, "--verify-tag", "--title", "Plainbook " + tag,
            "--generate-notes", "--latest=false", *flags, *files)
    # Use the attested assets already published for this tag, even on a retry with a fresh build.
    with tempfile.TemporaryDirectory() as tmp:
        run("gh", "release", "download", tag, "--dir", tmp)
        run("gh", "attestation", "verify", Path(tmp) / "SHA256SUMS", "--repo", os.environ["GITHUB_REPOSITORY"],
            "--source-digest", os.environ["GITHUB_SHA"])
        digest = verify_files(Path(tmp))
    source = f"{image}@{digest}"
    check_image(source, digest)
    def alias(name):
        ref = f"{image}:{name}"
        run("docker", "buildx", "imagetools", "create", "--tag", ref, source)
        check_image(ref, digest)
    alias(tag[1:])
    published, latest = decision(tag)
    if not published:
        raise ValueError(f"Cannot confirm publication of {tag}")
    if latest:
        alias(tag[1:].rsplit(".", 1)[0])
        alias("latest")
        run("gh", "release", "edit", tag, "--latest")
        if run("gh", "release", "view", "--json", "tagName", "--jq", ".tagName").strip() != tag:
            raise ValueError("Default release was not updated. Rerun the job to finish.")


if __name__ == "__main__":
    tag = os.environ["GITHUB_REF_NAME"]
    if sys.argv[1:] == ["prepare"]:
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("published=" + str(decision(tag)[0]).lower(), file=out)
    elif sys.argv[1:] == ["promote"]:
        promote(tag, os.environ["IMAGE"])
    else:
        raise SystemExit("Expected prepare or promote")
