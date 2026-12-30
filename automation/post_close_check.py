#!/usr/bin/env python3
"""Read-only post-close check of one KRX trading day, run from an operator shell.

The 16:00 digest (``daily_ops_digest.py``) grades the watcher's own ``/state``
from inside the cluster. A person checking a day afterwards also needs the
things the digest does not read: whether every CronJob ran, what the watcher
logged (HTTP 429s and whether each was retried, warnings, minutes without a
tick), the ledger's intents for that day, the broker's view of holdings, MCP
calls that came back empty, and the agent host's daemon and codex state.
Gathering those by hand meant re-deriving a dozen commands every time, so this
script does it in one pass and prints a graded summary.

It only reads. It calls ``kubectl get``, ``kubectl get --raw`` (watcher
``/state`` and ``/ledger``, MCP ``/api/dashboard``, and, only when the current
log file does not reach back to the start of the day, the kubelet's rotated
container log files through ``nodes/proxy``) and ``kubectl logs``, and,
when ``--agent-host`` is given, runs a fixed read-only probe over ssh (or
directly, with ``--agent-host local``, when the check itself runs on the agent
host). It never
places, cancels or changes orders, workloads, config or secrets, and it never
sends anything anywhere: the operator writes the message and sends it.

The dashboard reads the account through the same app key the watcher uses and
some of those reads are limited to one a second, so the script will not fetch
it while the session is open unless ``--allow-session-reads`` is passed.

A read-only account (``view`` in the namespaces, ``get`` on the two
services' proxy, ``get/list`` nodes) is enough on most days. It has no
``nodes/proxy``: the kubelet authorizes a WebSocket upgrade (a GET) to
``/exec`` with that same permission, so it is not a read-only grant. On a day
the kubelet rotated a log after midnight, such an account counts only the
current file and the check says from what time.

Logs and the watcher's ``/state`` live only as long as the pod. When every
pod started after the checked session (a deploy, a restart), the check says
what it could not count (🟡) instead of grading the missing day as a fault.

The API server's TLS certificate is read with a bare TLS handshake to the
server in the kubeconfig (no credential is sent, no API call is made), so the
check warns 30 days and alarms 7 days before it expires. When it expired on
2026-12-27 every CronJob stopped, the in-cluster health check with them, and
nothing said so; this check runs outside the cluster.

Kubelet log timestamps carry the node's offset; they are converted to KST.
The watcher's own log text is UTC, ``/state`` and the ledger are KST.

Usage::

    python automation/post_close_check.py                 # last trading day
    python automation/post_close_check.py --date 2026-11-20 \\
        --agent-host "$OPS_AGENT_HOST" --json /tmp/check.json

Site-specific values come from arguments or the environment, never from this
file: ``OPS_AGENT_HOST`` (ssh target of the agent runtime host),
``MULTICA_PROJECT``, ``OPS_INGRESS_NAMESPACE`` / ``OPS_INGRESS_DEPLOYMENT``
(the ingress whose access log shows MCP responses).
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shlex
import socket
import ssl
import subprocess
import sys
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.services.krx_calendar import (  # noqa: E402
    is_krx_trading_day,
    krx_regular_session_status,
)

KST = timezone(timedelta(hours=9))

OK, WARN, ALERT, INFO = "🟢", "🟡", "🔴", "ℹ️"
_GRADE_ORDER = {OK: 0, INFO: 0, WARN: 1, ALERT: 2}

TERMINAL_LEDGER_STATES = frozenset({"FILLED", "CANCELLED", "REJECTED", "RELEASED"})

# How soon a 429'd read must be answered by the same endpoint to count as
# retried. The client waits 1.2 s (paced account reads) or 0.75 s (market
# reads) before asking again.
RETRY_WINDOW_SECONDS = 3.0
# How many times in a row one read can be refused before the client gives up.
# Market reads ask up to three times (waiting 0.75 s, then 1.5 s), so a retry
# can itself be refused and the third ask still get through.
MAX_ATTEMPTS = 3

# Warnings the watcher prints on healthy days. Each is still counted; it is
# graded as information rather than a finding.
#: The open tick reads indices before Kiwoom has the day's breadth, so the
#: first tick or two of a session report an incomplete regime.
OPEN_TICK_WARNINGS = (
    re.compile(r"planner degraded.*지수·등락 종목 수 불완전"),
    re.compile(r"cycle data path degraded \(1 consecutive\)"),
)
OPEN_TICK_GRACE = timedelta(minutes=2)
#: The broker closes the realtime socket each morning and whenever another
#: process on the same app key is issued a token; the stream reconnects. Only
#: a day with more drops than this is worth a look.
REALTIME_DROP = re.compile(r"realtime stream error")
REALTIME_DROPS_WARN = 10

_KUBELET_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})\s(.*)$")
_CRI_LINE = re.compile(r"^(\S+) (stdout|stderr) ([FP]) ?(.*)$")
_ROTATED_LOG = re.compile(r'href="(\d+\.log\.(\d{8}-\d{6})(?:\.gz)?)"')
_HTTP_LINE = re.compile(r'HTTP Request: (?:GET|POST) \S+/(?P<endpoint>[^/\s"]+) "HTTP/1\.1 (?P<status>\d{3})')
_LEVEL = re.compile(r"\s(WARNING|ERROR|CRITICAL)\s")
_INGRESS_EMPTY_MCP = re.compile(r'"POST /mcp HTTP/1\.1" 200 0 .*?(\d+)ms\s*$')
#: A container's first log line follows its start within this; a current log
#: file that begins later than that was started by a rotation.
FIRST_LINE_AFTER_START = timedelta(minutes=5)
#: Enough of the head of a log to hold its first line.
LOG_HEAD_BYTES = 65536


@dataclass
class Finding:
    grade: str
    section: str
    text: str


@dataclass
class Report:
    day: date
    findings: list[Finding] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)

    def add(self, grade: str, section: str, text: str) -> None:
        self.findings.append(Finding(grade, section, text))

    @property
    def verdict(self) -> str:
        worst = max((_GRADE_ORDER[f.grade] for f in self.findings), default=0)
        return {0: "정상", 1: "주의", 2: "이상"}[worst]


# --------------------------------------------------------------------------
# pure helpers (unit-tested)
# --------------------------------------------------------------------------


def default_check_day(now: datetime) -> date:
    """The most recent trading day whose session has closed by ``now``."""

    now = now.astimezone(KST)
    day = now.date()
    for _ in range(15):
        if is_krx_trading_day(day):
            closes = session_hours(day)[1]
            if day < now.date() or now >= closes + timedelta(minutes=5):
                return day
        day -= timedelta(days=1)
    raise RuntimeError("no trading day within the last two weeks")


def session_hours(day: date) -> tuple[datetime, datetime]:
    """Regular-session open and close of ``day`` in KST (special sessions included)."""

    status = krx_regular_session_status(datetime.combine(day, time(12, 0), KST))
    opens = status.opens_at or time(9, 0)
    closes = status.closes_at or time(15, 30)
    return datetime.combine(day, opens, KST), datetime.combine(day, closes, KST)


def to_kst(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST)


def cron_field_matches(spec: str, value: int) -> bool:
    """Match one cron field (``*``, ``a``, ``a-b``, ``*/n``, ``a-b/n``, lists)."""

    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = int(step_text)
        if part == "*":
            low, high = 0, 10_000
        elif "-" in part:
            low_text, high_text = part.split("-", 1)
            low, high = int(low_text), int(high_text)
        else:
            low = high = int(part)
        if low <= value <= high and (value - low) % step == 0:
            return True
    return False


def cron_due_on(schedule: str, day: date) -> bool:
    """Whether a 5-field cron schedule fires at least once on ``day``."""

    fields = schedule.split()
    if len(fields) != 5:
        return True  # unknown form: assume due, so a miss is not hidden
    _minute, _hour, dom, month, dow = fields
    cron_dow = (day.weekday() + 1) % 7  # cron: 0=Sunday
    dow_ok = cron_field_matches(dow, cron_dow) or (cron_dow == 0 and cron_field_matches(dow, 7))
    dom_ok = cron_field_matches(dom, day.day)
    if not cron_field_matches(month, day.month):
        return False
    if dom != "*" and dow != "*":
        return dom_ok or dow_ok  # cron ORs the two day fields when both are set
    return dom_ok and dow_ok


def cron_first_time_on(schedule: str, day: date, tz: tzinfo = KST) -> datetime | None:
    """The first time a 5-field schedule fires on ``day`` in ``tz``, or None."""

    fields = schedule.split()
    if len(fields) != 5 or not cron_due_on(schedule, day):
        return None
    minute, hour = fields[0], fields[1]
    for h in range(24):
        if not cron_field_matches(hour, h):
            continue
        for m in range(60):
            if cron_field_matches(minute, m):
                return datetime.combine(day, time(h, m), tz)
    return None


def cronjob_zone(spec: dict[str, Any]) -> tzinfo:
    """The zone a CronJob's schedule is read in: ``spec.timeZone``, else UTC.

    Without ``timeZone`` the controller uses its own local time, which is UTC
    on this cluster (kubeadm static pods). An unknown name falls back to UTC
    too rather than failing the whole section.
    """

    name = spec.get("timeZone")
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc


def grade_cronjob(item: dict[str, Any], day: date, jobs: list[dict[str, Any]],
                  now: datetime | None = None) -> tuple[str, str]:
    """Grade one CronJob for ``day`` from its status and any Jobs still kept.

    When the check runs on ``day`` itself, a CronJob whose first slot of the
    day is still ahead (the post-close check's own forwarder at 16:35 while
    the check starts at 16:30) has not been missed: it is reported as pending.
    The slot is read in the CronJob's own zone (``cronjob_zone``). Once the
    slot has passed with no run, it is graded as before.
    """

    name = item["metadata"]["name"]
    spec = item.get("spec", {})
    schedule = spec.get("schedule", "")
    status = item.get("status", {})
    last_scheduled = to_kst(status.get("lastScheduleTime"))
    last_success = to_kst(status.get("lastSuccessfulTime"))
    if spec.get("suspend"):
        return WARN, f"{name}: suspended"
    if not cron_due_on(schedule, day):
        return INFO, f"{name}: not due on {day} ({schedule})"
    if now is not None and now.astimezone(KST).date() == day:
        first = cron_first_time_on(schedule, day, cronjob_zone(spec))
        if first is not None and now < first:
            return INFO, (f"{name}: pending — first run on {day} at {first.astimezone(KST):%H:%M} KST "
                          f"({schedule} {spec.get('timeZone') or 'UTC'}), not run yet")

    mine = [j for j in jobs if _job_owner(j) == name and (to_kst(j.get("status", {}).get("startTime")) or datetime.min.replace(tzinfo=KST)).date() == day]
    if mine:
        failed = [j["metadata"]["name"] for j in mine if j.get("status", {}).get("failed")]
        done = [j for j in mine if j.get("status", {}).get("succeeded")]
        if failed:
            return ALERT, f"{name}: {len(failed)} failed job(s) on {day}: {', '.join(failed)}"
        return OK, f"{name}: {len(done)}/{len(mine)} job(s) succeeded on {day}"

    when = lambda t: t.strftime("%m-%d %H:%M") if t else "never"  # noqa: E731
    if last_scheduled is None or last_scheduled.date() < day:
        return ALERT, f"{name}: no run on {day} (last scheduled {when(last_scheduled)})"
    if last_scheduled.date() > day:
        return INFO, (
            f"{name}: jobs from {day} already expired (TTL); latest run "
            f"{when(last_scheduled)}, last success {when(last_success)}"
        )
    if last_success is None or last_success < last_scheduled:
        return ALERT, f"{name}: last run {when(last_scheduled)} has no success (last success {when(last_success)})"
    return OK, f"{name}: last run {when(last_scheduled)} succeeded {when(last_success)}"


def _job_owner(job: dict[str, Any]) -> str | None:
    for ref in job.get("metadata", {}).get("ownerReferences", []) or []:
        if ref.get("kind") == "CronJob":
            return ref.get("name")
    return None


@dataclass
class LogLine:
    at: datetime
    text: str


def parse_kubelet_lines(lines: Iterable[str], day: date) -> list[LogLine]:
    """Keep the ``kubectl logs --timestamps`` lines whose KST date is ``day``."""

    kept: list[LogLine] = []
    for raw in lines:
        line = _kubelet_line(raw)
        if line and line.at.date() == day:
            kept.append(line)
    return kept


def _kubelet_line(raw: str) -> LogLine | None:
    match = _KUBELET_LINE.match(raw.rstrip("\n"))
    if not match:
        return None
    stamp, fraction, offset, text = match.groups()
    micro = (fraction or ".0")[1:7].ljust(6, "0")
    tz = timezone.utc if offset == "Z" else _offset(offset)
    return LogLine(datetime.fromisoformat(stamp).replace(microsecond=int(micro), tzinfo=tz).astimezone(KST), text)


def _offset(text: str) -> timezone:
    sign = 1 if text[0] == "+" else -1
    hours, minutes = int(text[1:3]), int(text[4:6])
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def parse_cri_lines(lines: Iterable[str]) -> list[str]:
    """Turn the lines of a kubelet log file into ``kubectl logs --timestamps`` lines.

    On disk each line is ``<time> <stream> <tag> <text>``. A tag ``P`` marks a
    piece of a long line that the next pieces of the same stream continue, up
    to the one tagged ``F``; the joined line keeps the first piece's time.
    """

    out: list[str] = []
    pending: dict[str, tuple[str, list[str]]] = {}
    for raw in lines:
        match = _CRI_LINE.match(raw.rstrip("\n"))
        if not match:
            continue
        stamp, stream, tag, text = match.groups()
        first, pieces = pending.pop(stream, (stamp, []))
        pieces.append(text)
        if tag == "P":
            pending[stream] = (first, pieces)
        else:
            out.append(f"{first} {''.join(pieces)}")
    out.extend(f"{first} {''.join(pieces)}" for first, pieces in pending.values())
    return out


def rotated_log_files(listing: str, since: datetime) -> list[str]:
    """Rotated files in a kubelet container log directory that may hold lines from ``since`` on.

    When ``N.log`` reaches ``containerLogMaxSize`` the kubelet renames it to
    ``N.log.<YYYYmmdd-HHMMSS>`` (its local time) and later gzips it, and
    ``kubectl logs`` stops returning those lines. A file holds nothing newer
    than its stamp, so one stamped more than a day before ``since`` (room for
    the node's time zone) is left unread. Newest first.
    """

    floor = since.astimezone(KST).replace(tzinfo=None) - timedelta(days=1)
    found = {}
    for name, stamp in _ROTATED_LOG.findall(listing):
        if datetime.strptime(stamp, "%Y%m%d-%H%M%S") >= floor:
            found[name] = stamp
    return sorted(found, key=lambda name: found[name], reverse=True)


def current_log_covers(first_line: str | None, since: datetime, started: datetime | None) -> bool:
    """Whether a container's current log file holds every line from ``since`` on.

    ``first_line`` is the first ``kubectl logs --timestamps`` line of the
    current file and ``started`` the container's start. A file that begins at
    or before ``since`` cannot have lines from ``since`` on in an older file.
    One that begins within ``FIRST_LINE_AFTER_START`` of the container's
    start has never been rotated, so this container has no older file. Any
    other file was opened by a rotation after ``since``: the lines before it
    are in rotated files. An empty or unreadable head proves nothing.
    """

    line = _kubelet_line(first_line) if first_line else None
    if line is None:
        return False
    if line.at <= since:
        return True
    return started is not None and timedelta(0) <= line.at - started <= FIRST_LINE_AFTER_START


def container_started(pod: dict[str, Any], container: str) -> datetime | None:
    """When the running ``container`` of ``pod`` started, in KST."""

    for status in pod.get("status", {}).get("containerStatuses", []) or []:
        if status.get("name") == container:
            return to_kst(((status.get("state") or {}).get("running") or {}).get("startedAt"))
    return None


def log_container(pod: dict[str, Any]) -> str:
    """The container ``kubectl logs`` reads by default."""

    return (pod["metadata"].get("annotations") or {}).get("kubectl.kubernetes.io/default-container") \
        or pod["spec"]["containers"][0]["name"]


def started_after_session(pods: list[dict[str, Any]], closes: datetime) -> datetime | None:
    """When the logging containers started, if every one started at or after ``closes``.

    ``kubectl logs`` reads only the running container's files, and a new pod
    (a deploy) or a restarted container starts them empty. When all of them
    started after the session, the session's lines are gone: the day cannot be
    counted, which says nothing about how it went. ``None`` when any pod
    started before the close or its start is unknown.
    """

    starts = [container_started(pod, log_container(pod)) for pod in pods]
    if not starts or any(start is None or start < closes for start in starts):
        return None
    return min(starts)


def read_rotated_logs(names: list[str], read: Callable[[str], bytes], since: datetime) -> tuple[list[str], list[str]]:
    """Read rotated files newest first until one starts before ``since``.

    Returns the lines oldest first, in ``kubectl logs --timestamps`` form, and
    the names of the files read.
    """

    chunks: list[list[str]] = []
    done: list[str] = []
    for name in names:
        data = read(name)
        if name.endswith(".gz"):
            data = gzip.decompress(data)
        lines = parse_cri_lines(data.decode("utf-8", errors="replace").splitlines())
        chunks.append(lines)
        done.append(name)
        first = next((line for line in map(_kubelet_line, lines) if line), None)
        if first and first.at < since:
            break
    return [line for chunk in reversed(chunks) for line in chunk], done


def _pair_rate_limited(http: list[tuple[datetime, str, int]]) -> tuple[int, list[str]]:
    """Count the 429s that a retry got past, and list the ones none did.

    A refused read is asked again a moment later, and that retry can be refused
    too. So the 429s of one endpoint are followed as a run: each next answer of
    that endpoint has to come within the window of the one before. A run that
    ends in a 200 was retried, every 429 in it; a run that ends any other way,
    or reaches ``MAX_ATTEMPTS`` refusals, means the client gave up.
    """

    retried = 0
    unrecovered: list[str] = []
    runs: dict[str, list[datetime]] = {}

    def give_up(endpoint: str) -> None:
        unrecovered.extend(f"{at:%H:%M:%S} {endpoint}" for at in runs.pop(endpoint))

    for at, endpoint, status in http:
        run = runs.get(endpoint)
        if run and (at - run[-1]).total_seconds() > RETRY_WINDOW_SECONDS:
            give_up(endpoint)
            run = None
        if status == 429:
            runs.setdefault(endpoint, []).append(at)
            if len(runs[endpoint]) >= MAX_ATTEMPTS:
                give_up(endpoint)
        elif run:
            if status == 200:
                retried += len(runs.pop(endpoint))
            else:
                give_up(endpoint)
    for endpoint in list(runs):
        give_up(endpoint)
    unrecovered.sort()
    return retried, unrecovered


# One line per failed tick: "watcher tick failed: <what> — <cause>". A tick's
# traceback repeats the message, so counting matching lines would count one
# failure twice; this line is the one count per tick. ``/state``'s
# ``failures.<category>.count`` is no daily count either: it adds up every kind
# of failure in that category since the watcher started (on 2026-12-30 it
# read 2 for one ReadTimeout and the 09:00 degraded market_regime tick).
TICK_FAILED = re.compile(r"watcher tick failed: (?P<what>.*?)(?: — (?P<cause>[A-Za-z][\w.]*))?\s*$")


def summarize_watcher_log(lines: list[LogLine], opens: datetime, closes: datetime) -> dict[str, Any]:
    """HTTP status counts, 429 retries, warnings and session coverage."""

    http: list[tuple[datetime, str, int]] = []
    warnings: Counter[str] = Counter()
    expected: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    realtime_drops = 0
    tick_failures: list[str] = []
    for line in lines:
        failed = TICK_FAILED.search(line.text)
        if failed:
            tick_failures.append(f"{line.at:%H:%M:%S} {failed['cause'] or failed['what']}")
        match = _HTTP_LINE.search(line.text)
        if match:
            http.append((line.at, match["endpoint"], int(match["status"])))
            continue
        level = _LEVEL.search(line.text)
        if "Traceback" in line.text:
            errors["Traceback"] += 1
            continue
        if not level:
            continue
        message = line.text[level.end():].strip()
        key = re.sub(r"\d+(\.\d+)?", "N", message)[:160]
        if level.group(1) != "WARNING":
            errors[key] += 1
        elif REALTIME_DROP.search(message):
            realtime_drops += 1
            expected[key] += 1
        elif opens <= line.at <= opens + OPEN_TICK_GRACE and any(p.search(message) for p in OPEN_TICK_WARNINGS):
            expected[key] += 1
        else:
            warnings[key] += 1

    statuses = Counter(f"{endpoint} {status}" for _, endpoint, status in http)
    retried, unrecovered = _pair_rate_limited(http)
    other_errors = [f"{at:%H:%M:%S} {e} {s}" for at, e, s in http if s not in (200, 429)]

    session_minutes = int((closes - opens).total_seconds() // 60)
    covered = {at.replace(second=0, microsecond=0) for at, _, _ in http if opens <= at < closes}
    return {
        "http_status_counts": dict(sorted(statuses.items())),
        "rate_limited": sum(1 for *_, s in http if s == 429),
        "rate_limited_retried": retried,
        "rate_limited_unrecovered": unrecovered,
        "http_errors": other_errors,
        "warnings": dict(warnings.most_common()),
        "expected_warnings": dict(expected.most_common()),
        "realtime_drops": realtime_drops,
        "tick_failures": tick_failures,
        "errors": dict(errors.most_common()),
        "session_minutes": session_minutes,
        "session_minutes_with_reads": len(covered),
    }


def empty_mcp_responses(lines: list[LogLine]) -> list[str]:
    """Ingress access-log lines where ``POST /mcp`` answered 200 with no body.

    The agent's curl then fails with ``(18) transfer closed with outstanding
    read data remaining``; a response that took the client's whole timeout is
    the client giving up instead.
    """

    hits = []
    for line in lines:
        match = _INGRESS_EMPTY_MCP.search(line.text)
        if match:
            hits.append(f"{line.at:%H:%M:%S} ({match.group(1)}ms)")
    return hits


def ledger_day_intents(ledger: dict[str, Any], day: date) -> list[dict[str, Any]]:
    return [row for row in ledger.get("recent") or [] if row.get("trading_day") == day.isoformat()]


#: Days before the API server certificate expires at which the check warns
#: and alarms. kubeadm issues the control-plane certificates for one year and
#: renews them only on a control-plane upgrade or by hand.
CERT_WARN_DAYS = 30
CERT_ALERT_DAYS = 7


def _der_element(data: bytes, at: int) -> tuple[int, int, int]:
    """Tag, start and end of the contents of the DER element at ``at``."""

    if at + 2 > len(data):
        raise ValueError("truncated DER")
    tag, length = data[at], data[at + 1]
    at += 2
    if length & 0x80:
        count = length & 0x7F
        if not 1 <= count <= 4 or at + count > len(data):
            raise ValueError("bad DER length")
        length = int.from_bytes(data[at:at + count], "big")
        at += count
    if at + length > len(data):
        raise ValueError("truncated DER")
    return tag, at, at + length


def _asn1_time(tag: int, raw: bytes) -> datetime:
    text = raw.decode("ascii")
    if tag == 0x17:  # UTCTime YYMMDDHHMMSSZ; RFC 5280: YY >= 50 is 19YY
        year = int(text[:2])
        text = f"{year + (1900 if year >= 50 else 2000)}{text[2:]}"
    elif tag != 0x18:  # GeneralizedTime YYYYMMDDHHMMSSZ
        raise ValueError(f"not an ASN.1 time (tag {tag:#x})")
    return datetime.strptime(text, "%Y%m%d%H%M%SZ").replace(tzinfo=timezone.utc)


def certificate_not_after(der: bytes) -> datetime:
    """``notAfter`` of a DER X.509 certificate (RFC 5280 §4.1), in UTC.

    The standard library parses a certificate only once it has been verified
    against a CA. The expiry has to be readable when verification would fail
    (the certificate has expired, or the operator's trust store lacks the
    cluster CA), so the few fields in front of it are walked here.
    """

    def expect(want: int, got: int, what: str) -> None:
        if got != want:
            raise ValueError(f"{what}: tag {got:#x}, expected {want:#x}")

    tag, at, _ = _der_element(der, 0)
    expect(0x30, tag, "Certificate")
    tag, at, _ = _der_element(der, at)
    expect(0x30, tag, "TBSCertificate")
    tag, start, end = _der_element(der, at)
    if tag == 0xA0:  # [0] version, absent in v1 certificates
        at = end
        tag, start, end = _der_element(der, at)
    expect(0x02, tag, "serialNumber")
    at = end
    for what in ("signature", "issuer"):
        tag, _, at = _der_element(der, at)
        expect(0x30, tag, what)
    tag, start, _ = _der_element(der, at)
    expect(0x30, tag, "validity")
    _, _, after_not_before = _der_element(der, start)
    tag, start, end = _der_element(der, after_not_before)
    return _asn1_time(tag, der[start:end])


def grade_cert_expiry(not_after: datetime, now: datetime) -> tuple[str, str]:
    left = not_after - now
    when = f"{not_after.astimezone(KST):%Y-%m-%d %H:%M} KST"
    days = left.days  # whole days left, floored
    if left <= timedelta(0):
        return ALERT, (f"API server certificate expired at {when}: CronJobs and API clients fail "
                       "until the control-plane certificates are renewed")
    if left <= timedelta(days=CERT_ALERT_DAYS):
        return ALERT, f"API server certificate expires {when} ({days} days left): renew the control-plane certificates now"
    if left <= timedelta(days=CERT_WARN_DAYS):
        return WARN, f"API server certificate expires {when} ({days} days left): schedule the control-plane renewal"
    return OK, f"API server certificate valid until {when} ({days} days)"


def api_server_endpoint(server: str) -> tuple[str, int]:
    """Host and port of the kubeconfig's ``https://`` API server URL."""

    parsed = urllib.parse.urlsplit(server.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("the kubeconfig's cluster server is not an https:// URL")
    return parsed.hostname, parsed.port or 443


# --------------------------------------------------------------------------
# collection (shells out; not unit-tested)
# --------------------------------------------------------------------------


class Kube:
    def __init__(self, kubectl: str, namespace: str):
        self.kubectl = kubectl
        self.namespace = namespace

    def _run(self, args: list[str], timeout: int = 120) -> str:
        done = subprocess.run([self.kubectl, *args], capture_output=True, text=True, timeout=timeout)
        if done.returncode != 0:
            raise RuntimeError(done.stderr.strip() or f"kubectl {' '.join(args)} failed")
        return done.stdout

    def json(self, *args: str) -> dict[str, Any]:
        return json.loads(self._run([*args, "-o", "json"]))

    def api_server(self) -> tuple[str, str | None]:
        """The current context's API server URL and its ``tls-server-name``.

        Read from the local kubeconfig; ``config view`` without ``--raw``
        prints no credential, and nothing is sent to the cluster.
        """

        out = self._run([
            "config", "view", "--minify", "-o",
            "jsonpath={.clusters[0].cluster.server}{'\\n'}{.clusters[0].cluster.tls-server-name}",
        ], timeout=30)
        server, _, name = out.partition("\n")
        return server.strip(), name.strip() or None

    def raw(self, service_port: str, path: str) -> dict[str, Any]:
        url = f"/api/v1/namespaces/{self.namespace}/services/{service_port}/proxy{path}"
        return json.loads(self._run(["get", "--raw", url]))

    def raw_bytes(self, path: str) -> bytes:
        done = subprocess.run([self.kubectl, "get", "--raw", path], capture_output=True, timeout=300)
        if done.returncode != 0:
            raise RuntimeError(done.stderr.decode(errors="replace").strip() or f"kubectl get --raw {path} failed")
        return done.stdout

    def pods(self, namespace: str, deployment: str) -> list[dict[str, Any]]:
        selector = self.json("-n", namespace, "get", "deployment", deployment)["spec"]["selector"]["matchLabels"]
        labels = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
        return self.json("-n", namespace, "get", "pods", "-l", labels).get("items", [])

    def pod_logs(self, pod: dict[str, Any], since: datetime) -> tuple[list[str], list[tuple[str, str]]]:
        """``kubectl logs --timestamps`` lines of a pod from ``since`` on, and graded notes.

        ``kubectl logs`` only returns the container's current log file, so
        once the kubelet rotates it (``containerLogMaxSize``, 10 MiB by
        default) the morning of a busy day is gone from it. When the head of
        the current file shows that happened after ``since``, the rotated
        files are read through the node's kubelet (``nodes/proxy``). An
        account without ``nodes/proxy`` then gets a warning that says from
        what time the count starts; on other days it never needs it.
        """

        meta = pod["metadata"]
        container = log_container(pod)
        notes: list[tuple[str, str]] = []
        rotated: list[str] = []
        try:
            head = self._run(
                ["-n", meta["namespace"], "logs", meta["name"], "-c", container, "--timestamps",
                 f"--limit-bytes={LOG_HEAD_BYTES}"],
            )
            first_line = next(iter(head.splitlines()), None)
        except Exception:
            first_line = None
        if not current_log_covers(first_line, since, container_started(pod, container)):
            first = _kubelet_line(first_line) if first_line else None
            begins = f" (current file begins {first.at:%m-%d %H:%M:%S})" if first else ""
            base = (f"/api/v1/nodes/{pod['spec'].get('nodeName')}/proxy/logs/pods/"
                    f"{meta['namespace']}_{meta['name']}_{meta['uid']}/{container}/")
            try:
                names = rotated_log_files(self.raw_bytes(base).decode(errors="replace"), since)
                rotated, read = read_rotated_logs(names, lambda name: self.raw_bytes(base + name), since)
                if read:
                    notes.append((INFO, f"{meta['name']}: also read rotated log {', '.join(read)}"))
            except Exception as error:
                notes.append((WARN, f"{meta['name']}: rotated logs unreadable, counting only the current file"
                                    f"{begins}: {str(error)[:160]}"))
        current = self._run(
            [
                "-n", meta["namespace"], "logs", meta["name"], "-c", container, "--timestamps",
                f"--since-time={since.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
            ],
            timeout=300,
        )
        return rotated + current.splitlines(), notes


def day_log_lines(kube: Kube, report: Report, section: str, pods: list[dict[str, Any]]) -> list[LogLine]:
    """That day's log lines of these pods, rotated files included, in time order."""

    raw: list[str] = []
    for pod in pods:
        lines, notes = kube.pod_logs(pod, datetime.combine(report.day, time(0), KST))
        raw.extend(lines)
        for grade, note in notes:
            report.add(grade, section, note)
    return sorted(parse_kubelet_lines(raw, report.day), key=lambda line: line.at)


def fetch_server_certificate(host: str, port: int, server_name: str | None = None,
                             timeout: float = 10.0) -> bytes:
    """The DER certificate the server presents in a TLS handshake.

    Not verified on purpose: only its expiry is read, and an expired or
    unknown-CA certificate is exactly what must still be readable. Nothing
    is sent after the handshake.
    """

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with context.wrap_socket(sock, server_hostname=server_name or host) as tls:
            der = tls.getpeercert(binary_form=True)
    if not der:
        raise RuntimeError("the API server presented no certificate")
    return der


def check_api_server_cert(kube: Kube, report: Report, now: datetime,
                          fetch: Callable[..., bytes] = fetch_server_certificate) -> None:
    server, server_name = kube.api_server()
    host, port = api_server_endpoint(server)
    not_after = certificate_not_after(fetch(host, port, server_name))
    grade, text = grade_cert_expiry(not_after, now)
    report.add(grade, "control-plane", text)
    report.data["api_server_cert_not_after"] = not_after.isoformat()


def check_cronjobs(kube: Kube, report: Report) -> None:
    cronjobs = kube.json("-n", kube.namespace, "get", "cronjobs").get("items", [])
    jobs = kube.json("-n", kube.namespace, "get", "jobs").get("items", [])
    for item in sorted(cronjobs, key=lambda c: c["metadata"]["name"]):
        grade, text = grade_cronjob(item, report.day, jobs, now=datetime.now(KST))
        report.add(grade, "cronjobs", text)


def check_watcher(kube: Kube, report: Report, opens: datetime, closes: datetime) -> None:
    pods = kube.json("-n", kube.namespace, "get", "pods", "-l", "app=kiwoom-watcher").get("items", [])
    for pod in pods:
        restarts = sum(c.get("restartCount", 0) for c in pod.get("status", {}).get("containerStatuses", []))
        grade = WARN if restarts else OK
        report.add(grade, "watcher", f"pod {pod['metadata']['name']}: restarts {restarts}")

    state = kube.raw("kiwoom-watcher:8001", "/state")
    report.data["watcher_state"] = {k: state.get(k) for k in (
        "started_at", "mode", "execute_orders", "last_tick_at", "last_error", "api_failure_count",
        "failures", "daily_entry_breaker", "regime", "portfolio", "close_auction_entries",
        "in_flight", "agent_pause",
    )}
    started = to_kst(state.get("started_at"))
    if started and opens <= started < closes:
        report.add(WARN, "watcher", f"watcher restarted during the session at {started:%H:%M:%S}")
    last_tick = to_kst(state.get("last_tick_at"))
    if started and started >= closes:
        # /state lives in the process: one started after the session knows nothing of it.
        report.add(WARN, "watcher", (
            f"ticks of {report.day} not checked: the watcher started {started:%m-%d %H:%M:%S}, after that "
            f"session (pod replaced or restarted), so /state has none of them (last tick since then {last_tick})"
        ))
    elif last_tick is None or last_tick.date() < report.day:
        report.add(ALERT, "watcher", f"no tick on {report.day} (last tick {last_tick})")
    elif last_tick.date() == report.day and last_tick < closes - timedelta(minutes=2):
        report.add(ALERT, "watcher", f"last tick {last_tick:%H:%M:%S} is before the close {closes:%H:%M}")
    else:
        report.add(OK, "watcher", f"last tick {last_tick:%Y-%m-%d %H:%M:%S}, mode {state.get('mode')}, execute_orders {state.get('execute_orders')}")
    if state.get("last_error"):
        report.add(WARN, "watcher", f"last_error: {state['last_error']}")
    if state.get("in_flight"):
        report.add(WARN, "watcher", f"in_flight: {state['in_flight']}")
    if state.get("agent_pause"):
        report.add(WARN, "watcher", f"agent_pause: {state['agent_pause']}")
    breaker = state.get("daily_entry_breaker") or {}
    if breaker.get("trading_day") == report.day.isoformat():
        grade = WARN if breaker.get("tripped") else OK
        report.add(grade, "watcher", f"entry breaker tripped={breaker.get('tripped')} new_entries={breaker.get('new_entries')}")
    regime = state.get("regime") or {}
    if regime:
        report.add(INFO, "watcher", (
            f"regime at last tick: {regime.get('regime')} KOSPI {regime.get('kospi_change_pct')}% "
            f"KOSDAQ {regime.get('kosdaq_change_pct')}% extreme_risk_off={regime.get('extreme_risk_off')}"
        ))
    for category, failure in (state.get("failures") or {}).items():
        at = to_kst((failure or {}).get("last_at"))
        if at and at.date() == report.day:
            report.add(INFO, "watcher", f"failure '{category}' last at {at:%H:%M:%S}: {failure.get('last_detail')}")

    ledger = kube.raw("kiwoom-watcher:8001", "/ledger?limit=50")
    safety = (ledger.get("storage_safety") or {}).get("state")
    report.add(OK if safety == "local" else ALERT, "ledger", f"storage_safety {safety}")
    unresolved = ledger.get("unresolved_count")
    report.add(OK if unresolved == 0 else ALERT, "ledger", f"unresolved intents {unresolved}")
    intents = ledger_day_intents(ledger, report.day)
    report.data["ledger_intents"] = intents
    if not intents:
        report.add(INFO, "ledger", f"no order intents on {report.day}")
    for row in intents:
        grade = OK if row.get("state") in TERMINAL_LEDGER_STATES else WARN
        report.add(grade, "ledger", (
            f"{row.get('created_at', '')[11:19]} {row.get('side')} {row.get('stock_code')} x{row.get('quantity')} "
            f"→ {row.get('state')} filled {row.get('filled_quantity')} ({row.get('origin')})"
        ))

    lines = day_log_lines(kube, report, "watcher-log", pods)
    summary = summarize_watcher_log(lines, opens, closes)
    report.data["watcher_log"] = summary
    coverage = summary["session_minutes_with_reads"]
    covered = coverage >= summary["session_minutes"] * 0.95
    restarted = None if covered else started_after_session(pods, closes)
    if restarted:
        report.add(WARN, "watcher-log", (
            f"no log of {report.day}'s session: the watcher pod started {restarted:%m-%d %H:%M:%S}, after it "
            "(pod replaced or restarted, not a fault). Not counted for the session: minutes with Kiwoom reads, "
            "HTTP statuses and 429 retries, warnings and errors"
        ))
    else:
        report.add(
            OK if covered else ALERT, "watcher-log",
            f"session minutes with Kiwoom reads {coverage}/{summary['session_minutes']}"
            + ("" if covered or not lines else f" (that day's log starts {lines[0].at:%H:%M:%S})"),
        )
    report.add(INFO, "watcher-log", f"HTTP {summary['http_status_counts']}")
    if summary["rate_limited"]:
        grade = WARN if summary["rate_limited_unrecovered"] else INFO
        report.add(grade, "watcher-log", (
            f"429 {summary['rate_limited']} (retried to 200: {summary['rate_limited_retried']}, "
            f"unrecovered: {summary['rate_limited_unrecovered'] or 0})"
        ))
    for item in summary["http_errors"]:
        report.add(ALERT, "watcher-log", f"HTTP error {item}")
    for message, count in summary["errors"].items():
        report.add(ALERT, "watcher-log", f"x{count} {message}")
    for message, count in summary["warnings"].items():
        report.add(WARN, "watcher-log", f"x{count} {message}")
    for message, count in summary["expected_warnings"].items():
        report.add(INFO, "watcher-log", f"x{count} (expected) {message}")
    if summary["tick_failures"]:
        causes = Counter(item.split(" ", 1)[1] for item in summary["tick_failures"])
        report.add(INFO, "watcher-log", (
            f"failed ticks {len(summary['tick_failures'])} by cause {dict(causes)}: "
            f"{summary['tick_failures'][:10]}"
        ))
    if summary["realtime_drops"] > REALTIME_DROPS_WARN:
        report.add(WARN, "watcher-log", f"realtime stream dropped {summary['realtime_drops']} times")


def check_dashboard(kube: Kube, report: Report) -> None:
    ymd = f"{report.day:%Y%m%d}"
    dashboard = kube.raw("kiwoom-mcp:8000", f"/api/dashboard?start_date={ymd}&end_date={ymd}")
    overview = dashboard.get("overview") or {}
    report.data["dashboard_overview"] = overview
    report.add(INFO, "broker", (
        f"holdings {overview.get('holdings_count')}, open orders {overview.get('active_orders_count')}, "
        f"trade history rows {overview.get('trade_history_count')} (today-only sources such as "
        "executions and open orders describe the day the check runs)"
    ))
    if overview.get("active_orders_count"):
        report.add(WARN, "broker", f"open orders at the broker: {overview['active_orders_count']}")
    holdings = ((dashboard.get("tables") or {}).get("holdings") or {}).get("rows") or []
    report.data["holdings"] = [
        {"code": row.get("stock_code"), "name": row.get("stock_name"), "quantity": _int(row.get("quantity"))}
        for row in holdings
    ]
    if holdings:
        report.add(INFO, "broker", "holdings " + ", ".join(
            f"{row.get('stock_name')} {_int(row.get('quantity'))}" for row in holdings
        ))
    for source in dashboard.get("sources") or []:
        if source.get("status") not in ("ok", "empty"):
            report.add(WARN, "broker", f"source {source.get('api_id')} {source.get('status')}: {source.get('message')}")


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip() or 0)
    except ValueError:
        return None


def check_ingress(kube: Kube, report: Report, namespace: str, deployment: str) -> None:
    pods = kube.pods(namespace, deployment)
    lines = [line for line in day_log_lines(kube, report, "mcp", pods) if "kiwoom-mcp" in line.text]
    hits = empty_mcp_responses(lines)
    report.data["empty_mcp_responses"] = hits
    restarted = None if hits else started_after_session(pods, session_hours(report.day)[1])
    if restarted:
        report.add(WARN, "mcp", (
            f"no ingress log of {report.day}'s session: the ingress pod started {restarted:%m-%d %H:%M:%S}, "
            "after it (pod replaced or restarted). Not counted: POST /mcp answered 200 with an empty body"
        ))
    else:
        report.add(WARN if hits else OK, "mcp", f"POST /mcp answered 200 with an empty body: {len(hits)} {hits}")


# Runs on the agent host through ``ssh <host> python3 - <day> <project>``.
# Read-only: it lists files, reads the daemon log and asks multica for issues.
AGENT_HOST_PROBE = r'''
import json, os, re, shutil, subprocess, sys, time
day, project = sys.argv[1], sys.argv[2]
home = os.path.expanduser("~")
out = {}
standalone = os.path.join(home, ".codex", "packages", "standalone")
current = os.path.join(standalone, "current")
out["codex_current"] = os.path.basename(os.path.realpath(current)) if os.path.lexists(current) else None
releases = os.path.join(standalone, "releases")
out["codex_releases"] = sorted(os.listdir(releases)) if os.path.isdir(releases) else []
try:
    with open(os.path.join(home, ".codex", "version.json")) as fh:
        out["codex_update_check"] = json.load(fh)
except Exception as error:
    out["codex_update_check"] = {"error": str(error)}
detected = None
try:
    with open(os.path.join(home, ".multica", "daemon.log"), errors="replace") as fh:
        for line in fh:
            if "agent version detected" in line and "name=codex" in line:
                detected = line
except Exception as error:
    out["daemon_log_error"] = str(error)
if detected:
    path = re.search(r"path=(\S+)", detected)
    version = re.search(r'version="([^"]+)"', detected)
    out["daemon_codex_path"] = path.group(1) if path else None
    out["daemon_codex_version"] = version.group(1) if version else None
    out["daemon_codex_path_exists"] = bool(path) and os.path.exists(path.group(1))
ps = subprocess.run(["ps", "-eo", "pid,lstart,args"], capture_output=True, text=True).stdout
out["daemon_processes"] = [l.strip() for l in ps.splitlines() if "multica daemon start" in l and "grep" not in l]
multica = shutil.which("multica") or "/usr/local/bin/multica"


def ask_multica(args):
    # The Multica service now and then answers with a transient server error
    # (2026-12-02: the day's search failed once, then passed four times in a
    # row), so ask up to three times before giving up. Returns (json, error).
    error = ""
    for attempt in range(3):
        if attempt:
            time.sleep(3)
        done = subprocess.run([multica] + args, capture_output=True, text=True)
        try:
            return json.loads(done.stdout), None
        except Exception:
            error = (done.stderr or done.stdout).strip()[:300]
    return None, error or "no output"


issues = []
if project:
    found, error = ask_multica(["issue", "search", day, "--project", project, "--include-closed",
                                "--limit", "50", "--output", "json"])
    if error:
        out["issue_search_error"] = error
    for issue in (found or {}).get("issues", []):
        run_rows, runs_error = ask_multica(["issue", "runs", issue["identifier"], "--output", "json"])
        row = {
            "identifier": issue.get("identifier"), "title": issue.get("title"), "status": issue.get("status"),
            "runs": [{"status": r.get("status"), "error": r.get("error"), "started_at": r.get("started_at"),
                      "completed_at": r.get("completed_at")} for r in run_rows or []],
        }
        if runs_error:
            row["runs_error"] = runs_error
        issues.append(row)
out["issues"] = issues
print(json.dumps(out, ensure_ascii=False))
'''


LOCAL_AGENT_HOST = "local"


def agent_host_command(host: str, day: date, project: str) -> list[str]:
    """The argv that runs AGENT_HOST_PROBE (fed on stdin) on the agent host.

    ``local`` means this script already runs on the agent host (the post-close
    check agent itself), so the same probe runs here without ssh.
    """

    if host == LOCAL_AGENT_HOST:
        return [sys.executable, "-", day.isoformat(), project]
    # ssh joins its arguments into one remote command line, so quote them;
    # an empty project would otherwise vanish instead of arriving as "".
    remote = " ".join(["python3", "-", shlex.quote(day.isoformat()), shlex.quote(project)])
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, remote]


