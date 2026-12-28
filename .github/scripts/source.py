from __future__ import annotations

import concurrent.futures
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NoReturn, cast

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SOURCE_FILE = PROJECT_ROOT / "source.toml"
LOCK_FILE = PROJECT_ROOT / "source.lock.toml"

LOCK_VERSION = 1
GITHUB_API = "https://api.github.com"
USER_AGENT = "fskills-source/2.2"
GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class LogLevel:
    INFO = "INFO"
    WARN = "WARN"
    ERROR = "ERROR"


def log(message: str, level: str = LogLevel.INFO) -> None:
    """Emit a timestamped, level-tagged line to stdout (errors to stderr)."""
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {level:5} {message}"
    print(line, file=sys.stderr if level == LogLevel.ERROR else sys.stdout, flush=True)


class SourceError(Exception):
    """User-facing configuration or source resolution error."""


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceSpec:
    repo: str | None
    path: Path | None
    branch: str | None
    target: Path
    selectors: tuple[str, ...]
    package_name: str | None

    @property
    def is_local(self) -> bool:
        return self.path is not None

    @property
    def identifier(self) -> str:
        if self.path is not None:
            return self.path.as_posix()
        return cast(str, self.repo)

    @property
    def link_namespace(self) -> str | None:
        """Remote: repo owner; local: path leaf."""
        if self.repo is not None:
            return self.repo.split("/")[0]
        if self.path is not None:
            return PurePosixPath(self.path).name
        return None


@dataclass(frozen=True)
class ResolvedPackage:
    source_path: PurePosixPath
    name: str


@dataclass(frozen=True)
class RepositorySnapshot:
    branch: str
    commit: str
    files: frozenset[PurePosixPath]
    directories: frozenset[PurePosixPath]


@dataclass(frozen=True)
class SourceState:
    spec: SourceSpec
    branch: str | None
    remote_commit: str | None
    locked_commit: str | None
    packages: tuple[ResolvedPackage, ...]
    local_packages: tuple[str, ...]

    @property
    def is_local(self) -> bool:
        return self.spec.is_local

    @property
    def commit_changed(self) -> bool:
        if self.is_local:
            return False
        return self.locked_commit != self.remote_commit

    @property
    def local_changed(self) -> bool:
        expected = {package.name for package in self.packages}
        actual = set(self.local_packages)
        return expected != actual

    @property
    def missing_packages(self) -> tuple[str, ...]:
        expected = {package.name for package in self.packages}
        actual = set(self.local_packages)
        return tuple(sorted(expected - actual))

    @property
    def extra_packages(self) -> tuple[str, ...]:
        if self.is_local:
            return ()
        expected = {package.name for package in self.packages}
        actual = set(self.local_packages)
        return tuple(sorted(actual - expected))

    @property
    def needs_sync(self) -> bool:
        if self.is_local:
            return False
        return self.locked_commit is None or self.commit_changed or self.local_changed

    @property
    def status(self) -> str:
        if self.is_local:
            return "LOCAL"
        if self.locked_commit is None:
            return "UNLOCKED"
        if self.commit_changed:
            return "UPDATE"
        if self.local_changed:
            return "DESYNC"
        return "UP-TO-DATE"


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------


def fail(message: str) -> NoReturn:
    raise SourceError(message)


def _tee_stderr(stream: object, captured: list[str]) -> None:
    """Forward subprocess stderr to our stderr live while buffering it for errors."""
    try:
        while True:
            chunk = stream.read(1)  # type: ignore[attr-defined]
            if not chunk:
                break
            captured.append(chunk)
            sys.stderr.write(chunk)
            sys.stderr.flush()
    except (OSError, ValueError):
        pass


