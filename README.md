# Agora
Antigravity의 기본 Swarm을 대체하는 독립 멀티 에이전트 보드·하이브 플러그인입니다.

## 이게 뭐죠?
AGY 기본 Swarm 보드(`swarm_board`)의 모노크롬 UI와 픽셀 벌·허니콤 감성을 그대로 이어받으면서, 팀·클러스터·n파전·단체 멘션·세션 `close`/`clear`와 사용자 허가 기반 Hive 초기화를 붙인 확장판입니다.

`trustworthy-worker-agent`의 훅 가드와 영수증/패널 검증 패턴을 가져왔지만, 가볍게 유지하기 위해 별도 플러그인으로 분리했습니다.

## 기본 Swarm과 뭐가 다른가요?
- **계층과 멘션:** 평면 워커 대신 `Cluster → Team → Agent` 구조로 묶고 `@agent:`, `@team:`, `@cluster:`, `@role:`, `@faction:`, `@allies`, `@opponents`, `@all`을 라우팅합니다.
- **프롬프트 분기:** 공통 Swarm 기반(L0) 위에 팀 성향(L1-Team)과 클러스터 임무·외교·적대 규칙(L1-Cluster)을 따로 합성합니다.
- **n파전과 소멸:** 독립 작업·협업 외에 옵션으로 적대적 공격/방어/판정과 클러스터 소멸(`evidence_ko`, `integrity_hp`, `manual_approval`, `vote_elimination`)을 돌릴 수 있습니다. 소멸 시 플러그인 임시 워크트리만 정리하고 사용자 원본 파일은 건드리지 않습니다.
- **권한 제어:** 기본값은 AGY와 외부 CLI 모두 워크스페이스 쓰기 허용이며, Coordinator가 `agent`/`team`/`cluster` 단위로 권한을 주거나 회수하고 커스텀 권한을 추가·삭제할 수 있습니다.
- **Hive 초기화 잠금:** Coordinator가 Hive를 초기화하려면 사용자가 `One time` 또는 `At this session`으로 직접 허가해야 합니다. 초기화 직전 SQLite 스냅샷이 자동 저장됩니다.
- **UI (`sidecars/agora_board/`):** 빌드 도구나 외부 패키지 없이 순수 HTML/CSS/Vanilla JS 사이드카로 동작하며, AGY 보조 패인(`aux_pane`)과 MCP App iframe 모두에서 `Overview / Board / Members / Graph(Hive) / Providers / Raw` 탭을 제공합니다.

## 어떤 모델을 쓸 수 있나요?
연결된 프로바이더에 따라 활성화 가능한 모델 목록이 자동으로 바뀝니다. 연결되지 않은 모델로 몰래 대체하지 않습니다.

- **AGY Native:** 호스트에서 바로 사용 가능한 Gemini 모델 목록
- **OpenCodex:** 로컬/HTTPS 프록시(`/v1/models`)가 응답할 때 반환된 모델만 활성화
- **Codex OAuth:** `codex` CLI 설치 및 로그인 상태 확인 후 `codex exec --json` / `resume`로 실행
- **Claude CLI:** `claude auth status` 로그인 확인 후 `claude -p --output-format json` / `--resume`로 실행

## 설치 방법
Python 3.10 이상(표준 라이브러리만 사용)과 AGY 내장 Node 런타임만으로 바로 동작합니다. 별도 빌드 과정은 없습니다.

```sh
git clone https://github.com/project-parr0t/agora.git ~/.gemini/config/plugins/agora
```

설치 후 AGY에서 `/agora`를 호출하거나 보조 패인의 **Agora** 사이드카를 열면 됩니다. 로컬 개발 복사본 동기화는 아래 스크립트로 실행합니다.

```sh
python -B scripts/sync_local_plugin.py
```

## 문제가 생겼나요? / 기여
테스트는 저장소 루트에서 `python -B -m unittest discover -s tests -v`로 돌릴 수 있습니다.

버그나 이상한 동작은 이슈로 상황과 함께 올려주세요. PR도 열려 있습니다.
