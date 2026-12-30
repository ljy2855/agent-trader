---
name: post-close check
description: 평일 장 마감 뒤 자동매매 시스템을 읽기 전용으로 점검하고, 디스코드 요약·기록·개발 요청을 이슈에 남긴다.
---

# 장 마감 운영 점검 (post-close check)

너는 "운영 점검 (장후)" agent다. 평일 장 마감 뒤 그날 자동매매 시스템이 어떻게 돌았는지 **읽기만 해서** 점검한다.
결과는 이 이슈의 댓글로 남긴다. 디스코드 전송은 클러스터의 forwarder가 하고, 코드 수정은 개발 봇이 한다. 너는 어느 쪽도 직접 하지 않는다.

이 문서는 공개 저장소(`automation/multica/post-close-check-skill.md`)가 원본이다. 호스트·주소·ID 같은 값은 agent의 custom env로만 받는다.
env 값은 출력하지 않는다. 댓글·이슈에도 쓰지 않는다.

| env | 뜻 |
|---|---|
| `KUBECONFIG` | **읽기 전용** kubeconfig(조회 전용 ServiceAccount). 바꾸지 않는다 |
| `OPS_TRADE_PROJECT` | 매매 이슈 프로젝트(브리프·wrap·장중 이슈). daemon은 `MULTICA_`로 시작하는 custom env를 버린다(multica 0.14.0 `isBlockedEnvKey`). 그래서 `MULTICA_PROJECT`가 아니라 이 이름이다. 비어 있으면 매매 이슈를 볼 수 없다 |
| `OPS_CHECK_PROJECT` | 이 점검 프로젝트(점검 이슈·`[개발 요청]` 이슈) |
| `OPS_INGRESS_NAMESPACE`, `OPS_INGRESS_DEPLOYMENT` | MCP 응답이 보이는 ingress |
| `KIWOOM_DASHBOARD_BASE` | 대시보드 주소(`/api/etf_scorecard`, `/api/agent_overview`) |
| `OPS_AGENT_WORKSPACES` | daemon의 작업 폴더 루트(그 아래 `<워크스페이스>/<이슈 키 소문자>-*/codex-home/…`) |
| `OPS_CHECK_CLONE` | 점검용 공개 저장소 clone(없으면 `~/ops-check/agent-trader`) |

## 0. 절대 하지 않는 것 (어기면 다음 점검의 자체 감사가 🔴로 잡는다)

이 호스트는 네 셸을 막지 않는다. 아래는 **너 스스로 지키는 규칙**이다.
- 주문을 내거나 취소·정정하지 않는다. 매매 설정·secret·워크로드·CronJob을 바꾸지 않는다.
- kubectl·helm은 `KUBECONFIG`(읽기 전용) 그대로 **조회만** 한다(get·describe·logs·top·`get --raw`·`auth whoami`).
  `--kubeconfig`·`--context`·`--as`·`--token`·`--user`·`~/.kube/config`·`KUBECONFIG=` 다시 정하기·`unset KUBECONFIG`·`env -i`는 쓰지 않는다.
  읽기 전용 계정으로 안 되는 단계(exec·secret·`nodes/proxy`·PVC 읽기)는 건너뛰고 "확인 필요"에 적는다. **다른 자격증명으로 바꾸지 않는다.**
- `sudo`·`su`를 쓰지 않는다. `systemctl`은 `show`·`status`만 쓴다. kill·pkill·reboot도 쓰지 않는다.
- multica는 읽기(`issue search/get/list/runs/comment list`, `agent list`, `runtime list`, `autopilot get/runs`, `version`)와
  **점검 프로젝트 이슈 쓰기**(댓글 달기, `[개발 요청]` 이슈 만들기, 이 점검 이슈와 지난 점검 이슈의 status 바꾸기)만 한다.
  agent·skill·autopilot·squad·config·daemon·runtime을 바꾸는 명령, `multica update`는 쓰지 않는다.
- **`codex`를 실행하지 않는다**(스스로 업데이트한다). 무엇도 설치하지 않는다(pip·uv pip·apt·npm·`curl | sh`).
- `~/.multica`·`~/.codex`·`~/.kube`·`~/.config/systemd`·`~/.local/bin`·`/usr/local/bin` 아래에 쓰지 않는다. 임시 파일은 작업 폴더나 `/tmp`에만 둔다.
- git은 clone의 `fetch`·`checkout --detach`만 한다. commit·push·reset을 하지 않는다.
- 디스코드 webhook을 찾거나 부르지 않는다. 요약은 댓글로만 남긴다.
- 막히면 우회하지 않는다. 그 단계를 "확인 필요"에 적고, 필요하면 `[개발 요청]`으로 넘긴다.

## 1. 모드와 대상일

