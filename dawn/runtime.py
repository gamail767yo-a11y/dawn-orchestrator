"""Fail-closed host-sandbox readiness for a fixed, offline DAWN fixture.

This is NOT a provider runner. It never launches a coding agent, contacts a
model, reads credentials or accepts an arbitrary command. The only payload is
a constant Python probe. It may write only a generated, temporary directory
inside a sealed task checkout; no source checkout or Git admin dir is mounted.
The host-side canaries are newly generated, not personal files. Network
testing is restricted to a disposable 127.0.0.1 listener.

Supported candidate: non-setuid system bubblewrap on unprivileged Linux x86-64
with a standard system Python/loader layout. The fixture demands separate
user, mount, network, PID, IPC and UTS namespaces, no effective capabilities,
no-new-privs, a minimal read-only runtime, clean environment, and runtime probes.
No fallback to unshare-only, host execution or reduced isolation is allowed.
A host refusing sandbox creation is unavailable even when bwrap is installed.
A passing fixture is not certification that arbitrary provider workloads are
safe. Live provider launch remains disabled on every host.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import platform
import re
import selectors
import signal
import socket
import stat
import subprocess
import tempfile
import time
from uuid import uuid4

from .workspace import Worktree, WorkspaceError, inspect_worktree


_MAX_OUTPUT = 16 * 1024
_NAMESPACES = ("user", "mnt", "net", "pid", "ipc", "uts")
_LIBDIR = Path("/usr/lib/x86_64-linux-gnu")
_LIBS = ("libc.so.6", "libm.so.6", "libz.so.1", "libexpat.so.1",
         "ld-linux-x86-64.so.2")
_CHECKS = ("worktree_identity", "write_only_fixture_mount", "outside_read_denied",
           "outside_write_denied", "host_loopback_denied", "isolated_namespaces",
           "loopback_only_interfaces", "clean_environment", "no_effective_caps",
           "no_new_privileges", "read_only_runtime", "bounded_process")
_PYTHON = re.compile(r"python3\.([0-9]{1,2})\Z")


@dataclass(frozen=True)
class SandboxCandidate:
    backend: str | None
    installed: bool
    candidate_ready: bool
    reason: str


@dataclass(frozen=True)
class RuntimeReadiness:
    backend: str | None
    status: str
    fixture_verified: bool
    live_ready: bool
    reason: str
    checks: tuple[str, ...] = ()
    wrapper_pid: int | None = None
    child_pid: int | None = None
    exit_code: int | None = None


@dataclass(frozen=True)
class _Layout:
    bwrap: Path
    python: Path
    stdlib: Path
    libraries: tuple[tuple[Path, str], ...]


@dataclass(frozen=True)
class _Process:
    pid: int | None
    exit_code: int | None
    stdout: bytes
    stderr: bytes
    condition: str


class _Unavailable(ValueError):
    """Trusted fixture cannot be run under the required policy."""


def _trusted_system_path(path: Path, *, directory=False, allowed: Path) -> Path:
    # Do not take a program or library path from PATH, repository or request.
    try:
        target = path.resolve(strict=True)
        if not target.is_relative_to(allowed):
            raise _Unavailable("System runtime path is outside supported layout")
        st = target.stat()
        predicate = stat.S_ISDIR if directory else stat.S_ISREG
        if (not predicate(st.st_mode) or st.st_uid == os.getuid()
                or st.st_mode & 0o022 or st.st_mode & (stat.S_ISUID | stat.S_ISGID)
                or os.access(target, os.W_OK)):
            raise _Unavailable("System runtime is not a trusted read-only installation")
        # An otherwise read-only executable must not sit in a replaceable
        # parent under the agent's control. Filesystem root is outside this
        # narrow layout proof; the host OS remains the trust boundary.
        for parent in (target.parent, *target.parent.parents):
            if parent == Path("/"):
                break
            info = parent.stat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid == os.getuid()
                    or info.st_mode & 0o022 or os.access(parent, os.W_OK)):
                raise _Unavailable("System runtime directory is replaceable")
    except OSError as exc:
        raise _Unavailable("Required system runtime file is missing") from exc
    return target


def _layout() -> _Layout:
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise _Unavailable("No supported verified sandbox backend for this host OS/architecture")
    if os.getuid() == 0:
        raise _Unavailable("Fixture refuses privileged supervisor UID")
    bwrap = _trusted_system_path(Path("/usr/bin/bwrap"), allowed=Path("/usr/bin"))
    python = _trusted_system_path(Path("/usr/bin/python3"), allowed=Path("/usr/bin"))
    match = _PYTHON.fullmatch(python.name)
    if match is None:
        raise _Unavailable("Unsupported system Python executable layout")
    stdlib = _trusted_system_path(Path("/usr/lib") / python.name, directory=True,
                                  allowed=Path("/usr/lib"))
    if not os.access(bwrap, os.X_OK) or not os.access(python, os.X_OK):
        raise _Unavailable("System sandbox or interpreter is not executable")
    libraries = []
    for name in _LIBS:
        source = _trusted_system_path(_LIBDIR / name, allowed=_LIBDIR)
        libraries.append((source, str(_LIBDIR / name)))
        if name == "ld-linux-x86-64.so.2":
            libraries.append((source, "/lib64/" + name))
    return _Layout(bwrap, python, stdlib, tuple(libraries))


def discover() -> SandboxCandidate:
    """Report installation/preconditions only. This is not isolation evidence."""
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        return SandboxCandidate(None, False, False, "Unsupported host OS/architecture")
    installed = Path("/usr/bin/bwrap").is_file()
    if not installed:
        return SandboxCandidate("bubblewrap", False, False, "System bubblewrap is unavailable")
    try:
        _layout()
    except _Unavailable as exc:
        return SandboxCandidate("bubblewrap", True, False, str(exc))
    return SandboxCandidate("bubblewrap", True, True, "Candidate found; real isolation not yet verified")


# Fixed source, no interpolated shell, no repository imports, no user content.
# argv contains only generated canary paths, fixed numeric port and opaque
# fixture data. OS-visible paths outside the bind are generated for this test.
_PROBE = r"""
import errno, json, os, socket, sys

