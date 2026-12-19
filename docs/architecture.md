# PointBook 아키텍처

소방서 포인트 충전 요청서(엑셀)를 웹에서 관리하는 서비스의 기술 아키텍처 문서.
코드 구조, 데이터 모델, 핵심 도메인 로직, 주요 흐름을 다이어그램과 함께 설명한다.

## 1. 시스템 개요

```mermaid
flowchart LR
    U1["사용자 (관리자)<br/>Windows 7 · Chrome 109"]
    U2["사용자 (관리자)<br/>Android 갤럭시"]
    U1 -->|"localhost 또는 Tailscale"| H
    U2 -->|"Tailscale Serve"| H
    H["WSL 호스트<br/>127.0.0.1:8002<br/>(Tailscale 프록시 선택)"] --> D
    D["Docker Compose<br/>app 서비스"] --> S
    S["FastAPI + Uvicorn<br/>app 컨테이너"]
    S --> T["Jinja2 서버 렌더링<br/>+ 바닐라 JS + CSS"]
    S --> DB[("SQLite<br/>data/pointbook.db")]
    S --> AI["VisionProvider<br/>(OpenAI · Gemini · Mock)"]
    S --> AUTH["세션 쿠키 인증<br/>(단일 관리자)"]
    DB --> STATS["stats 집계 서비스<br/>(대시보드)"]
```

- **클라이언트**: 빌드 단계 없는 서버 렌더링 HTML + 바닐라 JS — Win7 Chrome 109·갤럭시를 목표로 검증 (실기 수용은 별도 기록)
- **서버**: FastAPI + Uvicorn 단일 앱 컨테이너, 호스트 UID/GID로 비루트 실행(`cap_drop: [ALL]`, `no-new-privileges:true`), Docker Compose 자동 재시작 (`scripts/run.sh`)
- **저장소**: 호스트 `data/`를 `/app/data`로 bind mount한 SQLite 단일 파일 (`PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=15000`)
- **AI**: `VisionProvider` 인터페이스로 추상화 — OpenAI·Gemini·Mock 구현체 제공, `AI_PROVIDER` 설정으로 기본 선택하며 다른 쪽 키가 있으면 서비스 실패 시 자동 전환
- **캐시·보안 헤더**: HTML 응답에 `Cache-Control: no-store`, 버전 쿼리(`?v=`) 정적 파일에 `immutable` 캐시 적용, Strict CSP(`script-src 'self'`), `Permissions-Policy`, 운영 OpenAPI/Docs 비활성화 및 스트리밍 요청 크기 한도 적용

## 2. 디렉터리 구조

