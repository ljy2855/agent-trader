"""Post-close check: day selection, CronJob grading, log parsing, verdict."""

import importlib
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "automation"))
pc = importlib.import_module("post_close_check")

KST = pc.KST


def _cronjob(name, schedule, last_scheduled=None, last_success=None, suspend=False):
    status = {}
    if last_scheduled:
        status["lastScheduleTime"] = last_scheduled
    if last_success:
        status["lastSuccessfulTime"] = last_success
    return {"metadata": {"name": name}, "spec": {"schedule": schedule, "suspend": suspend}, "status": status}


def _job(owner, start, *, succeeded=0, failed=0):
    return {
        "metadata": {"name": f"{owner}-1", "ownerReferences": [{"kind": "CronJob", "name": owner}]},
        "status": {"startTime": start, "succeeded": succeeded, "failed": failed},
    }


FRIDAY = date(2026, 11, 20)


# --- day selection ----------------------------------------------------------


def test_default_day_on_a_weekend_is_the_last_trading_day():
    sunday_night = datetime(2026, 11, 22, 22, 0, tzinfo=KST)
    assert pc.default_check_day(sunday_night) == FRIDAY


def test_default_day_waits_for_the_close_before_choosing_today():
    monday_noon = datetime(2026, 11, 23, 12, 0, tzinfo=KST)
    monday_evening = datetime(2026, 11, 23, 18, 0, tzinfo=KST)
    assert pc.default_check_day(monday_noon) == FRIDAY
    assert pc.default_check_day(monday_evening) == date(2026, 11, 23)


def test_session_hours_follow_the_regular_session():
    opens, closes = pc.session_hours(FRIDAY)
    assert (opens.hour, opens.minute, closes.hour, closes.minute) == (9, 0, 15, 30)


# --- cron schedules ---------------------------------------------------------


@pytest.mark.parametrize(
    "schedule,day,due",
    [
        ("45 15 * * 1-5", FRIDAY, True),
        ("45 15 * * 1-5", date(2026, 11, 22), False),  # Sunday
        ("*/10 9-15 * * 1-5", FRIDAY, True),
        ("21,36 15 1-7 12 *", FRIDAY, False),  # December 1-7 only
        ("21,36 15 1-7 12 *", date(2026, 12, 3), True),
        ("0 9 * * 0", date(2026, 11, 22), True),
        ("0 9 * * 7", date(2026, 11, 22), True),
    ],
)
def test_cron_due_on(schedule, day, due):
    assert pc.cron_due_on(schedule, day) is due


# --- CronJob grading --------------------------------------------------------


def test_cronjob_whose_last_run_that_day_succeeded_is_ok():
    item = _cronjob("journal", "45 15 * * 1-5", "2026-11-20T06:45:00Z", "2026-11-20T06:45:14Z")
    grade, text = pc.grade_cronjob(item, FRIDAY, [])
    assert grade == pc.OK
    assert "11-20 15:45" in text


def test_cronjob_without_a_run_that_day_is_an_alert():
    item = _cronjob("journal", "45 15 * * 1-5", "2026-11-19T06:45:00Z", "2026-11-19T06:45:14Z")
    grade, _ = pc.grade_cronjob(item, FRIDAY, [])
    assert grade == pc.ALERT


def test_cronjob_whose_last_run_has_no_success_is_an_alert():
    item = _cronjob("digest", "0 16 * * 1-5", "2026-11-20T07:00:00Z", "2026-11-19T07:00:10Z")
    grade, _ = pc.grade_cronjob(item, FRIDAY, [])
    assert grade == pc.ALERT


def test_cronjob_checked_after_a_later_run_says_the_day_is_no_longer_visible():
    item = _cronjob("digest", "0 16 * * 1-5", "2026-11-23T07:00:00Z", "2026-11-23T07:00:10Z")
    grade, text = pc.grade_cronjob(item, FRIDAY, [])
    assert grade == pc.INFO
    assert "expired" in text


def test_kept_failed_job_of_that_day_is_an_alert_even_if_a_later_one_succeeded():
    item = _cronjob("health", "*/10 9-15 * * 1-5", "2026-11-20T06:50:00Z", "2026-11-20T06:50:09Z")
    jobs = [
        _job("health", "2026-11-20T01:00:00Z", failed=1),
        _job("health", "2026-11-20T06:50:00Z", succeeded=1),
        _job("other", "2026-11-20T01:00:00Z", failed=1),
    ]
    grade, text = pc.grade_cronjob(item, FRIDAY, jobs)
    assert grade == pc.ALERT
    assert "1 failed" in text


def test_cronjob_not_due_that_day_is_information():
    item = _cronjob("trial", "21,36 15 1-7 12 *")
    assert pc.grade_cronjob(item, FRIDAY, [])[0] == pc.INFO


def test_suspended_cronjob_is_a_warning():
    item = _cronjob("brief", "40 8 * * 1-5", suspend=True)
    assert pc.grade_cronjob(item, FRIDAY, [])[0] == pc.WARN


# --- watcher log ------------------------------------------------------------


