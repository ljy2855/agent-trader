#!/usr/bin/env python3
"""Forward today's autopilot-generated brief/wrap output to Discord.

The Multica autopilot creates an issue and triggers the PM agent. This
script polls that issue's latest completed run, extracts the agent
output (with the expected ACTION tag), and posts it to Discord.

Issue lookup strategies (preferred → fallback):

1. ``--autopilot <uuid>`` — query the autopilot's run history directly,
   pick today's completed run, follow ``run.issue_id``. This is the
   precise pairing and works even when Multica creates the issue with
   ``project_id=null`` (an orphan; the legacy ``--project`` filter
   misses those entirely).
2. ``--title-prefix "[Pre-open]"`` — list issues, match prefix +
   today's date. Used when ``--autopilot`` is omitted, or as a fallback
   if the autopilot's run history doesn't contain today's entry yet.

Usage::

    forward_autopilot_brief.py --autopilot <uuid> \\
        --required-action BRIEF_DONE \\
        --discord-title "Pre-Open Brief" --discord-emoji "🌅" \\
        --title-prefix "[Pre-open]"

Environment (set by the K8s CronJob via the kiwoom-watcher-env secret):

* ``MULTICA_BIN``           — path to multica CLI (default ``multica`` on PATH)
* ``KIWOOM_TRADING_MODE``   — "mock" | "live" (label only, doesn't switch)
* ``TRADING_MODE_LABEL``    — display label (e.g. ``🔴 LIVE``)
* ``DISCORD_WEBHOOK_URL``   — Discord webhook to POST into
* ``MULTICA_PROJECT``       — optional, used only by the title-prefix
  fallback path. The ``--autopilot`` path ignores it.

Exit codes:
* 0 — Discord message sent (with the agent output, even if ACTION tag missing)
* 0 — Discord message sent with a fallback warning when the agent did not
  answer in time, or the autopilot is paused
* 1 — Multica could not be read (one "조회 실패" message was posted), or the
  autopilot has no run today although it is active (the gate failed; one
  message was posted). The Job shows Failed so the post-close check sees it.

A failed ``multica`` call is not an empty result. On 2026-12-29 the CLI login
had expired: every lookup failed, the forwarder read that as "no issue today",
posted "the autopilot did not fire" and exited 0. Now the lookups raise
``MulticaLookupError`` and the run posts one message that says Multica could
not be read and whether the login looks expired. A sign-in failure is reported
at once. Any other failure is retried: three tries for the first lookup, and
until the deadline while waiting for the agent or the post-close summary.

The script posts at most one message per run. The Job must not retry it
(``backoffLimit: 0``, ``restartPolicy: Never``), or a failed run posts again.
Discord errors are logged, never raised.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from multica_auth import looks_like_auth_failure, redact

# automation/ lands on sys.path[0], not the repo root — same shim as
# daily_ops_digest.py so `src.services` is importable.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from src.services.krx_calendar import DAY_CLOSED, krx_day_status, krx_regular_session_status
except Exception:  # pragma: no cover - import fallback
    krx_day_status = None  # type: ignore[assignment]
    krx_regular_session_status = None  # type: ignore[assignment]
    DAY_CLOSED = "closed"

KST = timezone(timedelta(hours=9))
# Digit-aware: TIER1/TIER2 carry a trailing digit, so `[A-Z_]+` would
# truncate them to "TIER". Used for both Discord forwarding and the
# end-of-day in_review cleanup.
ACTION_RE = re.compile(r"<!--\s*ACTION:\s*([A-Z0-9_]+)", re.IGNORECASE)

# Terminal ACTION tags that mark an issue as operationally resolved. An
# in_review issue from a past trading day carrying one of these can be
# auto-closed (status=done) — see `_close_resolved_issues`.
VALID_ACTIONS = frozenset(
    {
        "HOLD", "TRIM", "TAKE_PROFIT", "CUT_LOSS", "ROTATE", "ACKNOWLEDGE",
        "ESCALATE", "MITIGATE", "TIER1", "TIER2", "REJECT",
        "WRAP_DONE", "BRIEF_DONE",
    }
)

MULTICA_BIN = os.environ.get("MULTICA_BIN", "multica")
PROJECT = os.environ.get("MULTICA_PROJECT", "")
DAILY_LABEL = os.environ.get("TRADING_MODE_LABEL", "")
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
# The watcher's per-day parent issue is titled `YYYY-MM-DD <suffix>`;
# src/services/multica_dispatch.py reads the same variable and default.
DAILY_TITLE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2} "
    + re.escape(os.environ.get("DAILY_ISSUE_SUFFIX", "장중 실거래"))
)


def _today_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def _krx_closure_today() -> str | None:
    """Why the exchange is shut today, or None when it is (or may be) open.

    The CronJob runs on a weekday cron that cannot see the exchange calendar.
    On a holiday there is no brief to forward — `autopilot_calendar_gate.py`
    does not fire the autopilots then — and the not-found fallback below would
    post a red "the autopilot failed" embed for a market that never opened.
    An uncertain calendar day is not a closure: the session may still run.
    """

    if krx_day_status is None:
        return None
    status = krx_day_status(datetime.now(KST).date())
    return status.reason if status.state == DAY_CLOSED else None


def _err(msg: str) -> None:
    print(f"[forward_autopilot_brief] {msg}", file=sys.stderr)


def _run(args: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        [MULTICA_BIN, *args], capture_output=True, text=True, check=False
    )
    return proc.returncode, proc.stdout, proc.stderr


class MulticaLookupError(RuntimeError):
    """A ``multica`` read failed, so "nothing found" would be a guess.

    ``auth`` is True when the CLI says the saved login no longer works; that
    does not fix itself, so it is reported without waiting. ``detail`` is the
    redacted error for the pod log only — Discord gets a fixed sentence.
    """

    def __init__(self, what: str, stderr: str = ""):
        self.what = what
        self.auth = looks_like_auth_failure(stderr)
        self.detail = redact(stderr)
        super().__init__(f"{what} failed: {self.detail}")


def _run_json(args: list[str], what: str) -> object:
    """Run a read, return its parsed JSON, or raise ``MulticaLookupError``."""

    rc, out, err = _run(args)
    if rc != 0:
        raise MulticaLookupError(what, err)
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise MulticaLookupError(what, f"unparseable output ({exc.msg})") from exc


def _retrying(lookup, *, attempts: int, wait_seconds: int):
    """Call ``lookup()``; retry a non-sign-in failure up to ``attempts`` times."""

    for attempt in range(1, max(attempts, 1) + 1):
        try:
            return lookup()
        except MulticaLookupError as exc:
            _err(str(exc))
            if exc.auth or attempt >= attempts:
                raise
            time.sleep(wait_seconds)
    raise AssertionError("unreachable")


def _list_today_issues(title_prefix: str) -> list[dict]:
    """Find issues created today whose title starts with the given prefix.

    No ``--project`` filter — autopilot-created issues sometimes land
    with ``project_id=null`` (Multica CLI's ``autopilot update --project``
    doesn't seem to persist), and we want them found anyway.
    """

    today = _today_kst()
    # Sort by recency, not the default "position" (manual kanban order): the
    # API caps results at 100 regardless of --limit, so a position-ordered
    # page can miss today's issues entirely and the forwarder silently posts
    # nothing. Same defect the digest hit on 2026-07-24 (SWO-614). This call
    # is workspace-wide on purpose (see docstring), so its page is the most
    # crowded of any issue-list site here.
    data = _run_json(
        [
            "issue",
            "list",
            "--output",
            "json",
            "--limit",
            "100",
            "--sort",
            "created_at",
            "--direction",
            "desc",
        ],
        "issue list",
    )
    items = data if isinstance(data, list) else (data or {}).get("issues", [])
    matched: list[dict] = []
    for issue in items:
        title = issue.get("title") or ""
        created = issue.get("createdAt") or issue.get("created_at") or ""
        if not title.startswith(title_prefix):
            continue
        # Match either the title contains today's date OR the issue was
        # created today (autopilot template might not substitute date).
        if today in title or str(created).startswith(today):
            matched.append(issue)
    matched.sort(
        key=lambda i: i.get("createdAt") or i.get("created_at") or "",
        reverse=True,
    )
    return matched


def _autopilot_today_issue_id(autopilot_id: str) -> str | None:
    """Find the issue created by today's autopilot run.

    Queries ``multica autopilot runs <id>`` and picks the run whose
    ``triggered_at`` falls on today's KST date. Returns its ``issue_id``
    or ``None`` if no run fired today yet. Raises ``MulticaLookupError``
    when the runs cannot be read.
    """

    today = _today_kst()
    data = _run_json(
        ["autopilot", "runs", autopilot_id, "--output", "json", "--limit", "20"],
        "autopilot runs",
    )
    runs = data if isinstance(data, list) else (data or {}).get("runs", [])
    # Convert UTC triggered_at to KST date and pick today's run (latest).
    candidates: list[tuple[str, dict]] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        triggered = run.get("triggered_at") or run.get("created_at") or ""
        if not triggered:
            continue
        try:
            dt = datetime.fromisoformat(triggered.replace("Z", "+00:00"))
        except ValueError:
            continue
        kst_date = dt.astimezone(KST).strftime("%Y-%m-%d")
        if kst_date == today:
            candidates.append((triggered, run))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1].get("issue_id")


def _fetch_issue_meta(issue_id: str) -> dict | None:
    rc, out, err = _run(["issue", "get", issue_id, "--output", "json"])
    if rc != 0:
        _err(f"issue get {issue_id} failed: {redact(err)}")
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    # CLI returns the issue object at the top level for `issue get`.
    return data if isinstance(data, dict) else None


def _backfill_project(issue_id: str, project_id: str) -> bool:
    """Bind an autopilot-created orphan issue to the real-stock project.

    Autopilot's ``--project`` flag is silently dropped by the multica
    server (verified on 0.3.1), so every brief/wrap issue lands with
    ``project_id=null``. We patch it post-hoc so the issue is visible
    in the project's issue queue alongside watcher cycle traces.
    """

    rc, _out, err = _run(["issue", "update", issue_id, "--project", project_id, "--output", "json"])
    if rc != 0:
        _err(f"issue project backfill {issue_id} failed: {redact(err)}")
        return False
    return True


def _latest_completed_run(issue_id: str) -> dict | None:
    data = _run_json(["issue", "runs", issue_id, "--output", "json"], "issue runs")
    runs = data if isinstance(data, list) else (data or {}).get("runs", [])
    completed = [r for r in runs if isinstance(r, dict) and r.get("status") == "completed"]
    if not completed:
        return None
    completed.sort(key=lambda r: r.get("completed_at") or "", reverse=True)
    return completed[0]


def _latest_agent_comment(issue_id: str, *, agent_id: str | None, since: str | None) -> str | None:
    """Return the latest agent-authored comment body posted after the run started.

    The daily-wrap / pre-open-brief PM agent posts the actual content as an
    issue comment, not in run.result.output (output only contains narration
    + "Posted the daily-wrap comment..."). Fetch comments and prefer the
    one written by the assigned agent during this run.
    """

    rc, out, err = _run(
        ["issue", "comment", "list", issue_id, "--output", "json"]
    )
    if rc != 0:
        _err(f"issue comment list {issue_id} failed: {redact(err)}")
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    items = data if isinstance(data, list) else (data or {}).get("comments", [])
    candidates: list[dict] = []
    for c in items:
        if not isinstance(c, dict):
            continue
        if agent_id and c.get("author_id") != agent_id:
            continue
        if since:
            created = c.get("created_at") or ""
            if created and created < since:
                continue
        candidates.append(c)
    if not candidates:
        return None
    candidates.sort(key=lambda c: c.get("created_at") or "", reverse=True)
    body = candidates[0].get("content") or candidates[0].get("body")
    return body if isinstance(body, str) and body.strip() else None


def _wait_for_run(issue_id: str, *, timeout_seconds: int, poll_seconds: int) -> dict | None:
    """Poll until a completed run exists or the timeout elapses.

    A failed read is retried like an unfinished run; a sign-in failure, or a
    failure on the last read, raises ``MulticaLookupError``.
    """

    deadline = time.time() + max(timeout_seconds, 1)
    while time.time() < deadline:
        try:
            run = _latest_completed_run(issue_id)
        except MulticaLookupError as exc:
            _err(str(exc))
            if exc.auth:
                raise
            run = None
        if run is not None:
            return run
        time.sleep(poll_seconds)
    return _latest_completed_run(issue_id)


def _extract_action(text: str | None) -> str:
    if not text:
        return "NO_TAG"
    m = ACTION_RE.search(text)
    if not m:
        return "NO_TAG"
    return m.group(1).upper()


def _post_discord(title: str, description: str, *, color: int) -> None:
    if len(description) > 3900:
        description = description[:3897] + "..."
    payload = {
        "username": f"Kiwoom Brief {DAILY_LABEL}".strip(),
        "embeds": [
            {
                "title": title,
                "description": description,
                "color": color,
            }
        ],
    }
    _send_payload(payload, label=title)


def _post_plain(content: str, *, username: str, dry_run: bool) -> None:
    """Post ``content`` as a plain message (no embed), as the ops check did by hand."""

    payload = {"username": username, "content": content}
    if dry_run:
        print(f"[dry-run] discord payload ({len(content)} chars), not sent:")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    _send_payload(payload, label=username)


def _send_payload(payload: dict, *, label: str) -> None:
    if not WEBHOOK_URL:
        _err("DISCORD_WEBHOOK_URL not set — printing payload instead")
        print(f"[discord {label}]\n{json.dumps(payload, ensure_ascii=False)}")
        return
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        WEBHOOK_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            # Discord/Cloudflare returns 403 (error 1010) on the default
            # Python-urllib user-agent. Match send_discord_webhook.py.
            "User-Agent": "kiwoom-brief-forwarder/1.0",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status not in (200, 204):
                _err(f"discord status {resp.status}")
    except urllib.error.HTTPError as exc:
        _err(f"discord HTTP error {exc.code}: {exc.read()[:200]!r}")
    except urllib.error.URLError as exc:
        _err(f"discord network error: {exc}")


COLOR_INFO = 3447003
COLOR_SUCCESS = 3066993
COLOR_WARN = 16705372
COLOR_ERROR = 15158332


def _fmt_title(emoji: str, label: str) -> str:
    today = _today_kst()
    parts = [emoji, today]
    if DAILY_LABEL:
        parts.append(DAILY_LABEL)
    parts.append(label)
    return " ".join(p for p in parts if p)


def _issue_has_valid_action(issue_id: str) -> bool:
    """True if any comment on the issue carries a VALID_ACTIONS tag."""

    rc, out, _err = _run(
        ["issue", "comment", "list", issue_id, "--output", "json"]
    )
    if rc != 0:
        return False
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return False
    comments = data if isinstance(data, list) else data.get("comments", [])
    for c in comments:
        if not isinstance(c, dict):
            continue
        body = c.get("content") or c.get("body") or ""
        m = ACTION_RE.search(body)
        if m and m.group(1).upper() in VALID_ACTIONS:
            return True
    return False


def _is_daily_container(issue: dict) -> bool:
    """True for the watcher's per-day parent issue.

    It only groups the day's issues. Since 2026-11-04 it has no assignee
    (`ensure_daily_issue`), so no agent comments on it and it never carries
    an ACTION tag. The wrap moves it to in_review; when the wrap fails it
    stays in todo. Its children are judged on their own.
    """

    title = str(issue.get("title") or "")
    return not issue.get("assignee_id") and DAILY_TITLE_RE.fullmatch(title) is not None


def _list_by_status(status: str) -> list[dict] | None:
    """The project's issues in one status, or None when the list fails."""

    # A page is 100 rows at most, and multica 0.9.0 refuses a larger limit.
    # More than that in one status is cleared over the following runs.
    rc, out, err = _run(
        [
            "issue", "list", "--project", PROJECT,
            "--status", status, "--limit", "100", "--output", "json",
        ]
    )
    if rc != 0:
        _err(f"close-resolved list failed ({status}): {redact(err)}")
        return None
    try:
        return json.loads(out).get("issues", [])
    except (json.JSONDecodeError, AttributeError):
        return None


def _close_resolved_issues() -> int:
    """Move resolved in_review issues from past trading days to done.

    Agents finish their run and post an ACTION comment but leave the issue
    in ``in_review``; without this they pile up indefinitely. We close only
    issues that are (a) created before today KST and (b) carry a terminal
    ACTION tag or are a past day's container (`_is_daily_container`, in
    in_review or todo). Today's issues stay open since their cycle may still
    be live. Idempotent: re-running closes nothing new.
    """

    if not PROJECT:
        _err("close-resolved skipped: MULTICA_PROJECT unset")
        return 0
    today = _today_kst()
    issues = _list_by_status("in_review")
    if issues is None:
        return 0
    # Nothing else in todo is closed: there it is work nobody has done yet.
    issues += [it for it in _list_by_status("todo") or [] if _is_daily_container(it)]

    closed = 0
    for it in issues:
        created = it.get("created_at") or ""
        try:
            cdate = datetime.fromisoformat(
                created.replace("Z", "+00:00")
            ).astimezone(KST).strftime("%Y-%m-%d")
        except ValueError:
            cdate = created[:10]
        if cdate >= today:
            continue  # today's issues may still be active
        if not (_is_daily_container(it) or _issue_has_valid_action(it["id"])):
            continue  # unresolved — leave for manual review
        crc, _o, cerr = _run(["issue", "status", it["id"], "done"])
        if crc == 0:
            closed += 1
        else:
            _err(f"close-resolved status failed {it['id']}: {redact(cerr)}")
    if closed:
        _err(f"close-resolved: moved {closed} issue(s) to done")
    return closed


# --- tagged-comment forwarding (the post-close ops check) --------------------
# The check agent leaves two comments on its issue: the Discord summary, which
# ends with the ACTION tag, and a record for the operator's notes. Picking "the
# assignee's latest comment" would forward whichever came last, so this path
# forwards the comment that carries the tag. It also waits for the issue to
# appear (on a late-closing special session the check fires at 17:40, after
# this job starts) and, when nothing tagged arrives by the deadline, says so
# from outside the agent runtime — the only alarm that does not depend on the
# daemon the check watches.

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
DISCORD_CONTENT_LIMIT = 2000


def _tag_re(tag: str) -> re.Pattern[str]:
    return re.compile(r"<!--\s*ACTION:\s*" + re.escape(tag) + r"\s*-->", re.IGNORECASE)


def _comments(issue_id: str) -> list[dict]:
    data = _run_json(["issue", "comment", "list", issue_id, "--output", "json"], "issue comment list")
    items = data if isinstance(data, list) else (data or {}).get("comments", [])
    return [c for c in items if isinstance(c, dict)]


def tagged_comment(comments: list[dict], tag: str) -> str | None:
    """The newest comment body that carries ``<!-- ACTION: tag -->``."""

    pattern = _tag_re(tag)
    hits = [c for c in comments if pattern.search(str(c.get("content") or c.get("body") or ""))]
    if not hits:
        return None
    hits.sort(key=lambda c: c.get("created_at") or "", reverse=True)
    return str(hits[0].get("content") or hits[0].get("body"))


def plain_content(body: str, *, limit: int, issue_ref: str) -> str:
    """Discord content: HTML comments removed, cut at a line boundary to ``limit``."""

    text = HTML_COMMENT_RE.sub("", body)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) <= limit:
        return text
    note = f"\n…(잘림 — 전문은 이슈 {issue_ref})"
    room = max(limit - len(note), 0)
    cut = text[:room]
    if "\n" in cut:
        cut = cut[: cut.rindex("\n")]
    return (cut.rstrip() + note)[:limit]