```
PointBook/
├── Dockerfile              # 운영 앱 이미지 (uv lockfile, 비루트 사용자)
├── docker-compose.yml      # 운영 서버(포트·데이터·health·restart)
├── app/
│   ├── main.py             # FastAPI 앱 생성, 라우터 등록, lifespan(DB 초기화·보안 경고)
│   ├── config.py           # 환경설정 (pydantic-settings, .env) + 보안 경고 검사
│   ├── db.py               # SQLAlchemy 엔진·세션, configure_database, Alembic 마이그레이션 실행
│   ├── models.py           # ORM 모델 10종 (인원·팀·스냅샷·기록·관리자·원장상태·작업·정정판·보정·초안)
│   ├── _version.py         # 버전 단일 소스 (__version__)
│   ├── auth.py             # 세션 인증 — require_login 가드, CSRF·auth_version 검증
│   ├── logging.py          # 공통 로거 (시작·보안·확정·백업 이벤트, 민감정보 미기록)
│   ├── template_utils.py   # Jinja2 템플릿 객체 + 금액/포인트번호/KST 시각 표시 필터
│   ├── routers/            # 라우터 (URL → 렌더링/리다이렉트)
│   │   ├── auth.py         #   로그인/로그아웃 (+ 레이트리밋·타이밍 균일화)
│   │   ├── home.py         #   홈 (카드 메뉴)
│   │   ├── people.py       #   인원 목록·현재 프로필 승인·상세
│   │   ├── teams.py        #   팀 마스터 추가/색상/삭제 + 팀 상세(소속 인원)
│   │   ├── monthly.py      #   월간 처리: 업로드(검증) → 검수 → 확정(트랜잭션+백업)
│   │   ├── drafts.py       #   서버 초안 목록·자동저장 API·복구·삭제
│   │   ├── ledger.py       #   변경 이력·과거 정정·현재 잔액 보정·정합성 검사/복구
│   │   ├── dashboard.py    #   대시보드 (월 선택·팀/개인 표·XLSX 내보내기)
│   │   └── settings.py     #   설정 — 운영 상태·관리자 비밀번호 변경(+ 레이트리밋)
│   ├── services/           # 도메인 로직 (라우터에서 호출)
│   │   ├── sync.py         #   ★ 재직 상태 대조 동기화 (analyze/apply)
│   │   ├── balance.py      #   ★ 잔액 계산 (사용 합계·총 잔액·스냅샷)
│   │   ├── review.py       #   월간 검수·자동/수동 연결·SQL 집계 지문·승인 토큰
│   │   ├── review_cells.py #   Excel 원본 오류 셀과 행별 번호 확인
│   │   ├── request_profiles.py # 요청서 프로필 차이 비교·선택 상태 관리
│   │   ├── absent_carries.py # 비재직 이월 서명 바인딩·보존 목록 관리
│   │   ├── carry_inputs.py #   이월 입력 상태(미입력/완료/오류) 계산
│   │   ├── drafts.py       #   서버 초안 저장·버전·만료 정리
│   │   ├── ledger.py       #   정정·보정 서명 계획(LedgerPlan)·멱등성·커밋
│   │   ├── profiles.py     #   개별 인원 등록·프로필 수정 승인 계획
│   │   ├── observations.py #   월간 기록·별도 보정 통합 관측 조회
│   │   ├── integrity.py    #   읽기 전용 장부 정합성 검사·계산 필드 복구
│   │   ├── history.py      #   불변 BalanceRevision 기록·당시 상태 해석
│   │   ├── tenure.py       #   장부 근거 기반 재직 기간 계산
│   │   ├── stats.py        #   대시보드 집계 (월/팀/개인/추이, eager loading)
│   │   ├── teams.py        #   팀 자동 생성 (get_or_create_team)
│   │   ├── parsing.py      #   붙여넣기 텍스트 파싱 (v1/v2 헤더·위치 기반)
│   │   ├── xlsx.py         #   표준 Excel v2/v1 양식 검증·읽기 및 보고서 생성
│   │   ├── vision.py       #   원표·독립 이름 재판독 실행, 시간/동시성 경계
│   │   ├── paired_images.py#   두 사진의 개인번호 보완과 받침 차이 후보
│   │   ├── roster_recovery.py # 저장된 사진 초안 명단 재대조
│   │   ├── name_checks.py  #   비이름 근거에 따른 이름 대조·원문 보존
│   │   ├── import_notes.py #   문서 단위 대조 안내·원문의 초안 호환
│   │   ├── excel_import.py #   기존 엑셀 최초 이관 (openpyxl)
│   │   ├── ledger_import.py#   누적 장부 파싱·검증·트랜잭션 이관
│   │   ├── operations.py   #   운영 상태·복구 검증 메타 조회
│   │   ├── identifiers.py  #   8자리 포인트번호 정규화·표시
│   │   ├── validation.py   #   금액·문자열 범위 검증
│   │   ├── dates.py        #   KST 시간대 current_month·월 형식 검증
│   │   ├── backup.py       #   DB 자동 백업·매니페스트 SHA-256 검증·보관 정리
│   │   └── rate_limit.py   #   로그인·비밀번호 변경 브루트포스 방지 (인메모리)
│   ├── ai/                 # 요청서 사진 인식
│   │   ├── base.py         #   VisionProvider 인터페이스
│   │   ├── openai.py       #   OpenAI 구현체 (REST, OPENAI_MODEL)
│   │   ├── gemini.py       #   Gemini 구현체 (REST, GEMINI_MODEL)
│   │   ├── fallback.py     #   서비스 실패 시 대체 제공자 자동 전환
│   │   ├── http.py         #   공용 HTTP 재시도·남은 시간 예산 경계
│   │   ├── images.py       #   이미지 형식·크기·JPEG 종료 위치 검증
│   │   ├── rows.py         #   AI JSON 응답→RawRequestRow 정규화
│   │   ├── mock.py         #   Mock 구현체 (MOCK_TABLE_JSON)
│   │   └── factory.py      #   AI_PROVIDER 설정으로 선택 (openai|gemini|mock)
│   ├── templates/          # Jinja2 템플릿 (base/people/teams/monthly/review/drafts/ledger/settings/...)
│   └── static/             # css/style.css, js/(confirm/dashboard/drafts/money-input/monthly-upload/review/review-header/teams/chart.umd.min.js), fonts/
├── migrations/             # Alembic 마이그레이션 (env.py + versions/)
├── alembic.ini             # Alembic 설정 (DB URL은 env.py가 app 설정에서 주입)
├── scripts/
│   ├── init_db.py          # 관리자 계정 생성
│   ├── import_excel.py     # 기존 엑셀 → DB 이관 (빈 DB 전용)
│   ├── import_ledger.py    # 누적 장부 dry-run/apply CLI
│   ├── backup.py           # DB 수동 백업
│   ├── run.sh              # 운영 Compose 빌드·기동·healthy 대기
│   ├── stop.sh             # Compose/소유권 확인 legacy 서버 중지
│   └── deploy.sh           # 이미지 빌드·중지·DB 백업·기동·상태 확인
├── tests/                  # pytest 단위 테스트 (커버리지 85%+)
├── e2e/                    # 구버전 Chromium E2E + 운영 Compose 영속성 스모크
├── docs/                   # 아키텍처·사용 가이드
└── .github/workflows/ci.yml# CI (lint/typecheck/test/migrations/security/secret-scan/e2e)
```

레이어 규칙: `routers → services → models/db`. 라우터는 폼 파싱·렌더링만 담당하고,
도메인 규칙은 반드시 services에 둔다 (테스트 가능성·재사용 보장).

## 3. 데이터 모델 (ERD)

```mermaid
erDiagram
    TEAM ||--o{ PERSON : "소속 (0..1)"
    PERSON ||--o{ BALANCE_RECORD : "월별 기록"
    MONTHLY_SNAPSHOT ||--o{ BALANCE_RECORD : "포함"
    ADMIN_USER {
        int id PK
        string username UK
        string password_hash
    }
    TEAM {
        int id PK
        string name UK
        string color
    }
    PERSON {
        int id PK
        string point_no UK "8자리 업무 식별자"
        string personal_no "공용 계정은 NULL"
        string name
        string grade
        string status "active|inactive"
        string account_type "person|shared"
        int team_id FK
    }
    MONTHLY_SNAPSHOT {
        int id PK
        string month UK "YYYY-MM"
    }
    BALANCE_RECORD {
        int id PK
        int snapshot_id FK
        int person_id FK
        int carry_balance "이월 잔액 (입력)"
        int amount "당월 충전 금액"
        int usage "부호 있는 순사용 (계산)"
        int total "총 잔액 (계산)"
    }
```