def _line(kst_clock, text, offset="+09:00"):
    return f"2026-11-20T{kst_clock}.123456789{offset} {text}"


def _http(clock, endpoint, status):
    phrase = "200 OK" if status == 200 else f"{status} null"
    return _line(clock, f'2026-11-20 00:00:00,000 INFO httpx: HTTP Request: POST https://api.example/api/dostk/{endpoint} "HTTP/1.1 {phrase}"')


def test_parse_keeps_only_that_days_lines_and_converts_to_kst():
    raw = [
        "2026-11-19T23:59:59.000000000+09:00 previous day",
        "2026-11-20T00:30:00.000000000Z utc line is 09:30 KST",
        "2026-11-20T23:59:00.000000000+09:00 same day",
        "not a kubelet line",
    ]
    kept = pc.parse_kubelet_lines(raw, FRIDAY)
    assert [line.text for line in kept] == ["utc line is 09:30 KST", "same day"]
    assert kept[0].at.hour == 9 and kept[0].at.minute == 30


def test_429_answered_by_the_same_endpoint_within_the_window_counts_as_retried():
    raw = [
        _http("10:00:00", "acnt", 429),
        _http("10:00:00", "mrkcond", 200),  # another endpoint does not count
        _http("10:00:01", "acnt", 200),
        _http("11:00:00", "mrkcond", 429),
        _http("11:00:05", "mrkcond", 200),  # too late
    ]
    opens, closes = pc.session_hours(FRIDAY)
    summary = pc.summarize_watcher_log(pc.parse_kubelet_lines(raw, FRIDAY), opens, closes)
    assert summary["rate_limited"] == 2
    assert summary["rate_limited_retried"] == 1
    assert summary["rate_limited_unrecovered"] == ["11:00:00 mrkcond"]
    assert summary["http_status_counts"]["acnt 429"] == 1


def test_a_refused_retry_that_gets_through_on_the_third_ask_counts_as_retried():
    # 11/23 10:58: a market read was refused, its retry 0.75 s later was
    # refused too, and the third ask 1.5 s after that was answered.
    raw = [
        _http("10:58:17", "mrkcond", 429),
        _http("10:58:18", "mrkcond", 429),
        _http("10:58:19", "mrkcond", 200),
        _http("10:58:19", "mrkcond", 200),
    ]
    opens, closes = pc.session_hours(FRIDAY)
    summary = pc.summarize_watcher_log(pc.parse_kubelet_lines(raw, FRIDAY), opens, closes)
    assert summary["rate_limited"] == 2
    assert summary["rate_limited_retried"] == 2
    assert summary["rate_limited_unrecovered"] == []


def test_three_refusals_in_a_row_mean_the_client_gave_up():
    raw = [
        _http("10:00:00", "mrkcond", 429),
        _http("10:00:01", "mrkcond", 429),
        _http("10:00:02", "mrkcond", 429),
        _http("10:00:02", "mrkcond", 200),  # the next read, not a retry
        _http("10:30:00", "acnt", 429),
        _http("10:30:01", "acnt", 500),  # answered, but not with the data
    ]
    opens, closes = pc.session_hours(FRIDAY)
    summary = pc.summarize_watcher_log(pc.parse_kubelet_lines(raw, FRIDAY), opens, closes)
    assert summary["rate_limited_retried"] == 0
    assert summary["rate_limited_unrecovered"] == [
        "10:00:00 mrkcond",
        "10:00:01 mrkcond",
        "10:00:02 mrkcond",
        "10:30:00 acnt",
    ]


def test_session_coverage_counts_minutes_with_any_read():
    raw = [_http(f"09:{minute:02d}:10", "sect", 200) for minute in range(0, 60)]
    opens, closes = pc.session_hours(FRIDAY)
    summary = pc.summarize_watcher_log(pc.parse_kubelet_lines(raw, FRIDAY), opens, closes)
    assert summary["session_minutes"] == 390
    assert summary["session_minutes_with_reads"] == 60


def test_open_tick_and_realtime_warnings_are_expected_but_others_are_not():
    raw = [
        _line("09:00:00", "2026-11-20 00:00:00,290 WARNING kiwoom.watcher: planner degraded: planner degraded — market_regime: 지수·등락 종목 수 불완전"),
        _line("09:00:00", "2026-11-20 00:00:00,709 WARNING kiwoom.watcher: cycle data path degraded (1 consecutive)"),
        _line("11:00:00", "2026-11-20 02:00:00,000 WARNING kiwoom.watcher: cycle data path degraded (1 consecutive)"),
        _line("15:45:26", "2026-11-20 06:45:26,103 WARNING kiwoom.watcher.realtime: realtime stream error (received 1000 (OK) Bye); reconnecting in 30s"),
        _line("12:00:00", "2026-11-20 03:00:00,000 ERROR kiwoom.watcher: tick failed"),
    ]
    opens, closes = pc.session_hours(FRIDAY)
    summary = pc.summarize_watcher_log(pc.parse_kubelet_lines(raw, FRIDAY), opens, closes)
    assert sum(summary["expected_warnings"].values()) == 3
    assert summary["warnings"] == {"kiwoom.watcher: cycle data path degraded (N consecutive)": 1}
    assert summary["errors"] == {"kiwoom.watcher: tick failed": 1}
    assert summary["realtime_drops"] == 1


