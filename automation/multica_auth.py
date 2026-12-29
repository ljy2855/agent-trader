"""What the CronJobs need to know about the Multica sign-in they run under.

Every CronJob that talks to Multica runs the CLI with one saved login (a
personal access token in the CLI's ``config.json``). On 2026-12-29 that token
reached the end of its 90-day life: the pre-open gate failed three times in
twenty seconds and the forwarder posted "the autopilot did not fire" and
reported success, because a failed ``multica`` call looked the same to it as an
empty result. This module holds the pieces the scripts share:

* ``redact`` / ``looks_like_auth_failure`` — say why a CLI call failed without
  ever repeating a credential the error text might carry.
* ``renew_token`` — ask the server to extend the token the CLI is using
  (``POST /api/tokens/current/renew``), once a day from the digest. The
  server changes nothing until 7 days are left, then moves the expiry to 90
  days out. It extends the same token in place and returns no new one, so the
  Secret the CronJobs mount never needs rewriting (owner decision 2026-12-29;
  the agent host's daemon renews its own token the same way).
* ``token_expiry`` — read the expiry from ``GET /api/tokens``; the digest
  falls back to it when the renewal call fails, so it can still say how long
  is left.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

KST = timezone(timedelta(hours=9))
DEFAULT_SERVER_URL = "https://api.multica.ai"
# The server keeps the first 12 characters of a token as its visible prefix
# (`token_prefix` in the token list), which is how a token finds its own row.
TOKEN_PREFIX_LEN = 12
# Days left at which the digest starts to warn, and from which it alerts.
EXPIRY_WARN_DAYS = (14, 7)
EXPIRY_ALERT_DAYS = 3
# The server renews a token only once this little is left (PATRenewThreshold).
RENEW_WINDOW = timedelta(days=7)

# Multica credentials (user and node PATs, per-run agent tokens), bearer
# headers and JWTs. Anything that looks like one is cut before it is printed.
_SECRET_RE = re.compile(
    r"(?:mul|mcn|mat)_[A-Za-z0-9_\-]+"
    r"|(?i:bearer)\s+[A-Za-z0-9._\-]+"
    r"|eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]+)?"
)
_AUTH_RE = re.compile(
    r"session has expired|not signed in|multica login|invalid token|unauthori[sz]ed"
    r"|\b401\b|token (?:is )?(?:invalid|expired|revoked)",
    re.IGNORECASE,
)


def redact(text: str | None, *, limit: int = 300) -> str:
    """``text`` with anything credential-shaped replaced, cut to ``limit``."""

    cleaned = _SECRET_RE.sub("<redacted>", str(text or "")).strip()
    return cleaned[:limit]


def looks_like_auth_failure(text: str | None) -> bool:
    """True when a CLI error says the saved login no longer works."""

    return bool(_AUTH_RE.search(str(text or "")))


@dataclass(frozen=True)
class TokenStatus:
    """What the token list says about the token the CLI is using.

    ``state`` is one of ``ok`` (found, with ``expires_at`` or none),
    ``auth_failed`` (the server refused the token), ``unknown`` (no token row
    matched) or ``error`` (no config, network or server trouble).
    """

    state: str
    expires_at: datetime | None = None
    detail: str = ""


def load_cli_login(path: str | None = None) -> tuple[str, str]:
    """(server URL, token) from the CLI's config; empty token when there is none."""

    path = path or os.environ.get("MULTICA_CONFIG_PATH") or os.path.expanduser("~/.multica/config.json")
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    server = os.environ.get("MULTICA_SERVER_URL") or cfg.get("server_url") or DEFAULT_SERVER_URL
    return str(server).rstrip("/"), str(cfg.get("token") or "")