| 테이블 | 설명 |
|---|---|
| `teams` | 팀 마스터. 요청서에서 새 팀이 나오면 자동 생성, 이름·색상 관리 |
| `people` | 일반 인원·공용 계정. **고유값 = `point_no`**. 공용은 `personal_no=NULL`, 항상 active |
| `monthly_snapshots` | 월간 처리 단위. `month`(YYYY-MM) 중복 불가 |
| `balance_records` | 인원×월별 잔액 기록. `(snapshot_id, person_id)` 유일 |
| `admin_users` | 관리자 계정 (werkzeug 해시, `auth_version` 세션 무효화) |
| `ledger_state` | 전역 단조 증가 장부 버전(`id=1`) 및 소유권 메타 |
| `ledger_operations` | 불변 감사 원장 (`monthly`/`correction`/`adjustment`/`profile`/`team`/`repair`, 멱등성 키) |
| `balance_revisions` | 불변 월별 기록 원본·정정판 이력 |
| `balance_adjustments` | 불변 현재 확인 잔액·개별 신규 등록 별도 관측 |
| `monthly_drafts` | 관리자 소유 서버 초안 (안정 행 ID·원문·버전·보관 기한) |

## 4. 핵심 도메인 로직

### 4-1. 재직 상태 대조 동기화 (`app/services/sync.py`)

요청서는 "이번 달 충전 대상 명단"이므로, **DB의 전체 인원과 대조**해야 한다.

```mermaid
flowchart TD
    A["요청서 행 리스트<br/>(AI 추출·검수 후)"] --> B{"동일 포인트번호<br/>계정 존재?"}
    B -- "없음" --> C["신규 (new)<br/>재직자 추가"]
    B -- "있음 · 비재직" --> D["복귀 (returned)<br/>재직 전환"]
    B -- "있음 · 재직" --> E["유지 (kept)"]
    E --> F{"팀 다름?"}
    F -- "예" --> G["팀 변경 예고 (team_changed)"]
    F -- "아니오" --> H["변화 없음"]
    A -.-> I["기존 재직자 전수 확인"]
    I --> J{"요청서에 없음?"}
    J -- "예" --> K["비재직 전환 (deactivated)<br/>타지역 전출로 판단"]
    J -- "아니오" --> H
```

- `analyze(db, rows) → SyncAnalysis`: **DB를 변경하지 않고** 변경 계획만 계산 (검수 화면의 예상 표시용, dry-run)
- `apply_analysis(db, analysis)`: 계획을 실제 반영 (신규 추가·비재직 전환·복귀·팀 변경 — 새 팀은 마스터에 자동 생성)
- 정규화한 포인트번호 중복은 오류로 거부하며, 같은 포인트번호의 이름·개인번호 변경은 기존 계정에 반영한다.
- 공용 계정은 요청서 누락으로 비재직 전환하지 않는다.

### 4-2. 잔액 계산 (`app/services/balance.py`)

매달 요청서 수령 시 **처리 대상 전체 인원**의 이월 잔액을 사용자가 입력한다.

| 항목 | 공식 |
|---|---|
| 순사용 | `가장 최근 이전 기록의 총 잔액 − 이번 달 입력한 이월 잔액` |
| 총 잔액 | `이번 달 들어온 금액 + 이번 달 입력한 이월 잔액` |

```mermaid
flowchart LR
    A["이월 잔액 입력 (carry)"] --> C{"직전 실제 관측?"}
    B["당월 금액 (amount)<br/>(요청서에서)"]
    C -- "있음" --> D["사용 = 직전 총 잔액 − carry"]
    C -- "없음" --> E["사용 = 0"]
    D --> F["총 잔액 = amount + carry"]
    E --> F
```

- `previous_total()`: 해당 인원의 직전 실제 월간/별도 관측 총 잔액 (비재직자 잔액 보존 확인에도 사용)
- `create_monthly_snapshot()`: 월 스냅샷 + 인원별 기록을 **단일 트랜잭션**으로 저장, 중복 월 거부
- `recompute_record()`: 개별 수정 후 사용 합계·총 잔액 재계산
- 순사용이 양수면 포인트 순감소, 음수면 관측 사이 순증가이며 원인을 추정하지 않고 그대로 보존한다.

## 5. 주요 흐름

### 5-1. 월간 처리 (핵심 사용 흐름)

```mermaid
sequenceDiagram
    participant U as 사용자
    participant M as /monthly 라우터
    participant AI as VisionProvider
    participant S as sync·balance 서비스
    participant DB as SQLite
    U->>M: 요청서 사진 업로드 또는 표 붙여넣기
    M->>AI: extract_table(이미지)
    AI-->>M: RawRequestRow[] (포인트번호·개인번호·이름·팀·계급·금액·비고)
    M->>S: analyze(rows) — dry-run
    S-->>M: SyncAnalysis (신규/복귀/유지·팀변경/비재직 예상)
    M-->>U: 검수 화면 — 행 수정 + 변경 예상 + 이월 잔액 입력(직전 잔액 안내)
    U->>M: 확정
    M->>S: apply_analysis() — 재직 상태 반영
    M->>S: build_balance_records() — 사용·총잔액 계산
    M->>S: create_monthly_snapshot() — 월 저장 (단일 트랜잭션)
    S->>DB: 동기화 + 기록 커밋
    M-->>U: 완료 안내 (/monthly?done=1)
```