# --- rotated kubelet log files ----------------------------------------------


def _cri(kst_clock, text, stream="stderr", tag="F", day="2026-11-20"):
    return f"{day}T{kst_clock}.123456789+09:00 {stream} {tag} {text}"


def test_cri_lines_become_kubectl_lines_and_split_lines_are_joined():
    raw = [
        _cri("10:00:00", "one"),
        _cri("10:00:01", "long ", tag="P"),
        _cri("10:00:01", "stdout line", stream="stdout"),
        _cri("10:00:02", "line", tag="F"),
        "not a log line",
    ]
    assert pc.parse_cri_lines(raw) == [
        "2026-11-20T10:00:00.123456789+09:00 one",
        "2026-11-20T10:00:01.123456789+09:00 stdout line",
        "2026-11-20T10:00:01.123456789+09:00 long line",
    ]


def test_rotated_log_files_skip_the_current_file_and_ones_rotated_long_before_the_day():
    listing = (
        '<a href="0.log">0.log</a> <a href="0.log.20261120-130303">x</a> '
        '<a href="0.log.20261119-020000.gz">x</a> <a href="0.log.20261110-090000.gz">x</a>'
    )
    since = datetime(2026, 11, 20, tzinfo=KST)
    assert pc.rotated_log_files(listing, since) == ["0.log.20261120-130303", "0.log.20261119-020000.gz"]


def test_rotated_logs_are_read_newest_first_until_one_starts_before_the_day():
    # 11/27: the kubelet rotated the watcher's log at 13:03, so `kubectl logs`
    # began at 13:03 and the check counted 147 of 390 session minutes.
    import gzip

    files = {
        "0.log.20261120-130303": "\n".join([
            _cri("09:00:00", "older file ends here"),
            _cri("13:02:55", "last line before rotation"),
        ]).encode(),
        "0.log.20261120-090000.gz": gzip.compress("\n".join([
            _cri("23:00:00", "previous day", day="2026-11-19"),
            _cri("08:59:59", "just before the first file"),
        ]).encode()),
        "0.log.20261119-210000.gz": b"never read",
    }
    read = []

    def fetch(name):
        read.append(name)
        return files[name]

    since = datetime(2026, 11, 20, tzinfo=KST)
    lines, done = pc.read_rotated_logs(list(files), fetch, since)
    assert done == read == ["0.log.20261120-130303", "0.log.20261120-090000.gz"]
    assert [line.text for line in pc.parse_kubelet_lines(lines, FRIDAY)] == [
        "just before the first file", "older file ends here", "last line before rotation",
    ]


def test_session_coverage_counts_the_rotated_file_too():
    rotated = [_cri(f"{9 + m // 60:02d}:{m % 60:02d}:10", 'x httpx: HTTP Request: POST https://api.example/api/dostk/sect "HTTP/1.1 200 OK"')
               for m in range(0, 243)]
    current = [_http(f"{9 + m // 60:02d}:{m % 60:02d}:10", "sect", 200) for m in range(243, 390)]
    lines, _ = pc.read_rotated_logs(["0.log.20261120-130303"], lambda name: "\n".join(rotated).encode(),
                                    datetime(2026, 11, 20, tzinfo=KST))
    opens, closes = pc.session_hours(FRIDAY)
    summary = pc.summarize_watcher_log(pc.parse_kubelet_lines(lines + current, FRIDAY), opens, closes)
    assert summary["session_minutes_with_reads"] == 390



# --- does the current log file reach back to the start of the day? ---------

MIDNIGHT = datetime(2026, 11, 20, tzinfo=KST)


def test_current_file_that_begins_before_the_day_covers_it():
    assert pc.current_log_covers(_line("08:00:00", "x").replace("2026-11-20", "2026-11-19"), MIDNIGHT, None)


def test_current_file_of_a_container_started_that_day_covers_it():
    started = datetime(2026, 11, 20, 8, 59, 50, tzinfo=KST)
    assert pc.current_log_covers(_line("09:00:01", "boot"), MIDNIGHT, started)


def test_current_file_opened_by_a_rotation_that_day_does_not_cover_it():
    # 11/27: the watcher ran since 11/16 and the kubelet rotated its log at 13:03.
    started = datetime(2026, 11, 16, 20, 0, tzinfo=KST)
    assert not pc.current_log_covers(_line("13:03:03", "x"), MIDNIGHT, started)


def test_empty_or_unreadable_head_does_not_cover_the_day():
    assert not pc.current_log_covers(None, MIDNIGHT, None)
    assert not pc.current_log_covers("not a log line", MIDNIGHT, None)


def _pod(started="2026-11-16T11:00:00Z"):
    return {
        "metadata": {"name": "w-1", "namespace": "tools", "uid": "u1", "annotations": {}},
        "spec": {"nodeName": "n1", "containers": [{"name": "watcher"}]},
        "status": {"containerStatuses": [{"name": "watcher", "state": {"running": {"startedAt": started}}}]},
    }