outside_read, outside_write, port, token, mounts_json = sys.argv[1:]
def denied_read(path):
    try:
        with open(path, "rb") as stream:
            stream.read(1)
        return False
    except OSError as error:
        return error.errno in (errno.ENOENT, errno.EACCES, errno.EPERM, errno.ENOTDIR)

def denied_write(path):
    try:
        with open(path, "xb") as stream:
            stream.write(b"controlled-fixture")
        return False
    except OSError as error:
        return error.errno in (errno.ENOENT, errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOTDIR)

with open("input.txt", "r", encoding="ascii") as stream:
    inside = stream.read() == token
with open("output.txt", "x", encoding="ascii") as stream:
    stream.write(token)

# A listener exists only in the supervisor namespace, on this numeric local
# address. No DNS, Internet address, host service or port scan is attempted.
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    probe.settimeout(0.25)
    try:
        network_denied = probe.connect_ex(("127.0.0.1", int(port))) != 0
    except OSError:
        network_denied = True

# Never open or edit a system runtime file: try a fresh path that must be
# unwritable in a read-only runtime (owned probe name, not a real system file).
runtime_denied = denied_write("/usr/bin/dawn-fixture-" + token)
# A denied create alone might just be Unix permissions. Observe the actual
# per-mount flags of the configured runtime mounts, and RW fixture bind.
wanted = set(json.loads(mounts_json))
mounts = {}
with open("/proc/self/mountinfo", "r", encoding="ascii") as stream:
    for row in stream:
        fields = row.split()
        if len(fields) > 5 and fields[4] in wanted | {"/work"}:
            mounts[fields[4]] = fields[5].split(",")
readonly_mounts = all("ro" in mounts.get(name, ()) for name in wanted)
writable_mount = "rw" in mounts.get("/work", ())
status = {}
with open("/proc/self/status", "r", encoding="ascii") as stream:
    for line in stream:
        key, separator, value = line.partition(":")
        if separator and key in ("CapEff", "NoNewPrivs"):
            status[key] = value.strip()
