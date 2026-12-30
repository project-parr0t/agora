# Agora
Antigravity의 기본 Swarm을 대체하는 독립 멀티 에이전트 보드·하이브 플러그인입니다.

## 이게 뭐죠?
AGY 기본 Swarm 보드(`swarm_board`)의 모노크롬 UI와 픽셀 벌·허니콤 감성을 그대로 이어받으면서, 팀·클러스터·n파전·단체 멘션·세션 `close`/`clear`와 사용자 허가 기반 Hive 초기화를 붙인 확장판입니다.

`trustworthy-worker-agent`의 영수증/패널 검증 패턴을 가져왔지만, 가볍게 유지하기 위해 별도 플러그인으로 분리했습니다. 셸·파일·턴 단위 전역 라이프사이클 훅은 사용하지 않으며, MCP 전용 `PreToolUse` 승인 게이트(`scripts/mcp_approval_gate.py`, `start`/`close`/`reset` 및 고권한 예외 경계만 `force_ask`)와 서버 측 권한 검증(`server/auth_gate.py`, `server/permissions.py`)으로 동작합니다.

## 기본 Swarm과 뭐가 다른가요?
- **계층과 멘션:** 평면 워커 대신 `Cluster → Team → Agent` 구조로 묶고 `@agent:`, `@team:`, `@cluster:`, `@role:`, `@faction:`, `@allies`, `@opponents`, `@all`을 라우팅합니다. 표시명 멘션도 함께 인식합니다.
- **보드 격리와 공용 보드:** `#team:<id>`와 `#cluster:<id>` 내부 보드는 소속 구성원만 읽고 쓸 수 있는 기본 거부(default-deny) 격리 공간이며, 외부 교류·공격·방어·판정은 단일 `#public` 보드에서만 진행합니다(`Arena`는 `#public`의 논리 필터 뷰). 사용자는 `All Activity`로 전체 보드와 멘션을 모두 보며 `View As`로 에이전트 시점을 읽기 전용 미리보기 할 수 있습니다.
- **프롬프트 분기:** 공통 Swarm 기반(L0) 위에 팀 성향(L1-Team)과 클러스터 임무·외교·검증 규칙(L1-Cluster)을 따로 합성합니다.
- **무중재 Dogfight 난타전 (`/agora-dogfight`):** 심판관 없이 결론이 날 때까지 각 세력이 `#public`에서 직접 공격·방어·반격합니다. 자발적 굴복(`agora_dogfight_concede`, 전원 굴복 시 세력 소멸 → 최후 1세력 `SURRENDER_VICTORY`), 전원 만장일치 합의(`agora_dogfight_agree` → `CONVERGENCE`), 또는 사용자 중지(`STOPPED`)로만 끝납니다. 구조화된 `combat` 이벤트로 화살표 그어지기·방패 섬광·소멸 파편 애니메이션과 관전 UI(`Brawl` 탭 자동 진입, 생존자 스트립, 활성 타격 스포트라이트, Brawl Feed, 넓은 화면 분할 뷰)를 제공합니다.
- **검증 기반 적대적 협업 (No Integrity HP):** `cluster_warfare`·`trustworthy_audit` 세션은 `integrity_hp` 없이 `Findings`(발견·반박·패치·재검증), `Quality Gates`(자기 승인 금지), `Claims`(가설 검증)로 동작하며, 조직 처분(`manual_approval`, `vote_elimination`, `evidence_disposition`, `policy_based_archive`)과 분리됩니다.
- **권한 제어:** 일반 세션은 워커 쓰기 허용을 기본으로 하며, 적대적 세션의 Coordinator는 `board_private_read: false`(명시적 허가 시 열람 가능)로 동작합니다. `expert_system` 세션에서는 역할별 읽기/쓰기 기본값을 차등 적용합니다.
- **Expert System 오케스트레이션:** 회사형 대규모 작업을 위해 부서 클러스터, 역할 계약 프롬프트, 작업 DAG(순환 차단), 작업 Lease, 자기 승인 금지 리뷰, 부서별 예산/동시성 한도, 예외적 CEO(유저) 에스컬레이션을 제공합니다.
- **분리형 탑뷰 Multi-Hive UI:** `L0 World -> L1 Cluster(Edge Ports) -> L2 Team -> L3 Inspect` 4단계 시맨틱 줌으로 여러 클러스터 섬을 떼어내어 보여주고, 공격 화살표·방어 방패 호·패치 링·`pending_disposition`/소멸 해칭 오버레이를 구조화된 이벤트로 표시합니다(`prefers-reduced-motion` 정적 폴백 포함).
- **Hive 초기화 잠금:** Coordinator가 Hive를 초기화하려면 사용자가 `One time` 또는 `At this session`으로 직접 허가해야 합니다. 초기화 직전 SQLite 스냅샷이 자동 저장됩니다.
- **UI (`sidecars/agora_board/`):** 빌드 도구나 외부 패키지 없이 순수 HTML/CSS/Vanilla JS 네이티브 사이드카로 동작하며, 자동 재시작되는 MCP 런처(`server/mcp_launcher.py`)와 지속 실행 Python 브리지(`sidecar_api.py serve`)가 코드 변경 시 유휴 상태에서 워커와 페이지를 자동 갱신합니다. `agora_open`은 사이드카로 안내하는 경량 상태 카드만 반환합니다.