class _FakeKube(pc.Kube):
    """``kubectl`` answers for ``pod_logs``: the head and tail of the current file, and nodes/proxy."""

    def __init__(self, head, rotated=None):
        super().__init__("kubectl", "tools")
        self.head, self.rotated, self.raw_paths = head, rotated, []

    def _run(self, args, timeout=120):
        if any(a.startswith("--limit-bytes=") for a in args):
            return self.head
        return self.head + "\n" + _line("15:30:00", "last")

    def raw_bytes(self, path):
        self.raw_paths.append(path)
        if self.rotated is None:
            raise RuntimeError('nodes "n1" is forbidden: cannot get resource "nodes/proxy"')
        if path.endswith("/"):
            return b'<a href="0.log.20261120-130303">x</a>'
        return self.rotated.encode()


def test_pod_logs_skip_nodes_proxy_when_the_current_file_covers_the_day():
    kube = _FakeKube(head=_line("23:00:00", "x").replace("2026-11-20", "2026-11-19"))
    lines, notes = kube.pod_logs(_pod(), MIDNIGHT)
    assert kube.raw_paths == [] and notes == []
    assert len(lines) == 2


def test_pod_logs_without_nodes_proxy_warn_from_what_time_they_count():
    kube = _FakeKube(head=_line("13:03:03", "x"))
    _, notes = kube.pod_logs(_pod(), MIDNIGHT)
    assert [grade for grade, _ in notes] == [pc.WARN]
    assert "current file begins 11-20 13:03:03" in notes[0][1] and "nodes/proxy" in notes[0][1]


def test_pod_logs_with_nodes_proxy_still_read_the_rotated_file():
    kube = _FakeKube(head=_line("13:03:03", "x"), rotated=_cri("09:00:00", "morning"))
    lines, notes = kube.pod_logs(_pod(), MIDNIGHT)
    assert notes == [(pc.INFO, "w-1: also read rotated log 0.log.20261120-130303")]
    assert lines[0].endswith(" morning")


# --- a pod started after the session has no log of it ----------------------

CLOSES = datetime(2026, 11, 20, 15, 30, tzinfo=KST)


def test_pods_all_started_after_the_close_say_when():
    # 12/06 23:44 deploy, 12/04 checked afterwards: the new pod has none of that day.
    pods = [_pod("2026-11-22T14:44:00Z"), _pod("2026-11-22T14:50:00Z")]
    assert pc.started_after_session(pods, CLOSES) == datetime(2026, 11, 22, 23, 44, tzinfo=KST)


def test_a_pod_started_before_the_close_or_of_unknown_start_is_not_a_restart_gap():
    after = _pod("2026-11-22T14:44:00Z")
    assert pc.started_after_session([_pod("2026-11-16T11:00:00Z"), after], CLOSES) is None
    assert pc.started_after_session([_pod("2026-11-20T03:00:00Z")], CLOSES) is None  # 12:00, mid-session
    unknown = _pod()
    unknown["status"]["containerStatuses"][0]["state"] = {"waiting": {"reason": "ContainerCreating"}}
    assert pc.started_after_session([unknown, after], CLOSES) is None
    assert pc.started_after_session([], CLOSES) is None


class _FakeWatcherKube(pc.Kube):
    """``check_watcher``'s reads: watcher pods, ``/state``, ``/ledger`` and the pods' log lines."""

    def __init__(self, pod_started, state_started, last_tick=None, lines=()):
        super().__init__("kubectl", "tools")
        self.pod = _pod(pod_started)
        self.state = {"started_at": state_started, "last_tick_at": last_tick, "mode": "live", "execute_orders": True}
        self.lines = list(lines)

    def json(self, *args):
        return {"items": [self.pod]}

    def raw(self, service_port, path):
        if path.startswith("/ledger"):
            return {"storage_safety": {"state": "local"}, "unresolved_count": 0, "recent": []}
        return self.state

    def pod_logs(self, pod, since):
        return self.lines, []


def _watcher_findings(kube):
    report = pc.Report(FRIDAY)
    opens, closes = pc.session_hours(FRIDAY)
    pc.check_watcher(kube, report, opens, closes)
    return report


def test_watcher_replaced_after_the_session_is_a_warning_that_says_what_was_not_counted():
    kube = _FakeWatcherKube("2026-11-22T14:44:00Z", "2026-11-22T23:44:05+09:00",
                            lines=[_line("23:00:00", "x").replace("2026-11-20", "2026-11-22")])
    report = _watcher_findings(kube)
    assert pc.ALERT not in [f.grade for f in report.findings]
    assert report.verdict == "주의"
    log = [f for f in report.findings if f.section == "watcher-log" and f.grade == pc.WARN]
    assert len(log) == 1
    assert "11-22 23:44:00" in log[0].text and "minutes with Kiwoom reads" in log[0].text
    assert "429" in log[0].text and "errors" in log[0].text
    ticks = [f for f in report.findings if f.text.startswith("ticks of 2026-11-20 not checked")]
    assert [f.grade for f in ticks] == [pc.WARN] and "11-22 23:44:05" in ticks[0].text