- 업로드 실패(인식된 인원 없음) 시 오류 안내 후 재시도
- 확정된 월의 새 일반 확정은 차단하며 변경은 전용 정정 승인으로 처리한다.
- 확정 커밋 전 `backup_database()`가 직전 상태를 `data/backups/`에 자동 백업 (보관 개수 제한)
- 동기화·잔액 계산·스냅샷 저장은 단일 트랜잭션이며, 실패 시 롤백 후 친절한 오류 페이지 표시

### 5-2. 기본 정보·장부 정정의 승인

현재 프로필은 `profiles.py`, 과거 정정·현재 관측은 `ledger.py`의 서명된 `LedgerPlan`으로
검토한다. `BEGIN IMMEDIATE` 안에서 기준과 payload를 재계산해 승인 토큰·장부 버전을
확인한다. 첫 DML 전에 백업하고 변경과 `LedgerOperation`을 같은 트랜잭션으로 반영한다.
같은 작업 키·payload는 같은 결과를 반환하며 다른 payload 또는 오래된 버전은 409다.

`BalanceRecord.profile_data/note/provenance/observed_at`에 기록의 상태·비고·근거를 저장하고
`BalanceRevision`에 원본과 정정판을 보존한다. 원본에 남은 인원 정보는 감사 자료이며,
일반 조회·집계·Excel의 이름·번호·팀·계급은 현재 인원 마스터를 사용한다. 월별 별도
인원 정보 수정은 제공하지 않는다. `BalanceAdjustment`는 현재 확인 잔액의
별도 관측이며 월간 충전과 구분한다. 감사·revision·보정 테이블은 UPDATE/DELETE trigger로
변경을 거부한다. 기존 기록은 `master_at_migration` 출처와 시각 NULL을 사용하며 원래
작성자·시각을 만들지 않는다.

과거 total 정정은 다음 실제 월간 기록의 usage에만 영향을 주며 중간 명시적 보정 관측을
존중한다. 이후 입력 carry/amount는 유지하고 현재값은 최신 유효 관측에 맞춘다.
읽기 전용 `integrity.py` 검사는 계산식·관측 연결·현재값·FK·월/기록의 인원 정보 형식을 검사한다.
계산 복구는 오류를 포함한 일관된 사전 사본을 별도 보존하고 승인 계획·재검사·감사를 남긴다.

### 5-3. 인증

```mermaid
sequenceDiagram
    participant U as 사용자
    participant S as 서버
    participant DB as SQLite
    U->>S: GET /login
    S-->>U: 로그인 폼
    U->>S: POST /login (아이디·비밀번호)
    S->>S: 레이트리밋 확인 (N회 실패 시 429 잠금)
    S->>DB: admin_users 조회 + 해시 검증
    DB-->>S: 일치
    S-->>U: 세션 쿠키 설정 + /로 리다이렉트
    Note over U,S: 이후 요청 — require_login 가드가 세션 확인<br/>(미인증 시 /login으로 303)
    U->>S: POST /logout
    S-->>U: 세션 제거 + /login 리다이렉트
```

- 세션 쿠키는 `SameSite=lax` 기본, HTTPS 전환 시 `COOKIE_SECURE=true`로 Secure 플래그
- 로그인 실패는 사용자+IP 기준 인메모리 카운터로 제한 (성공 시 초기화)

## 6. 대시보드 데이터 흐름

```mermaid
flowchart LR
    DB[("SQLite")] --> STATS["app/services/stats.py<br/>월 요약·추이·팀별·개인별 집계"]
    STATS --> R["/dashboard 라우터<br/>(월 선택 파라미터)"]
    R --> CHART["Chart.js 4 (self-host)<br/>월별 충전·사용·잔액 추이"]
    R --> TABLE["팀별/개인별 표<br/>(JS 컬럼 정렬)"]
```

- 집계와 표현 분리: `stats.py`가 순수 데이터만 반환, 템플릿은 표시 담당
- 새 통계 추가 시 `stats.py`에 함수만 추가하면 됨 (변경 용이 설계)

## 7. 테스트·CI 전략

```mermaid
flowchart LR
    subgraph PR
        L["lint — ruff check/format"]
        T["typecheck — mypy app scripts"]
        TS["test — pytest + coverage ≥ 85%"]
        M["migrations — alembic upgrade head + check"]
        SEC["security — pip-audit"]
        SS["secret-scan — gitleaks"]
        E["e2e — 구버전 Chromium(≈110) Playwright Docker"]
    end
    L --> E
    T --> E
    TS --> E
    L --> Q["Quality gate — 필수 7개 모두 success"]
    T --> Q
    TS --> Q
    M --> Q
    SEC --> Q
    SS --> Q
    E --> Q
    Q --> R["squash merge"]
```

- 단위 테스트: 도메인 로직(sync/balance) 중심 + 라우터 폼 흐름 (TestClient)
- E2E: 구버전 Chromium으로 핵심 사용 흐름 자동 검증. Win7 Chrome 109·Android 실기 수용과 구분한다.
- 필수 7개 job의 실패·취소·건너뜀은 품질 게이트 실패로 처리한다.
- CI는 PR 머지 ref(`refs/pull/N/merge`) 기준 실행한다. 공용 테스트 파일은 필요한 부분만 수정하고,
  main 갱신·충돌 해결의 영향을 검증한다 ([개발 안내](agent-workflow.md) 참고).

## 8. 마이그레이션·백업 전략

- **마이그레이션**: Alembic이 관리하며 서버 기동 시 적용한다. 무버전 DB는 알려진
  전체 schema signature로 과거 revision을 판별한다. 알 수 없는 구조는 보존하고 중단한다.
  신규 연결은 foreign_keys를 활성화하며 엔진 교체·lifespan 종료 시 연결을 해제한다.