def run_command(
    args: list[str],
    *,
    cwd: Path | None = None,
    retries: int = 3,
    stream: bool = False,
) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")

    last_error = ""
    for attempt in range(1, retries + 1):
        stdout = ""
        stderr = ""

        if stream:
            proc = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            captured: list[str] = []
            tee = threading.Thread(
                target=_tee_stderr, args=(proc.stderr, captured), daemon=True
            )
            tee.start()
            stdout = proc.stdout.read()
            proc.wait()
            tee.join()
            stderr = "".join(captured)
            returncode = proc.returncode
        else:
            result = subprocess.run(
                args,
                cwd=cwd,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            stdout = result.stdout
            stderr = result.stderr
            returncode = result.returncode

        if returncode == 0:
            return stdout

        command = " ".join(args)
        detail = stderr.strip() or stdout.strip()
        last_error = (
            f"command failed: {command}\n{detail}"
            if detail
            else f"command failed: {command}"
        )

        is_network_error = any(
            err in detail.lower()
            for err in (
                "unexpected eof",
                "connection reset",
                "timed out",
                "could not resolve host",
                "failed to connect",
                "tls connect error",
                "gnutls_handshake",
                "ssl routines",
                "invalid index-pack output",
            )
        )

        if is_network_error and attempt < retries:
            summary_err = detail.splitlines()[-1] if detail else "network error"
            log(
                f"network glitch on {args[0]} ({summary_err}), retrying ({attempt}/{retries})...",
                LogLevel.WARN,
            )
            time.sleep(1.5 * attempt)
            continue
        break

    fail(last_error)


def ensure_git() -> None:
    if shutil.which("git") is None:
        fail("git is required but was not found in PATH")


def load_toml(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as handle:
            value = tomllib.load(handle)
    except FileNotFoundError:
        fail(f"file not found: {path.relative_to(PROJECT_ROOT)}")
    except tomllib.TOMLDecodeError as exc:
        fail(f"invalid TOML in {path.relative_to(PROJECT_ROOT)}: {exc}")

    return cast(dict[str, object], value)


def as_table(value: object, *, context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        fail(f"{context} must be a table")
    return cast(dict[str, object], value)


def as_string(value: object, *, context: str) -> str:
    if not isinstance(value, str):
        fail(f"{context} must be a string")
    value = value.strip()
    if not value:
        fail(f"{context} must not be empty")
    return value


def as_string_list(value: object, *, context: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        fail(f"{context} must be an array of strings")

    values = cast(list[object], value)
    if not values:
        fail(f"{context} must not be empty")

    result: list[str] = []
    for index, item in enumerate(values, start=1):
        result.append(as_string(item, context=f"{context}[{index}]"))
    return tuple(result)


def normalize_relative_path(value: str, *, field: str) -> Path:
    value = value.strip().rstrip("/")
    if not value:
        fail(f"{field} must not be empty")
    if "\\" in value:
        fail(f"{field} must use POSIX paths: {value!r}")

    path = PurePosixPath(value)
    if path.is_absolute():
        fail(f"{field} must be relative: {value!r}")
    if any(part in {".", "..", ""} for part in path.parts):
        fail(f"{field} contains an invalid path component: {value!r}")

    return Path(*path.parts)


def normalize_selector_path(value: str) -> PurePosixPath:
    if not value or value.startswith("/") or "\\" in value:
        fail(f"invalid selector path: {value!r}")

    path = PurePosixPath(value)
    if path.is_absolute():
        fail(f"invalid selector path: {value!r}")
    if any(part in {".", "..", ""} for part in path.parts):
        fail(f"invalid selector path: {value!r}")

    return path


# ---------------------------------------------------------------------------
# source.toml parsing
# ---------------------------------------------------------------------------


def parse_package_name(
    raw: dict[str, object], index: int, repo: str | None
) -> str | None:
    """Wrap name for a single-skill repo root: explicit `package_name` field, else repo leaf."""
    override = raw.get("package_name")
    if override is not None:
        name = as_string(override, context=f"sources[{index}].package_name")
        if not name:
            fail(f"sources[{index}].package_name must be non-empty")
        return name
    if repo is None:
        return None
    return repo.split("/")[1]


def parse_repo(value: object) -> str:
    repo = as_string(value, context="repo")
    original = repo

    # Normalize GitHub's "Copy URL" formats to the canonical `owner/repository`
    # at this single entry point, so config, lockfile, URL building and dedup
    # all keep seeing one shape: https/ssh URLs, git@host: forms, and .git suffix.
    repo = repo.rstrip("/")
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]

    for prefix in (
        "https://github.com/",
        "http://github.com/",
        "ssh://git@github.com/",
        "git@github.com:",
    ):
        if repo.startswith(prefix):
            repo = repo[len(prefix) :]
            break

    parts = repo.split("/")
    if len(parts) != 2:
        fail(f"repo must use 'owner/repository' format: {original!r}")

    owner, name = parts
    if not GITHUB_REPO_PATTERN.fullmatch(owner) or not GITHUB_REPO_PATTERN.fullmatch(name):
        fail(f"invalid repo: {original!r}")

    return repo


def is_exclusion_selector(selector: str) -> bool:
    return selector.startswith("!")


def validate_selector(selector: str) -> None:
    original = selector
    if is_exclusion_selector(selector):
        selector = selector[1:]
        if not selector or is_exclusion_selector(selector):
            fail(f"invalid selector: {original!r}")

    if selector == "*":
        return

    if selector.startswith("/") or "\\" in selector:
        fail(f"invalid selector: {original!r}")

    if selector.endswith("/*"):
        base = selector[:-2]
        if not base:
            fail(f"invalid selector: {original!r}")
        normalize_selector_path(base)
        return

    path = PurePosixPath(selector)
    if not path.parts:
        fail(f"invalid selector: {original!r}")

    last = path.parts[-1]
    if last.startswith("^"):
        if len(path.parts) < 2:
            fail(f"regex selector requires a base directory: {original!r}")
        base = PurePosixPath(*path.parts[:-1])
        normalize_selector_path(base.as_posix())
        try:
            re.compile(last)
        except re.error as exc:
            fail(f"invalid regex in selector {original!r}: {exc}")
        return

    if any(char in selector for char in "*?[]"):
        fail(f"unsupported selector syntax: {original!r}")

    normalize_selector_path(selector)


def parse_sources(path: Path | None = None) -> tuple[SourceSpec, ...]:
    source_path = SOURCE_FILE if path is None else path
    data = load_toml(source_path)
    raw_sources = data.get("sources", [])
    if not isinstance(raw_sources, list):
        fail("source.toml must contain [[sources]] entries")

    raw_items = cast(list[object], raw_sources)

    allowed_keys = {"repo", "path", "branch", "target", "skills", "package_name"}
    result: list[SourceSpec] = []
    seen_identifiers: set[str] = set()

    for index, raw_value in enumerate(raw_items, start=1):
        raw = as_table(raw_value, context=f"sources[{index}]")
        unknown = set(raw) - allowed_keys
        if unknown:
            names = ", ".join(sorted(str(value) for value in unknown))
            fail(f"sources[{index}] has unknown field(s): {names}")

        has_repo = "repo" in raw
        has_path = "path" in raw

        if has_repo and has_path:
            fail(f"sources[{index}] cannot specify both 'repo' and 'path'")
        if not has_repo and not has_path:
            fail(f"sources[{index}] must specify either 'repo' or 'path'")

        selectors = as_string_list(
            raw.get("skills", ["*"]),
            context=f"sources[{index}].skills",
        )
        for selector in selectors:
            validate_selector(selector)
        if not any(not is_exclusion_selector(selector) for selector in selectors):
            fail(f"sources[{index}].skills must include at least one non-exclusion selector")

        if has_repo:
            repo = parse_repo(raw.get("repo"))
            identifier = repo
            if identifier in seen_identifiers:
                fail(f"repository declared more than once: {repo}")
            seen_identifiers.add(identifier)
            branch_value = raw.get("branch")
            branch = (
                None
                if branch_value is None
                else as_string(branch_value, context=f"sources[{index}].branch")
            )

            target = normalize_relative_path(
                as_string(
                    raw.get("target", "skills/"), context=f"sources[{index}].target"
                ),
                field=f"sources[{index}].target",
            )

            package_name = parse_package_name(raw, index, repo)

            result.append(
                SourceSpec(
                    repo=repo,
                    path=None,
                    branch=branch,
                    target=target,
                    selectors=selectors,
                    package_name=package_name,
                )
            )

        else:
            if "branch" in raw:
                fail(f"sources[{index}] local source cannot specify 'branch'")

            path = normalize_relative_path(
                as_string(raw.get("path"), context=f"sources[{index}].path"),
                field=f"sources[{index}].path",
            )
            identifier = path.as_posix()
            if identifier in seen_identifiers:
                fail(f"local path declared more than once: {identifier}")
            seen_identifiers.add(identifier)

            target = (
                normalize_relative_path(
                    as_string(raw.get("target"), context=f"sources[{index}].target"),
                    field=f"sources[{index}].target",
                )
                if "target" in raw
                else path
            )

            result.append(
                SourceSpec(
                    repo=None,
                    path=path,
                    branch=None,
                    target=target,
                    selectors=selectors,
                    package_name=None,
                )
            )

    sources = tuple(result)
    validate_targets(sources)
    return sources


def validate_targets(sources: tuple[SourceSpec, ...]) -> None:
    items = [(source.target, source.identifier) for source in sources]
    for index, (target_a, id_a) in enumerate(items):
        for target_b, id_b in items[index + 1 :]:
            parts_a = target_a.parts
            parts_b = target_b.parts

            if parts_a == parts_b:
                fail(
                    f"multiple sources use the same target {target_a}: {id_a} and {id_b}"
                )

            shorter, longer = (
                (parts_a, parts_b)
                if len(parts_a) < len(parts_b)
                else (parts_b, parts_a)
            )
            if longer[: len(shorter)] == shorter:
                fail(
                    f"source targets overlap: {id_a} -> {target_a} and {id_b} -> {target_b}"
                )


def source_block_layout(text: str) -> list[tuple[int, int, int]]:
    """Return (block_start, header_start, block_end) offsets for each [[sources]] block.

    Leading comment lines directly above a header belong to that block, so
    removing or editing a block keeps comments attached to neighbouring blocks.
    """
    header_pattern = re.compile(r"^\s*\[\[sources\]\]\s*(?:#.*)?$")
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    headers = [
        index
        for index, line in enumerate(lines)
        if header_pattern.match(line.rstrip("\r\n"))
    ]
    starts: list[int] = []
    for header in headers:
        start = header
        while start > 0 and lines[start - 1].lstrip().startswith("#"):
            start -= 1
        starts.append(start)

    layout: list[tuple[int, int, int]] = []
    for index, header in enumerate(headers):
        block_end_line = starts[index + 1] if index + 1 < len(starts) else len(lines)
        layout.append(
            (offsets[starts[index]], offsets[header], offsets[block_end_line])
        )
    return layout


def render_source_block(spec: SourceSpec) -> str:
    lines = ["[[sources]]"]
    if spec.is_local:
        local_path = cast(Path, spec.path)
        lines.append(f"path = {toml_string(local_path.as_posix())}")
        if spec.target != local_path:
            lines.append(f"target = {toml_string(spec.target.as_posix())}")
    else:
        repo = cast(str, spec.repo)
        lines.append(f"repo = {toml_string(repo)}")
        lines.append(f"target = {toml_string(spec.target.as_posix())}")
        if spec.branch is not None:
            lines.append(f"branch = {toml_string(spec.branch)}")

    skills = "[" + ", ".join(toml_string(selector) for selector in spec.selectors) + "]"
    lines.append(f"skills = {skills}")

    if not spec.is_local and spec.package_name is not None:
        default_name = cast(str, spec.repo).split("/")[1]
        if spec.package_name != default_name:
            lines.append(f"package_name = {toml_string(spec.package_name)}")

    return "\n".join(lines) + "\n"


def validate_source_candidate(candidate: str) -> tuple[SourceSpec, ...]:
    """Parse candidate source.toml text through the same validation as the real file."""
    with tempfile.TemporaryDirectory(
        prefix=".fskills-config-",
        dir=PROJECT_ROOT,
    ) as temp_name:
        probe = Path(temp_name) / "source.toml"
        probe.write_text(candidate, encoding="utf-8")
        return parse_sources(probe)


def resolve_configured_source(
    specs: tuple[SourceSpec, ...],
    raw_identifier: str,
) -> tuple[int, SourceSpec]:
    for index, spec in enumerate(specs):
        if spec.identifier == raw_identifier:
            return index, spec

    try:
        normalized_repo = parse_repo(raw_identifier)
    except SourceError:
        normalized_repo = None
    if normalized_repo is not None:
        for index, spec in enumerate(specs):
            if spec.repo == normalized_repo:
                return index, spec

    available = ", ".join(sorted(spec.identifier for spec in specs))
    fail(f"unknown source {raw_identifier!r}; configured sources: {available}")


def prune_target_directory(target: Path) -> bool:
    path = PROJECT_ROOT / target
    if not path.exists() and not path.is_symlink():
        return False
    if path.is_symlink() or not path.is_dir():
        path.unlink()
    else:
        shutil.rmtree(path)
    return True


# ---------------------------------------------------------------------------
# GitHub authentication and API
# ---------------------------------------------------------------------------

_TOKEN_LOCK = threading.Lock()
_VALID_TOKENS_CACHE: list[str] | None = None
_WARNED_TOKENS: set[str] = set()


def _discover_tokens() -> tuple[str, ...]:
    """Collect credentials in priority order: gh CLI, GH_TOKEN, GITHUB_TOKEN."""
    tokens: list[str] = []

    if shutil.which("gh") is not None:
        try:
            # Hide both env vars so `gh auth token` reports gh's own configured
            # account; gh reads GH_TOKEN and GITHUB_TOKEN alike.
            env = os.environ.copy()
            env.pop("GH_TOKEN", None)
            env.pop("GITHUB_TOKEN", None)
            result = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
            if result.returncode == 0:
                gh_token = result.stdout.strip()
                if gh_token and gh_token not in tokens:
                    tokens.append(gh_token)
        except OSError:
            pass

    for variable in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(variable)
        if token and token.strip() and token.strip() not in tokens:
            tokens.append(token.strip())

    return tuple(tokens)


def github_tokens() -> tuple[str, ...]:
    global _VALID_TOKENS_CACHE
    with _TOKEN_LOCK:
        if _VALID_TOKENS_CACHE is None:
            _VALID_TOKENS_CACHE = list(_discover_tokens())
        return tuple(_VALID_TOKENS_CACHE)


def drop_invalid_token(token: str) -> None:
    with _TOKEN_LOCK:
        if _VALID_TOKENS_CACHE and token in _VALID_TOKENS_CACHE:
            _VALID_TOKENS_CACHE.remove(token)


def _warn_token_once(token: str, reason: str) -> None:
    with _TOKEN_LOCK:
        if token not in _WARNED_TOKENS:
            _WARNED_TOKENS.add(token)
            log(f"GitHub token {reason}; falling back to next auth method", LogLevel.WARN)


def github_api_get(url: str, *, token: str | None) -> dict[str, object] | None:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, headers=headers, method="GET")

    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            if token:
                _warn_token_once(token, "rejected" if exc.code == 401 else "rate-limited")
                drop_invalid_token(token)
            return None

        detail = exc.read().decode("utf-8", errors="replace").strip()
        fail(f"GitHub API returned HTTP {exc.code} for {url}: {detail}")
    except urllib.error.URLError as exc:
        fail(f"GitHub API request failed for {url}: {exc.reason}")

    try:
        parsed = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        fail(f"invalid GitHub API response for {url}: {exc}")

    if not isinstance(parsed, dict):
        fail(f"unexpected GitHub API response for {url}")

    return cast(dict[str, object], parsed)


def fetch_remote_tree_via_api(
    repo: str, commit: str
) -> tuple[set[PurePosixPath], set[PurePosixPath]] | None:
    url = f"{GITHUB_API}/repos/{repo}/git/trees/{commit}?recursive=1"
    for token in github_tokens():
        resp = github_api_get(url, token=token)
        if resp is not None:
            return parse_api_tree(resp)

    resp = github_api_get(url, token=None)
    if resp is not None:
        return parse_api_tree(resp)

    return None


def parse_api_tree(
    data: dict[str, object],
) -> tuple[set[PurePosixPath], set[PurePosixPath]]:
    tree = data.get("tree")
    if not isinstance(tree, list):
        fail("invalid git tree returned by GitHub API")

    files: set[PurePosixPath] = set()
    directories: set[PurePosixPath] = set()

    for item in tree:
        if isinstance(item, dict):
            path_str = item.get("path")
            item_type = item.get("type")
            if isinstance(path_str, str):
                p = PurePosixPath(path_str)
                if item_type == "blob":
                    files.add(p)
                    for parent in p.parents:
                        if parent != PurePosixPath("."):
                            directories.add(parent)
                elif item_type == "tree":
                    directories.add(p)

    return files, directories


# ---------------------------------------------------------------------------
# Git Remote & Local Snapshot State
# ---------------------------------------------------------------------------


def github_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def resolve_repo_remote_head(
    repo: str, requested_branch: str | None
) -> tuple[str, str]:
    if requested_branch is not None:
        output = run_command(
            ["git", "ls-remote", github_url(repo), f"refs/heads/{requested_branch}"]
        )
        expected_ref = f"refs/heads/{requested_branch}"
        for line in output.splitlines():
            fields = line.split("\t", 1)
            if len(fields) == 2 and fields[1] == expected_ref:
                commit = fields[0].strip().lower()
                if re.fullmatch(r"[0-9a-f]{40}", commit):
                    return requested_branch, commit
        fail(f"branch not found: {repo}:{requested_branch}")

    output = run_command(["git", "ls-remote", "--symref", github_url(repo), "HEAD"])
    branch = None
    commit = None

    for line in output.splitlines():
        line = line.strip()
        if line.startswith("ref: refs/heads/"):
            branch = line.split("\t")[0].removeprefix("ref: refs/heads/").strip()
        elif "\tHEAD" in line:
            commit = line.split("\t")[0].strip().lower()

    if branch and commit and re.fullmatch(r"[0-9a-f]{40}", commit):
        return branch, commit

    fail(f"could not determine default branch or HEAD commit for {repo}")


def fetch_remote_tree_via_git(
    repo: str, branch: str
) -> tuple[set[PurePosixPath], set[PurePosixPath]]:
    with tempfile.TemporaryDirectory(prefix="fskills-tree-") as temp_dir:
        dest = Path(temp_dir) / "repo"
        command = [
            "git",
            "clone",
            "--filter=blob:none",
            "--no-checkout",
            "--depth",
            "1",
            "--no-tags",
            "--branch",
            branch,
            github_url(repo),
            str(dest),
        ]
        run_command(command)

        output = run_command(
            ["git", "-C", str(dest), "ls-tree", "-r", "--name-only", "HEAD"]
        )
        files = {
            PurePosixPath(line.strip()) for line in output.splitlines() if line.strip()
        }
        directories: set[PurePosixPath] = set()
        for f in files:
            for parent in f.parents:
                if parent != PurePosixPath("."):
                    directories.add(parent)
        return files, directories


def build_repository_snapshot(
    repo: str, branch: str, commit: str
) -> RepositorySnapshot:
    try:
        res = fetch_remote_tree_via_api(repo, commit)
        if res is not None:
            files, directories = res
            return RepositorySnapshot(
                branch=branch,
                commit=commit,
                files=frozenset(files),
                directories=frozenset(directories),
            )
    except SourceError:
        pass

    files, directories = fetch_remote_tree_via_git(repo, branch)
    return RepositorySnapshot(
        branch=branch,
        commit=commit,
        files=frozenset(files),
        directories=frozenset(directories),
    )


def build_local_snapshot(path: Path) -> RepositorySnapshot:
    full_path = PROJECT_ROOT / path
    if not full_path.exists():
        fail(f"local source path does not exist: {path.as_posix()}")
    if not full_path.is_dir():
        fail(f"local source path is not a directory: {path.as_posix()}")

    files: set[PurePosixPath] = set()
    directories: set[PurePosixPath] = set()

    for root, _dirs, filenames in os.walk(full_path):
        root_path = Path(root)
        rel_root = root_path.relative_to(full_path)
        if rel_root != Path("."):
            directories.add(PurePosixPath(rel_root.as_posix()))

        for filename in filenames:
            rel_file = PurePosixPath((rel_root / filename).as_posix())
            files.add(rel_file)
            for parent in rel_file.parents:
                if parent != PurePosixPath("."):
                    directories.add(parent)

    return RepositorySnapshot(
        branch="local",
        commit="local",
        files=frozenset(files),
        directories=frozenset(directories),
    )


# ---------------------------------------------------------------------------
# Skill resolution
# ---------------------------------------------------------------------------


def skill_files_under(
    snapshot: RepositorySnapshot,
    root: PurePosixPath,
) -> tuple[PurePosixPath, ...]:
    prefix = root.parts
    matches = [
        path
        for path in snapshot.files
        if (path.name == "SKILL.md" and path.parts[: len(prefix)] == prefix)
    ]
    return tuple(sorted(matches, key=lambda path: path.as_posix()))


def package_root_for_skill_file(skill_file: PurePosixPath) -> PurePosixPath:
    parent = skill_file.parent
    if parent == PurePosixPath("."):
        fail("SKILL.md at repository root is not a skill package")

    if parent.name == "skill":
        root = parent.parent
        if root == PurePosixPath("."):
            fail(f"invalid package root for {skill_file}")
        return root

    return parent


def is_direct_child(path: PurePosixPath, base: PurePosixPath) -> bool:
    return (
        len(path.parts) == len(base.parts) + 1
        and path.parts[: len(base.parts)] == base.parts
    )


def package_for_directory(
    snapshot: RepositorySnapshot,
    directory: PurePosixPath,
) -> ResolvedPackage | None:
    if not skill_files_under(snapshot, directory):
        return None
    return ResolvedPackage(source_path=directory, name=directory.name)


def collect_all_packages(
    snapshot: RepositorySnapshot,
) -> dict[PurePosixPath, ResolvedPackage]:
    packages: dict[PurePosixPath, ResolvedPackage] = {}
    for skill_file in snapshot.files:
        if skill_file.name != "SKILL.md":
            continue
        root = package_root_for_skill_file(skill_file)
        packages[root] = ResolvedPackage(source_path=root, name=root.name)
    return packages


def resolve_all(
    snapshot: RepositorySnapshot,
    wrap_name: str | None = None,
) -> tuple[ResolvedPackage, ...]:
    if wrap_name is not None and PurePosixPath("SKILL.md") in snapshot.files:
        package = ResolvedPackage(source_path=PurePosixPath("."), name=wrap_name)
        return (package,)

    packages = collect_all_packages(snapshot)
    if not packages:
        fail("selector '*' matched no SKILL.md files")

    return tuple(sorted(packages.values(), key=lambda p: p.source_path.as_posix()))


def resolve_children(
    snapshot: RepositorySnapshot,
    base: PurePosixPath,
    pattern: re.Pattern[str] | None = None,
    *,
    strict: bool = True,
) -> tuple[ResolvedPackage, ...]:
    if base not in snapshot.directories:
        if strict:
            fail(f"selector path does not exist: {base.as_posix()}")
        return ()

    packages: dict[PurePosixPath, ResolvedPackage] = {}
    children = sorted(
        (d for d in snapshot.directories if is_direct_child(d, base)),
        key=lambda d: d.as_posix(),
    )

    for child in children:
        if pattern is not None and pattern.fullmatch(child.name) is None:
            continue
        package = package_for_directory(snapshot, child)
        if package is not None:
            packages[package.source_path] = package

    if not packages:
        if not strict:
            return ()
        selector = (
            f"{base.as_posix()}/*"
            if pattern is None
            else f"{base.as_posix()}/{pattern.pattern}"
        )
        fail(f"selector matched no skill packages: {selector}")

    return tuple(sorted(packages.values(), key=lambda p: p.source_path.as_posix()))


def resolve_exact(
    snapshot: RepositorySnapshot,
    path: PurePosixPath,
    *,
    strict: bool = True,
) -> tuple[ResolvedPackage, ...]:
    if path not in snapshot.directories:
        if strict:
            fail(f"skill path does not exist: {path.as_posix()}")
        return ()

    package = package_for_directory(snapshot, path)
    if package is None:
        if strict:
            fail(f"path is not a skill package (SKILL.md not found): {path.as_posix()}")
        return ()

    return (package,)


def resolve_selector(
    snapshot: RepositorySnapshot,
    selector: str,
    wrap_name: str | None = None,
) -> tuple[ResolvedPackage, ...]:
    if selector == "*":
        return resolve_all(snapshot, wrap_name)

    if selector.endswith("/*"):
        return resolve_children(snapshot, normalize_selector_path(selector[:-2]))

    path = PurePosixPath(selector)
    last = path.parts[-1]

    if last.startswith("^"):
        base = PurePosixPath(*path.parts[:-1])
        try:
            pattern = re.compile(last)
        except re.error as exc:
            fail(f"invalid regex in selector {selector!r}: {exc}")
        return resolve_children(snapshot, base, pattern)

    return resolve_exact(snapshot, path)


def resolve_exclusion_selector(
    snapshot: RepositorySnapshot,
    selector: str,
) -> tuple[ResolvedPackage, ...]:
    body = selector[1:]
    if body == "*":
        return tuple(collect_all_packages(snapshot).values())

    if body.endswith("/*"):
        return resolve_children(
            snapshot, normalize_selector_path(body[:-2]), strict=False
        )

    path = PurePosixPath(body)
    last = path.parts[-1]

    if last.startswith("^"):
        base = PurePosixPath(*path.parts[:-1])
        try:
            pattern = re.compile(last)
        except re.error as exc:
            fail(f"invalid regex in selector {selector!r}: {exc}")
        return resolve_children(snapshot, base, pattern, strict=False)

    return resolve_exact(snapshot, path, strict=False)


def resolve_packages(
    snapshot: RepositorySnapshot,
    selectors: tuple[str, ...],
    wrap_name: str | None = None,
) -> tuple[ResolvedPackage, ...]:
    includes = tuple(
        selector for selector in selectors if not is_exclusion_selector(selector)
    )
    if not includes:
        fail("at least one non-exclusion selector is required")

    packages: dict[PurePosixPath, ResolvedPackage] = {}
    for selector in includes:
        for package in resolve_selector(snapshot, selector, wrap_name):
            packages[package.source_path] = package

    excluded: set[PurePosixPath] = set()
    for selector in selectors:
        if not is_exclusion_selector(selector):
            continue
        for package in resolve_exclusion_selector(snapshot, selector):
            excluded.add(package.source_path)

    packages = {
        path: package
        for path, package in packages.items()
        if path not in excluded
    }
    if not packages:
        fail("selectors matched no skill packages after exclusions")

    names: dict[str, PurePosixPath] = {}
    for package in sorted(packages.values(), key=lambda p: p.source_path.as_posix()):
        previous = names.get(package.name)
        if previous is not None and previous != package.source_path:
            fail(
                f"skill name collision: {package.name!r}\n"
                f"  first: {previous.as_posix()}\n"
                f"  second: {package.source_path.as_posix()}"
            )
        names[package.name] = package.source_path

    return tuple(sorted(packages.values(), key=lambda p: p.source_path.as_posix()))


# ---------------------------------------------------------------------------
# Lock
# ---------------------------------------------------------------------------


def load_lock() -> dict[str, str]:
    if not LOCK_FILE.exists():
        return {}

    data = load_toml(LOCK_FILE)
    version = data.get("version")
    if version != LOCK_VERSION:
        fail(
            f"unsupported source.lock.toml version: {version!r}; expected {LOCK_VERSION}"
        )

    raw_sources = data.get("sources", [])
    if not isinstance(raw_sources, list):
        fail("source.lock.toml: sources must be an array of tables")

    result: dict[str, str] = {}
    for index, raw_value in enumerate(cast(list[object], raw_sources), start=1):
        raw = as_table(raw_value, context=f"source.lock.toml sources[{index}]")
        if set(raw) != {"repo", "commit"}:
            fail("source.lock.toml: each source must contain only repo and commit")

        repo = parse_repo(raw.get("repo"))
        commit = as_string(raw.get("commit"), context=f"lock commit for {repo}").lower()
        if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
            fail(f"invalid lock commit for {repo}: {commit!r}")
        if repo in result:
            fail(f"duplicate lock repository: {repo}")

        result[repo] = commit

    return result


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_lock(commits: dict[str, str]) -> str:
    lines = [f"version = {LOCK_VERSION}", ""]
    for repo, commit in commits.items():
        lines.extend(
            [
                "[[sources]]",
                f"repo = {toml_string(repo)}",
                f"commit = {toml_string(commit)}",
                "",
            ]
        )
    return "\n".join(lines)


def write_text_atomic(path: Path, content: str, *, prefix: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=prefix,
        suffix=".tmp",
        dir=path.parent,
        text=True,
    )
    os.close(fd)
    temporary = Path(temp_name)
    try:
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_lock_atomic(commits: dict[str, str]) -> None:
    write_text_atomic(LOCK_FILE, render_lock(commits), prefix=".source-lock-")


def write_source_atomic(content: str) -> None:
    write_text_atomic(SOURCE_FILE, content, prefix=".source-toml-")



# ---------------------------------------------------------------------------
# Local Materialized State
# ---------------------------------------------------------------------------


def local_package_names(target: Path) -> tuple[str, ...]:
    if not target.exists():
        return ()
    if not target.is_dir():
        fail(f"target exists but is not a directory: {target}")

    return tuple(
        sorted(
            entry.name
            for entry in target.iterdir()
            if (entry.is_dir() and not entry.name.startswith("."))
        )
    )


def build_source_state(
    spec: SourceSpec,
    locked_commits: dict[str, str],
) -> SourceState:
    target = PROJECT_ROOT / spec.target

    if spec.is_local:
        snapshot = build_local_snapshot(cast(Path, spec.path))
        packages = resolve_packages(snapshot, spec.selectors)
        return SourceState(
            spec=spec,
            branch=None,
            remote_commit=None,
            locked_commit=None,
            packages=packages,
            local_packages=local_package_names(target),
        )

    repo = cast(str, spec.repo)
    branch, remote_commit = resolve_repo_remote_head(repo, spec.branch)
    snapshot = build_repository_snapshot(repo, branch, remote_commit)
    includes = tuple(
        selector for selector in spec.selectors if not is_exclusion_selector(selector)
    )
    wrap_name = spec.package_name if includes == ("*",) else None
    packages = resolve_packages(snapshot, spec.selectors, wrap_name)

    return SourceState(
        spec=spec,
        branch=branch,
        remote_commit=remote_commit,
        locked_commit=locked_commits.get(repo),
        packages=packages,
        local_packages=local_package_names(target),
    )


def worker_count(item_count: int) -> int:
    """Cap concurrency at ~80% of CPU cores, with a small floor for I/O-bound work."""
    cores = os.cpu_count() or 1
    return max(2, min(item_count, int(cores * 0.8)))


def resolve_sources(locked_commits: dict[str, str]) -> tuple[SourceState, ...]:
    sources = parse_sources()
    workers = worker_count(len(sources))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        states = tuple(pool.map(lambda s: build_source_state(s, locked_commits), sources))
    validate_destination_collisions(states)
    return states


def validate_destination_collisions(states: tuple[SourceState, ...]) -> None:
    destinations: dict[Path, tuple[str, PurePosixPath]] = {}
    for state in states:
        for package in state.packages:
            destination = state.spec.target / package.name
            previous = destinations.get(destination)
            if previous is not None:
                first_id, first_path = previous
                fail(
                    f"skill destination collision: {destination.as_posix()}\n"
                    f"  first: {first_id}:{first_path.as_posix()}\n"
                    f"  second: {state.spec.identifier}:{package.source_path.as_posix()}"
                )
            destinations[destination] = (state.spec.identifier, package.source_path)


# ---------------------------------------------------------------------------
# Materialization & Pruning
# ---------------------------------------------------------------------------


def clone_full_repository(repo: str, branch: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "git",
        "clone",
        "--progress",
        "--depth",
        "1",
        "--no-tags",
        "--branch",
        branch,
        github_url(repo),
        str(destination),
    ]
    run_command(command, stream=True)


def git_tracked_files(repo_dir: Path, subtree: PurePosixPath) -> tuple[str, ...]:
    """Git-tracked files under `subtree`; excludes untracked housekeeping (.github/, __pycache__/)."""
    subtree_str = "." if subtree == PurePosixPath(".") else subtree.as_posix()
    output = run_command(["git", "-C", str(repo_dir), "ls-files", "--", subtree_str])
    return tuple(line for line in output.splitlines() if line.strip())


def stage_source(
    state: SourceState,
    repo_dir: Path,
    staging_root: Path,
) -> Path:
    staging_target = staging_root / Path(*state.spec.target.parts)
    staging_target.mkdir(parents=True, exist_ok=True)

    is_root_wrap = any(p.source_path == PurePosixPath(".") for p in state.packages)

    for package in state.packages:
        subtree = (
            PurePosixPath(".")
            if package.source_path == PurePosixPath(".")
            else package.source_path
        )

        destination = staging_target / package.name

        if is_root_wrap:
            destination.mkdir(parents=True, exist_ok=True)
            for rel in git_tracked_files(repo_dir, subtree):
                src = repo_dir / rel
                dest = destination / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if src.is_symlink():
                    os.symlink(os.readlink(src), dest)
                elif src.is_dir():
                    os.makedirs(dest, exist_ok=True)
                else:
                    shutil.copy2(src, dest)
        else:
            shutil.copytree(
                repo_dir / Path(*package.source_path.parts),
                destination,
                symlinks=True,
            )

    return staging_target


def apply_staged_targets(
    staged: tuple[tuple[SourceState, Path], ...],
    transaction_root: Path,
) -> None:
    backups_root = transaction_root / "backups"
    swaps: list[tuple[Path, Path | None]] = []

    try:
        for state, staged_target in staged:
            target = PROJECT_ROOT / state.spec.target
            target.parent.mkdir(parents=True, exist_ok=True)

            backup: Path | None = None
            if target.exists() or target.is_symlink():
                backup = backups_root / Path(*state.spec.target.parts)
                backup.parent.mkdir(parents=True, exist_ok=True)
                target.rename(backup)

            swaps.append((target, backup))
            staged_target.rename(target)

    except OSError as exc:
        for target, backup in reversed(swaps):
            try:
                if target.exists():
                    shutil.rmtree(target) if target.is_dir() else target.unlink()
                if backup is not None and backup.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    backup.rename(target)
            except OSError:
                pass
        fail(f"failed to apply staged skills: {exc}")

    for _, backup in swaps:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def short_commit(commit: str | None) -> str:
    return "-" if commit is None else commit[:12]


def state_to_dict(state: SourceState) -> dict[str, object]:
    return {
        "type": "local" if state.is_local else "remote",
        "repo": state.spec.repo,
        "path": state.spec.path.as_posix() if state.spec.path is not None else None,
        "branch": state.branch,
        "remote_commit": state.remote_commit,
        "locked_commit": state.locked_commit,
        "target": state.spec.target.as_posix(),
        "namespace": state.spec.link_namespace,
        "status": state.status,
        "needs_sync": state.needs_sync,
        "selectors": list(state.spec.selectors),
        "packages": [
            {"name": p.name, "source_path": p.source_path.as_posix()}
            for p in state.packages
        ],
        "missing_packages": list(state.missing_packages),
        "extra_packages": list(state.extra_packages),
    }


def print_state(state: SourceState) -> None:
    source_label = (
        f"{state.spec.identifier} (local)" if state.is_local else state.spec.identifier
    )
    log(f"Source: {source_label}")

    if not state.is_local:
        log(f"  branch: {state.branch}")
        log(f"  remote: {short_commit(state.remote_commit)}")
        log(f"  locked: {short_commit(state.locked_commit)}")

    log(f"  target: {state.spec.target.as_posix()}/")
    log(f"  status: {state.status}")

    for selector in state.spec.selectors:
        log(f"  selector: {selector}")
    for package in state.packages:
        log(f"    + {package.name} ({package.source_path.as_posix()})")

    if state.missing_packages:
        log("  missing locally (will add):")
        for name in state.missing_packages:
            log(f"    ! {name}")

    if state.extra_packages:
        log("  extra locally (will prune):")
        for name in state.extra_packages:
            log(f"    - {name}")

    log(f"  packages: {len(state.packages)}")
    log("")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_check(*, as_json: bool = False) -> int:
    ensure_git()

    try:
        locked = load_lock()
        states = resolve_sources(locked)

        configured_remote_repos = {s.spec.repo for s in states if not s.is_local}
        stale_lock = sorted(set(locked) - configured_remote_repos)

        updates = [state for state in states if state.commit_changed]
        unlocked = [
            state
            for state in states
            if not state.is_local and state.locked_commit is None
        ]
        desynced = [state for state in states if state.local_changed]
        needs_sync = any(state.needs_sync for state in states) or bool(stale_lock)

        if as_json:
            report = {
                "summary": {
                    "sources": len(states),
                    "updates": len(updates),
                    "unlocked": len(unlocked),
                    "local_desync": len(desynced),
                    "stale_lock_entries": len(stale_lock),
                    "needs_sync": needs_sync,
                },
                "stale_locks": stale_lock,
                "sources": [state_to_dict(s) for s in states],
            }
            print(json.dumps(report, indent=2))
            return 0

        for state in states:
            print_state(state)

        log("Check passed.")
        log(f"  sources: {len(states)}")
        log(f"  updates: {len(updates)}")
        log(f"  unlocked: {len(unlocked)}")
        log(f"  local desync (missing/extra): {len(desynced)}")
        log(f"  stale lock entries: {len(stale_lock)}")

    except SourceError as exc:
        if as_json:
            print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
        else:
            log(str(exc), LogLevel.ERROR)
        return 1

    return 0


def resolve_targets(
    states: tuple[SourceState, ...], targets: tuple[str, ...]
) -> tuple[SourceState, ...]:
    """Resolve repo identifiers to states; fail on unknown or ambiguous matches."""
    by_repo: dict[str, SourceState] = {
        cast(str, s.spec.repo): s for s in states if not s.is_local
    }
    selected: list[SourceState] = []
    seen: set[str] = set()
    for raw_identifier in targets:
        # Normalize the same GitHub URL / SSH forms accepted by `add` so a
        # target copied from the browser matches the canonical stored repo.
        identifier = parse_repo(raw_identifier)
        if identifier not in by_repo:
            available = ", ".join(sorted(by_repo))
            fail(f"unknown repo {identifier!r}; configured repos: {available}")
        if identifier in seen:
            fail(f"duplicate repo in targets: {identifier}")
        seen.add(identifier)
        selected.append(by_repo[identifier])
    return tuple(selected)


def cmd_update(targets: tuple[str, ...] = ()) -> int:
    ensure_git()

    try:
        log("[1/4] Resolving sources (checking remote heads)...")
        locked = load_lock()
        states = resolve_sources(locked)

        # With no targets, behave as before: sync everything that needs it.
        # With targets, only those repos are eligible (even if up-to-date).
        if targets:
            selected = resolve_targets(states, targets)
            selected_repos = {cast(str, s.spec.repo) for s in selected}
            # Explicit targets are always synced; stale-lock removal is limited to
            # configured repos so a targeted run never prunes unrelated lock entries.
            changed = selected
            stale_lock: list[str] = []
        else:
            selected_repos = {s.spec.repo for s in states if not s.is_local}
            changed = tuple(state for state in states if state.needs_sync)
            stale_lock = sorted(set(locked) - selected_repos)

        log(f"Update plan ({len(changed)} source(s)):")
        for state in states:
            if targets and state not in selected:
                continue
            if state.is_local:
                log(f"SKIP  {state.spec.identifier:32} (local source)")
                continue

            if not state.needs_sync and not targets:
                action = "SKIP"
                reason = "up-to-date"
            else:
                action = "SYNC"
                reasons: list[str] = []
                if state.locked_commit is None:
                    reasons.append("unlocked")
                elif state.commit_changed:
                    reasons.append("remote commit changed")
                if state.missing_packages:
                    reasons.append(f"+{len(state.missing_packages)} missing")
                if state.extra_packages:
                    reasons.append(f"-{len(state.extra_packages)} extra")
                if not reasons:
                    reasons.append("forced")
                reason = ", ".join(reasons)

            log(
                f"{action:4} {state.spec.identifier:32} "
                f"{short_commit(state.locked_commit)} -> {short_commit(state.remote_commit)} "
                f"({reason})"
            )

        if stale_lock:
            log("Stale lock entries will be removed:")
            for repo in stale_lock:
                log(f"  - {repo}")

        if not changed and not stale_lock:
            log("Everything is already up-to-date.")
            return 0

        with tempfile.TemporaryDirectory(
            prefix=".fskills-update-",
            dir=PROJECT_ROOT,
        ) as transaction_name:
            transaction_root = Path(transaction_name)
            staged: list[tuple[SourceState, Path]] = []

            log(f"[2/4] Fetching {len(changed)} source(s)...")
            for index, state in enumerate(changed):
                repo_dest = transaction_root / "repos" / f"repo-{index}"
                log(f"  [{index + 1}/{len(changed)}] Fetching {state.spec.identifier}@{cast(str, state.branch)}...")
                clone_full_repository(
                    cast(str, state.spec.repo),
                    cast(str, state.branch),
                    repo_dest,
                )

                staged_target = stage_source(
                    state, repo_dest, transaction_root / "staging"
                )
                staged.append((state, staged_target))

            log("[3/4] Applying staged skills atomically...")
            apply_staged_targets(tuple(staged), transaction_root)

            # Merge new commits into the existing lock so targeted updates never
            # clobber the pins of repos that were not synced this run.
            log("[4/4] Updating lockfile...")
            commits = load_lock()
            for state in changed:
                if state.remote_commit is not None:
                    commits[cast(str, state.spec.repo)] = state.remote_commit
            for repo in stale_lock:
                commits.pop(repo, None)
            write_lock_atomic(commits)

    except SourceError as exc:
        log(str(exc), LogLevel.ERROR)
        return 1
    except OSError as exc:
        log(str(exc), LogLevel.ERROR)
        return 1

    log(f"Update completed successfully ({len(changed)} source(s) synced).")
    return 0


def cmd_link(destination_str: str, *, force: bool = False) -> int:
    dest_path = Path(destination_str).expanduser().resolve()
    if not dest_path.exists():
        dest_path.mkdir(parents=True, exist_ok=True)
    elif not dest_path.is_dir():
        fail(f"destination exists but is not a directory: {dest_path}")

    locked = load_lock()
    states = resolve_sources(locked)

    expected_links: dict[str, Path] = {}

    for state in states:
        target_dir = (PROJECT_ROOT / state.spec.target).resolve()
        for package in state.packages:
            pkg_path = (target_dir / package.name).resolve()
            if not pkg_path.is_dir():
                continue

            link_name = (
                f"{state.spec.link_namespace}-{package.name}"
                if state.spec.link_namespace
                else package.name
            )

            if link_name in expected_links:
                first = expected_links[link_name].relative_to(PROJECT_ROOT)
                second = pkg_path.relative_to(PROJECT_ROOT)
                fail(
                    f"skill name collision when linking: {link_name!r}\n"
                    f"  first:  {first}\n"
                    f"  second: {second}"
                )
            expected_links[link_name] = pkg_path

    log(f"Linking {len(expected_links)} skills to {dest_path.as_posix()}/")

    created = 0
    updated = 0
    pruned = 0

    project_root_resolved = PROJECT_ROOT.resolve()

    for entry in sorted(dest_path.iterdir()):
        entry_name = entry.name

        if entry.is_symlink():
            try:
                raw_target = os.readlink(entry)
                is_pointing_to_fskills = str(project_root_resolved) in os.path.abspath(
                    os.path.join(dest_path, raw_target)
                )
            except OSError:
                is_pointing_to_fskills = False

            if entry_name not in expected_links:
                if is_pointing_to_fskills or force:
                    log(f"  - prune link: {entry_name}", LogLevel.INFO)
                    entry.unlink()
                    pruned += 1
                continue

        elif entry_name in expected_links:
            if force:
                log(f"  - force remove existing non-symlink: {entry_name}", LogLevel.INFO)
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
                pruned += 1
            else:
                fail(
                    f"destination item already exists and is not a symlink: {entry}\n"
                    f"  use --force to overwrite and remove existing non-symlink items."
                )

    for skill_name, src_path in expected_links.items():
        link_target = dest_path / skill_name

        if link_target.is_symlink():
            try:
                current_src = link_target.resolve()
                if current_src == src_path:
                    continue
            except (OSError, RuntimeError):
                pass
            link_target.unlink()
            updated += 1
        else:
            created += 1

        log(f"  + link: {skill_name} -> {src_path.relative_to(PROJECT_ROOT)}")
        link_target.symlink_to(src_path, target_is_directory=True)

    log(
        f"Completed: {created} created, {updated} updated, {pruned} pruned."
        if (created or updated or pruned)
        else "All links are already up-to-date."
    )
    return 0


def cmd_add(
    repo: str,
    *,
    target: str | None = None,
    skills: tuple[str, ...] = ("skills/*",),
) -> int:
    """Append a new [[sources]] entry to source.toml (config only, no network)."""
    try:
        normalized_repo = parse_repo(repo)
        for selector in skills:
            validate_selector(selector)
        if target is None:
            target = f"skills/{normalized_repo.split('/')[1]}"
        normalized_target = normalize_relative_path(target, field="target")

        existing = parse_sources()
        if any(spec.repo == normalized_repo for spec in existing):
            fail(f"repo already configured: {normalized_repo}")

        new_spec = SourceSpec(
            repo=normalized_repo,
            path=None,
            branch=None,
            target=normalized_target,
            selectors=skills,
            package_name=None,
        )
        text = SOURCE_FILE.read_text(encoding="utf-8")
        block = render_source_block(new_spec)
        if not text or text.endswith("\n\n"):
            separator = ""
        elif text.endswith("\n"):
            separator = "\n"
        else:
            separator = "\n\n"
        candidate = text + separator + block
        validate_source_candidate(candidate)
        write_source_atomic(candidate)
    except SourceError as exc:
        log(str(exc), LogLevel.ERROR)
        return 1
    except OSError as exc:
        log(str(exc), LogLevel.ERROR)
        return 1

    log(
        f"Added {normalized_repo} -> {normalized_target.as_posix()}/ "
        f"(skills: {', '.join(skills)})"
    )
    log("Run 'just update' to sync, then 'just link-omp' to link.")
    return 0


def cmd_remove(identifier: str) -> int:
    """Remove a configured source and prune its materialized target and lock entry."""
    try:
        specs = parse_sources()
        index, spec = resolve_configured_source(specs, identifier)
        text = SOURCE_FILE.read_text(encoding="utf-8")
        layout = source_block_layout(text)
        if len(layout) != len(specs):
            fail("source.toml block layout does not match parsed sources")

        block_start, _, block_end = layout[index]
        candidate = text[:block_start] + text[block_end:]
        validate_source_candidate(candidate)
        write_source_atomic(candidate)

        pruned_target = False
        if not spec.is_local:
            pruned_target = prune_target_directory(spec.target)

        removed_lock = False
        if spec.repo is not None:
            locked = load_lock()
            if spec.repo in locked:
                locked.pop(spec.repo)
                write_lock_atomic(locked)
                removed_lock = True
    except SourceError as exc:
        log(str(exc), LogLevel.ERROR)
        return 1
    except OSError as exc:
        log(str(exc), LogLevel.ERROR)
        return 1

    log(f"Removed {spec.identifier} from source.toml.")
    if spec.is_local:
        log(f"  kept local source directory: {spec.target.as_posix()}/")
    elif pruned_target:
        log(f"  pruned target: {spec.target.as_posix()}/")
    else:
        log(f"  target not present: {spec.target.as_posix()}/")
    if removed_lock:
        log(f"  removed lock entry: {cast(str, spec.repo)}")
    log("Run 'just link-omp' or 'just link-opencode' to prune links.")
    return 0


def cmd_edit(
    identifier: str,
    *,
    target: str | None = None,
    skills: tuple[str, ...] = (),
    branch: str | None = None,
    package_name: str | None = None,
) -> int:
    """Update an existing source entry in source.toml (config only, no network)."""
    try:
        if (
            target is None
            and not skills
            and branch is None
            and package_name is None
        ):
            fail(
                "edit requires at least one of "
                "--target, --skills, --branch, --package-name"
            )

        specs = parse_sources()
        index, existing = resolve_configured_source(specs, identifier)

        if existing.is_local and (branch is not None or package_name is not None):
            fail("local source cannot specify --branch or --package-name")

        new_target = (
            normalize_relative_path(target, field="target")
            if target is not None
            else existing.target
        )
        new_selectors = skills if skills else existing.selectors
        for selector in new_selectors:
            validate_selector(selector)

        new_spec = SourceSpec(
            repo=existing.repo,
            path=existing.path,
            branch=branch if branch is not None else existing.branch,
            target=new_target,
            selectors=new_selectors,
            package_name=(
                package_name if package_name is not None else existing.package_name
            ),
        )

        old_target_path = PROJECT_ROOT / existing.target
        new_target_path = PROJECT_ROOT / new_target
        target_changed = new_target != existing.target
        if (
            target_changed
            and (old_target_path.exists() or old_target_path.is_symlink())
            and new_target_path.is_relative_to(old_target_path)
        ):
            fail(
                f"new target {new_target.as_posix()} is inside old target "
                f"{existing.target.as_posix()}; remove the old target first"
            )

        text = SOURCE_FILE.read_text(encoding="utf-8")
        layout = source_block_layout(text)
        if len(layout) != len(specs):
            fail("source.toml block layout does not match parsed sources")

        _, header_start, block_end = layout[index]
        replacement = render_source_block(new_spec)
        if block_end < len(text):
            replacement += "\n"
        candidate = text[:header_start] + replacement + text[block_end:]
        validate_source_candidate(candidate)
        write_source_atomic(candidate)

        pruned_target = False
        if target_changed:
            pruned_target = prune_target_directory(existing.target)
    except SourceError as exc:
        log(str(exc), LogLevel.ERROR)
        return 1
    except OSError as exc:
        log(str(exc), LogLevel.ERROR)
        return 1

    log(f"Updated {new_spec.identifier} in source.toml.")
    if target_changed:
        if pruned_target:
            log(f"  pruned old target: {existing.target.as_posix()}/")
        else:
            log(f"  old target not present: {existing.target.as_posix()}/")
        log(f"  new target: {new_target.as_posix()}/")
    if skills:
        log(f"  selectors: {', '.join(new_selectors)}")
    if new_spec.branch != existing.branch:
        log(f"  branch: {new_spec.branch or '-'}")
    if new_spec.package_name != existing.package_name:
        log(f"  package_name: {new_spec.package_name or '-'}")
    log("Run 'just update' to apply changes.")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def usage() -> None:
    print(
        "Usage:\n"
        "  python .github/scripts/source.py check [--json]\n"
        "  python .github/scripts/source.py update [repo ...]\n"
        "  python .github/scripts/source.py add <repo> [--target <dir>] [--skills <sel> ...]\n"
        "  python .github/scripts/source.py remove <source>\n"
        "  python .github/scripts/source.py edit <source> [--target <dir>] [--skills <sel> ...]\n"
        "      [--branch <branch>] [--package-name <name>]\n"
        "  python .github/scripts/source.py link <destination> [--force]\n"
        "\n"
        "update with no repo syncs every source that needs it.\n"
        "update <repo> [...] syncs only the named repo(s), e.g. update Mic92/mics-skills.\n"
        "add appends a [[sources]] entry (default target skills/<repo>, skills skills/*).\n"
        "remove deletes the source entry and prunes its synced target and lock entry.\n"
        "edit updates target/selectors/branch/package_name for an existing source.\n"
        "selectors support leading \"!\" to exclude matches, e.g. skills/* + !skills/duplicate.",
    )


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        usage()
        return 2

    command = argv[1]
    if command in {"-h", "--help", "help"}:
        usage()
        return 0

    if command == "check":
        as_json = len(argv) == 3 and argv[2] == "--json"
        if len(argv) == 3 and not as_json:
            usage()
            return 2
        if len(argv) > 3:
            usage()
            return 2
        return cmd_check(as_json=as_json)

    if command == "update":
        return cmd_update(tuple(argv[2:]))

    if command == "add":
        repo = None
        target = None
        skills: list[str] = []
        i = 2
        while i < len(argv):
            arg = argv[i]
            if arg == "--target" and i + 1 < len(argv):
                target = argv[i + 1]
                i += 2
            elif arg == "--skills" and i + 1 < len(argv):
                skills.append(argv[i + 1])
                i += 2
            elif not arg.startswith("-") and repo is None:
                repo = arg
                i += 1
            else:
                usage()
                return 2
        if repo is None:
            usage()
            return 2
        selected = tuple(skills) if skills else ("skills/*",)
        return cmd_add(repo, target=target, skills=selected)

    if command == "remove":
        if len(argv) != 3:
            usage()
            return 2
        return cmd_remove(argv[2])

    if command == "edit":
        identifier = None
        target = None
        skills: list[str] = []
        branch = None
        package_name = None
        i = 2
        while i < len(argv):
            arg = argv[i]
            if arg == "--target" and i + 1 < len(argv):
                target = argv[i + 1]
                i += 2
            elif arg == "--skills" and i + 1 < len(argv):
                skills.append(argv[i + 1])
                i += 2
            elif arg == "--branch" and i + 1 < len(argv):
                branch = argv[i + 1]
                i += 2
            elif arg == "--package-name" and i + 1 < len(argv):
                package_name = argv[i + 1]
                i += 2
            elif not arg.startswith("-") and identifier is None:
                identifier = arg
                i += 1
            else:
                usage()
                return 2
        if identifier is None:
            usage()
            return 2
        return cmd_edit(
            identifier,
            target=target,
            skills=tuple(skills),
            branch=branch,
            package_name=package_name,
        )

    if command == "link":
        if len(argv) < 3:
            usage()
            return 2

        destination = None
        force = False

        for arg in argv[2:]:
            if arg == "--force":
                force = True
            elif not arg.startswith("-") and destination is None:
                destination = arg
            else:
                usage()
                return 2

        if destination is None:
            usage()
            return 2

        return cmd_link(destination, force=force)

    log(f"unknown command: {command}", LogLevel.ERROR)
    usage()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
