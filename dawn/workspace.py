"""Local Git change separation, NOT a security sandbox.

Only an operator-owned, ordinary repository and private output directory are
supported. No shell, model calls, credential prompts, hooks, git network access,
push, merge, reset or removal. A linked checkout shares refs/objects with the
original: do not use it to execute untrusted code. There is no real agent runner.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from uuid import uuid4


class WorkspaceError(ValueError):
    """Precondition, identity check or local Git operation failed."""


# Do not resolve an executable from an input repository or user-modified PATH.
_GIT = shutil.which("git", path=os.defpath)
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}\Z")
_BRANCH = re.compile(r"dawn/[0-9a-f]{32}\Z")
_CONFIG = re.compile(
    rb"(?:core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode)"
    rb"|user\.(?:name|email)|init\.defaultbranch|extensions\.objectformat"
    rb"|remote\.[\w./-]+\.(?:url|fetch)|branch\.[\w./-]+\.(?:remote|merge))\Z"
)


def _git(root: Path, *args: str) -> bytes:
    if not _GIT:
        raise WorkspaceError("System Git executable unavailable")
    env = {"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
           "GIT_ALLOW_PROTOCOL": "", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}
    cmd = [_GIT, "--no-pager", "-c", "core.hooksPath=" + os.devnull,
           "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false",
           "-c", "gc.auto=0", "-C", str(root), *args]
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                              env=env, timeout=30, check=False, shell=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WorkspaceError("Local Git call failed or timed out") from e
    if proc.returncode:
        raise WorkspaceError(f"Git {args[0]} failed (exit {proc.returncode}); no automatic cleanup")
    return proc.stdout


def _path(value: str | Path, exists: bool = True) -> Path:
    try:
        if not isinstance(value, (str, Path)) or (isinstance(value, str) and not value):
            raise ValueError("invalid path")
        given = Path(value).absolute()
        resolved = given.resolve(strict=exists)
    except (OSError, RuntimeError, TypeError, ValueError) as e:
        raise WorkspaceError("Missing or unusable directory") from e
    if given != resolved:
        raise WorkspaceError("Use canonical paths; links and traversal are not accepted")
    return resolved


def _rootpath(root: Path, flag: str) -> Path:
    raw = _git(root, "rev-parse", "--path-format=absolute", flag)
    return _path(os.fsdecode(raw.removesuffix(b"\n")))


def _check_config(root: Path) -> None:
    # Checkout filters and config includes can execute external programs. Reject
    # nontrivial/local extension configurations instead of guessing at safety.
    keys = _git(root, "config", "--local", "--no-includes", "--name-only", "-z", "--list")
    if any(not _CONFIG.fullmatch(k) for k in keys.split(b"\0") if k):
        raise WorkspaceError("Repository uses local Git settings outside the prototype allowlist")


def _oid(root: Path) -> str:
    value = _git(root, "rev-parse", "--verify", "HEAD^{commit}").rstrip(b"\n").decode("ascii")
    if not _OID.fullmatch(value):
        raise WorkspaceError("Unexpected HEAD identity")
    return value


@dataclass(frozen=True)
class CheckoutIdentity:
    """Sealed creation-time POSIX node identities; local provenance, not a sandbox."""
    linked_gitdir: str
    nodes: tuple[tuple[str, int, int], ...]


def _node(path: Path, *, directory: bool) -> tuple[str, int, int]:
    """Reject symlinks and unexpected node types/owners."""
    try:
        st = path.lstat()
    except OSError as exc:
        raise WorkspaceError("Pinned filesystem node missing") from exc
    predicate = stat.S_ISDIR if directory else stat.S_ISREG
    if (not predicate(st.st_mode) or st.st_uid != os.getuid()
            or (not directory and st.st_nlink != 1)):
        raise WorkspaceError("Expected an owner-controlled local filesystem node")
    return str(path), st.st_dev, st.st_ino


def _pointer(path: Path) -> bytes:
    expected = _node(path, directory=False)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            s = os.fstat(stream.fileno())
            if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid()
                    or s.st_nlink != 1 or (str(path), s.st_dev, s.st_ino) != expected):
                raise WorkspaceError("Linked checkout pointer changed")
            data = stream.read(16385)
    except OSError as exc:
        raise WorkspaceError("Cannot inspect linked checkout pointer") from exc
    if not data or len(data) > 16384:
        raise WorkspaceError("Invalid linked checkout pointer size")
    return data


def _source_nodes(repo: Path, pool: Path) -> tuple[tuple[str, int, int], ...]:
    nodes = (_node(repo, directory=True), _node(repo / ".git", directory=True),
             _node(pool, directory=True))
    if pool.stat().st_mode & 0o077:
        raise WorkspaceError("Pool must remain an owner-only directory")
    return nodes


def _checkout_identity(repo: Path, pool: Path, path: Path) -> CheckoutIdentity:
    """Capture or compare only the ordinary layout created by local Git."""
    source = _source_nodes(repo, pool)
    checkout = _node(path, directory=True)
    pointer_path = path / ".git"
    raw = _pointer(pointer_path)
    if not raw.startswith(b"gitdir: ") or not raw.endswith(b"\n"):
        raise WorkspaceError("Invalid checkout gitdir pointer")
    linked = _path(os.fsdecode(raw[len(b"gitdir: "):-1]))
    admin = _path(repo / ".git" / "worktrees")
    if linked.parent != admin or linked.name != path.name:
        raise WorkspaceError("Linked gitdir is not the original task admin directory")
    linked_nodes = (_node(admin, directory=True), _node(linked, directory=True))
    if _pointer(linked / "gitdir") != os.fsencode(str(pointer_path)) + b"\n":
        raise WorkspaceError("Linked checkout backlink changed")
    if _pointer(linked / "commondir") != b"../..\n":
        raise WorkspaceError("Linked checkout common directory changed")
    pointer_nodes = tuple(_node(x, directory=False) for x in
                          (pointer_path, linked / "gitdir", linked / "commondir"))
    return CheckoutIdentity(str(linked), source + (checkout,) + linked_nodes + pointer_nodes)


@dataclass(frozen=True)
class Worktree:
    repo: Path
    pool: Path
    path: Path
    task_id: str
    base: str
    branch: str
    identity: CheckoutIdentity | None = None


@dataclass(frozen=True)
class WorktreeEvidence:
    base: str
    head: str
    branch: str
    tracked_paths: tuple[str, ...]   # union: staged vs base and worktree vs index
    untracked_paths: tuple[str, ...] # non-ignored files only; contents not read


@dataclass(frozen=True)
class RestorePlan:
    task_id: str
    path: Path
    base: str
    head: str
    affected_paths: tuple[str, ...]
    requires_confirmation: bool = True
    action: str = "Keep task changes isolated. Inspect the diff before any manual disposal."


def create_worktree(repo: str | Path, pool: str | Path, task_id: str,
                    expected_head: str) -> Worktree:
    """Create a uniquely named task branch at a pinned commit in a sibling/private pool.

    Uncommitted original changes are not copied. Source repo must already exist.
    Creates only the final pool directory if missing. Never overwrites a checkout.
    """
    if not isinstance(task_id, str) or not _TASK.fullmatch(task_id):
        raise WorkspaceError("Invalid task identifier")
    if not isinstance(expected_head, str) or not _OID.fullmatch(expected_head):
        raise WorkspaceError("Expected a full lowercase commit id")
    root, parent = _path(repo), _path(pool, exists=False)
    if not (root / ".git").is_dir() or (root / ".git").is_symlink():
        raise WorkspaceError("An ordinary non-bare repository root is required")
    if _rootpath(root, "--show-toplevel") != root or _rootpath(root, "--git-common-dir") != root / ".git":
        raise WorkspaceError("Repository identity mismatch")
    _check_config(root)
    if _oid(root) != expected_head:
        raise WorkspaceError("Source HEAD no longer matches expected base")
    if parent.is_relative_to(root) or root.is_relative_to(parent):
        raise WorkspaceError("Worktree pool and source must be disjoint")
    try:
        parent.mkdir(mode=0o700, exist_ok=True)
        st = parent.stat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise WorkspaceError("Pool must be an owner-only directory (mode 0700)")
    except OSError as e:
        raise WorkspaceError("Private pool unavailable") from e
    original_nodes = _source_nodes(root, parent)
    token = uuid4().hex
    path, branch = parent / f"{task_id}-{token}", f"dawn/{token}"
    if os.path.lexists(path):
        raise WorkspaceError("Refusing to reuse an existing task directory")
    _git(root, "worktree", "add", "-b", branch, "--", str(path), expected_head)
    identity = _checkout_identity(root, parent, path)
    if identity.nodes[:3] != original_nodes:
        raise WorkspaceError("Source or pool changed during checkout creation")
    handle = Worktree(root, parent, path, task_id, expected_head, branch, identity)
    if inspect_worktree(handle).head != expected_head:
        raise WorkspaceError("New checkout does not match pinned base")
    return handle


def _names(raw: bytes) -> tuple[str, ...]:
    return tuple(sorted(os.fsdecode(n) for n in raw.split(b"\0") if n))


def inspect_worktree(worktree: Worktree) -> WorktreeEvidence:
    """Verify provenance before reading a Git diff; no application/test code runs."""
    h = worktree
    if (not isinstance(h, Worktree) or not isinstance(h.identity, CheckoutIdentity)
            or not all(isinstance(x, str) for x in (h.base, h.task_id, h.branch))
            or not all(isinstance(x, Path) and x.is_absolute()
                       for x in (h.repo, h.pool, h.path))
            or not (_OID.fullmatch(h.base) and _TASK.fullmatch(h.task_id)
                    and _BRANCH.fullmatch(h.branch))):
        raise WorkspaceError("Invalid or unsealed worktree handle")
    token = h.branch.split("/")[1]
    root, pool, path = _path(h.repo), _path(h.pool), _path(h.path)
    if path != pool / f"{h.task_id}-{token}" or pool.is_relative_to(root) or root.is_relative_to(pool):
        raise WorkspaceError("Unexpected checkout path")
    # Do not ask Git to follow a substituted .git pointer before comparison.
    if _checkout_identity(root, pool, path) != h.identity:
        raise WorkspaceError("Original checkout, pool, source or linked gitdir identity changed")
    if (_rootpath(path, "--git-common-dir") != root / ".git"
            or _rootpath(path, "--show-toplevel") != path
            or str(_rootpath(path, "--git-dir")) != h.identity.linked_gitdir):
        raise WorkspaceError("Checkout Git identity changed")
    _check_config(path)
    branch = _git(path, "symbolic-ref", "--quiet", "HEAD").removesuffix(b"\n")
    if branch != f"refs/heads/{h.branch}".encode():
        raise WorkspaceError("Unexpected task branch")
    head = _oid(path)
    _git(path, "merge-base", "--is-ancestor", h.base, head)
    flags = ("--name-only", "-z", "--no-renames", "--no-ext-diff",
             "--no-textconv", "--ignore-submodules=all")
    # git diff <base> alone misses a staged edit if the working copy was then
    # restored to its original bytes. Both layers count when planning a restore.
    index_names = _names(_git(path, "diff", *flags, "--cached", h.base, "--"))
    work_names = _names(_git(path, "diff", *flags, "--"))
    tracked = tuple(sorted(set(index_names).union(work_names)))
    untracked = _git(path, "ls-files", "--others", "--exclude-standard", "-z", "--")
    if _checkout_identity(root, pool, path) != h.identity or _oid(path) != head:
        raise WorkspaceError("Checkout or HEAD changed during observation")
    return WorktreeEvidence(h.base, head, h.branch, tracked, _names(untracked))


def rollback_preview(worktree: Worktree) -> RestorePlan:
    """Describe what is isolated. Never delete files, change refs or run rollback."""
    e = inspect_worktree(worktree)
    paths = tuple(sorted(set(e.tracked_paths + e.untracked_paths)))
    return RestorePlan(worktree.task_id, worktree.path, e.base, e.head, paths)


@dataclass(frozen=True)
class AdapterEvent:
    kind: str
    message: str


class FakeAdapter:
    """Explicit fixture only. Inputs are enums; none are executed as commands."""

    @staticmethod
    def run(scenario: str = "complete") -> tuple[AdapterEvent, ...]:
        scenarios = {
            "complete": (AdapterEvent("started", "Synthetic task started"),
                         AdapterEvent("completed", "Synthetic task finished; not tool evidence")),
            "blocked": (AdapterEvent("started", "Synthetic task started"),
                        AdapterEvent("blocked", "New capability requires user review")),
            "repeat": (AdapterEvent("started", "Synthetic task started"),) +
                      (AdapterEvent("progress", "Same synthetic read"),) * 3,
        }
        if scenario not in scenarios:
            raise WorkspaceError("Unknown fixture; external runners are disabled")
        return scenarios[scenario]
