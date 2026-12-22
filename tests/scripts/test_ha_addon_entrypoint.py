"""Tests for scripts/ha-addon-entrypoint.sh."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[2]
ENTRYPOINT = ROOT / "scripts" / "ha-addon-entrypoint.sh"
REPO_REF_SCRIPT = ROOT / "scripts" / "dev-image" / "repo_ref.sh"

STUB_GIT = """#!/bin/sh
printf '%s\\n' "$*" >> "$STUB_GIT_LOG"
case "$*" in
    *--symref*)
        printf 'ref: refs/heads/main\\tHEAD\\n0123abcd\\tHEAD\\n'
        ;;
    *" init "*)
        ;;
    *" remote add "*)
        ;;
    *" fetch "*)
        if [ "${STUB_CREATE_MANIFEST:-1}" = "1" ]; then
            # args include -C <target_dir>
            target=""
            prev=""
            for arg in "$@"; do
                if [ "$prev" = "-C" ]; then
                    target="$arg"
                    break
                fi
                prev="$arg"
            done
            mkdir -p "$target/custom_ext"
            printf '{"domain": "custom_ext", "name": "Custom"}\\n' > "$target/custom_ext/manifest.json"
        fi
        ;;
    *" reset "*)
        ;;
esac
"""

STUB_MASS = """#!/usr/bin/env python3
import json, os, sys
print(json.dumps({
    "args": sys.argv[1:],
    "PYTHONDEVMODE": os.environ.get("PYTHONDEVMODE"),
}))
"""


def _make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _run_entrypoint(
    tmp_path: Path,
    *,
    options: dict[str, object] | None = None,
    provider_repo_env: str | None = None,
    create_manifest: bool = True,
    extra_args: list[str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    if options is not None:
        (data_dir / "options.json").write_text(json.dumps(options), encoding="utf-8")

    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(exist_ok=True)
    _make_executable(stub_bin / "git", STUB_GIT)
    mass_bin = _make_executable(stub_bin / "mass", STUB_MASS)
    git_log = tmp_path / "git.log"
    git_log.write_text("", encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
        "REPO_REF_SCRIPT": str(REPO_REF_SCRIPT),
        "MASS_BIN": str(mass_bin),
        "SKIP_JEMALLOC": "1",
        "STUB_GIT_LOG": str(git_log),
        "STUB_CREATE_MANIFEST": "1" if create_manifest else "0",
    }
    env.pop("PYTHONDEVMODE", None)
    env.pop("PROVIDER_REPO", None)
    if provider_repo_env is not None:
        env["PROVIDER_REPO"] = provider_repo_env

    args = [str(ENTRYPOINT), "--data-dir", str(data_dir), "--cache-dir", str(data_dir / ".cache")]
    if extra_args:
        args.extend(extra_args)

    proc = subprocess.run(  # noqa: S603
        args,
        capture_output=True,
        check=False,
        env=env,
        text=True,
    )
    return proc, git_log.read_text(encoding="utf-8").splitlines()


def test_empty_provider_repo_cleans_stale_dir_and_skips_dev_mode(tmp_path: Path) -> None:
    """Empty provider_repo removes stale checkouts and leaves dev mode disabled."""
    stale = tmp_path / "data" / "provider-repo-1"
    stale.mkdir(parents=True)
    (stale / "old.txt").write_text("stale", encoding="utf-8")

    proc, git_calls = _run_entrypoint(tmp_path, options={"provider_repo": ""})
    assert proc.returncode == 0, proc.stderr
    assert not stale.exists()
    assert git_calls == []
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["PYTHONDEVMODE"] is None
    assert "--dev-providers-dir" not in payload["args"]


def test_single_provider_repo_from_options_json(tmp_path: Path) -> None:
    """A single provider_repo in options.json fetches shallowly and enables PYTHONDEVMODE=1."""
    proc, git_calls = _run_entrypoint(
        tmp_path, options={"provider_repo": "vitals5/my-provider@main"}
    )
    assert proc.returncode == 0, proc.stderr
    data_dir = tmp_path / "data"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["PYTHONDEVMODE"] == "1"
    assert payload["args"][-2:] == ["--dev-providers-dir", str(data_dir / "provider-repo-1")]
    assert any("fetch --depth 1 origin -- main" in call for call in git_calls)
    assert any("https://github.com/vitals5/my-provider.git" in call for call in git_calls)


def test_multiple_comma_separated_provider_repos(tmp_path: Path) -> None:
    """Multiple comma- or space-separated repos are all fetched and passed to mass."""
    proc, git_calls = _run_entrypoint(
        tmp_path, options={"provider_repo": "owner/repo1@v1, owner/repo2@pr-5"}
    )
    assert proc.returncode == 0, proc.stderr
    data_dir = tmp_path / "data"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["PYTHONDEVMODE"] == "1"
    assert payload["args"][-4:] == [
        "--dev-providers-dir",
        str(data_dir / "provider-repo-1"),
        "--dev-providers-dir",
        str(data_dir / "provider-repo-2"),
    ]
    assert any("fetch --depth 1 origin -- v1" in call for call in git_calls)
    assert any("fetch --depth 1 origin -- refs/pull/5/head" in call for call in git_calls)


def test_invalid_provider_ref_fails_clearly(tmp_path: Path) -> None:
    """An invalid provider_repo reference aborts with a non-zero exit code."""
    proc, _ = _run_entrypoint(tmp_path, options={"provider_repo": "not-a-valid-ref"})
    assert proc.returncode != 0
    assert "does not name a provider repository" in proc.stderr


def test_provider_repo_without_manifest_fails_clearly(tmp_path: Path) -> None:
    """A fetched repository without any manifest.json aborts with a readable error."""
    proc, _ = _run_entrypoint(
        tmp_path,
        options={"provider_repo": "owner/empty-repo@main"},
        create_manifest=False,
    )
    assert proc.returncode != 0
    assert "holds no provider folder" in proc.stderr
