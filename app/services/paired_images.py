"""지급표를 기준으로 별도 명단의 개인번호만 보완한다. DB 계정 연결과는 별개다."""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from app.services.name_checks import MAX_NAME_CANDIDATES, normalized_grade, similar_final_consonant
from app.services.parsing import ROW_FIELDS, RawRequestRow

_PERSONAL_NO = re.compile(r"[0-9]{4}")
NUMBERLESS_NOTICE = (
    "개인번호 명단에서 4자리 개인번호를 한 명도 읽지 못했습니다. 명단 양식이 바뀌었거나 사진이 "
    "흐릴 수 있습니다. 번호를 직접 입력하거나, 제목을 포함한 붙여넣기로 다시 입력하세요."
)


@dataclass
class PairedRequest:
    rows: list[RawRequestRow]
    import_notice: str = ""


def _source(row: RawRequestRow) -> dict[str, str]:
    return {key: getattr(row, key) for key in (*ROW_FIELDS, "source_line", "source_issue")}


def _key(row: RawRequestRow) -> tuple[str, str, str]:
    return row.team.strip(), normalized_grade(row.grade), row.name.strip()


def _without_finals(key: tuple[str, str, str]) -> tuple[str, str, str]:
    """동일 팀·계급에서 한글 종성을 뺀 이름으로 후보 범위만 좁힌다."""
    team, grade, name = key
    stem = "".join(
        chr(ord(ch) - (ord(ch) - 0xAC00) % 28) if "가" <= ch <= "힣" else ch for ch in name
    )
    return team, grade, stem


class _RosterIndex:
    def __init__(self, roster: list[RawRequestRow]) -> None:
        self.exact: dict[tuple[str, str, str], list[tuple[int, RawRequestRow]]] = defaultdict(list)
        self.names: dict[str, list[RawRequestRow]] = defaultdict(list)
        self.stems: dict[tuple[str, str, str], list[RawRequestRow]] = defaultdict(list)
        for index, row in enumerate(roster):
            key = _key(row)
            self.exact[key].append((index, row))
            self.names[key[2]].append(row)
            if all(key):
                self.stems[_without_finals(key)].append(row)

    def near_names(self, key: tuple[str, str, str]) -> list[RawRequestRow]:
        return [
            row
            for row in self.stems.get(_without_finals(key), [])
            if similar_final_consonant(key[2], row.name)
        ]


def _has_number(row: RawRequestRow) -> bool:
    return _PERSONAL_NO.fullmatch(row.personal_no.strip()) is not None


def merge_roster(payments: list[RawRequestRow], roster: list[RawRequestRow]) -> PairedRequest:
    """양쪽에서 유일한 팀·계급·이름만 결합하며 중복/불일치는 사람이 확인한다."""
    rows = [replace(row) for row in payments]
    payment_counts = Counter(_key(row) for row in rows)
    by_roster = _RosterIndex(roster)
    used: set[int] = set()
    # 번호를 하나도 못 읽은 명단은 문서 안내로 한 번 알리고 번호 없는 행에는 같은 경고를 붙이지 않는다.
    # 그 행은 연결 전까지 확정할 수 없다. 지급표에 번호가 있는 행은 대조하지 못했다는 경고를 유지한다.
    numberless = bool(roster) and not any(_has_number(row) for row in roster)
    for original, row in zip(payments, rows, strict=True):
        key = _key(row)
        candidates = by_roster.exact.get(key, [])
        related = by_roster.names.get(key[2], [])
        near_names = by_roster.near_names(key)
        warning = ""
        match = candidates[0] if len(candidates) == 1 else None
        if (
            all(key)
            and payment_counts[key] == 1
            and match is not None
            and not match[1].source_issue
            and match[1].account_type == row.account_type == "person"
            and _has_number(match[1])
        ):
            index, other = match
            used.add(index)
            if row.personal_no.strip() and row.personal_no.strip() != other.personal_no.strip():
                warning = "지급표와 개인번호 명단의 번호가 다릅니다. 두 원문을 확인하세요."
            else:
                row.personal_no = other.personal_no.strip()
        elif not numberless or row.personal_no.strip() or row.point_no.strip():
            warning = (
                "명단에서 이 인원의 개인번호 4자리를 읽지 못했습니다. 원본을 확인해 개인번호를 입력하세요."
                if match is not None and not _has_number(match[1])
                else "개인번호 명단과 팀·계급·이름이 다르거나 중복/불완전합니다. 후보를 확인해 개인번호를 입력하세요."
                if related
                else "개인번호 명단에서 이름을 찾지 못했습니다. 개인번호 또는 기존 인원을 직접 확인하세요."
            )
            if near_names:
                names = ", ".join(
                    f"{other.name} ({other.personal_no or '번호 미확인'})"
                    for other in near_names[:MAX_NAME_CANDIDATES]
                )
                warning += f" 받침이 다른 이름 후보: {names}. 같은 사람인지 원본을 확인하세요. 자동 연결하지 않았습니다."
            roster_warnings = dict.fromkeys(
                other.source_warning for other in [*related, *near_names] if other.source_warning
            )
            if roster_warnings:
                warning += "\n명단의 이름 재확인: " + "\n".join(roster_warnings)
        if warning:
            row.source_warning = "\n".join(filter(None, [row.source_warning, warning]))
            row.source_issue = " ".join(filter(None, [row.source_issue, warning]))
        # 자동 보완 전 지급표 원문과 같은 이름의 모든 후보를 보존한다.
        row.source_line = json.dumps(
            {
                "지급표": _source(original),
                "개인번호 명단 후보": [_source(other) for other in related],
                "받침 차이 이름 후보": [
                    _source(other) for other in near_names[:MAX_NAME_CANDIDATES]
                ],
            },
            ensure_ascii=False,
        )
    unused = [other for i, other in enumerate(roster) if i not in used]
    notice = ""
    if unused and numberless:
        notice = NUMBERLESS_NOTICE
    elif unused:
        detail = "; ".join(
            f"{other.team} {other.grade} {other.name} {other.personal_no}" for other in unused
        )
        notice = (
            f"개인번호 명단 중 자동 연결에 사용하지 않은 {len(unused)}명: {detail}. "
            "지급표와 대조하세요. 명단만 보고 충전 행을 추가하지 않았습니다."
        )
    if unused:
        notice += "\n미사용 명단 원문: " + json.dumps(
            [_source(row) for row in unused], ensure_ascii=False
        )
    return PairedRequest(rows, notice)