def check_agent_host(report: Report, host: str, project: str) -> None:
    done = subprocess.run(
        agent_host_command(host, report.day, project),
        input=AGENT_HOST_PROBE, capture_output=True, text=True, timeout=180,
    )
    if done.returncode != 0:
        report.add(WARN, "agents", f"agent host probe failed: {done.stderr.strip()[:200]}")
        return
    probe = json.loads(done.stdout)
    report.data["agent_host"] = probe
    grade_agent_host(report, probe, project=project)


def grade_agent_host(report: Report, probe: dict[str, Any], project: str | None = None) -> None:
    path_exists = probe.get("daemon_codex_path_exists")
    daemon_path = probe.get("daemon_codex_path") or ""
    current = probe.get("codex_current") or ""
    if path_exists is False:
        report.add(ALERT, "agents", f"daemon's codex binary is gone: {daemon_path}")
    elif "/releases/" in daemon_path and current and current not in daemon_path:
        report.add(WARN, "agents", (
            f"daemon runs {probe.get('daemon_codex_version')} but codex 'current' is {current}; "
            f"releases kept: {probe.get('codex_releases')} — the next auto-update may remove the daemon's binary"
        ))
    else:
        report.add(OK, "agents", f"daemon codex {probe.get('daemon_codex_version')} = current {current}")
    check = probe.get("codex_update_check") or {}
    if check.get("last_checked_at"):
        report.add(INFO, "agents", f"codex update check: latest {check.get('latest_version')} at {check.get('last_checked_at')}")
    if len(probe.get("daemon_processes") or []) != 1:
        report.add(WARN, "agents", f"multica daemon processes: {probe.get('daemon_processes')}")
    # Without the issue list the day's agent runs went unchecked, which must
    # not read as a clean pass.
    # An empty issue list must never read as a clean day: a trading day always
    # has at least the brief and the wrap.
    if project is not None and not project:
        report.add(WARN, "agents", (
            "no Multica trading project given (--multica-project / MULTICA_PROJECT / OPS_TRADE_PROJECT): "
            "the day's agent runs were not checked"
        ))
    elif probe.get("issue_search_error"):
        report.add(WARN, "agents", (
            f"multica issue search failed, the day's agent runs were not checked: {probe['issue_search_error'][:200]}"
        ))
    elif not probe.get("issues") and is_krx_trading_day(report.day):
        report.add(WARN, "agents", (
            f"multica issue search found no issue of {report.day} in the trading project: "
            "the brief and wrap were not checked (wrong project, or they never ran)"
        ))
    for issue in probe.get("issues") or []:
        label = f"{issue.get('identifier')} [{issue.get('status')}] {issue.get('title')}"
        if issue.get("runs_error"):
            report.add(WARN, "agents", f"{label}: multica issue runs failed: {issue['runs_error'][:200]}")
            continue
        runs = issue.get("runs") or []
        failed = [r for r in runs if r.get("status") not in ("completed",)]
        grade = ALERT if failed else OK
        report.add(grade, "agents", (
            f"{label}: runs {[r.get('status') for r in runs]}"
            + (f" errors {[r.get('error') for r in failed]}" if failed else "")
        ))


