"""한 프로세스의 AI 실행을 제한한다. 취소/시간초과도 실행 중 슬롯을 해제하지 않는다."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from app.ai.base import VisionError, VisionProvider
from app.ai.factory import get_provider
from app.ai.images import normalize_image
from app.config import get_settings
from app.services.import_notes import join_notices
from app.services.name_checks import compare_name_reads, name_check_unavailable
from app.services.parsing import RawRequestRow


class VisionExecutor:
    def __init__(self, max_workers: int) -> None:
        self._state_lock = threading.Lock()
        self._active = 0
        self._closed = False
        self._slots = threading.BoundedSemaphore(max_workers)
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="pointbook-ai")

    async def extract(
        self,
        provider: VisionProvider,
        data: bytes,
        filename: str,
        timeout: float,
        *,
        roster: bool = False,
        names_only: bool = False,
    ) -> list[RawRequestRow]:
        if not self._slots.acquire(blocking=False):
            raise VisionError(
                "다른 AI 인식이 진행 중입니다. 잠시 후 다시 시도해 주세요.", code="busy"
            )
        with self._state_lock:
            self._active += 1
        provider = provider.limited(timeout)
        try:
            if names_only:
                future = self._pool.submit(provider.extract_names, data, filename, roster=roster)
            else:
                extract = provider.extract_roster if roster else provider.extract_table
                future = self._pool.submit(extract, data, filename)
        except RuntimeError:
            self._release()
            raise VisionError(
                "AI 실행이 종료 중입니다. 잠시 후 다시 시도해 주세요.", code="shutdown"
            ) from None
        future.add_done_callback(lambda _: self._release())
        wrapped = asyncio.wrap_future(future)
        # Consume eventual failures even if HTTP client disconnected or timed out.
        wrapped.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        try:
            return await asyncio.wait_for(asyncio.shield(wrapped), timeout=timeout)
        except TimeoutError:
            raise VisionError(
                "AI 인식 시간이 초과되었습니다. 기존 인식 종료 후 재시도해 주세요.", code="timeout"
            ) from None
        except VisionError:
            raise
        except Exception:  # noqa: BLE001 — 외부 예외에는 키·원문이 포함될 수 있다.
            raise VisionError("AI 인식에 실패했습니다.", code="worker_failure") from None

    def _release(self) -> None:
        with self._state_lock:
            self._active -= 1
        self._slots.release()

    @property
    def closed_and_idle(self) -> bool:
        with self._state_lock:
            return self._closed and self._active == 0

    def shutdown(self) -> None:
        with self._state_lock:
            self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)


_executor: VisionExecutor | None = None
_executor_lock = threading.Lock()


def shutdown_vision() -> None:
    global _executor
    with _executor_lock:
        if _executor is not None:
            _executor.shutdown()
            if _executor.closed_and_idle:
                _executor = None


async def extract_image(data: bytes, filename: str, *, roster: bool = False) -> list[RawRequestRow]:
    return (await read_images([(data, filename, roster)]))[0].rows


async def extract_image_pair(
    data: bytes, filename: str, roster_data: bytes, roster_filename: str
) -> tuple[list[RawRequestRow], list[RawRequestRow]]:
    rows = await read_images([(data, filename, False), (roster_data, roster_filename, True)])
    return rows[0].rows, rows[1].rows


@dataclass
class ImageRead:
    rows: list[RawRequestRow]
    notice: str = ""


async def read_images(
    documents: list[tuple[bytes, str, bool]],
) -> list[ImageRead]:
    settings = get_settings()
    normalized = []
    for data, filename, roster in documents:
        data, _mime = await asyncio.to_thread(
            normalize_image,
            data,
            filename,
            max_bytes=settings.max_upload_mb * 1024 * 1024,
            label="개인번호 명단 사진" if roster else "요청서 사진",
        )
        normalized.append((data, filename, roster))
    documents = normalized  # 두 원본 모두 검사한 뒤에만 AI를 호출한다.
    provider = get_provider()
    global _executor
    with _executor_lock:
        if _executor is None or _executor.closed_and_idle:
            _executor = VisionExecutor(settings.ai_max_concurrency)
        executor = _executor
    # 두 원표를 먼저 확보한다. 재확인 실패/시간 초과가 다음 원표 인식을 막지 않게 한다.
    initial: list[tuple[list[RawRequestRow], float, bool]] = []
    for data, filename, roster in documents:
        began = time.monotonic()
        rows = await executor.extract(
            provider, data, filename, settings.ai_timeout_seconds, roster=roster
        )
        initial.append((rows, time.monotonic() - began, _fell_back(provider)))
    if not provider.supports_name_recheck:
        return [
            ImageRead(rows, _fallback_notice(provider, table=True) if switched else "")
            for rows, _elapsed, switched in initial
        ]
    result = []
    for (data, filename, roster), (rows, elapsed, switched) in zip(documents, initial, strict=True):
        table_notice = _fallback_notice(provider, table=True) if switched else ""
        # 재확인은 각 원표의 기존 시간 예산 안에서만 수행한다(다른 사진 소요 시간은 차감하지 않음).
        remaining = settings.ai_timeout_seconds - elapsed
        if remaining <= 0:
            result.append(ImageRead(name_check_unavailable(rows), table_notice))
            continue
        try:
            checked = await executor.extract(
                provider, data, filename, remaining, roster=roster, names_only=True
            )
        except VisionError:
            result.append(ImageRead(name_check_unavailable(rows), table_notice))
        else:
            notices: list[str] = []
            compared = compare_name_reads(rows, checked, roster=roster, notices=notices)
            # 원표는 기본 제공자가 읽고 재확인만 넘어간 경우를 구분해 알린다.
            recheck_notice = (
                _fallback_notice(provider, table=False)
                if _fell_back(provider) and not switched
                else ""
            )
            result.append(ImageRead(compared, join_notices(table_notice, recheck_notice, *notices)))
    return result


def _fell_back(provider: VisionProvider) -> bool:
    return bool(getattr(provider, "fallback_used", False))


def _fallback_notice(provider: VisionProvider, *, table: bool) -> str:
    primary = getattr(provider, "primary_label", "기본 AI")
    secondary = getattr(provider, "secondary_label", "대체 AI")
    if table:
        return (
            f"{primary} 호출이 실패해 {secondary}가 사진을 인식했습니다. "
            "인식 결과를 원본과 대조하세요."
        )
    return f"{primary} 호출이 실패해 이름 재확인은 {secondary}가 수행했습니다."