def _session_deadline(day_close: datetime | None, minutes: int) -> datetime:
    close = day_close or datetime.now(KST).replace(hour=15, minute=30, second=0, microsecond=0)
    return close + timedelta(minutes=minutes)


def _today_close() -> datetime | None:
    if krx_regular_session_status is None:
        return None
    now = datetime.now(KST)
    status = krx_regular_session_status(now.replace(hour=12, minute=0, second=0, microsecond=0))
    if status.closes_at is None:
        return None
    return datetime.combine(now.date(), status.closes_at, KST)


def _find_today_issue(args: argparse.Namespace) -> tuple[str | None, str]:
    issue_id = _autopilot_today_issue_id(args.autopilot) if args.autopilot else None
    if issue_id is None:
        issues = _list_today_issues(args.title_prefix)
        if issues:
            issue_id = issues[0].get("id")
    if issue_id is None:
        return None, "?"
    meta = _fetch_issue_meta(issue_id) or {}
    return issue_id, str(meta.get("identifier") or meta.get("title") or issue_id)


def _latest_run_status(issue_id: str) -> str | None:
    rc, out, _e = _run(["issue", "runs", issue_id, "--output", "json"])
    if rc != 0:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    runs = data if isinstance(data, list) else (data or {}).get("runs", [])
    runs = [r for r in runs if isinstance(r, dict)]
    if not runs:
        return None
    runs.sort(key=lambda r: r.get("created_at") or r.get("started_at") or "", reverse=True)
    return str(runs[0].get("status") or "")