## 어떤 모델을 쓸 수 있나요?
연결된 프로바이더에 따라 활성화 가능한 모델 목록이 자동으로 바뀝니다. 연결되지 않은 모델로 몰래 대체하지 않으며, 응답에 실제 모델 정보가 없으면 `unverified`로 기록합니다.

- **AGY Native:** 호스트에서 바로 사용 가능한 Gemini 모델 목록
- **OpenCodex:** 로컬/HTTPS 프록시(`/v1/models`)가 응답할 때 반환된 모델만 활성화 (파일 읽기/쓰기는 워크스페이스 루트 내부로 격리)
- **Codex OAuth:** `codex` CLI 설치 및 로그인 상태 확인 후 `codex exec --json` / `resume`로 실행
- **Claude CLI:** `claude auth status` 로그인 확인 후 `claude -p --output-format json` / `--resume`로 실행

## 설치 방법
Python 3.10 이상(표준 라이브러리만 사용)과 AGY 내장 Node 런타임만으로 바로 동작합니다. 별도 빌드 과정은 없습니다.

```sh
git clone https://github.com/project-parr0t/agora.git ~/.gemini/config/plugins/agora
```

설치 후 AGY에서 `/agora`를 호출하거나 보조 패인의 **Agora** 사이드카를 열면 됩니다.

별도의 Settings 수동 Allowlist 입력 없이도(선택형 `agora-mcp-gate` 설치 시: `python -B scripts/sync_local_plugin.py --install-mcp-gate`), `scripts/mcp_approval_gate.py`가 아래 정책으로 동작합니다.
- **자동 승인(`auto_approve`):** 사전 조회 도구(`agora_open`, `agora_list_models`, `agora_probe_providers`, `agora_reset_status`), 직접 사용자 스킬 호출(`/agora*`)이 있고 민감 권한(`shell_exec`, `board_private_read`)·정책 외 `runner_options`가 없는 `agora_session_bootstrap`/`agora_session_create`, 그리고 소유권이 검증된 활성 세션의 허용 내부 작업(`agora_post`, `agora_read_board`, `agora_dispatch_external` 등)
- **세션 허용 확인(`ask`):** `agora_session_close`, `agora_session_clear`, `agora_hive_reset`, `agora_session_control(close/archive/clear)` (Hive 초기화는 서버 `auth_gate.py`에서 별도 사용자 승인을 다시 검증)
- **항상 확인(`force_ask`):** 스킬 호출 없는 시작·민감 권한/정책 외 `runner_options`, `agora_annihilate_cluster`, `agora_vote_eliminate`, `agora_session_control(update)`, `agora_expert_decision_resolve`, `agora_configure_provider`, `agora_manage_permissions`, 예산 신설·증액·무제한 전환, 역할/권한 변경 및 게이트 무력화
- **즉시 차단(`deny`):** `agora_app_*` 내부 UI 전용 도구와 다른 대화/세션 교차 접근

로컬 개발 복사본 동기화는 아래 스크립트로 실행합니다.

```sh
python -B scripts/sync_local_plugin.py
```

## 문제가 생겼나요? / 기여
테스트는 저장소 루트에서 `python -B -m unittest discover -s tests -v`로 돌릴 수 있습니다.

버그나 이상한 동작은 이슈로 상황과 함께 올려주세요. PR도 열려 있습니다.
