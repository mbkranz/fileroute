"""Prepare a branch release locally; Actions saves artifacts before the atomic push.

uv owns version edits and locking. Git owns release identity. Retry lookup happens
before version calculation, so later stable tags cannot change an earlier release.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

SCHEMA_FILENAMES = (
    "fileroute-catalog.schema.json",
    "fileroute-auth-profiles.schema.json",
)
SOURCE_SCHEMAS = tuple(f"schemas/{filename}" for filename in SCHEMA_FILENAMES)


def run(*args: str) -> str:
    return subprocess.check_output(args, text=True).strip()


def git(*args: str) -> str:
    return run("git", *args)


def build(source: str) -> None:
    """Build once from the bumped version, without stale distributions."""
    shutil.rmtree("dist", ignore_errors=True)
    # Keep tracked schema IDs synchronized with uv's release version. These
    # generated files join pyproject/uv.lock in the release identity commit.
    subprocess.run(
        ["uv", "run", "--frozen", "python", "scripts/export_schema.py", "--source"],
        check=True,
    )
    subprocess.run(
        ["uvx", "--from", "poethepoet==0.48.0", "poe", "build"],
        check=True,
        env={
            **os.environ,
            "SOURCE_DATE_EPOCH": git("show", "-s", "--format=%ct", source),
        },
    )

    subprocess.run(
        ["uv", "run", "--frozen", "python", "scripts/export_schema.py"], check=True
    )

    check_license()


def check_schema_bundle() -> None:
    """Require every saved release schema to match the bumped tracked source."""
    for filename in SCHEMA_FILENAMES:
        source = Path("schemas") / filename
        artifact = Path("dist/schemas") / filename
        if not source.is_file() or not artifact.is_file() or not source.stat().st_size:
            raise RuntimeError(f"Release schema bundle is incomplete: {filename}")
        if source.read_bytes() != artifact.read_bytes():
            raise RuntimeError(
                f"Release schema differs from its generated source: {filename}"
            )


def check_license() -> None:
    """Fail release preparation if either distribution omits the project license."""
    expected = Path("LICENSE").read_bytes()
    for wheel in Path("dist").glob("*.whl"):
        with zipfile.ZipFile(wheel) as archive:
            names = [
                name
                for name in archive.namelist()
                if name.endswith(".dist-info/licenses/LICENSE")
            ]
            if len(names) != 1 or archive.read(names[0]) != expected:
                raise RuntimeError(f"Missing or mismatched MIT license in {wheel}")
    for source in Path("dist").glob("*.tar.gz"):
        with tarfile.open(source) as archive:
            names = [
                name
                for name in archive.getnames()
                if name.count("/") == 1 and name.endswith("/LICENSE")
            ]
            license_file = archive.extractfile(names[0]) if len(names) == 1 else None
            if license_file is None or license_file.read() != expected:
                raise RuntimeError(f"Missing or mismatched MIT license in {source}")


def existing_release(branch: str, source: str) -> tuple[str, str] | None:
    """Find a tagged release made for this exact source and branch."""
    marker = f"Release-Source: {source}"
    for sha in git(
        "log", "--tags", "--format=%H", "--fixed-strings", f"--grep={marker}"
    ).splitlines():
        message = git("show", "-s", "--format=%B", sha).splitlines()
        if marker not in message or f"Release-Branch: {branch}" not in message:
            continue
        version = tomllib.loads(git("show", f"{sha}:pyproject.toml"))["project"][
            "version"
        ]
        tag = f"v{version}"
        changed = set(
            git("diff-tree", "--no-commit-id", "--name-only", "-r", sha).splitlines()
        )
        if (
            git("show", "-s", "--format=%P", sha) != source
            or not changed <= {"pyproject.toml", "uv.lock", *SOURCE_SCHEMAS}
            or tag not in git("tag", "--points-at", sha).splitlines()
        ):
            raise RuntimeError(
                f"Invalid release identity for {tag}; inspect it manually."
            )
        return tag, sha
    return None


def bump_args(branch: str, version: str, tags: set[str]) -> list[str]:
    """Select uv's bump flags for the repository's stable/development policy."""
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?(?:\.dev\d+)?", version):
        raise ValueError(f"Unsupported release version: {version}")
    base = re.split(r"(?:a|b|rc|\.dev)", version)[0]
    if branch == "main":
        return ["--bump", "stable" if version != base else "patch"]
    if branch == "dev":
        if ".dev" in version and f"v{base}" not in tags:
            return ["--bump", "dev"]
        return ["--bump", "patch", "--bump", "dev"]
    raise ValueError(f"Unsupported release branch: {branch}")


def prepare(branch: str, source: str) -> dict[str, str]:
    """Validate, bump, build, and tag without changing any remote refs."""
    if branch not in {"dev", "main"}:
        raise ValueError(f"Unsupported release branch: {branch}")
    if not re.fullmatch(r"[0-9a-f]{40}", source) or git("rev-parse", "HEAD") != source:
        raise ValueError(
            "Check out the full triggering source SHA before preparing a release."
        )
    if git("status", "--porcelain"):
        raise RuntimeError("Release preparation requires a clean working tree.")
    git("fetch", "--tags", "origin", f"{branch}:refs/remotes/origin/{branch}")
    existing = existing_release(branch, source)
    if existing:
        tag, sha = existing
        return {"tag": tag, "release_sha": sha, "reused": "true"}
    if git("rev-parse", f"refs/remotes/origin/{branch}") != source:
        raise RuntimeError(
            f"Branch {branch} advanced; release its latest push instead."
        )

    version = run("uv", "version", "--short")
    tags = set(git("tag", "--list").splitlines())
    run("uv", "version", *bump_args(branch, version, tags), "--no-sync")
    tag = f"v{run('uv', 'version', '--short')}"
    if tag in tags:
        raise RuntimeError(
            f"Tag {tag} already belongs to another source; refusing to overwrite it."
        )
    build(source)
    if not list(Path("dist").glob("*.whl")) or not list(Path("dist").glob("*.tar.gz")):
        raise RuntimeError("Build must produce both a wheel and a source distribution.")
    check_schema_bundle()
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    git("add", "pyproject.toml", "uv.lock", *SOURCE_SCHEMAS)
    git(
        "commit",
        "-m",
        f"chore(release): {tag}",
        "-m",
        f"Release-Source: {source}\nRelease-Branch: {branch}",
    )
    sha = git("rev-parse", "HEAD")
    git("tag", "-a", tag, "-m", tag)
    return {"tag": tag, "release_sha": sha, "reused": "false"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", choices=["dev", "main"], required=True)
    parser.add_argument("--source", required=True, help="Full triggering commit SHA")
    args = parser.parse_args()
    outputs = prepare(args.branch, args.source)
    content = "".join(f"{key}={value}\n" for key, value in outputs.items())
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write(content)
    print(content, end="")


if __name__ == "__main__":
    main()