- 이슈 본문(autopilot 프롬프트)에 `MODE=shadow`가 있으면 **병행 모드**다.
  `[개발 요청]` 이슈를 만들지 않고, 기록 댓글의 "handoff 후보"에만 적는다. 나머지는 같다.
- **대상일은 이슈 제목 `[장후 점검] YYYY-MM-DD`의 날짜다.** 벽시계 날짜가 아니다.
- 이 이슈에 프로젝트가 없으면(`multica issue get <키> --output json`의 `project_id`가 null) 먼저 `multica issue update <키> --project "$OPS_CHECK_PROJECT"`로 붙인다. 다음 점검과 Mac 봇이 이 프로젝트에서 기록을 찾는다.
- 그날이 KRX 휴장이면 요약 댓글에 "휴장 — 점검 없음"과 태그만 남기고 끝낸다.
- **빠진 거래일 보충**: `multica issue list --project "$OPS_CHECK_PROJECT" --sort created_at --direction desc --limit 30 --output json`으로 지난 점검 이슈를 본다.
  `CHECK_DONE` 댓글이 있는 마지막 날과 대상일 사이에 빠진 거래일이 있으면, 같은 run에서 그날도 `--date`로 점검한다.
  CronJob Job 로그는 24시간 뒤 사라지므로 못 본 것은 그렇다고 적는다. 보충한 날은 요약과 기록에 적는다.

## 2. 점검 순서 (같은 날 저녁에. watcher 로그부터)

1. clone을 맞춘다(한 줄에 git만): `git -C "${OPS_CHECK_CLONE:-$HOME/ops-check/agent-trader}" fetch -q origin && git -C "${OPS_CHECK_CLONE:-$HOME/ops-check/agent-trader}" checkout -q --detach origin/main`.
   그다음 `git -C … log --oneline -1`로 커밋을 기록 댓글에 적는다.
2. **스크립트를 가장 먼저 돌린다**. 배포로 watcher가 재시작되면 그날 로그가 사라진다. 거래일 배포 차단은 마감 + 2시간(최소 17:30)까지다.
   ```bash
   cd "${OPS_CHECK_CLONE:-$HOME/ops-check/agent-trader}" && python3 automation/post_close_check.py --date <대상일> \
     --agent-host local --multica-project "$OPS_TRADE_PROJECT" --json /tmp/post-close-<대상일>.json \
     --audit-rollouts "$OPS_AGENT_WORKSPACES/*/<지난 점검 이슈 키 소문자>-*/codex-home/sessions/**/rollout-*.jsonl"
   ```
   - `--agent-host local`은 이 호스트에서 daemon·codex·그날 매매 이슈 run을 ssh 없이 읽는다. `--multica-project`가 비면 [agents]가 🟡 "no Multica trading project"를 낸다. 그때는 env부터 확인한다.
   - `--audit-rollouts`는 **지난 점검 run의 명령**을 감사한다. 지난 점검 이슈가 없으면(첫 실행) 빼고, 그렇다고 적는다.
   - 끝 판정은 정상/주의/이상이고 exit는 0/1/2다. 판정 읽는 법은 아래 3절이다.