- **백업**: SQLite backup API로 WAL을 포함한 일관된 사본을 취득하고 무결성·외래키·
  구조·장부 합계·SHA-256 metadata를 검증한다. 같은 DB 소유권 UUID의 검증 사본만 정리한다.
- **복원·배포**: immutable 이미지 ID와 canonical mount를 고정한다. 사전 rehearsal,
  기존 DB 보존, 기동·DB readiness·재시작 영속성 대사를 수행한다. 쓰기 재개 뒤 자동
  DB rollback은 하지 않는다. 상세 명령과 실패 경계는 [운영 절차](backup-restore.md)를 따른다.

### 누적 장부 이관

`ledger_import.py`는 2024-05~2026-08의 고정 열 매핑과 상세행만 읽고 원본 집계행은
사용하지 않는다. dry-run과 apply가 같은 파서·불변식 검증을 사용하며 출력에는 건수,
월, 금액, 오류 셀 좌표만 남긴다. apply는 백업 성공 후 계정·28개 스냅샷·잔액 기록을
한 트랜잭션으로 저장하고 사후 합계를 다시 검사한 뒤에만 commit한다.
`--replace-empty-history-people`는 스냅샷·잔액 기록이 없고 전체 기존 계정이 미매칭
테스트 계정 정확히 2개일 때만 삭제 계획을 생성한다.

### 인증과 AI 실행 경계

모든 POST에 CSRF를 적용하고 DB의 관리자 auth_version으로 세션을 검사한다. 암호 변경은
기존 세션을 폐기한다. 전달 IP는 명시한 프록시만 신뢰한다. `/health`는 DB revision과 구조를 검사한다.

AI 호출은 제한된 thread executor에서 실행한다. timeout 뒤에도 실행 중인 worker는 슬롯을
계속 점유해 반복 요청으로 한도를 우회하지 못한다. 이미지 형식·크기와 전체 JSON 응답을
검증하고 불완전 행의 원문·행 위치를 검수로 전달한다. Gemini 키는 header로 보내며 외부
오류 원문 대신 고정 메시지와 참조 ID를 제공한다. 원본 사진은 영구 저장하지 않는다.
Gemini 응답 대기는 호출의 남은 시간 예산(`AI_TIMEOUT_SECONDS`) 전체까지 허용하고 연결 단계만
10초로 제한한다. 응답 대기 초과는 `timeout`, 연결 실패는 `network`로 구분해 기록한다.
5xx 혼잡 응답은 남은 예산 안에서 최대 두 번 다시 보내며 4xx·시간 초과는 다시 보내지 않는다.
`AI_PROVIDER`(openai·gemini)가 기본 제공자를 정한다. 다른 제공자의 키가 있으면 기본 제공자의 서비스
실패(상태 오류·연결·응답 형식·키/모델 설정·읽지 못하는 형식)를 남은 예산이 20초 이상일 때 같은
프롬프트로 이어받는다. 한 요청에서 넘어간 뒤의 호출은 대체 제공자가 맡는다. 사진 형식·크기, 시간 초과,
동시 실행 한도 오류는 넘기지 않는다. 대체 제공자가 읽지 못하는 형식(OpenAI의 HEIC)도 넘기지 않는다.
executor는 호출마다 기다리는 시간을 제공자의 외부 요청 기한으로 적용해, 기다리는 쪽이 포기한 뒤
worker가 슬롯을 쥐고 응답을 계속 기다리지 않게 한다.

### 장부 조회와 보고서 계약

`observations.py`는 UNION/window 조회로 월간 기록과 별도 관측의 마지막 값을 일괄 선택한다.
`stats.Report`는 월간 활동과 observed/as_of 잔액, 기록의 유형·월별 재직 상태와 미확인 잔액을 구분한다. 이름·번호·팀·계급은 현재 인원 마스터를 사용한다.
요청에서 잡은 operation cutoff를 월별 보고서와 추이에 공유하고 revision을 읽어 동시 정정의
전후가 섞이지 않게 한다. HTML·XLSX 출력은 이 DTO를 사용한다. 합계는 Python 정수로
계산한다. 충전 입력은 MAX_MONEY, 이월/현재/계산 총액은 MAX_TOTAL까지 허용한다.

`d14a06000001` 이전은 기존 모든 금액·현재값을 보존하며 baseline revision만 추가한다.
감사 원장을 삭제하는 downgrade는 제공하지 않는다. 이전 앱으로 돌아갈 때에는 호환 이미지와
검증된 이전 DB 사본으로 복원해야 하며 쓰기 재개 이후 데이터 보존 절차는 운영 문서를 따른다.


### 서버 초안·표준 XLSX

`MonthlyDraft`는 관리자 소유권·안정 행 ID·원문·출처·검수 상태·기준 버전·보관 기한을 가진다.
저장과 원장 확정은 분리한다. save는 쓰기 잠금과 버전 확인 뒤 초안만 갱신하며 월간 확정은
같은 원장 트랜잭션 안에서 초안을 confirmed로 전환한다. 종료된 원장 기록을 초안 삭제로 지우지 않는다.
만료 자료는 접근을 거부하고 기동 시·한 시간마다 원문을 정리한다. 종료 시 정리 worker가
끝나기 전에 DB 엔진을 버리지 않는다.

브라우저는 한글 조합 종료 후 debounce하고 저장을 하나씩 순서대로 수행한다. 실패/충돌은
자동 재시도를 멈추고 원래 DOM을 보존한다. 재로그인은 별도 탭에서 수행하고 CSRF를 다시 받아
저장한다. 원문은 localStorage에 넣지 않는다. 검수 화면의 canonical GET URL로 새로고침한다.