def _autopilot_status(autopilot_id: str) -> str | None:
    """The autopilot's status (``active``, ``paused``…); raises when unreadable."""

    data = _run_json(["autopilot", "get", autopilot_id, "--output", "json"], "autopilot get")
    data = data if isinstance(data, dict) else {}
    status = (data.get("autopilot") or data).get("status")
    return str(status) if status else None


def _missing_run_notice(args: argparse.Namespace) -> tuple[str, bool]:
    """Why today has no autopilot run, and whether that is a failure.

    A paused autopilot is the operator's stop: the gate skips it on purpose.
    An active one with no run means the gate Job failed for good — this
    message is how anyone hears about that, so the gate itself stays quiet
    and nothing is said twice.
    """

    status = _autopilot_status(args.autopilot) if args.autopilot else None
    if status and status != "active":
        return f"autopilot이 `{status}` 상태라 오늘은 발화하지 않았습니다(수동 정지).", False
    return ("오늘 autopilot 실행 기록도 이슈도 없습니다. 발화 게이트 Job이 실패한 것으로 보입니다 — "
            "Job 상태와 로그를 확인하세요."), True


def _report_lookup_failure(args: argparse.Namespace, exc: MulticaLookupError) -> int:
    """Post the one "Multica could not be read" message and fail the run.

    The text is fixed: neither the CLI's error nor anything else from it goes
    to Discord, so no credential can ride along.
    """

    _err(f"giving up: {exc}")
    cause = (
        "Multica 로그인이 만료됐거나 폐기된 것으로 보입니다. 클러스터의 Multica 토큰을 새로 넣어야 합니다."
        if exc.auth
        else "로그인 오류는 아닙니다. Multica 서버나 네트워크를 확인하세요."
    )
    text = (
        f"🔴 Multica 조회 실패 — 오늘 {args.discord_title} 결과를 확인하지 못했습니다 (`{exc.what}`).\n"
        f"{cause}\n같은 원인이면 발화 게이트도 실패했고, 이후 Multica를 쓰는 Job도 실패합니다."
    )
    if args.pick_tag:
        username = args.username or f"Kiwoom Brief {DAILY_LABEL}".strip()
        _post_plain(text[: args.max_chars], username=username, dry_run=args.dry_run)
    else:
        _post_discord(_fmt_title(args.discord_emoji, args.discord_title), text, color=COLOR_ERROR)
    return 1