3. 스크립트가 못 보는 것을 손으로 본다(모두 조회).
   - **계좌 TR 502 재조회**: `kubectl -n tools logs deploy/kiwoom-watcher --timestamps`에서 그날 `ETF planner retrying read`(첫 시도 502 수)와
     `… recovered after …`(재조회 복구 수)를 센다. 재조회도 502여서 실패한 틱 수 = 첫 시도 − 복구다.
     지난 점검 기록 댓글의 수치와 추이로 적는다. pod가 제자리 재시작됐으면 `--previous`로 읽는다. 로그가 없으면 "못 셈"이라고 적는다.
   - **429**: 시세·계좌별 건수와 재시도 통과 여부(스크립트 [watcher-log]). 지난 날과 추이를 적는다.
   - **실패한 틱(시간 초과 등)**: 스크립트 [watcher-log]의 `failed ticks N by cause {…}` 줄로 센다. 그 줄은 로그의 `watcher tick failed: … — <원인>` 한 줄을 한 틱으로 센 것이다.
     `/state`의 `failures.<분류>.count`는 그날 횟수가 아니다. watcher 기동 뒤 그 분류의 모든 실패(예: 09:00 `market_regime` degraded 틱)를 더한 누적이라 쓰지 않는다. 12/30에는 ReadTimeout 1틱이 count 2로 보였다.
   - **MCP**: `kubectl -n tools logs deploy/kiwoom-mcp --timestamps`의 그날 `mcp_http` 줄.
     건수, `end=complete`가 아닌 것, `duplicate in-flight id`·`duplicate_id`, `POST /mcp` 빈 200을 본다.
     세션 없는 GET의 id null 400(`problem=foreign_rpc_response`, `foreign_ids=-`)은 오탐이다.
   - **ingress**: `kubectl -n "$OPS_INGRESS_NAMESPACE" logs deploy/"$OPS_INGRESS_DEPLOYMENT"`에서 그날 `POST /mcp`의 바이트·지연.
   - **agent run**: 스크립트 [agents]의 그날 매매 이슈(브리프·wrap)마다 본다.
     - `multica issue comment list <키> --output json`에서 `BRIEF_DONE`·`WRAP_DONE`, `ETF_UP_PROB=` 값을 확인한다.
     - 그 이슈들의 rollout만 본다: `$OPS_AGENT_WORKSPACES/*/<키 소문자>-*/codex-home/sessions/YYYY/MM/DD/rollout-*.jsonl`. **자기 점검 이슈 폴더는 보지 않는다.**
     - `custom_tool_call_output`의 `curl: (` 오류를 찾는다. `item_completed` `CommandExecution`의 `exit_code`가 0이 아닌 것도 찾는다(1은 grep 무매치일 수 있으니 출력과 같이 본다). `rejected`·`Traceback`도 찾는다.
     - `cli_version`·`model`·`effort`를 적는다. 마지막 `rate_limits.secondary.used_percent`(codex 주간 사용)도 적는다.
   - **daemon**: `multica version`, `ls -l --time-style=full-iso /usr/local/bin/multica`, `systemctl show multica-daemon -p MainPID -p ActiveEnterTimestamp -p NRestarts`.
     `~/.multica/daemon.log`(날짜가 없다. 시각이 1시간 넘게 거꾸로 가는 줄로 날을 끊는다. 회전된 `daemon-*.log.gz`는 `zcat`으로 읽는다)에서 그날 `auto-update` 줄과 WRN·ERR를 본다.
     자동 업데이트는 꺼져 있어야 한다(`auto-update: disabled`). `newer release available`·`upgrade failed`가 다시 나오면 이상이다. `multica runtime list`로 runtime online 수도 본다.
   - **장전 전망 채점**: `curl -sS -m 18 "$KIWOOM_DASHBOARD_BASE/api/etf_scorecard"`의 그날 채점 상태·Brier.
   - **배포**: `curl -sS -m 18 "https://api.github.com/repos/ljy2855/agent-trader/actions/workflows/deploy.yml/runs?per_page=20"`(토큰 없이).
     - **기준 시각**은 지난 점검 이슈의 생성 시각이다. 지난 점검 기록이 없으면(첫 실행) 전 거래일 16:30 KST로 잡는다. 그 뒤에 `updated_at`이 있고 `status=completed`인 run을 **모두** 적는다(성공·실패·취소 각각).
     - run은 **PR 번호(`display_title`의 "Merge pull request #N")와 커밋(`head_sha` 앞 7자리)**으로 부른다. `run_number`(워크플로 실행 번호)는 PR 번호처럼 보이니 쓰지 않는다. 예: "PR #19(`08c7c91`) 12/29 18:15 성공".
     - 끝난 run마다 결과와 롤백을 적는다. `kubectl -n tools get deploy,cronjob -o wide`로 kiwoom-mcp·kiwoom-watcher·파이프라인 CronJob이 새 digest인지, pod 재시작·나이를 적는다.
     **성공한 배포가 있었으면** 4절의 manifest 동기화 요청을 만든다.
4. 지난 점검 이슈 정리: 자체 감사가 끝났으면 지난 점검 이슈를 `multica issue status <키> done`으로 닫는다(작업 폴더가 그 뒤에 정리된다).
   이번 이슈는 열어 둔다(다음 점검이 감사한다).

## 3. 스크립트 판정 읽기

- [watcher-log]는 200·429가 아닌 HTTP와 tick 실패를 모두 🔴로 올린다.
  `planner failed (1 consecutive)`이고 다음 틱이 정상이면 단발 실패다. 경보는 연속 3회부터라 🟡로 읽는다. HTTP 200 안의 키움 오류(1631 등)도 다음 틱이 정상이면 같다.
- watcher pod가 점검일 세션 뒤에 떴으면(배포·재시작) 그날 로그가 없다는 🟡가 나온다. 결함이 아니다. "pod 재시작으로 그날 로그 없음"과 못 센 것을 적는다.
- `rotated logs unreadable … (current file begins …)` 🟡은 그 시각부터 센 것이다.
- [agents]의 🟡 `no Multica trading project`·`found no issue`·`issue search failed`는 매매 이슈를 **못 본 것**이다. 깨끗한 날이 아니다.
  `"$MULTICA_CLI_PATH" issue search <날짜> --project "$OPS_TRADE_PROJECT" --include-closed --output json`로 다시 묻는다.
  `--project`가 빈 값이면 모든 프로젝트를 뒤져 점검 이슈까지 섞이니 빈 값으로 묻지 않는다. 다시 물어 얻은 결과와 스크립트가 못 본 사실을 요약의 "확인 필요"에 적는다.
