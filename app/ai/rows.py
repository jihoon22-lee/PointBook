"""AI와 Mock의 동일한 원문/스키마 계약."""

import json
import re

from app.ai.base import VisionError
from app.services.parsing import MAX_REQUEST_ROWS, ROW_FIELDS, RawRequestRow


def _reject_constant(value: str) -> None:
    raise ValueError("JSON 상수 오류")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 중복 필드")
        result[key] = value
    return result


def load_json(text: str) -> object:
    try:
        return json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise VisionError("AI 응답 JSON을 파싱할 수 없습니다.", code="invalid_json") from None


# 판독마다 달라질 수 있는 하이픈·점·괄호·공백. 줄바꿈은 다른 번호의 경계로 본다.
_SEPARATORS = r"[ \t.()\-\u2010-\u2015\u2212]"
_LONG_NUMBER = re.compile(rf"\d(?:{_SEPARATORS}{{0,3}}\d){{7,}}")
PHONE_ISSUE = "휴대전화 번호의 자릿수를 확인할 수 없습니다. 원본에서 뒷 4자리를 확인하세요."


def _digit_count(text: str) -> int:
    return sum(char.isdigit() for char in text)


def _keep_last_four(text: str) -> str:
    hidden = _digit_count(text) - 4
    result = []
    for char in text:
        if char.isdigit():
            result.append("*" if hidden > 0 else char)
            hidden -= 1
        else:
            result.append(char)
    return "".join(result)


def _hide_long_numbers(value: object, *, longest: int = 7) -> object:
    """초안에 전체 전화번호가 남지 않게 한다. 구분자와 줄바꿈은 유지한다."""
    if isinstance(value, dict):
        return {key: _hide_long_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_hide_long_numbers(item) for item in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        hidden = _hide_long_numbers(str(value), longest=longest)
        return value if hidden == str(value) else hidden
    if not isinstance(value, str):
        return value
    return _LONG_NUMBER.sub(
        lambda match: (
            _keep_last_four(match.group())
            if _digit_count(match.group()) > longest
            else match.group()
        ),
        value,
    )


def _without_phone_numbers(
    item: dict[str, object], *, roster: bool
) -> tuple[dict[str, object], bool]:
    """원문 기록을 만들기 전에 적용한다. 자릿수가 맞지 않는 번호를 가렸는지도 알린다.

    지급표는 개인번호 칸의 휴대전화 전체 번호만 줄이고 다른 원문은 바꾸지 않는다.
    """
    result = dict(item)
    number = result.get("personal_no")
    unclear = False
    if isinstance(number, str):
        plain = re.sub(_SEPARATORS, "", number.strip())
        if re.fullmatch(r"010[0-9]{8}", plain):
            result["personal_no"] = plain[-4:]
        elif roster and _digit_count(number) > 7:
            # 중간 글자를 못 읽은 번호도 나머지 숫자를 남기지 않는다.
            result["personal_no"] = _keep_last_four(number)
            unclear = True
    if roster:
        # 명단에 8자리 포인트번호가 함께 있으면 그대로 둔다.
        result = {
            key: _hide_long_numbers(value, longest=8 if key == "point_no" else 7)
            for key, value in result.items()
        }
    return result, unclear


def parse_rows(text: str, *, roster: bool = False, names_only: bool = False) -> list[RawRequestRow]:
    data = load_json(text)
    if not isinstance(data, list) or not data:
        raise VisionError("AI가 요청서 행 배열을 반환하지 않았습니다.", code="empty_rows")
    if len(data) > MAX_REQUEST_ROWS:
        raise VisionError(f"AI 응답이 최대 {MAX_REQUEST_ROWS}행을 초과했습니다.", code="row_limit")
    rows = []
    for index, item in enumerate(data, 1):
        unclear_phone = False
        if isinstance(item, dict):
            item, unclear_phone = _without_phone_numbers(item, roster=roster)
        elif roster:
            item = _hide_long_numbers(item)
        source = json.dumps(item, ensure_ascii=False)
        if not isinstance(item, dict):
            rows.append(
                RawRequestRow(
                    source_line=source,
                    source_issue=f"AI {index}행: 행 객체가 아닙니다. 원문을 확인하세요.",
                )
            )
            continue
        values = {}
        issues = []
        for key in ROW_FIELDS:
            value = item.get(key, "person" if key == "account_type" else "")
            if key == "account_type" and (
                value is None or (isinstance(value, str) and not value.strip())
            ):
                # 지급표에는 유형 열이 없다. 공용 표시가 없으면 일반 인원으로 검수한다.
                value = "person"
            if value is None:
                values[key] = ""
            elif isinstance(value, str):
                values[key] = value
            elif key == "amount" and type(value) is int:
                values[key] = str(value)
            else:
                values[key] = json.dumps(value, ensure_ascii=False)
                issues.append(f"{key} 필드의 자료형을 확인하세요.")
        if unclear_phone:
            issues.append(PHONE_ISSUE)
        if set(item) - set(ROW_FIELDS):
            issues.append("알 수 없는 필드가 있습니다. 원문을 확인하세요.")
        raw_type = item.get("account_type")
        omitted_type = raw_type is None or (isinstance(raw_type, str) and not raw_type.strip())
        row = RawRequestRow(
            **values,
            source_line=source,
            source_cells=(),
            account_type_input="omitted" if omitted_type else "explicit",
        )
        if not roster and not names_only:
            try:
                row.validated()
            except ValueError as exc:
                # 누락된 포인트번호는 연결 단계에서, 유형 생략 시 빈 개인번호는
                # 기존 공용계정 여부를 확인한 뒤 검수 단계에서 필수 여부를 판단한다.
                field = getattr(exc, "field", "")
                pending_number = field == "point_no" and not row.point_no.strip()
                pending_type = (
                    field == "personal_no"
                    and omitted_type
                    and not row.personal_no.strip()
                    and len(row.personal_no) <= 50
                )
                if not (pending_number or pending_type):
                    issues.append(str(exc))
        row.source_issue = f"AI {index}행: " + " ".join(issues) if issues else ""
        rows.append(row)
    return rows
