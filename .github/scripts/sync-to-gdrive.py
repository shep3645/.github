#!/usr/bin/env python3
"""Stage tracked source and mirror it into one repository's Drive folder."""

import argparse
import configparser
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile


BLOCKED_PATH_PARTS = frozenset({
    ".aws", ".azure", ".cache", ".claude", ".codex", ".docker", ".git",
    ".gnupg", ".gradle", ".hermes", ".idea", ".mypy_cache", ".next",
    ".nuxt", ".obsidian", ".pytest_cache", ".ruff_cache", ".ssh", ".terraform", ".tox",
    ".venv", "__pycache__", "artifacts", "build", "cache", "coverage",
    "credentials", "dist", "logs", "memory", "memories", "node_modules",
    "obj", "output", "outputs", "paste-cache", "secret", "secrets", "session-env", "target", "tokens",
    "vendor", "venv",
})
BLOCKED_FILENAMES = frozenset({
    ".git-credentials", ".gitleaks.toml", ".gitleaksignore", ".netrc", "_netrc", ".npmrc", ".pypirc", ".yarnrc.yml",
    "git-credentials", "hermes_claude_login_memory.md", "id_dsa", "id_ecdsa",
    "id_ed25519", "id_rsa", "kubeconfig", "rclone.conf", "secrets.yml", "settings.local.json",
})
BLOCKED_NAME = re.compile(
    r"(?:^|[._-])(?:api[._-]?keys?|client[._-]?secrets?|credentials?|"
    r"private[._-]?keys?|service[._-]?accounts?|secrets?|tokens?)"
    r"\.(?:conf|csv|ini|json|toml|tsv|txt|ya?ml)$"
    r"|^client_secret(?:[_-].+)?\.json$|(?:^|[._-])rclone[^/]*\.conf$"
    r"|\.(?:key|keystore|log(?:\.\d+)?|p12|pem|pfx|ppk|pyc|pyo|swp|tfstate(?:\.backup)?)$"
    r"|\.(?:7z|a|class|dll|dylib|exe|gz|jar|o|rar|so(?:\.\d+)*|tar|tgz|xz|zip|zst)$"
)
WORKFLOW_ONLY_REPOSITORIES = frozenset({"iqfeed-data", "obsidian-vault", "secrets"})
WORKFLOW_ONLY_PATHS = frozenset({
    ".github/scripts/sync-to-gdrive.py", ".github/workflows/sync-to-gdrive.yml",
})


def git(*arguments, cwd=None, input_bytes=None, valid_status=(0,)):
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, input=input_bytes, capture_output=True,
    )
    if result.returncode not in valid_status:
        raise ValueError(f"git {arguments[0]} failed with exit code {result.returncode}")
    return result.stdout


def blocked_path(path, repository):
    parts = tuple(part.casefold() for part in path.parts)
    name = parts[-1]
    if repository.rsplit("/", 1)[-1].casefold() in WORKFLOW_ONLY_REPOSITORIES:
        return path.as_posix() not in WORKFLOW_ONLY_PATHS
    return (
        any(part in BLOCKED_PATH_PARTS or part.startswith(".env") for part in parts)
        or name in BLOCKED_FILENAMES
        or name.startswith("settings.json.bak-")
        or BLOCKED_NAME.search(name) is not None
    )


def safe_file(root, path):
    """Return a regular path only when every component is inside the checkout."""
    candidate = root
    for index, part in enumerate(path.parts):
        candidate = candidate / part
        info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return None
        if index == len(path.parts) - 1:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Tracked source is no longer a regular file: {str(path)!r}")
            return candidate
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Tracked path has a non-directory parent: {str(path)!r}")