def forward_tagged(args: argparse.Namespace) -> int:
    """Wait for today's tagged comment and forward it, or report it missing."""

    deadline = _session_deadline(_today_close(), args.deadline_after_close_minutes)
    username = args.username or f"Kiwoom Brief {DAILY_LABEL}".strip()
    issue_id, ref = None, "?"
    lookup_error: MulticaLookupError | None = None
    while True:
        try:
            if issue_id is None:
                issue_id, ref = _find_today_issue(args)
                if issue_id and args.backfill_project:
                    meta = _fetch_issue_meta(issue_id) or {}
                    if not (meta.get("project_id") or meta.get("projectId")):
                        _backfill_project(issue_id, args.backfill_project)
            if issue_id:
                body = tagged_comment(_comments(issue_id), args.pick_tag)
                if body is not None:
                    _post_plain(plain_content(body, limit=args.max_chars, issue_ref=ref),
                                username=username, dry_run=args.dry_run)
                    return 0
            lookup_error = None
        except MulticaLookupError as exc:
            _err(str(exc))
            if exc.auth:
                return _report_lookup_failure(args, exc)
            lookup_error = exc
        if datetime.now(KST) >= deadline:
            break
        time.sleep(args.poll_seconds)

    if lookup_error is not None:
        return _report_lookup_failure(args, lookup_error)
    failed = False
    if issue_id is None:
        try:
            why, failed = _missing_run_notice(args)
        except MulticaLookupError as exc:
            return _report_lookup_failure(args, exc)
    else:
        status = _latest_run_status(issue_id)
        why = (f"이슈 {ref}에 `{args.pick_tag}` 요약 댓글이 없습니다"
               + (f" (마지막 run: {status})" if status else " (run 없음 — daemon·codex 확인)") + ".")
    title = args.discord_title or "점검"
    message = (f"⚠️ **{_today_kst()} {title} 미완료** — {deadline:%H:%M}까지 결과가 오지 않았습니다.\n"
               f"{why}\n점검 agent·daemon 상태를 확인하세요.")
    _post_plain(message[: args.max_chars], username=username, dry_run=args.dry_run)
    return 1 if failed else 0