def check_rollout_audit(report: Report, patterns: list[str]) -> None:
    """Grade the check agent's own commands (see automation/rollout_audit.py).

    The agent host does not stop the check agent from writing, so a forbidden
    command is reported here after the fact: one alert per finding, never a
    pass when no rollout was found.
    """

    from automation import rollout_audit

    files, commands, findings = rollout_audit.audit_globs(patterns)
    report.data["self_audit"] = {
        "files": files, "commands": commands,
        "findings": [f.__dict__ for f in findings],
    }
    if not files:
        report.add(WARN, "self-audit", f"no rollout matched {patterns}: the check agent's commands were not audited")
        return
    for finding in findings[:10]:
        report.add(ALERT, "self-audit", f"{finding.rule}: {finding.command} ({os.path.basename(finding.file)})")
    if len(findings) > 10:
        report.add(ALERT, "self-audit", f"… {len(findings) - 10} more forbidden commands")
    if not findings:
        report.add(OK, "self-audit", f"{commands} commands in {len(files)} rollout file(s), none forbidden")


# --------------------------------------------------------------------------


def check_etf_shadow(report: Report, state_path: str) -> None:
    """Summarise the paper ETF books (opt-in). Information only: never changes the verdict."""

    from automation import etf_shadow_report as shadow

    state = shadow.load_state(shadow.Path(state_path))
    alarm = state["alarm"]
    books = state["books"]
    base = shadow.es.book_row(books["base"], state["as_of"])
    parts = [f"{state['as_of']} 종가 기준 위험도 {shadow.es.LEVELS[alarm['level']]}, 고점 대비 {alarm['dd'] * 100:.2f}%",
             f"현행 위험자산 {base['risk_weight'] * 100:.1f}%"]
    for mode, book in books.items():
        if mode != "base":
            row = shadow.es.book_row(book, state["as_of"])
            parts.append(f"{shadow.es.MODES[mode]} {row['risk_weight'] * 100:.1f}% "
                         f"({(row['risk_weight'] - base['risk_weight']) * 100:+.1f}%p)")
    if state["as_of"] < report.day.isoformat():
        parts.append(f"모의 상태가 {report.day} 종가를 아직 반영하지 않음")
    report.add(INFO, "etf-shadow", "모의 전용 — " + ", ".join(parts))
    report.data["etf_shadow_report"] = shadow.render_report(state)