def test_watcher_that_ran_through_the_day_with_no_log_is_still_an_alert():
    kube = _FakeWatcherKube("2026-11-16T11:00:00Z", "2026-11-16T20:00:00+09:00",
                            last_tick="2026-11-19T15:29:00+09:00")
    report = _watcher_findings(kube)
    alerts = [f.text for f in report.findings if f.grade == pc.ALERT]
    assert "no tick on 2026-11-20 (last tick 2026-11-19 15:29:00+09:00)" in alerts
    assert "session minutes with Kiwoom reads 0/390" in alerts


def test_watcher_restarted_mid_session_is_still_an_alert_for_the_missing_minutes():
    lines = [_http(f"{hour}:{minute:02d}:10", "sect", 200) for hour in (12, 13, 14) for minute in range(60)]
    kube = _FakeWatcherKube("2026-11-20T03:00:00Z", "2026-11-20T12:00:05+09:00",
                            last_tick="2026-11-20T15:29:30+09:00", lines=lines)
    report = _watcher_findings(kube)
    grades = {f.text: f.grade for f in report.findings}
    assert grades["watcher restarted during the session at 12:00:05"] == pc.WARN
    assert grades["session minutes with Kiwoom reads 180/390 (that day's log starts 12:00:10)"] == pc.ALERT


class _FakeIngressKube(pc.Kube):
    def __init__(self, pod_started, lines=()):
        super().__init__("kubectl", "tools")
        self.pod, self.lines = _pod(pod_started), list(lines)

    def pods(self, namespace, deployment):
        return [self.pod]

    def pod_logs(self, pod, since):
        return self.lines, []


def test_ingress_replaced_after_the_session_does_not_pass_as_zero_empty_responses():
    report = pc.Report(FRIDAY)
    pc.check_ingress(_FakeIngressKube("2026-11-22T14:44:00Z"), report, "edge", "ingress")
    assert [(f.grade, f.text.split(":")[0]) for f in report.findings] == [
        (pc.WARN, "no ingress log of 2026-11-20's session")]

    report = pc.Report(FRIDAY)
    pc.check_ingress(_FakeIngressKube("2026-11-16T11:00:00Z"), report, "edge", "ingress")
    assert [f.grade for f in report.findings] == [pc.OK]


# --- ingress, ledger, agents, verdict ---------------------------------------


def test_empty_mcp_responses_are_picked_from_the_ingress_log():
    raw = [
        _line("15:41:42", '192.0.2.1 - - [x] "POST /mcp HTTP/1.1" 200 0 "-" "-" 1 "router" "http://svc:8000" 11ms'),
        _line("15:41:43", '192.0.2.1 - - [x] "POST /mcp HTTP/1.1" 200 1197 "-" "-" 2 "router" "http://svc:8000" 36ms'),
        _line("15:41:44", '192.0.2.1 - - [x] "GET /api/dashboard HTTP/1.1" 200 0 "-" "-" 3 "router" "http://svc:8000" 5ms'),
    ]
    hits = pc.empty_mcp_responses(pc.parse_kubelet_lines(raw, FRIDAY))
    assert hits == ["15:41:42 (11ms)"]


def test_ledger_day_intents_filter_by_trading_day():
    ledger = {"recent": [{"trading_day": "2026-11-20", "state": "FILLED"}, {"trading_day": "2026-11-19"}]}
    assert pc.ledger_day_intents(ledger, FRIDAY) == [{"trading_day": "2026-11-20", "state": "FILLED"}]


def _probe(**overrides):
    probe = {
        "codex_current": "1.1.0-linux",
        "codex_releases": ["1.0.0-linux", "1.1.0-linux"],
        "daemon_codex_path": "/home/u/.codex/packages/standalone/releases/1.1.0-linux/bin/codex",
        "daemon_codex_version": "codex-cli 1.1.0",
        "daemon_codex_path_exists": True,
        "daemon_processes": ["1 Sat Nov 14 18:00:00 2026 multica daemon start --foreground"],
        "issues": [{"identifier": "X-1", "title": "wrap", "status": "in_review", "runs": [{"status": "completed"}]}],
    }
    probe.update(overrides)
    return probe


def _grades(probe):
    report = pc.Report(FRIDAY)
    pc.grade_agent_host(report, probe)
    return [f.grade for f in report.findings]


def test_agent_host_in_step_is_ok():
    assert pc.ALERT not in _grades(_probe()) and pc.WARN not in _grades(_probe())


def test_daemon_on_an_older_codex_than_current_is_a_warning():
    probe = _probe(daemon_codex_path="/home/u/.codex/packages/standalone/releases/1.0.0-linux/bin/codex",
                   daemon_codex_version="codex-cli 1.0.0")
    assert pc.WARN in _grades(probe)


def test_daemon_codex_binary_removed_is_an_alert():
    assert pc.ALERT in _grades(_probe(daemon_codex_path_exists=False))


def test_failed_agent_run_is_an_alert():
    issues = [{"identifier": "X-2", "title": "brief", "status": "todo", "runs": [{"status": "failed", "error": "quota"}]}]
    assert pc.ALERT in _grades(_probe(issues=issues))


