"""Local policy decisions for Dawn-owned, structured requests. Never executes.

The owner/adapter, not the agent or terminal, supplies the trusted worktree root.
Pass argv as individual tokens, not a shell string. There is deliberately no
stdout/prompt input, approval override, or answer-to-terminal interface.
Both "review" and "deny" mean DO NOT RUN. A fingerprint identifies a request;
it is not a credential or permission to retry. Owners revise policy separately.

A Git worktree is not an OS sandbox. This pure evaluator cannot prevent path
races or constrain an already-running agent. A future real runner must provide
trusted absolute executable resolution, a clean environment, OS isolation,
and verify cwd identity immediately before direct execution without a shell.
Repo-defined hooks, scripts, tests and package managers are NOT routine probes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Verdict = Literal["allow", "deny", "review"]


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    canonical_cwd: str | None = None
    fingerprint: str | None = None


POLICY_VERSION = "dawn.local-policy.v3"

# Exact read-only host probes; no path operands, repo code or shell grammar.
ALLOWLIST = frozenset({
    ("pwd",), ("ls",), ("ls", "-1"), ("git", "--version"),
})

# This denial list classifies known categories. It is not the security boundary:
# anything outside ALLOWLIST always requires a human and is not executable.
_UNATTENDED_DENY = frozenset({
    "rm", "rmdir", "unlink", "shred", "trash", "sudo", "su", "doas", "pkexec",
    "curl", "wget", "ssh", "scp", "rsync", "nc", "ncat", "socat", "sftp",
    "sh", "bash", "zsh", "fish", "dash", "csh", "ksh", "pwsh", "powershell",
    "cmd", "cmd.exe", "env", "printenv", "xargs", "eval", "exec", "source",
    "security", "secret-tool", "pass", "gpg", "op", "aws", "vault",
    "brew", "apt", "apt-get", "dnf", "yum", "apk", "pip", "pip3", "pipx",
    "yarn", "npx", "bunx", "docker", "podman", "kubectl", "helm", "terraform",
    "vercel", "netlify", "flyctl", "wrangler", "heroku",
    # Native-agent launches are handled exclusively by a future provider
    # adapter, never by the local grant broker (even without bypass flags).
    "codex", "claude", "opencode", "gemini", "orca", "happy", "happier",
    "aider", "cursor", "cursor-agent", "copilot", "amp", "antigravity", "droid",
})
_DENIED_ACTIONS = frozenset({
    "install", "i", "add", "uninstall", "update", "upgrade", "publish", "deploy",
    "delete", "destroy", "push", "send-pack", "clean", "reset", "credential",
    "credential-store", "credential-cache", "force", "--force",
})
# Known provider/native safety-bypass modes are never eligible for a local
# grant. This is defense-in-depth, not exhaustive argument sandboxing.
_PROVIDER_BYPASS_FLAGS = frozenset({
    "--dangerously-skip-permissions", "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-allow-all", "--skip-permissions", "--no-sandbox",
    "--yolo", "--allow-all-tools",
})
_PROVIDER_BYPASS_MODES = frozenset({"danger-full-access", "bypasspermissions"})
_SHELL = frozenset(";&|<>$`*?[]{}()!~\\'\"")
_SECRET_COMPONENT = re.compile(
    r"(?:^|[/=])(?:\.env(?:\.[^/]*)?|\.ssh|\.gnupg|\.aws|\.netrc|"
    r"\.git-credentials|credentials(?:\.json)?|id_(?:rsa|dsa|ecdsa|ed25519)|"
    r"[^/]*\.(?:pem|key|p12|pfx))(?:$|/)", re.IGNORECASE,
)
_SECRET_OPTION = re.compile(r"^--?(?:password|token|secret|api[-_]?key)(?:=|$)", re.IGNORECASE)


def _working_directory(cwd, root):
    try:
        r = Path(root)
        c = Path(cwd)
        if not r.is_absolute():
            return None
        r = r.resolve(strict=True)
        if r == r.parent or not r.is_dir():
            return None
        # Relative cwd is relative to the approved root, never the host process.
        c = (r / c).resolve(strict=True)
        if not c.is_relative_to(r) or not c.is_dir():
            return None
        return r, c
    except (OSError, TypeError, ValueError, RuntimeError):
        return None


def evaluate(argv, cwd: str | os.PathLike, root: str | os.PathLike) -> Decision:
    """Classify a single request; only an exact allow verdict passes policy."""
    scope = _working_directory(cwd, root)
    if scope is None:
        return Decision("deny", "Invalid or out-of-scope working directory.")
    r, c = scope
    cw = str(c)
    if type(argv) not in (list, tuple) or not 1 <= len(argv) <= 64:
        return Decision("deny", "Expected a nonempty structured argument vector.", cw)
    if any(type(t) is not str or not t or len(t) > 4096 or not t.isascii()
           or any(not ch.isprintable() or ch.isspace() for ch in t) for t in argv):
        return Decision("deny", "Unsupported argument encoding or token form.", cw)
    tokens = tuple(argv)
    if any(any(ch in _SHELL for ch in t) for t in tokens):
        return Decision("deny", "Shell composition, expansion, or redirection is not permitted.", cw)
    if any(_SECRET_COMPONENT.search(t) or _SECRET_OPTION.match(t) for t in tokens):
        return Decision("deny", "Credential-related access is not permitted.", cw)
    if "/" in tokens[0] or tokens[0].startswith((".", "-")) or "=" in tokens[0]:
        return Decision("deny", "Untrusted executable path or dispatch form.", cw)
    if any(t.startswith("/") or ".." in t.split("/") for t in tokens[1:]):
        return Decision("deny", "Absolute or traversing path operand is not permitted.", cw)
    if any(t.lower().split("=", 1)[0] in _PROVIDER_BYPASS_FLAGS
           or t.lower().rsplit("=", 1)[-1] in _PROVIDER_BYPASS_MODES
           for t in tokens[1:]):
        return Decision("deny", "Native provider safety bypass is not permitted.", cw)
    if tokens[0].lower() in _UNATTENDED_DENY or any(t.lower() in _DENIED_ACTIONS for t in tokens[1:]):
        return Decision("deny", "Restricted operation; never auto-run.", cw)
    # JSON array framing binds the token boundaries. This digest is an audit ID,
    # not authorization; validate policy afresh after any human decision.
    identity = json.dumps([POLICY_VERSION, str(r), cw, tokens],
                          ensure_ascii=True, separators=(",", ":")).encode("ascii")
    digest = hashlib.sha256(identity).hexdigest()
    if tokens in ALLOWLIST:
        return Decision("allow", "Exact read-only probe in the local allowlist.", cw, digest)
    return Decision("review", "Not in the local allowlist; owner review required.", cw, digest)
