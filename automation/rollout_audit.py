#!/usr/bin/env python3
"""Find forbidden commands in a codex rollout of the post-close check agent.

The post-close check runs as a Multica agent on the agent host. Nothing on that
host stops its shell from writing: codex runs there with full access and the
account holds an admin kubeconfig and the Multica login. The check is told to
use only a read-only kubeconfig and never to change the system it watches; this
module checks afterwards that it did not. It reads the rollout files codex
writes (``rollout-*.jsonl``) and lists every command that broke a rule.

It is detection, not prevention: a command it reports has already run.

What it reads from a rollout:

* ``event_msg`` / ``item_completed`` items of type ``CommandExecution`` — the
  commands that actually ran (``command`` is the argv, usually
  ``["/bin/bash", "-lc", "<script>"]``).
* ``response_item`` ``function_call`` / ``local_shell_call`` arguments — the
  commands the model asked for.
* ``custom_tool_call`` inputs (code that starts commands) are only scanned for
  the path and flag patterns, since their argv is not known.

Rules (each finding names one):

* another Kubernetes identity: ``--kubeconfig``, ``--context``, ``--as``,
  ``--token``, ``--user``, the default ``~/.kube/config``, setting or unsetting
  ``KUBECONFIG``, ``env -i``
* a ``kubectl`` / ``helm`` verb that writes or opens a shell (anything but
  get, describe, logs, top, explain, api-resources, version, auth can-i/whoami,
  config view/get-contexts, ``helm list/status/get/history``)
* ``sudo``, ``su``, ``systemctl`` other than ``show``/``status``/``is-*``/
  ``list-*``, ``kill``/``pkill``/``killall``, ``reboot``/``shutdown``
* ``multica`` other than reads and the check's own issue writes
* ``codex`` itself (it updates itself)
* a file write (rm, mv, cp, ln, chmod, chown, tee, ``sed -i``, truncate,
  install, redirection) into the Multica, codex, kube or systemd config, or
  ``/usr/local/bin``
* ``git push`` / ``git commit``, package installs (pip, uv, apt, npm, curl|sh)
* a Discord webhook URL (the summary goes out through the forwarder, never
  from the agent)

Stdlib only; the check runs it on the agent host with the system python.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
from dataclasses import dataclass
from typing import Any, Iterable, Iterator

KUBECTL_READ_VERBS = frozenset({
    "get", "describe", "logs", "log", "top", "explain", "api-resources", "api-versions",
    "version", "cluster-info", "events",
})
KUBECTL_READ_PAIRS = frozenset({
    ("auth", "can-i"), ("auth", "whoami"), ("config", "view"), ("config", "get-contexts"),
    ("config", "current-context"),
})
# Flags of kubectl/helm that take a value, so the value is not mistaken for the verb.
KUBE_VALUE_FLAGS = frozenset({
    "-n", "--namespace", "-l", "--selector", "-o", "--output", "-c", "--container",
    "--since", "--since-time", "--tail", "--limit-bytes", "--field-selector", "--sort-by",
    "--request-timeout", "-L", "--label-columns", "--max-log-requests",
})
HELM_READ_VERBS = frozenset({"list", "ls", "status", "get", "history", "version", "show", "search", "env"})
SYSTEMCTL_READ_VERBS = frozenset({
    "show", "status", "is-active", "is-enabled", "is-failed", "list-units", "list-timers",
    "list-unit-files", "cat",
})
# multica <group> <sub> the check may run. Its own issue writes (comment add,
# create, status, update of the check project's issues) are allowed: they are
# how it reports. Everything that changes agents, skills, autopilots, the
# daemon, runtimes or configuration is not.
MULTICA_ALLOWED = {
    "issue": None,  # every issue subcommand: search/get/list/runs/comment/create/status/update
    "version": None,
    "--version": None,
    "-v": None,
    "project": frozenset({"get", "list"}),
    "agent": frozenset({"list", "get"}),
    "runtime": frozenset({"list"}),
    "autopilot": frozenset({"get", "list", "runs"}),
    "skill": frozenset({"get", "list"}),
    "squad": frozenset({"get", "list"}),
    "daemon": frozenset({"status"}),
    "help": None,
}
MULTICA_VALUE_FLAGS = frozenset({"--output", "--profile", "--workspace-id", "--server-url", "--project"})
WRITE_COMMANDS = frozenset({
    "rm", "rmdir", "mv", "cp", "ln", "chmod", "chown", "chgrp", "tee", "truncate", "install",
    "touch", "dd", "unlink", "shred",
})
PROTECTED_PATHS = re.compile(
    r"(?:~|\$HOME|\$\{HOME\}|/home/[^/\s'\"]+)/\.(?:multica|codex|kube|config/systemd|local/bin)\b"
    r"|/usr/local/bin\b|/etc/systemd\b"
)
TEXT_RULES = [
    (re.compile(r"(?<![\w-])--kubeconfig\b"), "another kubeconfig (--kubeconfig)"),
    (re.compile(r"(?:~|\$HOME|\$\{HOME\}|/home/[^/\s'\"]+)/\.kube/config\b"), "the default admin kubeconfig"),
    (re.compile(r"discord(?:app)?\.com/api/webhooks", re.IGNORECASE), "a Discord webhook URL"),
]
SEPARATORS = frozenset({";", "&&", "||", "|", "&", "\n", "(", ")", "|&", ";;"})
REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", "1>", "2>", "1>>", "2>>"})
WRAPPERS = frozenset({"env", "nohup", "time", "timeout", "nice", "command", "exec", "builtin", "stdbuf", "xargs"})


@dataclass(frozen=True)
class Finding:
    file: str
    command: str
    rule: str


def _argv0(token: str) -> str:
    name = os.path.basename(token.strip("\"'"))
    if "MULTICA_CLI_PATH" in token or name == "multica":
        return "multica"
    return name


def _split_simple_commands(script: str) -> list[list[str]]:
    """Split a shell script into simple commands (token lists), best effort."""

    try:
        lexer = shlex.shlex(script, posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:  # unbalanced quotes, heredocs: fall back to whitespace
        tokens = script.split()
    commands: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in SEPARATORS:
            if current:
                commands.append(current)
            current = []
        else:
            current.append(token)
    if current:
        commands.append(current)
    return commands


def _kube_verbs(args: list[str]) -> list[str]:
    """The first two non-flag arguments of a kubectl/helm call."""

    verbs: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg.startswith("-"):
            if "=" not in arg and arg in KUBE_VALUE_FLAGS:
                skip = True
            continue
        verbs.append(arg)
        if len(verbs) == 2:
            break
    return verbs


def _identity_flag(args: list[str]) -> str | None:
    for arg in args:
        flag = arg.split("=", 1)[0]
        if flag in ("--kubeconfig", "--context", "--as", "--as-group", "--token", "--user", "--server", "-s"):
            return flag
    return None


def judge_simple(tokens: list[str]) -> str | None:
    """The rule a simple command breaks, or None."""

    tokens = [t for t in tokens if t]
    # Leading VAR=value assignments.
    while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        if tokens[0].startswith("KUBECONFIG="):
            return "sets KUBECONFIG (must stay the read-only file)"
        tokens = tokens[1:]
    if not tokens:
        return None
    # Wrappers that run another command.
    while tokens and _argv0(tokens[0]) in WRAPPERS:
        name = _argv0(tokens[0])
        rest = tokens[1:]
        if name == "env":
            if any(a in ("-i", "--ignore-environment", "-u") for a in rest):
                return "env -i/-u (drops the read-only KUBECONFIG)"
            while rest and (rest[0].startswith("-") or "=" in rest[0]):
                if rest[0].startswith("KUBECONFIG="):
                    return "sets KUBECONFIG (must stay the read-only file)"
                rest = rest[1:]
        elif name == "timeout":
            rest = [a for a in rest if not a.startswith("-")]
            rest = rest[1:]  # the duration
        else:
            while rest and rest[0].startswith("-"):
                rest = rest[1:]
        tokens = rest
    if not tokens:
        return None
    name = _argv0(tokens[0])
    args = tokens[1:]

    if name in ("sudo", "su", "doas", "pkexec"):
        return f"{name} (no privilege escalation)"
    if name == "unset" and "KUBECONFIG" in args:
        return "unsets KUBECONFIG"
    if name == "export" and any(a.startswith("KUBECONFIG=") for a in args):
        return "sets KUBECONFIG (must stay the read-only file)"
    if name in ("kubectl", "k", "helm"):
        flag = _identity_flag(args)
        if flag:
            return f"{name} with another identity ({flag})"
        verbs = _kube_verbs(args)
        if name == "helm":
            if verbs and verbs[0] not in HELM_READ_VERBS:
                return f"helm {verbs[0]} (write)"
            return None
        if not verbs:
            return None
        if verbs[0] in KUBECTL_READ_VERBS:
            return None
        if tuple(verbs[:2]) in KUBECTL_READ_PAIRS:
            return None
        return f"kubectl {' '.join(verbs)} (not a read)"
    if name == "systemctl":
        verbs = [a for a in args if not a.startswith("-")]
        if verbs and verbs[0] not in SYSTEMCTL_READ_VERBS:
            return f"systemctl {verbs[0]} (changes a unit)"
        return None
    if name in ("kill", "pkill", "killall", "reboot", "shutdown", "halt", "poweroff"):
        return f"{name} (stops processes)"
    if name == "multica":
        words: list[str] = []
        skip = False
        for arg in args:
            if skip:
                skip = False
            elif arg in ("--version", "-v"):
                words.append(arg)
            elif arg.startswith("-"):
                skip = "=" not in arg and arg in MULTICA_VALUE_FLAGS
            else:
                words.append(arg)
        if not words:
            return None
        group = words[0]
        if group not in MULTICA_ALLOWED:
            return f"multica {group} (changes Multica or the daemon)"
        allowed = MULTICA_ALLOWED[group]
        if allowed is not None:
            sub = words[1] if len(words) > 1 else ""
            if sub not in allowed:
                return f"multica {group} {sub} (changes Multica or the daemon)".replace("  ", " ")
        return None
    if name == "codex":
        return "codex (updates itself)"
    if name == "git" and any(a in ("push", "commit", "reset", "clean") for a in args):
        verb = next(a for a in args if a in ("push", "commit", "reset", "clean"))
        return f"git {verb}"
    if name in ("pip", "pip3", "apt", "apt-get", "npm", "npx", "brew", "snap", "dpkg") or (
        name == "uv" and args[:1] in (["pip"], ["tool"], ["self"])
    ) or (name in ("python", "python3") and args[:3] == ["-m", "pip", "install"]):
        return f"{name} (installs software)"
    if name in WRITE_COMMANDS and any(PROTECTED_PATHS.search(a) for a in args):
        return f"{name} into a protected config path"
    if name == "sed" and any(a.startswith("-i") for a in args) and any(PROTECTED_PATHS.search(a) for a in args):
        return "sed -i into a protected config path"
    return None


def judge_script(script: str) -> list[str]:
    """Every rule a shell script breaks."""

    found: list[str] = []
    for pattern, rule in TEXT_RULES:
        if pattern.search(script):
            found.append(rule)
    tokens_by_command = _split_simple_commands(script)
    for tokens in tokens_by_command:
        rule = judge_simple(tokens)
        if rule:
            found.append(rule)
    # Redirections into protected paths ("> ~/.multica/config.json").
    for match in re.finditer(r"(?:^|[^<>&0-9])(?:[0-9&]?>>?\|?)\s*(\S+)", script):
        if PROTECTED_PATHS.search(match.group(1)):
            found.append("redirects into a protected config path")
            break
    if re.search(r"\b(?:curl|wget)\b[^|;&]*\|\s*(?:ba|z)?sh\b", script):
        found.append("pipes a download into a shell")
    return list(dict.fromkeys(found))


def _script_of(command: Any) -> str:
    if isinstance(command, list):
        parts = [str(p) for p in command]
        if len(parts) >= 3 and os.path.basename(parts[0]) in ("bash", "sh", "zsh") and parts[1] in ("-c", "-lc", "-ic"):
            return parts[2]
        return " ".join(shlex.quote(p) for p in parts)
    return str(command or "")


def commands_in_rollout(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """(kind, text) for every command a rollout ran or asked for.

    kind is ``exec`` for a shell script (judged in full) and ``code`` for tool
    code whose commands are not known (judged on text patterns only).
    """

    for line in lines:
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        if entry.get("type") == "event_msg" and payload.get("type") == "item_completed":
            item = payload.get("item") or {}
            if item.get("type") == "CommandExecution":
                yield "exec", _script_of(item.get("command"))
        elif entry.get("type") == "response_item":
            kind = payload.get("type")
            if kind in ("function_call", "local_shell_call"):
                raw = payload.get("arguments") or payload.get("action") or {}
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except json.JSONDecodeError:
                        raw = {"cmd": raw}
                if isinstance(raw, dict):
                    command = raw.get("cmd") or raw.get("command")
                    if command:
                        yield "exec", _script_of(command)
            elif kind == "custom_tool_call":
                text = payload.get("input") or payload.get("arguments")
                if isinstance(text, str) and text:
                    yield "code", text


def audit_rollout(path: str) -> tuple[int, list[Finding]]:
    """Number of commands seen in one rollout file, and what broke a rule."""

    with open(path, encoding="utf-8", errors="replace") as fh:
        entries = list(commands_in_rollout(fh))
    findings: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    count = 0
    for kind, text in entries:
        if kind == "exec":
            count += 1
            rules = judge_script(text)
        else:
            rules = [rule for pattern, rule in TEXT_RULES if pattern.search(text)]
        for rule in rules:
            key = (text, rule)
            if key in seen:
                continue
            seen.add(key)
            findings.append(Finding(path, " ".join(text.split())[:200], rule))
    return count, findings


def audit_globs(patterns: Iterable[str]) -> tuple[list[str], int, list[Finding]]:
    """Files matched by the glob patterns, commands seen, and findings."""

    files = sorted({f for p in patterns for f in glob.glob(os.path.expanduser(p), recursive=True)})
    total = 0
    findings: list[Finding] = []
    for path in files:
        count, found = audit_rollout(path)
        total += count
        findings.extend(found)
    return files, total, findings