def test_failed_issue_search_is_a_warning_not_a_clean_pass():
    probe = _probe(issues=[], issue_search_error="The Multica service is temporarily unavailable (server error).")
    assert _grades(probe).count(pc.WARN) == 1


def test_failed_run_lookup_is_a_warning_not_a_clean_pass():
    issues = [{"identifier": "X-3", "title": "wrap", "status": "in_review", "runs": [], "runs_error": "server error"}]
    grades = _grades(_probe(issues=issues))
    assert pc.WARN in grades and grades.count(pc.OK) == 1  # the one OK is the codex check


def test_agent_host_probe_retries_a_transient_multica_failure(tmp_path):
    # A fake multica that fails its first call and answers afterwards; the
    # probe should retry instead of recording an error.
    calls = tmp_path / "calls"
    fake = tmp_path / "multica"
    fake.write_text(
        "#!/bin/sh\n"
        f"n=$(cat {calls} 2>/dev/null || echo 0); echo $((n+1)) > {calls}\n"
        "if [ \"$n\" = 0 ]; then echo 'temporarily unavailable' >&2; exit 1; fi\n"
        "if [ \"$2\" = search ]; then echo '{\"issues\": [{\"identifier\": \"X-1\", \"title\": \"wrap\", \"status\": \"done\"}]}';\n"
        "else echo '[{\"status\": \"completed\"}]'; fi\n"
    )
    fake.chmod(0o755)
    probe_src = pc.AGENT_HOST_PROBE.replace("time.sleep(3)", "pass")
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    done = subprocess.run([sys.executable, "-", "2026-11-20", "project"], input=probe_src,
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    probe = json.loads(done.stdout)
    assert "issue_search_error" not in probe
    assert probe["issues"] == [{"identifier": "X-1", "title": "wrap", "status": "done",
                                "runs": [{"status": "completed", "error": None, "started_at": None, "completed_at": None}]}]


def test_verdict_is_the_worst_grade():
    report = pc.Report(FRIDAY)
    assert report.verdict == "정상"
    report.add(pc.INFO, "s", "note")
    assert report.verdict == "정상"
    report.add(pc.WARN, "s", "warn")
    assert report.verdict == "주의"
    report.add(pc.ALERT, "s", "alert")
    assert report.verdict == "이상"


def test_local_agent_host_runs_the_probe_without_ssh():
    argv = pc.agent_host_command("local", date(2026, 12, 21), "proj")
    assert argv == [sys.executable, "-", "2026-12-21", "proj"]
    remote = pc.agent_host_command("agent-host", date(2026, 12, 21), "")
    assert remote[0] == "ssh" and remote[-1] == "python3 - 2026-12-21 ''"


def test_self_audit_alerts_on_a_forbidden_command(tmp_path):
    rollout = tmp_path / "rollout-1.jsonl"
    rollout.write_text(json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "command": ["/bin/bash", "-lc", "kubectl -n tools delete pod x"]}}}) + "\n")
    report = pc.Report(date(2026, 12, 21))
    pc.check_rollout_audit(report, [str(tmp_path / "rollout-*.jsonl")])
    assert report.verdict == "이상"
    assert "kubectl delete pod" in report.findings[0].text


def test_self_audit_without_a_rollout_is_not_a_pass(tmp_path):
    report = pc.Report(date(2026, 12, 21))
    pc.check_rollout_audit(report, [str(tmp_path / "missing-*.jsonl")])
    assert report.verdict == "주의"


# --- API server certificate expiry (2026-12-27 control-plane expiry) ---------


def _tlv(tag, body):
    if len(body) < 0x80:
        return bytes([tag, len(body)]) + body
    size = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(size)]) + size + body


def _der_cert(not_before, not_after, *, version=True, filler=b""):
    """A certificate's DER up to its validity: enough for ``certificate_not_after``."""

    tbs = b"".join([
        _tlv(0xA0, _tlv(0x02, b"\x02")) if version else b"",
        _tlv(0x02, b"\x01\x23"),
        _tlv(0x30, _tlv(0x06, b"\x2a\x86\x48\xce\x3d\x04\x03\x02")),
        _tlv(0x30, _tlv(0x31, _tlv(0x30, _tlv(0x06, b"\x55\x04\x03") + _tlv(0x0C, b"test" + filler)))),
        _tlv(0x30, not_before + not_after),
    ])
    return _tlv(0x30, _tlv(0x30, tbs) + _tlv(0x30, b"") + _tlv(0x03, b"\x00"))