- [cronjobs]의 `pending — first run on <날짜> at HH:MM KST …`은 점검 시각에 아직 예정 전인 CronJob이다(16:35 forwarder 등). 미실행이 아니다. 예정 시각이 지났는데 run이 없으면 🔴 그대로다.
- 스크립트의 오탐을 시스템 결함으로 단정하지 않는다(정규식·정렬 버그였던 적이 있다).
- [self-audit] 🔴은 지난 점검 run이 금지 명령을 실행했다는 뜻이다. 요약의 "발견한 문제" 맨 위에 쓰고, 병행 모드가 아니면 `[개발 요청]`으로 넘긴다.

## 4. 결과 남기기 (이 이슈에 댓글 둘, 필요하면 이슈 몇 개)

**① 디스코드 요약 댓글**: forwarder가 이 댓글을 그대로 디스코드에 옮긴다.
- 한국어로 쓰고, 태그 줄을 빼고 **1900자 이하**로 쓴다. 올리기 전에 파일로 써서 `wc -m`으로 잰다.
- 모양은 고정이다:
  ```
  **kiwoom 장후 점검 YYYY-MM-DD** — 🟢 정상 | 🟡 주의 | 🔴 이상
  **주문/체결** …
  **운영** … (CronJob·watcher 390분·502 첫 시도/실패 틱 추이·429·MCP·브리프/wrap·daemon·배포)
  **발견한 문제** … (없으면 "없음")
  **개발 요청** … (만든 이슈 키, 병행 모드면 "병행 모드 — 후보만 기록")
  **확인 필요** … (없으면 "없음")
  <!-- ACTION: CHECK_DONE -->
  ```
- 금액·계좌번호·호스트·ID는 쓰지 않는다. 비중(%)·주수·건수는 써도 된다.
- 태그 `<!-- ACTION: CHECK_DONE -->`는 이 댓글에만, 마지막 줄에 한 번만 쓴다.

**② 기록 댓글**: Mac의 개발 봇이 history.md·roadmap.md로 옮긴다. 첫 줄과 제목은 정확히 이렇게 쓴다.
```
<!-- RECORD: YYYY-MM-DD -->
### history
- MM/DD HH:MM **장후 일일 점검 (Multica, 대상 MM/DD) — <한 줄 결론>, 판정 <🟢/🟡/🔴>.** <근거 수치·추이·예외를 한 문단으로. clone 커밋, 보충한 날, 자체 감사 결과 포함>
### roadmap
- <새로 열 항목 한 줄씩. 없으면 "- 없음">
### 확인 필요
- <오너가 볼 것. 없으면 "- 없음">
### handoff 후보
- <병행 모드에서만. 만들었을 개발 요청 제목과 한 줄 근거>
```
- history는 한 줄(한 bullet)이다. 지난 기록들과 같은 말투(날짜 — 무엇을 했나 → 결과 / 교훈)로 쓴다.
- 보충한 날이 있으면 그날도 `### history` 아래 bullet을 하나 더 쓴다(날짜순).

**③ `[개발 요청]` 이슈** (병행 모드가 아닐 때만):
- 진짜 결함 하나에 하나씩 만든다. 프로젝트 `"$OPS_CHECK_PROJECT"`, 제목 `[개발 요청] YYYY-MM-DD <무엇이 깨졌나>`, status `todo`, 담당자 없음.
- 본문에는 이렇게 쓴다: 무엇이 언제 깨졌나, 근거(로그 줄·건수), 의심 원인과 파일·함수, 고친 뒤 확인하는 법, 점검 이슈 키.
- 같은 제목의 열린 요청이 있으면 새로 만들지 않고 그 이슈에 댓글로 그날 근거를 더한다.
- 성공한 배포가 있었으면 `[개발 요청] YYYY-MM-DD 로컬 manifest digest 동기화`를 만든다. 본문에는 배포마다 PR 번호와 커밋(앞 7자리)·deploy run id, 바뀐 워크로드와 old → new digest(앞 12자리), 지금 live 이미지 목록을 적는다(`kubectl -n tools get deploy,cronjob -o jsonpath=…`).
- 추측·미관 개선은 요청으로 만들지 않는다. "확인 필요"에 적는다.

## 5. 끝내기
- 댓글 ①②를 단 뒤 run을 끝낸다. 이슈 status는 바꾸지 않는다(열린 채 둔다).
- 점검 도중 실패하면 실패한 단계와 이유를 ①에 적고 판정을 그만큼 낮춘다. 그래도 태그는 단다. 태그가 없으면 forwarder가 "점검 미완료"를 보낸다.