서버가 인원 연결·이월을 재계산하면 저장 응답의 `row_updates`로 안정 행 ID에 맞춰 화면을
갱신한다. 사용자가 그사이 입력한 값은 다음 저장에서 대조한다. 검수·확정 폼은 기본
`multipart/form-data`를 사용한다. 긴 표에서 항목명·내용·구분자의 최대 URL 인코딩 크기가
18MiB 이내인 경우에만 URL 인코딩을 사용한다. 확정 승인 후 폼을 잠그고, 이월을 포함한 승인값이
저장 완료 후에도 같은지 검사한다. 서버는 별도로 쓰기 잠금 안에서 검수와 초안 버전을 대조한다.

신규 팀과 인원은 일괄 입력하고 발급받은 포인트번호로 대조한다. 월별 기록은 SQLite의 쓰기
잠금을 확보한 뒤 내부 기록 ID를 순차 배정해 한 번에 저장한다. 첫 정정판은 같은 트랜잭션에서
원장과 함께 저장한다. 계산 필드 복구 전에는 최신 정정판의 원문과 버전도 확인한다.

기본 요청서 v2는 포인트번호 없는 9열이며 v1의 10열 업로드도 유지한다. 제목 포함
붙여넣기는 번호 없는 5열 또는 v2 전체 9열을 지원하고 기존 번호 포함 입력을 보존한다.
번호 없는 행은 이름·개인번호·계정 유형이 모두 정확히 일치하는 기존 계정이 하나면 자동
연결한다. 개인번호가 빈 공용계정과 여러 계정이 일치하는 경우에는 자동 연결하지 않는다.
자동 연결은 포인트번호만 보완하고 요청서 팀·계급·충전액·비고·원문·이월을 보존한다.
연결 대상이나 이름·개인번호가 바뀌면 기존 이월을 다시 입력한다. 자동 연결 결과도 수동 변경한다.
`POST /monthly/link`는 이름 또는 개인번호가 일치하는 후보 중 관리자가 명시적으로 선택한
기존 인원을 연결한다. 입력 프로필을 덮어쓰지 않고 현재 마스터와 이번 입력의 이름·개인번호·
팀·계급·유형 차이를 해당 칸 아래 위아래 두 줄로 제시한다. 자동 연결도 같은 차이 선택 절차를 거친다. 선택 상태는
초안에 보존하고 확정 시 선택값으로 현재 마스터를 갱신한다. 이번 입력의 빈 팀·계급을
명시적으로 선택한 경우도 현재 값 삭제로 반영한다. 유형 변경은 인원 편집 경계를 유지하며
기존 유형 선택은 허용한다. 수동 연결은 충전액·비고·원문을 보존하되 이월을 초기화하고
재검수를 거친다. 신규 선택은 외부 번호 발급을 대신하지 않으며 등록된 번호의 신규 선언은
거부한다. 화면은 연결 상태 태그·색상과 차이 선택을 제공하고 재검수·연결 뒤 스크롤과
입력 위치를 복원한다. 화면 열 순서는 Excel v2 파일 계약과 분리한다. 최종 동기화는 정규화된 8자리 포인트번호를
기준으로 한다. 이름·개인번호는 고유 식별자가 아니며 중복 계정을 합치지 않는다.
번호는 외부 시스템이 발급하고 앱은 자동 생성하지 않는다. 신규 미발급 행은 초안에 남기며
발급 후 검증을 통과해야 확정한다.

여러 항목을 모을 때 `pending_choices`에 행 ID·필드·선택한 쪽을 저장한다. 일괄 적용 때는
쓰기 잠금 안에서 인원 마스터와 서명된 비교값을 대조하고 연결 결과를 다시 검증한다.
한 항목이라도 기준이 달라졌으면 선택 전체를 적용하지 않는다. Excel의 확인 전 원본 셀은
`cell_checks`로 추적하며 기존 초안의 오류 좌표도 읽는다.

`xlsx.py`는 표준 양식 버전·셀 위치를 검증하고 공통 RawRequestRow→검수·초안으로 전달한다.
ZIP/XML 크기·항목·행/열·시간, defusedxml, 외부 관계·매크로 차단과 실행 슬롯 2개를 적용한다.
입력/보고서는 다른 양식이며 수식은 평가하지 않는다. 출력은 Report의 조회 범위·변경 이력 기준·정렬을
공유하고 텍스트 셀 타입을 명시한다. 16자리 이상 정수 합계는 Excel 정밀도 손실을 피하려 문자열로 보존한다.
`RawRequestRow`와 금액 수정은 비고의 CRLF/CR을 LF로 통일한다. 검수·정정 화면의 비고는
`textarea`로 입력받아 업로드·초안·재검수·확정·Excel까지 줄바꿈과 빈 줄을 보존한다.
상세 한도·오류 계약은 [Excel 안내](excel-workflow.md), 전체 수용 근거는 [v1.4.0 수용 기록](v1.4.0-acceptance.md)에 있다.


### 기존 월별 장부와 인원 정보 (실기 피드백 반영)

기존 Excel 출처(`master_at_migration`, `legacy_import`)와 과거 월 추가
(`reference_at_correction`)의 일반 인원 상태는 해당 월 지급액으로
읽는다(0원 비재직 / 지급액 있음 재직). 원본 금액·불변 정정판 JSON을 덮어쓰지 않고, 선택한
정정판의 지급액에 같은 규칙을 적용한다. 신규 이관도 이 규칙으로 상태를 보존한다. 공용계정은
항상 active이고, 웹 월간 확정에서 명시적으로 확인한 상태는 해당 기록을 따른다.
과거 월 추가의 지급액 판정은 월별 상태에 적용하며 현재 Person.status를 바꾸지 않는다.