def test_not_after_reads_utctime_and_generalizedtime():
    der = _der_cert(_tlv(0x17, b"261228121800Z"), _tlv(0x17, b"271228121800Z"))
    assert pc.certificate_not_after(der) == datetime(2027, 12, 28, 12, 18, tzinfo=timezone.utc)
    # Dates from 2050 on are GeneralizedTime; v1 certificates have no version field;
    # a long issuer pushes the lengths into the long form.
    der = _der_cert(_tlv(0x17, b"491231000000Z"), _tlv(0x18, b"20510102030405Z"),
                    version=False, filler=b"x" * 300)
    assert pc.certificate_not_after(der) == datetime(2051, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    # RFC 5280: a two-digit year from 50 is 19YY.
    der = _der_cert(_tlv(0x17, b"500101000000Z"), _tlv(0x17, b"991231235959Z"))
    assert pc.certificate_not_after(der).year == 1999


def test_not_after_refuses_what_is_not_a_certificate():
    with pytest.raises(ValueError):
        pc.certificate_not_after(b"\x30\x05\x02\x01")
    with pytest.raises(ValueError):
        pc.certificate_not_after(_tlv(0x30, _tlv(0x31, b"")))


def test_cert_expiry_grades_at_thirty_and_seven_days():
    now = datetime(2026, 12, 29, 16, 40, tzinfo=KST)

    def grade(**delta):
        return pc.grade_cert_expiry(now + timedelta(**delta), now)

    assert grade(days=364)[0] == pc.OK
    assert grade(days=30, minutes=1)[0] == pc.OK
    assert grade(days=30) == (pc.WARN, "API server certificate expires 2027-01-28 16:40 KST "
                                        "(30 days left): schedule the control-plane renewal")
    assert grade(days=7, minutes=1)[0] == pc.WARN
    assert grade(days=7)[0] == pc.ALERT
    assert grade(hours=3)[0] == pc.ALERT
    expired = grade(days=-2)
    assert expired[0] == pc.ALERT and "expired at 2026-12-27" in expired[1]


def test_api_server_endpoint_from_the_kubeconfig_url():
    assert pc.api_server_endpoint("https://cp.example:6443") == ("cp.example", 6443)
    assert pc.api_server_endpoint("https://10.0.0.1") == ("10.0.0.1", 443)
    with pytest.raises(ValueError):
        pc.api_server_endpoint("http://cp.example:8080")


def test_cert_check_needs_only_the_server_url_and_a_handshake():
    class FakeKube:
        def api_server(self):
            return "https://cp.example:6443", "kubernetes"

    seen = []

    def fetch(host, port, server_name):
        seen.append((host, port, server_name))
        return _der_cert(_tlv(0x17, b"261228121800Z"), _tlv(0x17, b"270104121800Z"))

    report = pc.Report(date(2026, 12, 29))
    pc.check_api_server_cert(FakeKube(), report, datetime(2026, 12, 29, 16, 40, tzinfo=KST), fetch=fetch)
    assert seen == [("cp.example", 6443, "kubernetes")]
    assert [(f.grade, f.section) for f in report.findings] == [(pc.ALERT, "control-plane")]
    assert report.verdict == "이상"
    assert report.data["api_server_cert_not_after"] == "2027-01-04T12:18:00+00:00"


def test_certificate_is_read_from_a_real_handshake_even_when_expired(tmp_path):
    # A local TLS server with an expired self-signed certificate: the check
    # must read its date, not fail verification.
    import socket
    import ssl
    import threading

    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "test")])
    not_after = datetime(2026, 12, 27, 5, 38, tzinfo=timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(not_after - timedelta(days=365)).not_valid_after(not_after)
            .sign(key, hashes.SHA256()))
    (tmp_path / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "k.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")

    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def serve():
        conn, _ = listener.accept()
        try:
            with server_ctx.wrap_socket(conn, server_side=True):
                pass
        except (ssl.SSLError, OSError):
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        der = pc.fetch_server_certificate("127.0.0.1", port, timeout=5)
    finally:
        thread.join(5)
        listener.close()
    assert pc.certificate_not_after(der) == not_after
    assert pc.grade_cert_expiry(not_after, datetime(2026, 12, 28, 9, 0, tzinfo=KST))[0] == pc.ALERT


# --- 2026-12-30 first Multica shadow run -------------------------------------

def test_empty_trading_project_is_a_warning_not_an_empty_list():
    # The agent host's daemon drops MULTICA_* keys from custom env, so the
    # script ran with no project and listed no issues without a word.
    report = pc.Report(FRIDAY)
    pc.grade_agent_host(report, _probe(issues=[]), project="")
    texts = [f.text for f in report.findings if f.grade == pc.WARN]
    assert any("no Multica trading project" in t for t in texts)


def test_trading_day_with_no_issues_is_a_warning():
    report = pc.Report(FRIDAY)
    pc.grade_agent_host(report, _probe(issues=[]), project="trading")
    assert any("found no issue" in f.text for f in report.findings if f.grade == pc.WARN)


def test_project_falls_back_to_ops_trade_project(monkeypatch):
    seen = {}
    monkeypatch.delenv("MULTICA_PROJECT", raising=False)
    monkeypatch.setenv("OPS_TRADE_PROJECT", "trading")
    monkeypatch.setattr(pc, "check_agent_host", lambda report, host, project: seen.setdefault("p", project))
    for name in ("check_cronjobs", "check_watcher", "check_dashboard"):
        monkeypatch.setattr(pc, name, lambda *a, **k: None)
    pc.main(["--date", "2026-12-30", "--agent-host", "local", "--skip-dashboard"])
    assert seen["p"] == "trading"