def copy_source(root, path, destination):
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        source = safe_file(root, path)
        if source is None:
            raise ValueError(f"Tracked source became a redirect: {str(path)!r}")
        shutil.copyfile(source, destination, follow_symlinks=False)
        if destination.is_symlink():
            raise ValueError(f"Tracked source became a redirect: {str(path)!r}")
        return

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.open(root, directory_flags)
    try:
        for part in path.parts[:-1]:
            child_fd = os.open(part, directory_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = child_fd
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        source_fd = os.open(path.name, flags, dir_fd=parent_fd)
        with os.fdopen(source_fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError(f"Tracked source is no longer a regular file: {str(path)!r}")
            with destination.open("xb") as output:
                shutil.copyfileobj(source, output)
    finally:
        os.close(parent_fd)


def stage_snapshot(root, staging, repository):
    entries = git("ls-files", "--stage", "-z", cwd=root).split(b"\0")
    candidates = {}
    for entry in filter(None, entries):
        metadata, raw_path = entry.split(b"\t", 1)
        mode, _, stage = metadata.split()
        if stage != b"0":
            raise ValueError("Git index contains unmerged paths")
        if mode not in (b"100644", b"100755"):
            continue
        name = os.fsdecode(raw_path)
        path = PurePosixPath(name)
        if name != path.as_posix() or any(
            part in {".", "..", "/", "//"} or (os.name == "nt" and ("\\" in part or ":" in part))
            for part in path.parts
        ):
            raise ValueError(f"Unsafe Git index path: {name!r}")
        if blocked_path(path, repository):
            continue
        try:
            source = safe_file(root, path)
        except FileNotFoundError:
            source = None
        else:
            if source is None:
                continue
        candidates[raw_path] = source

    # --no-index lets Git apply actual ignore files to force-added paths, too.
    ignored = set(git(
        "check-ignore", "--no-index", "-z", "--stdin", cwd=root,
        input_bytes=b"\0".join(candidates) + (b"\0" if candidates else b""),
        valid_status=(0, 1),
    ).split(b"\0"))
    staged = set()
    for raw_path, source in candidates.items():
        if raw_path in ignored:
            continue
        name = os.fsdecode(raw_path)
        if source is None:
            raise ValueError(f"Tracked source file is missing: {name!r}")
        path = PurePosixPath(name)
        destination = staging.joinpath(*path.parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        copy_source(root, path, destination)
        staged.add(name)
    if not staged:
        raise ValueError("Refusing to sync an empty source snapshot")
    return staged


def remove_secret_files(staging, staged):
    report = staging.parent / "gitleaks.json"
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GITLEAKS_")}
    result = subprocess.run([
        "gitleaks", "dir", ".", "--redact=100", "--exit-code=42", "--ignore-gitleaks-allow",
        "--no-banner", "--no-color", "--log-level=warn", "--report-format=json", "--report-path", str(report),
    ], cwd=staging, env=env, capture_output=True)
    if result.returncode not in (0, 42):
        raise ValueError(f"Gitleaks scan failed with exit code {result.returncode}")
    try:
        findings = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("Gitleaks did not produce a readable report") from None
    if findings is None:
        findings = []
    if not isinstance(findings, list) or bool(findings) != (result.returncode == 42):
        raise ValueError("Gitleaks report does not match its scan status")

    # The scanner can warn and skip unreadable input without returning an error.
    warnings = result.stderr.strip()
    expected = rb"\S+ WRN leaks found: " + str(len(findings)).encode()
    if result.stdout.strip() or (warnings and (not findings or not re.fullmatch(expected, warnings))):
        raise ValueError("Gitleaks reported an incomplete scan")

    excluded = set()
    for finding in findings:
        name = finding.get("File") if isinstance(finding, dict) else None
        if not isinstance(name, str) or name not in staged:
            raise ValueError("Gitleaks report names a file outside the staged source list")
        excluded.add(name)
    for name in excluded:
        staging.joinpath(*PurePosixPath(name).parts).unlink()
    if len(excluded) == len(staged):
        raise ValueError("Refusing to sync an empty source snapshot after secret scanning")
    return len(excluded)


def config_path(path, root):
    resolved = path.resolve(strict=True)
    if resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError("rclone config must be a file outside the checkout")
    config = configparser.ConfigParser(interpolation=None)
    try:
        with resolved.open(encoding="utf-8") as config_file:
            config.read_file(config_file)
    except (configparser.Error, UnicodeError):
        raise ValueError("rclone config must be a readable INI file") from None
    if config.get("gdrive", "type", fallback=None) != "drive":
        raise ValueError("rclone config must define [gdrive] with type = drive")
    return resolved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--folder-id", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    repo_name = args.repository.rsplit("/", 1)[-1]
    if not re.fullmatch(r"shep3645/[A-Za-z0-9_.-]{1,100}", args.repository) or (
        repo_name in {".", ".."}
    ):
        parser.error("--repository must be a shep3645 repository slug")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", args.folder_id) or args.folder_id.casefold() == "root":
        parser.error("--folder-id must be an explicit Google Drive folder ID")

    try:
        root = Path(os.fsdecode(git("rev-parse", "--show-toplevel").removesuffix(b"\n"))).resolve(strict=True)
        config = config_path(args.config, root)
        with tempfile.TemporaryDirectory(prefix="gdrive-source-") as temp_dir:
            staging = Path(temp_dir) / "snapshot"
            staging.mkdir()
            staged = stage_snapshot(root, staging, args.repository)
            excluded = remove_secret_files(staging, staged)
            print(f"Staged {len(staged) - excluded} files for {args.repository}. Excluded {excluded} by secret scan.", flush=True)
            command = [
                "rclone", "sync", str(staging), f"gdrive:{repo_name}",
                "--config", str(config), "--drive-root-folder-id", args.folder_id,
                "--checksum", "--delete-after", "--drive-use-trash=true", "--drive-skip-shortcuts",
            ]
            if args.dry_run:
                command.append("--dry-run")
            # Use only the supplied rclone config and options.
            environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("RCLONE_")}
            return subprocess.run(command, env=environment).returncode
    except (OSError, ValueError) as exc:
        print(f"Sync stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