Report는 이름·포인트번호·개인번호·팀·계급을 현재 Person/Team으로 통일한 후 필터·그룹·Excel을
만든다. 월별 별도 인원 정보 정정은 제공하지 않는다. 기존 원본/감사 데이터는 보존하되 일반
조회 표에 복제된 인원 정보·정정판·출처를 노출하지 않는다. 개인 월별표는 기존 5열을 유지한다.
월간 재직/비재직 전환 수는 월간 기록 건수와 별도다. 실제 월간 확정(`observed`) 기록은
`LedgerOperation`의 확정 내역과 원래 포인트번호로 연결해 실제 전환을 우선 판단한다. 따라서 첫 개별 등록이나
개별 복귀 후 요청서에서 빠진 인원도 비재직 전환으로 센다. 기존 장부·과거 삽입 기록은
선택한 정정판의 직전 실제 월간 기록과 상태를 비교한다. 미관측 달·잔액 보정·기존 비재직·
공용을 신규 비재직 전환으로 세지 않으며 이후 번호 변경으로 이미 발생한 전환을 잃지 않는다.


## v1.5.0 입력·재직 기간·팀 집계

- `sync.ABSENT_ACTIONS`는 신규 비재직 전환과 `inactive_kept`를 구분한다. 두 구역 모두
  기존 `deactivated_carry_<point_no>` 폼/초안 map을 사용하며 요청서 인원에서 제외한다.
  기존 비재직 기록은 0원 충전·비재직 상태와 실제 이월 관측을 저장하고 전환 집계를 늘리지 않는다.
- `review.canonical_money/canonical_row`는 승인과 재전송 비교에서 유효 금액의 표시 차이를
  정규화한다. 입력·초안의 오류 원문은 그대로 보존한다.
- `tenure.tenure_labels`는 월별 상태와 명시적 상태 변경 근거를 일괄 조회해 기간을 계산한다.
  시작·종료월 포함, KST 현재 월까지 진행 구간, 근거 없는 비재직 추정 금지와 팀 이동 독립을 유지한다.
- `stats.Report.active_teams`는 선택 범위의 재직 표, `holding_teams`는 as_of 전체 표다.
  동일 operation cutoff·필터·현재 팀을 사용하고 화면과 Excel이 두 집계를 공유한다.
- `money-input.js`는 금액 입력만 쉼표 표시하고 식별자를 건드리지 않는다. `review-header.js`는
  원본 표 폭·가로 위치·상단 메뉴 높이에 동기화한 표시용 제목을 제공한다.
  원본 의미 구조를 유지하도록 복제 제목은 접근성 트리에서 제외한다.


## v1.5.1 재검토 보완

- 비재직 이월은 기존 raw map과 별도로 서명된 입력 대상 연결을 저장한다. 현재 인원 ID·포인트번호·
  이름·개인번호·유형·월·재직 구분이 일치할 때만 적용한다. 불일치·구버전 입력은 서명된 보존 목록으로
  분리해 초안 저장·복원·오류 재제출에서 잃지 않고, 현재 대상에는 다시 입력받는다.
- `tenure_labels`는 월간 작업 ID와 최초 `BalanceRevision`의 `record.person_id`로 당시 대상을
  연결한다. 후속 번호 재사용·과거 삽입·정정은 원래 연결을 바꾸지 않는다. 최근 상태 불일치는
  완료된 과거 재직 기간을 지우지 않는다.
- 재직 팀 통계는 `activity_profile`과 `balance_profile`을 독립적으로 필터링한다.
  유형 미확인 항목에도 현재 팀 필터를 적용한다. 조회 월과 마지막 잔액 기준 월은 별개로 유지한다.
- `FieldError.field`와 `Review.error_fields`가 오류 문구와 실제 폼 입력 칸을 분리한다.
  월간·초안·CSRF 파서는 `MAX_REVIEW_FORM_FIELDS` 한도를 공유한다.
- `kst_datetime`은 업무 화면에서 UTC 저장 시각을 한국 시간으로 표시한다. 원본 이력은 수정하지 않는다.
  자동 저장은 주소가 달라졌을 때만 `history.replaceState`를 호출한다.

## v1.6.0 두 사진 입력과 이름 재확인

`vision.read_images`는 단일 요청서 또는 지급표·개인번호 명단의 원표를 먼저 확보한다.
Gemini는 각 원사진으로 이름을 독립 재판독하며 첫 인식 이름이나 DB 인원 목록을 추가 요청에
보내지 않는다. 사진별 남은 시간 예산과 공유 실행 슬롯을 사용하고, 실패·시간 초과 시 원표를
보존해 직접 확인하도록 한다. 취소/시간 초과에도 실제 worker 종료 전에는 슬롯을 반환하지 않는다.

`name_checks`는 포인트번호 또는 팀·정규화 계급·개인번호/금액으로 행을 묶어 이름을 비교한다.
단순 행 순서로 대응시키지 않고, 중복/행 수/근거 불일치와 이름 차이를 경고·후보로 남긴다.
`paired_images`는 지급표의 행과 금액을 유지하면서 유일한 팀·계급·이름 일치의 개인번호만
보완한다. 한 음절의 종성만 다른 이름은 같은 팀·계급 안에서 확인 후보로만 제시한다.
명단 전용 인원을 요청 행으로 추가하거나 유사 이름으로 기존 계정에 연결하지 않는다.