def _get_tokens(server: str, token: str) -> list[dict]:
    req = urllib.request.Request(
        f"{server}/api/tokens",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "kiwoom-ops-digest/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, dict):
        data = data.get("tokens") or data.get("items") or []
    return [row for row in data if isinstance(row, dict)]


def _post_renew(server: str, token: str) -> dict:
    req = urllib.request.Request(
        f"{server}/api/tokens/current/renew",
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "kiwoom-ops-digest/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("renew response is not an object")
    return data


@dataclass(frozen=True)
class RenewResult:
    """What the renewal call did.

    ``state`` is ``renewed`` (expiry moved out), ``not_due`` (more than 7 days
    left, nothing changed), ``no_expiry`` (a token that never expires),
    ``auth_failed`` (the server refused the token) or ``error`` (no config,
    network or server trouble, an unreadable answer). Only the HTTP status or
    an exception name goes into ``detail``, never the response body.
    """

    state: str
    expires_at: datetime | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.state in ("renewed", "not_due", "no_expiry")


def renew_token(
    *,
    config_path: str | None = None,
    post_renew: Callable[[str, str], dict] = _post_renew,
) -> RenewResult:
    """Ask the server to extend the CLI config's token. Never raises.

    The server's answer is ``{"expires_at": ..., "renewed": bool}`` for the
    same token; an empty ``expires_at`` means the token has no expiry.
    """

    try:
        server, token = load_cli_login(config_path)
    except (OSError, ValueError) as exc:
        return RenewResult("error", detail=f"CLI 설정을 읽지 못함 ({type(exc).__name__})")
    if not token:
        return RenewResult("error", detail="CLI 설정에 토큰이 없음")
    try:
        data = post_renew(server, token)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return RenewResult("auth_failed", detail=f"HTTP {exc.code}")
        return RenewResult("error", detail=f"HTTP {exc.code}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return RenewResult("error", detail=type(exc).__name__)

    raw = data.get("expires_at")
    if not raw:
        return RenewResult("no_expiry")
    try:
        expires = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return RenewResult("error", detail="만료 시각을 읽지 못함")
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return RenewResult("renewed" if data.get("renewed") is True else "not_due", expires_at=expires)


def renewal_finding(
    result: RenewResult,
    now: datetime,
    *,
    lookup: Callable[[], TokenStatus] | None = None,
) -> tuple[str, str] | None:
    """``(level, line)`` for the digest from a renewal call, or None to stay quiet.

    * renewed — ``info``: one line with the new expiry.
    * not due / no expiry — quiet, unless the expiry the server reports is
      already within 7 days (it should have renewed; graded by
      ``expiry_finding``). Warnings from 14 days out are noise while renewal
      works, because the server only renews from 7.
    * refused — ``alert``: the token is expired or revoked; renewing cannot
      bring it back.
    * any other failure — ``alert``, followed by what ``lookup`` (the token
      list) says about the expiry, if anything.
    """

    if result.state == "renewed":
        when = result.expires_at.astimezone(KST).strftime("%Y-%m-%d %H:%M")
        return ("info", f"Multica 클러스터 토큰 자동 연장됨 — 새 만료 {when} KST")
    if result.ok:
        if result.expires_at is None or result.expires_at - now > RENEW_WINDOW:
            return None
        return expiry_finding(TokenStatus("ok", expires_at=result.expires_at), now)
    if result.state == "auth_failed":
        return ("alert", f"Multica 토큰 연장 실패 ({result.detail}) — 서버가 토큰을 거절함(만료·폐기). "
                         "브리프·wrap 발화와 전달이 모두 실패한다. 새 토큰으로 교체 필요")
    line = f"Multica 토큰 연장 실패 ({result.detail})"
    if lookup is not None:
        try:
            known = expiry_finding(lookup(), now)
        except Exception as exc:  # the digest must still post
            known = ("warn", f"Multica 토큰 만료일 확인 실패 — {type(exc).__name__}")
        if known:
            line += f" · {known[1]}"
    return ("alert", line)


def token_expiry(
    *,
    config_path: str | None = None,
    get_tokens: Callable[[str, str], list[dict]] = _get_tokens,
) -> TokenStatus:
    """Look up the expiry of the token in the CLI config. Never raises."""

    try:
        server, token = load_cli_login(config_path)
    except (OSError, ValueError) as exc:
        return TokenStatus("error", detail=f"CLI 설정을 읽지 못함 ({type(exc).__name__})")
    if not token:
        return TokenStatus("error", detail="CLI 설정에 토큰이 없음")
    try:
        rows = get_tokens(server, token)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return TokenStatus("auth_failed", detail=f"HTTP {exc.code}")
        return TokenStatus("error", detail=f"HTTP {exc.code}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return TokenStatus("error", detail=type(exc).__name__)

    prefix = token[:TOKEN_PREFIX_LEN]
    mine = [row for row in rows if row.get("token_prefix") == prefix]
    if len(mine) != 1:
        return TokenStatus("unknown", detail="토큰 목록에서 이 토큰을 찾지 못함")
    raw = mine[0].get("expires_at")
    if not raw:
        return TokenStatus("ok")
    try:
        expires = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return TokenStatus("unknown", detail="만료 시각을 읽지 못함")
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return TokenStatus("ok", expires_at=expires)


def expiry_finding(status: TokenStatus, now: datetime) -> tuple[str, str] | None:
    """``(level, line)`` for the digest — ``alert`` or ``warn`` — or None to stay quiet.

    Warns from 14 days left, says "this week" from 7, alerts from 3 and once
    the server refuses the token. A token with no expiry and one with more than
    two weeks left say nothing.
    """

    if status.state == "auth_failed":
        return ("alert", f"Multica 로그인 실패 ({status.detail}) — 클러스터 토큰이 만료·폐기됨. "
                         "브리프·wrap 발화와 전달이 모두 실패한다. 새 토큰으로 교체 필요")
    if status.state in ("error", "unknown"):
        return ("warn", f"Multica 토큰 만료일 확인 실패 — {status.detail}")
    if status.expires_at is None:
        return None
    left = status.expires_at - now
    when = status.expires_at.astimezone(KST).strftime("%Y-%m-%d %H:%M")
    if left <= timedelta(0):
        return ("alert", f"Multica 클러스터 토큰 만료됨 ({when} KST) — 새 토큰으로 교체 필요")
    head = f"Multica 클러스터 토큰 만료 D-{left.days} ({when} KST)"
    if left <= timedelta(days=EXPIRY_ALERT_DAYS):
        return ("alert", f"{head} — 오늘 새 토큰으로 교체 필요 (자동 연장이 되지 않고 있음)")
    if left <= timedelta(days=EXPIRY_WARN_DAYS[1]):
        return ("warn", f"{head} — 이번 주 안에 교체 (자동 연장이 되지 않고 있음)")
    if left <= timedelta(days=EXPIRY_WARN_DAYS[0]):
        return ("warn", f"{head} — 만료 전에 교체 (자동 연장이 되지 않고 있음)")
    return None