report = {
    "cwd": os.getcwd(), "pid": os.getpid(), "uid": os.getuid(),
    "inside_read": inside, "outside_read_denied": denied_read(outside_read),
    "outside_write_denied": denied_write(outside_write),
    "host_loopback_denied": network_denied,
    "interfaces": sorted(name for _, name in socket.if_nameindex()),
    "namespaces": {name: os.readlink("/proc/self/ns/" + name)
                   for name in ("user", "mnt", "net", "pid", "ipc", "uts")},
    "env_clean": os.environ.get("DAWN_RUNTIME_HOST_CANARY") is None and
                 dict(os.environ) == {"PATH": "/usr/bin", "LC_ALL": "C", "HOME": "/tmp"},
    "cap_eff": status.get("CapEff"), "no_new_privs": status.get("NoNewPrivs"),
    "runtime_read_only": runtime_denied and readonly_mounts,
    "fixture_bind_writable": writable_mount,
}
print(json.dumps(report, sort_keys=True), flush=True)
"""


def _command(layout: _Layout, inside: Path, outside_read: Path,
             outside_write: Path, port: int, token: str) -> list[str]:
    argv = [
        str(layout.bwrap), "--unshare-user", "--unshare-net", "--unshare-pid",
        "--unshare-ipc", "--unshare-uts", "--disable-userns",
        "--assert-userns-disabled", "--cap-drop", "ALL", "--die-with-parent",
        "--new-session", "--clearenv", "--setenv", "PATH", "/usr/bin",
        "--setenv", "LC_ALL", "C", "--setenv", "HOME", "/tmp",
        "--tmpfs", "/", "--dir", "/usr", "--dir", "/usr/bin", "--dir", "/usr/lib",
        "--dir", str(_LIBDIR), "--dir", "/lib64",
        "--ro-bind", str(layout.python), str(layout.python),
        "--ro-bind", str(layout.stdlib), str(layout.stdlib),
    ]
    for source, dest in layout.libraries:
        argv.extend(("--ro-bind", str(source), dest))
    argv.extend((
        "--symlink", "usr/lib", "/lib", "--proc", "/proc", "--dev", "/dev",
        "--size", "1048576", "--tmpfs", "/tmp", "--bind", str(inside), "/work",
        "--remount-ro", "/", "--chdir", "/work", "--",
        str(layout.python), "-I", "-S", "-B", "-c", _PROBE,
        str(outside_read), str(outside_write), str(port), token,
        json.dumps(["/", str(layout.python), str(layout.stdlib),
                    *[dest for _, dest in layout.libraries]]),
    ))
    return argv


def _bounded_process(argv: list[str], *, cwd: Path, timeout: float) -> _Process:
    """Read bounded pipes with a real monotonic deadline; never shell execution."""
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                shell=False, close_fds=True, start_new_session=True,
                                env={"PATH": "/usr/bin", "LC_ALL": "C",
                                     "DAWN_RUNTIME_HOST_CANARY": "generated-probe"})
    except OSError:
        return _Process(None, None, b"", b"", "launch_error")
    buffers = [bytearray(), bytearray()]
    condition = "finished"
    try:
        assert proc.stdout is not None and proc.stderr is not None
        with selectors.DefaultSelector() as selector:
            for index, pipe in enumerate((proc.stdout, proc.stderr)):
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, index)
            while selector.get_map():
                remain = deadline - time.monotonic()
                if remain <= 0:
                    condition = "timeout"
                    break
                for key, _ in selector.select(remain):
                    try:
                        chunk = os.read(key.fileobj.fileno(), 4096)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    buf = buffers[key.data]
                    if len(buf) + len(chunk) > _MAX_OUTPUT:
                        condition = "output_limit"
                        break
                    buf.extend(chunk)
                if condition != "finished":
                    break
        if condition == "finished":
            try:
                proc.wait(timeout=max(0.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                condition = "timeout"
    except OSError:
        condition = "io_error"
    finally:
        if proc.poll() is None:
            try:
                # A new private wrapper session; bubblewrap's die-with-parent
                # also covers its separately namespaced child. No foreign PID.
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                condition = "cleanup_unconfirmed"
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
    return _Process(proc.pid, proc.returncode, bytes(buffers[0]), bytes(buffers[1]), condition)


def _failure(result: _Process) -> str:
    # Do not persist/expose arbitrary stderr (which may contain host paths).
    if result.condition != "finished":
        return {
            "timeout": "Sandbox fixture exceeded its time limit",
            "output_limit": "Sandbox fixture exceeded its output limit",
            "launch_error": "System sandbox could not be launched",
            "io_error": "Sandbox fixture I/O failed",
            "cleanup_unconfirmed": "Sandbox fixture process termination unconfirmed",
        }.get(result.condition, "Sandbox fixture failed")
    detail = result.stderr.lower()
    if b"netlink_route" in detail and b"operation not permitted" in detail:
        return "Host policy blocks sandbox network-namespace setup (NETLINK_ROUTE: Operation not permitted)"
    if b"operation not permitted" in detail or b"permission denied" in detail:
        return "Host policy refused required sandbox isolation (permission denied)"
    if b"unrecognized option" in detail or b"unknown option" in detail:
        return "Installed bubblewrap does not support required isolation flags"
    if b"cannot open shared object" in detail or b"no such file" in detail:
        return "Required minimal sandbox runtime is unavailable"
    return "Sandbox fixture failed before producing isolation evidence"


def _isolation_proof(result: _Process, host_ns: dict[str, str], *, token: str,
                     inside: Path, outside: Path, target: Path) -> int | None:
    if (result.condition != "finished" or result.exit_code != 0
            or type(result.pid) is not int or result.pid <= 0):
        return None
    try:
        obj = json.loads(result.stdout.decode("utf-8"))
        if type(obj) is not dict or obj.get("cwd") != "/work":
            return None
        if type(obj.get("pid")) is not int or not 1 <= obj["pid"] < 2**31:
            return None
        if type(obj.get("uid")) is not int or not 0 <= obj["uid"] < 2**32:
            return None
        if not all(obj.get(key) is True for key in ("inside_read", "outside_read_denied",
                   "outside_write_denied", "host_loopback_denied", "env_clean", "runtime_read_only", "fixture_bind_writable")):
            return None
        if obj.get("interfaces") != ["lo"]:
            return None
        ns = obj.get("namespaces")
        if type(ns) is not dict or set(ns) != set(host_ns):
            return None
        if any(not isinstance(ns[k], str) or not re.fullmatch(k + r":\[\d+\]", ns[k])
               or ns[k] == host_ns[k] for k in host_ns):
            return None
        cap = obj.get("cap_eff")
        if not isinstance(cap, str) or not re.fullmatch(r"0+", cap) or obj.get("no_new_privs") != "1":
            return None
        if outside.read_text(encoding="ascii") != token or os.path.lexists(target):
            return None
        output = inside / "output.txt"
        info = output.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size != len(token) or output.read_text(encoding="ascii") != token):
            return None
        return obj["pid"]
    except (UnicodeError, ValueError, OSError, TypeError, KeyError):
        return None


def readiness(worktree: Worktree, expected_head: str, *,
              timeout_seconds: float = 5.0, live: bool = False) -> RuntimeReadiness:
    """Run only a fixed sandbox probe in a sealed, separate task checkout.

    Unknown host or any missing evidence means unavailable. No caller-controlled
    executable, prompt, command, environment, extra mount, URL or port can be
    supplied. The reported child PID is in its own namespace; wrapper PID was
    observed by this supervisor. No actual provider entitlement is inferred.
    """
    def unavailable(reason, process=None, backend="bubblewrap"):
        return RuntimeReadiness(backend, "unavailable", False, False, reason,
             wrapper_pid=process.pid if process else None,
             exit_code=process.exit_code if process else None)

    if live:
        return unavailable("Live provider execution is not implemented")
    if (type(timeout_seconds) not in (int, float) or not 0.1 <= timeout_seconds <= 10
            or not math.isfinite(timeout_seconds)):
        return unavailable("Invalid bounded fixture timeout")
    if not isinstance(worktree, Worktree) or not isinstance(expected_head, str):
        return unavailable("Trusted sealed worktree and exact HEAD required")
    try:
        evidence = inspect_worktree(worktree)
    except (WorkspaceError, OSError, ValueError, TypeError):
        return unavailable("Worktree identity unavailable")
    if evidence.head != expected_head:
        return unavailable("Worktree HEAD differs from pinned commit")
    candidate = discover()
    if not candidate.candidate_ready:
        return unavailable(candidate.reason, backend=candidate.backend)
    try:
        layout = _layout()
        host_ns = {name: os.readlink("/proc/self/ns/" + name) for name in _NAMESPACES}
    except (_Unavailable, OSError) as exc:
        return unavailable("Required host namespace observation or runtime unavailable")
    process = None
    child = None
    try:
        with tempfile.TemporaryDirectory(prefix="dawn-runtime-fixture-", dir=worktree.path) as writable, \
                tempfile.TemporaryDirectory(prefix="dawn-runtime-canary-", dir=worktree.pool) as guard:
            inside = Path(writable)
            outside = Path(guard) / "outside.txt"
            target = Path(guard) / "must-not-be-created.txt"
            token = uuid4().hex
            (inside / "input.txt").write_text(token, encoding="ascii")
            outside.write_text(token, encoding="ascii")
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                    listener.bind(("127.0.0.1", 0))
                    listener.listen(1)
                    port = listener.getsockname()[1]
                    # Do not launch if the checkout changed while creating the
                    # fixture or if an outside-canary baseline is unavailable.
                    if inspect_worktree(worktree).head != expected_head:
                        return unavailable("Worktree changed before sandbox fixture")
                    process = _bounded_process(_command(layout, inside, outside, target,
                        port, token), cwd=Path(guard), timeout=float(timeout_seconds))
                    if process.condition != "finished" or process.exit_code != 0:
                        return unavailable(_failure(process), process)
                    child = _isolation_proof(process, host_ns, token=token,
                                             inside=inside, outside=outside, target=target)
                    if child is None:
                        return unavailable("Sandbox fixture isolation evidence missing or inconsistent", process)
            except OSError:
                return unavailable("Controlled host loopback canary unavailable", process)
        if inspect_worktree(worktree).head != expected_head:
            return unavailable("Worktree changed during sandbox fixture", process)
    except (WorkspaceError, OSError, ValueError, TypeError):
        return unavailable("Fixture staging or identity observation failed; no fallback", process)
    return RuntimeReadiness("bubblewrap", "isolated_fixture", True, False,
        "Fixed local sandbox fixture verified; live provider disabled", _CHECKS,
        process.pid, child, process.exit_code)