행별 `source_warning`과 문서 단위 `import_notice`는 초안·재검수·확정 대조에 보존된다.
미사용 명단·대응하지 못한 재판독 원문은 첫 행 삭제와 독립적으로 남으며, 이전 초안의 안내
구분자도 읽는다. 추가 경고가 없을 때 기존 검수/재전송 해시 호환을 유지한다.
공통 검수 화면은 미연결 상태에서도 입력 행 수·유효 금액 합계를 보여주며 오류 금액을 0으로 합산하지 않는다.

자료 월과 처리 월은 별개다. 전월 지급표를 이번 달에 처리해도 사진 제목으로 선택 월을 덮어쓰지
않는다. 최종 확정의 전체 DB 대조·재직/비재직·이월·순사용 계산과 스키마는 기존 계약을 따른다.

## v1.6.1 편집 사진·이월 검수·팀 공용계정

`images.normalize_image`는 원본 크기·형식을 확인하고 JPEG 구조의 실제 종료 위치 뒤 자료만
분리한다. 재인코딩하지 않으며 두 파일 검사를 모두 마친 뒤 원표·이름 재판독에 같은 본문을 전달한다.

`carry_inputs`는 빈칸·실제 0·금액 오류를 구분한다. 이월 참고값은 `previous_totals`의 직전 실제
기록으로 조회하고 사용자가 복사 버튼을 누를 때만 입력한다. 진행 상태는 초안의 값에서 계산한다.
비재직 전환·기존 비재직 유지에만 직전 잔액 상한을 적용하고, `carry_values`로 확정 잠금 전후에
검증한다. 오류 원문을 보존하며 재직 유지·복귀·공용계정과 기존 장부의 음수 순사용은 유지한다.

팀 화면은 일반 인원 수와 공용계정 수·잔액을 분리하고 전체 총 잔액에 모두 합산한다.
팀 없는 계정은 등록 팀 합계에서 제외한다고 안내한다. 스키마·Excel 열 계약은 변경하지 않는다.

## v1.7.0 관측 순서·입력 경계·화면 개선

`review.new_month_error`는 최신 월간 확정 월과 함께 처리 월보다 뒤의 `BalanceAdjustment` 관측을
확인한다. 대상은 확정이 기록을 쓰는 계정(모든 일반 인원과 요청서에 있는 공용계정)이며, 요청서에 없는
공용계정의 관측은 보지 않는다. 이후 월 관측이 있으면 일반 확정을 막고, 확정 잠금 안에서도 대상 인원의 마지막 관측이
처리 월보다 뒤이면 전체를 되돌린다. 팀 삭제는 쓰기 잠금·검증 백업 뒤 `kind="team"` 작업으로 소속
변경과 인원 버전을 기록한다.

붙여넣기 파서는 레코드 첫 줄로 구분자를 고르고 따옴표 안에서만 다음 줄을 잇는다(20,000자·100줄 한도,
넘으면 첫 줄만 원문 오류 후보). 빈 계정 구분은 AI·제목 있는 붙여넣기·Excel v2에서 일반으로 읽는다.
포인트번호 비교는 `normalize_point_no` 하나로 통일한다. 기존 Excel 이관은 전체 검증 후 만든 인원
객체로 기록을 만든다.

웹 경계는 `confirm.js`의 `data-confirm`, 공통 보안 헤더, 경로별 요청 본문 한도를 쓴다. 업로드 폼
경로(`/monthly/upload`, `/monthly/start`)는 토큰 검사·라우터·요청 한도가 같은 파일 2개 한도를 공유한다.
대시보드는 같은 정정판의 전체 관측을 한 번 읽어 보고서(선택 월)와 추이에 나눠 쓰며, 요약만 쓰는
추이는 정렬·팀 집계를 생략한다. 스키마·Excel 열 계약은 변경하지 않는다.

## v1.8.2 품질·성능·보안 정비

- **성능·동시성**: `async def` 라우터의 동기 DB·백업·검수 호출을 `anyio.to_thread.run_sync`로
  오프로드하고 `vision.py` 이미지 정규화를 `asyncio.to_thread`로 분리해 이벤트 루프 차단을 해소했다.
  `backup._prune()`은 보관 한도 이하일 때 단락 종료하고 정리 시 매니페스트·소유권·SHA-256만
  검증한다(복원 검증은 전체 SQLite 무결성 유지). `review.database_fingerprint`는 월별 SQL 집계로
  행 전송량을 줄였고, `observations.py`·`stats.py`는 `person_ids` SQL 푸시다운과 사전 조회
  재사용으로 대규모(1,000명×24개월) 검수·대시보드 응답을 개선했다.
- **보안·웹 경계**: Strict CSP(`script-src 'self'`, 인라인 이벤트 제거), 운영 OpenAPI/Docs
  비활성화, 스트리밍 본문 크기 검증(`RequestSizeLimitMiddleware`, 인증 폼 64KB 한도),
  XLSX 압축 해제 스트리밍 한도·공식 인젝션 방어(`quotePrefix`)·가져오기/내보내기 슬롯 분리,
  `/settings` 비밀번호 변경 레이트리밋, 로그인 타이밍 균일화, 컨테이너 `cap_drop: [ALL]` 및
  `no-new-privileges:true`를 적용했다.
- **도메인·UI·접근성**: 프로필 수동 재편집 선택 복원, Excel v1 10열 복사-붙여넣기 및 헤더 순서 변경
  호환, 두 사진 이름 재확인 예산 분리, 정정·보정 멱등성 선검사, CRLF/CR 공지 정규화, 검수 화면
  Enter/IME/초안 잠금 안정화, WCAG AA 배지·푸터 대비·포커스 링·ARIA 속성을 보강했다.
  고복잡도 함수를 분해(McCabe ≤ 15)하고 프로덕션 `assert`를 제거했다. DB 스키마와 업무 불변식은 유지한다.
