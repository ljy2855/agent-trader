"""What the CronJobs need to know about the Multica sign-in they run under.

Every CronJob that talks to Multica runs the CLI with one saved login (a
personal access token in the CLI's ``config.json``). On 2026-12-29 that token
reached the end of its 90-day life: the pre-open gate failed three times in
twenty seconds and the forwarder posted "the autopilot did not fire" and
reported success, because a failed ``multica`` call looked the same to it as an
empty result. This module holds the two pieces the scripts share:

* ``redact`` / ``looks_like_auth_failure`` — say why a CLI call failed without
  ever repeating a credential the error text might carry.
* ``token_expiry`` — read the expiry of the token the CLI is using from
  ``GET /api/tokens`` so the daily digest can warn before it runs out. It only
  reads; renewing is left to a person on purpose.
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
        return ("alert", f"{head} — 오늘 새 토큰으로 교체 필요 (자동 갱신 없음)")
    if left <= timedelta(days=EXPIRY_WARN_DAYS[1]):
        return ("warn", f"{head} — 이번 주 안에 교체 (자동 갱신 없음)")
    if left <= timedelta(days=EXPIRY_WARN_DAYS[0]):
        return ("warn", f"{head} — 만료 전에 교체 (자동 갱신 없음)")
    return None