def _finish(args: argparse.Namespace, code: int = 0) -> int:
    """Run the optional end-of-day cleanup, then return ``code``.

    Cleanup runs regardless of whether forwarding succeeded so a wrap-agent
    timeout does not also block the inbox cleanup.
    """

    if getattr(args, "close_resolved", False):
        try:
            _close_resolved_issues()
        except Exception as exc:  # cleanup must never break the forwarder
            _err(f"close-resolved error: {exc}")
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--autopilot",
        help=(
            "Autopilot UUID. Preferred lookup: query its run history and "
            "follow today's run.issue_id directly. Works even when the "
            "autopilot creates orphan (project_id=null) issues."
        ),
    )
    parser.add_argument(
        "--title-prefix",
        required=True,
        help=(
            "Issue title prefix (e.g. '[Pre-open]'). Used as fallback "
            "when --autopilot is not set or has no run today."
        ),
    )
    parser.add_argument(
        "--required-action",
        required=True,
        help="Expected ACTION tag (e.g. BRIEF_DONE)",
    )
    parser.add_argument("--discord-title", required=True)
    parser.add_argument("--discord-emoji", default="📝")
    parser.add_argument("--timeout-seconds", type=int, default=420)
    parser.add_argument("--poll-seconds", type=int, default=20)
    parser.add_argument(
        "--close-resolved",
        action="store_true",
        help=(
            "After forwarding, move resolved in_review issues from past "
            "trading days (with a terminal ACTION tag) to done. Intended "
            "for the post-market run so the issue inbox stays clean."
        ),
    )
    parser.add_argument(
        "--pick-tag",
        help=(
            "Forward the newest comment carrying <!-- ACTION: TAG --> as plain "
            "content (HTML comments removed), waiting for it until the deadline; "
            "post a 'missing' notice if it never comes. Used by the post-close check."
        ),
    )
    parser.add_argument("--username", help="Discord username for --pick-tag messages")
    parser.add_argument("--max-chars", type=int, default=DISCORD_CONTENT_LIMIT,
                        help="content limit for --pick-tag messages (Discord: 2000)")
    parser.add_argument("--deadline-after-close-minutes", type=int, default=115,
                        help="--pick-tag: give up this long after today's close (15:30 + 115 = 17:25)")
    parser.add_argument("--backfill-project",
                        help="--pick-tag: bind a project-less issue to this project")
    parser.add_argument("--dry-run", action="store_true",
                        help="--pick-tag: print the Discord payload instead of sending it")
    args = parser.parse_args()
    if args.max_chars > DISCORD_CONTENT_LIMIT:
        parser.error(f"--max-chars may not exceed {DISCORD_CONTENT_LIMIT}")

    closure = _krx_closure_today()
    if closure:
        # The cleanup waits too: closing yesterday's issues wakes their parent
        # issue's squad leader, which is a PM run spent on a closed market.
        print(f"[forward_autopilot_brief] {_today_kst()} KRX 휴장({closure}) — 전달·정리 생략")
        return 0

    if args.pick_tag:
        return forward_tagged(args)
    try:
        return forward_latest_run(args)
    except MulticaLookupError as exc:
        return _report_lookup_failure(args, exc)