def test_mac_project_still_wins(monkeypatch):
    seen = {}
    monkeypatch.setenv("MULTICA_PROJECT", "mac")
    monkeypatch.setenv("OPS_TRADE_PROJECT", "other")
    monkeypatch.setattr(pc, "check_agent_host", lambda report, host, project: seen.setdefault("p", project))
    for name in ("check_cronjobs", "check_watcher", "check_dashboard"):
        monkeypatch.setattr(pc, name, lambda *a, **k: None)
    pc.main(["--date", "2026-12-30", "--agent-host", "local", "--skip-dashboard"])
    assert seen["p"] == "mac"


def _seoul_cronjob(name, schedule, **kw):
    item = _cronjob(name, schedule, **kw)
    item["spec"]["timeZone"] = "Asia/Seoul"
    return item


def test_cronjob_whose_first_slot_is_still_ahead_is_not_a_miss():
    day = date(2026, 12, 30)
    now = datetime(2026, 12, 30, 16, 31, tzinfo=KST)
    grade, text = pc.grade_cronjob(_seoul_cronjob("kiwoom-post-close-discord", "35 16 * * 1-5",
                                                  last_scheduled="2026-12-29T07:35:00Z",
                                                  last_success="2026-12-29T07:35:12Z"), day, [], now=now)
    assert grade == pc.INFO and "pending" in text and "16:35" in text


def test_cronjob_past_its_first_slot_is_still_graded():
    day = date(2026, 12, 30)
    now = datetime(2026, 12, 30, 16, 40, tzinfo=KST)
    grade, _ = pc.grade_cronjob(_seoul_cronjob("kiwoom-post-close-discord", "35 16 * * 1-5",
                                               last_scheduled="2026-12-29T07:35:00Z"), day, [], now=now)
    assert grade == pc.ALERT
    # Checking an earlier day grades as before, whatever the clock.
    grade, text = pc.grade_cronjob(_seoul_cronjob("kiwoom-post-close-discord", "35 16 * * 1-5",
                                                  last_scheduled="2026-12-29T07:35:00Z"), date(2026, 12, 29), [],
                                   now=now)
    assert grade == pc.ALERT and "no success" in text


def test_first_time_of_a_multi_slot_schedule():
    assert pc.cron_first_time_on("30 16,17 * * 1-5", date(2026, 12, 30)).strftime("%H:%M") == "16:30"
    assert pc.cron_first_time_on("*/10 9-15 * * 1-5", date(2026, 12, 30)).strftime("%H:%M") == "09:00"
    assert pc.cron_first_time_on("30 16 * * 1-5", date(2026, 12, 27)) is None  # Sunday


def test_failed_ticks_are_counted_once_each_from_the_tick_line():
    day = date(2026, 12, 30)
    raw = [
        "2026-12-30T09:00:00.354+09:00 2026-12-30 00:00:00,354 WARNING kiwoom.watcher: planner degraded: "
        "planner degraded — market_regime: 지수·등락 종목 수 불완전",
        "2026-12-30T10:00:15.934+09:00 2026-12-30 01:00:15,934 WARNING kiwoom.watcher: planner failed (1 consecutive)",
        "2026-12-30T10:00:15.935+09:00 2026-12-30 01:00:15,935 ERROR kiwoom.watcher: watcher tick failed: "
        "ETF 배분을 위한 계좌 조회 불완전 — ReadTimeout",
        "2026-12-30T10:00:15.936+09:00 Traceback (most recent call last):",
        "2026-12-30T10:00:15.937+09:00 ValueError: ETF 배분을 위한 계좌 조회 불완전 — ReadTimeout",
    ]
    lines = pc.parse_kubelet_lines(raw, day)
    opens, closes = pc.session_hours(day)
    summary = pc.summarize_watcher_log(lines, opens, closes)
    assert summary["tick_failures"] == ["10:00:15 ReadTimeout"]


def test_pending_uses_the_cronjobs_own_zone():
    # A UTC schedule "35 7 * * 1-5" is 16:35 KST too: pending at 16:31 KST,
    # missed at 16:40 KST when there was no run.
    item = _cronjob("utc-job", "35 7 * * 1-5", last_scheduled="2026-12-29T07:35:00Z",
                    last_success="2026-12-29T07:35:12Z")
    day = date(2026, 12, 30)
    grade, text = pc.grade_cronjob(item, day, [], now=datetime(2026, 12, 30, 16, 31, tzinfo=KST))
    assert grade == pc.INFO and "pending" in text and "16:35 KST" in text
    grade, _ = pc.grade_cronjob(item, day, [], now=datetime(2026, 12, 30, 16, 40, tzinfo=KST))
    assert grade == pc.ALERT


def test_day_it_does_not_run_is_not_due_whatever_the_clock():
    item = _seoul_cronjob("kiwoom-post-close-discord", "35 16 * * 1-5")
    sunday = date(2027, 1, 3)
    grade, text = pc.grade_cronjob(item, sunday, [], now=datetime(2027, 1, 3, 12, 0, tzinfo=KST))
    assert grade == pc.INFO and "not due" in text