def render(report: Report) -> str:
    lines = [f"# kiwoom post-close check {report.day} — {report.verdict}"]
    section = None
    for finding in report.findings:
        if finding.section != section:
            section = finding.section
            lines.append(f"\n[{section}]")
        lines.append(f"{finding.grade} {finding.text}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--date", help="trading day YYYY-MM-DD (default: last closed trading day)")
    parser.add_argument("--namespace", default="tools")
    parser.add_argument("--kubectl", default="kubectl")
    parser.add_argument("--agent-host", default=os.environ.get("OPS_AGENT_HOST", ""))
    # The agent host's daemon drops every MULTICA_* key from an agent's custom
    # env (isBlockedEnvKey, multica 0.14.0), so the post-close agent gets the
    # trading project as OPS_TRADE_PROJECT. The Mac keeps MULTICA_PROJECT.
    parser.add_argument("--multica-project",
                        default=os.environ.get("MULTICA_PROJECT") or os.environ.get("OPS_TRADE_PROJECT", ""))
    parser.add_argument("--ingress-namespace", default=os.environ.get("OPS_INGRESS_NAMESPACE", ""))
    parser.add_argument("--ingress-deployment", default=os.environ.get("OPS_INGRESS_DEPLOYMENT", ""))
    parser.add_argument("--skip-dashboard", action="store_true")
    parser.add_argument("--allow-session-reads", action="store_true",
                        help="fetch the dashboard even while the session is open")
    parser.add_argument("--json", help="also write the collected data and findings here")
    parser.add_argument("--audit-rollouts", action="append", default=[], metavar="GLOB",
                        help="codex rollout files of the post-close check agent to audit for forbidden "
                             "commands (repeatable; see automation/rollout_audit.py)")
    parser.add_argument("--etf-shadow-state", default="",
                        help="off by default: also print the paper ETF book's report from this state file "
                             "(read only, see automation/etf_shadow_report.py)")
    args = parser.parse_args(argv)

    now = datetime.now(KST)
    day = date.fromisoformat(args.date) if args.date else default_check_day(now)
    report = Report(day)
    if not is_krx_trading_day(day):
        report.add(WARN, "calendar", f"{day} is not a verified KRX trading day")
    opens, closes = session_hours(day)
    report.add(INFO, "calendar", f"session {opens:%H:%M}–{closes:%H:%M} KST")
    kube = Kube(args.kubectl, args.namespace)

    steps: list[tuple[str, Any]] = [
        # First: when it has expired, every step after it fails for that reason.
        ("control-plane", lambda: check_api_server_cert(kube, report, now)),
        ("cronjobs", lambda: check_cronjobs(kube, report)),
        ("watcher", lambda: check_watcher(kube, report, opens, closes)),
    ]
    session_open = krx_regular_session_status(now).is_open
    if args.skip_dashboard:
        pass
    elif session_open and not args.allow_session_reads:
        report.add(INFO, "broker", "dashboard skipped: the session is open (pass --allow-session-reads)")
    else:
        steps.append(("broker", lambda: check_dashboard(kube, report)))
    if args.ingress_namespace and args.ingress_deployment:
        steps.append(("mcp", lambda: check_ingress(kube, report, args.ingress_namespace, args.ingress_deployment)))
    if args.agent_host:
        steps.append(("agents", lambda: check_agent_host(report, args.agent_host, args.multica_project)))
    if args.audit_rollouts:
        steps.append(("self-audit", lambda: check_rollout_audit(report, args.audit_rollouts)))
    if args.etf_shadow_state:
        steps.append(("etf-shadow", lambda: check_etf_shadow(report, args.etf_shadow_state)))

    for name, step in steps:
        try:
            step()
        except Exception as error:  # one unreachable source must not hide the rest
            report.add(WARN, name, f"check failed: {type(error).__name__}: {str(error)[:200]}")

    print(render(report))
    if report.data.get("etf_shadow_report"):
        print("\n" + report.data["etf_shadow_report"])
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(
                {"day": day.isoformat(), "verdict": report.verdict,
                 "findings": [f.__dict__ for f in report.findings], "data": report.data},
                fh, ensure_ascii=False, indent=2, default=str,
            )
    return {"정상": 0, "주의": 1, "이상": 2}[report.verdict]


if __name__ == "__main__":
    raise SystemExit(main())