def forward_latest_run(args: argparse.Namespace) -> int:
    """The brief/wrap path: forward the agent's answer on today's autopilot issue."""

    issue_id: str | None = None
    issue_title: str = "?"
    # Read failures are retried a few times here: the agent's run has minutes
    # to go, a blip should not page. A sign-in failure is reported at once.
    lookup_retry = {"attempts": 3, "wait_seconds": args.poll_seconds}

    if args.autopilot:
        issue_id = _retrying(lambda: _autopilot_today_issue_id(args.autopilot), **lookup_retry)
        if issue_id:
            meta = _fetch_issue_meta(issue_id)
            if meta:
                issue_title = meta.get("title") or issue_id

    if issue_id is None:
        # Fallback: title-prefix search (legacy path)
        issues = _retrying(lambda: _list_today_issues(args.title_prefix), **lookup_retry)
        if not issues:
            why, failed = _missing_run_notice(args)
            _post_discord(
                _fmt_title(args.discord_emoji, args.discord_title),
                f"⚠️ 오늘 `{args.title_prefix}` 이슈를 찾지 못했습니다. {why}",
                color=COLOR_ERROR if failed else COLOR_WARN,
            )
            return _finish(args, 1 if failed else 0)
        issue = issues[0]
        issue_id = issue["id"]
        issue_title = issue.get("title") or issue_id
    run = _wait_for_run(
        issue_id,
        timeout_seconds=args.timeout_seconds,
        poll_seconds=args.poll_seconds,
    )
    if run is None:
        _post_discord(
            _fmt_title(args.discord_emoji, args.discord_title),
            (
                f"⚠️ PM agent 응답이 {args.timeout_seconds}초 내에 도착하지 않았습니다.\n"
                f"이슈: `{issue_title}` ({issue_id})"
            ),
            color=COLOR_WARN,
        )
        return _finish(args)

    run_output = (run.get("result") or {}).get("output") or ""
    # Prefer the agent's issue comment as the Discord body — the daily-wrap /
    # pre-open-brief PM posts the real content there and leaves only narration
    # in run.output. Fall back to run.output if no comment is available.
    meta = _fetch_issue_meta(issue_id) or {}
    assignee_id = meta.get("assignee_id") or meta.get("assigneeId")
    # Backfill project binding for orphan autopilot issues.
    if PROJECT and not (meta.get("project_id") or meta.get("projectId")):
        _backfill_project(issue_id, PROJECT)
    comment_body = _latest_agent_comment(
        issue_id,
        agent_id=str(assignee_id) if assignee_id else None,
        since=str(run.get("started_at") or "") or None,
    )
    output = comment_body if comment_body else run_output
    tag = _extract_action(output)

    if tag == args.required_action:
        color = COLOR_SUCCESS
    elif tag == "NO_TAG":
        color = COLOR_WARN
        output += "\n\n_(ACTION 태그 누락 — 그대로 전달함)_"
    else:
        color = COLOR_INFO
        output += f"\n\n_(예상 태그={args.required_action}, 도착={tag})_"

    _post_discord(
        _fmt_title(args.discord_emoji, args.discord_title),
        output,
        color=color,
    )
    return _finish(args)


if __name__ == "__main__":
    sys.exit(main())
