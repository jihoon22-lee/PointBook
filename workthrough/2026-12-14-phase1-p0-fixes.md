# Phase 1 (P0) 코드리뷰 치명 결함 및 CI 게이트 복구

## 문제와 범위

`main` (`99a446f`, v1.8.1) 전수 코드리뷰 및 정량 측정에서 확인된 P0 차단·실사용 결함 5건을 격리 worktree(`feature/review-phase1-p0-fixes`)에서 수정한다. DB 스키마·식별자·잔액 계산·Excel 열 계약은 변경하지 않는다.

1. **CI `security` 잡 실패**: `uv.lock`의 dev 의존성 `filelock 4.2.10`(`pip-audit[filecache]` → `cachecontrol` 경유)에서 알려진 취약점 30건 검출. `.github/workflows/ci.yml`의 `uv sync`에 `--locked` 누락.
2. **브라우저 히든 필드 CRLF 정규화 누락**: Chrome 109·Android가 `<input type="hidden">`의 `\n`을 `\r\n`으로 전송해 멀티라인 `import_notice`·`source_warning`이 포함된 검수의 `review_token` 검증 실패(409) 및 자동저장 시 초안 상태(`reviewed` → `needs_review`) 강등.
3. **기본 `.badge` 배경색 누락**: `style.css`의 `.badge`가 `color: #fff`만 선언하고 기본 `background`가 없어 `review.html`(신규·복귀·재직 유지 변경 예상)과 `dashboard.html`(`공용` 배지)이 흰 배경 위 흰 글씨로 비가시화.
4. **`backup._prune()` O(N) 전수 재검증 및 `async def` 이벤트 루프 블로킹**: `len(backups) <= keep`(기본 30)에서도 매 쓰기마다 기존 백업 전부에 `validate_backup()`(SQLite `integrity_check`·`foreign_key_check`·합계·SHA-256) 실행(17.7MB 기준 ~3.16초). `monthly`·`ledger`·`people`·`drafts`의 `async def` 핸들러와 `vision.read_images`가 동기 DB/백업/이미지 정규화를 이벤트 루프에서 직접 실행.
5. **테스트 `.env` 미격리**: 로컬 `.env`가 있는 체크아웃에서 `Settings(...)` 직접 호출이 운영/로컬 키를 읽어 `test_openai_fallback.py` 2건 실패.

## 변경

- `uv.lock`, `.github/workflows/ci.yml`: `filelock`을 `4.2.10` → `4.5.3`으로 갱신해 `pip-audit` 취약점 0건 달성, CI 5개 Python 잡에 `uv sync --locked --group dev` 적용.
- `app/services/parsing.py`, `app/services/import_notes.py`, `app/services/review.py`, `app/services/drafts.py`, `app/routers/monthly.py`: `RawRequestRow.__post_init__`에서 `source_warning`·`source_issue`의 CRLF/CR을 LF로 통일하고, `normalize_notice()`를 `split_notice`·`review_rows`·`draft_payload`·`monthly.confirm`·`store_review_response`에 일관 적용.
- `app/static/css/style.css`: `.badge` 기본 배경을 고대비 `#475569`(대비율 7.58:1)로 지정. 기존 `.badge-active`·`.badge-inactive`·`.link-state-*`·팀 인라인 배경은 우선순위 유지.
- `app/services/backup.py`: `_prune()`이 `len(backups) <= keep`일 때 즉시 반환하고, 초과 정리 시 방금 검증한 `verified_new` 재검증을 생략하며 기존 사본은 소유자·manifest 형식·파일 SHA-256 일치(`_is_owned_verified_backup`)로 검증. 복원(`validate_backup`)은 기존 SQLite 전체 무결성·합계 검증 유지.
- `app/routers/monthly.py`, `app/routers/ledger.py`, `app/routers/people.py`, `app/routers/drafts.py`, `app/services/vision.py`: `async def` 핸들러의 폼 파싱 이후 동기 DB·검수·백업 블록을 `anyio.to_thread.run_sync`로, `read_images`의 `normalize_image`를 `asyncio.to_thread`로 오프로드.
- `tests/conftest.py`, `tests/test_phase1_p0_fixes.py`: `Settings.model_config["env_file"] = None` 자동 격리 fixture 추가 및 CRLF·배지·백업 프루닝·스레드 오프로드·`.env` 격리 회귀 테스트 6건 추가.

## 검증

환경: 운영 `.env`·DB 없는 격리 worktree(`/home/jihoon/projects/PointBook-phase1`), Python 3.13.15, 임시 `DATABASE_PATH`, `AI_PROVIDER=mock`, 합성 자료.

| 항목 | 명령 | 결과 |
|---|---|---|
| 린트 · 포맷 | `uv run ruff check . && uv run ruff format --check .` | 통과 (204개 파일) |
| 타입 검사 | `uv run mypy app scripts` | 통과 (67개 파일, 오류 0건) |
| 의존성 취약점 | `uv run pip-audit` | 통과 (알려진 취약점 **0건**, 기존 30건 → 0건) |
| 마이그레이션 | `uv run alembic upgrade head && uv run alembic check` | 통과 (드리프트 0건) |
| 단위·통합 테스트 | `uv run pytest --cov=app --cov-report=term-missing --cov-fail-under=85` | **1,175 passed, 0 failed** · 커버리지 **94.94%** (5,390줄 중 273줄 미커버) · 428.00초 |
| 백업 성능 벤치마크 | 합성 1,000명×24개월(17.69MB) DB `backup_database(keep=30)` 5회 + `keep=4` 정리 | `keep=30` 내 **90.6~109.9 ms**(기존 5회차 627.4ms / 30개 보유 예상 ~3,158ms 대비 95%+ 단축), 정리 시 단일 검증 **12.3 ms**(기존 98.1ms 대비 8× 단축) |
| 독립 diff 검토 | 별도 subagent가 `main` 대비 전 변경 파일·장부 불변식·스레드 안전성·민감정보 검토 | **PASS** (차단 이슈 없음) |

## 한계 및 후속

- Docker 기반 구버전 Chromium E2E, `e2e/production-smoke.sh`, GitHub Actions `gitleaks`, Win7 Chrome 109·갤럭시 실기기 수용은 로컬에서 미실행(PR 푸시 후 CI 및 별도 실기 검증 필요).
- Phase 2(P1: `request_profiles` 수동 편집 되돌림, `parse_pasted_raw` 포인트번호 헤더, `vision.read_images` 두 사진 예산, `ledger._apply` 멱등성, XLSX 보안 검증, 운영 OpenAPI 비활성, 프론트 Enter/`drafts.js`/Android IME)는 다음 PR 묶음에서 순차 진행한다.
