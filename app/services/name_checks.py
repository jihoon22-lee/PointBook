"""독립 이름 재판독을 대조한다. 후보는 이름/번호/장부를 자동 변경하지 않는다."""

import json
import re
from collections import Counter, defaultdict
from dataclasses import replace

from app.services.identifiers import normalize_point_no
from app.services.import_notes import EVIDENCE_MARKER
from app.services.parsing import RawRequestRow
from app.services.validation import parse_money

GRADES = {"경": "소방경", "위": "소방위", "장": "소방장", "교": "소방교", "사": "소방사"}
MAX_NAME_CANDIDATES = 5


def normalized_grade(value: str) -> str:
    value = value.strip()
    return GRADES.get(value, value)


def similar_final_consonant(left: str, right: str) -> bool:
    """같은 길이 이름의 한 음절에서 종성만 다른지 판단한다. 자동 연결에는 사용하지 않는다."""
    left, right = left.strip(), right.strip()
    if not left or len(left) != len(right):
        return False
    different = [(a, b) for a, b in zip(left, right, strict=True) if a != b]
    if len(different) != 1:
        return False
    a, b = (ord(char) - 0xAC00 for char in different[0])
    return 0 <= a <= 11171 and 0 <= b <= 11171 and a // 28 == b // 28


def _anchor(row: RawRequestRow, *, roster: bool) -> tuple[str, ...] | None:
    """이름을 제외한 표 안의 근거. 단순 행 위치로는 대응하지 않는다."""
    if not row.name.strip():
        return None
    if roster:
        number = row.personal_no.strip()
        return ("roster", number) if re.fullmatch(r"[0-9]{4}", number) else None
    if row.point_no.strip():
        try:
            return ("point", normalize_point_no(row.point_no))
        except ValueError:
            return None
    if not row.team.strip() or not row.grade.strip():
        return None
    profile = (row.team.strip(), normalized_grade(row.grade))
    try:
        amount = str(parse_money(row.amount))
    except ValueError:
        return None
    return ("payment", *profile, amount, row.personal_no.strip())


def _payment_differences(row: RawRequestRow, other: RawRequestRow) -> list[str]:
    """포인트번호로 대응된 지급표도 다른 칸이 일치해야 한다. 금액 판독 실패는 불일치다."""
    differences = []
    if row.personal_no.strip() != other.personal_no.strip():
        differences.append("개인번호")
    if row.team.strip() != other.team.strip():
        differences.append("팀")
    if normalized_grade(row.grade) != normalized_grade(other.grade):
        differences.append("계급")
    try:
        same_amount = parse_money(row.amount) == parse_money(other.amount)
    except ValueError:
        same_amount = False
    if not same_amount:
        differences.append("충전액")
    return differences


class _NameRead:
    """각 판독의 근거 그룹·이름별 후보와 중복 포인트번호를 색인한다."""

    def __init__(self, rows: list[RawRequestRow], *, roster: bool) -> None:
        self.groups: dict[tuple[str, ...], list[RawRequestRow]] = defaultdict(list)
        self.names: dict[tuple[str, ...], list[RawRequestRow]] = defaultdict(list)
        self.point_counts: Counter[str] = Counter()
        for row in rows:
            if row.point_no.strip():
                try:
                    self.point_counts[normalize_point_no(row.point_no)] += 1
                except ValueError:
                    pass
            anchor = _anchor(row, roster=roster)
            if anchor is not None:
                self.groups[anchor].append(row)
                self.names[(*anchor, row.name.strip())].append(row)

    def point(self, row: RawRequestRow) -> str | None:
        """빈 번호는 허용하고, 잘못되거나 여러 행에서 쓴 번호는 확인 대상으로 남긴다."""
        if not row.point_no.strip():
            return ""
        try:
            number = normalize_point_no(row.point_no)
        except ValueError:
            return None
        return number if self.point_counts[number] == 1 else None

    def unique_candidate(
        self, row: RawRequestRow, anchor: tuple[str, ...], checked: "_NameRead"
    ) -> RawRequestRow | None:
        key = (*anchor, row.name.strip())
        candidates = checked.names.get(key, [])
        if row.source_issue or len(self.names[key]) != 1 or len(candidates) != 1:
            return None
        other = candidates[0]
        left, right = self.point(row), checked.point(other)
        if other.source_issue or left is None or right is None or left != right:
            return None
        return other


def _evidence(row: RawRequestRow) -> dict[str, str]:
    return {
        key: getattr(row, key)
        for key in ("name", "team", "grade", "personal_no", "point_no", "amount")
    }


def require_name_review(
    row: RawRequestRow, message: str, candidates: list[RawRequestRow] | None = None
) -> RawRequestRow:
    result = replace(row)
    result.source_warning = "\n".join(filter(None, [row.source_warning, message]))
    result.source_issue = " ".join(filter(None, [row.source_issue, message]))
    if candidates:
        result.source_line = json.dumps(
            {
                "처음 인식 원문": row.source_line or _evidence(row),
                "이름 재확인 후보": [
                    _evidence(candidate) for candidate in candidates[:MAX_NAME_CANDIDATES]
                ],
                "후보 수": len(candidates),
            },
            ensure_ascii=False,
        )
    return result


def name_check_unavailable(rows: list[RawRequestRow]) -> list[RawRequestRow]:
    return [
        require_name_review(
            row, "이름 재확인을 완료하지 못했습니다. 원본 사진에서 이름을 직접 확인하세요."
        )
        for row in rows
    ]


def compare_name_reads(
    original: list[RawRequestRow],
    checked: list[RawRequestRow],
    *,
    roster: bool = False,
    notices: list[str] | None = None,
) -> list[RawRequestRow]:
    """두 판독에서 근거와 이름이 유일하게 일치하는 행을 개별 확인한다."""
    first = _NameRead(original, roster=roster)
    second = _NameRead(checked, roster=roster)
    matched: set[int] = set()
    result = []
    for row in original:
        anchor = _anchor(row, roster=roster)
        candidates = second.groups.get(anchor, []) if anchor is not None else []
        other = first.unique_candidate(row, anchor, second) if anchor is not None else None
        if anchor is not None and other is not None:
            # 번호 없는 지급표는 이미 팀·계급·개인번호·금액으로 후보를 찾았다.
            fields = _payment_differences(row, other) if anchor[0] == "point" else []
            if not fields:
                matched.add(id(other))
                result.append(replace(row))
                continue
            message = f"이름 재확인에서 {'·'.join(fields)} 판독이 일치하지 않습니다. 원본 사진과 두 판독을 대조하세요."
        elif (
            anchor is not None
            and len(first.groups[anchor]) == len(candidates) == 1
            and row.name.strip() != candidates[0].name.strip()
        ):
            message = f"이름 확인: 처음 인식 ‘{row.name}’ / 재확인 ‘{candidates[0].name}’. 원본 사진과 대조해 사용할 이름을 확인하세요."
        else:
            names = ", ".join(other.name for other in candidates[:MAX_NAME_CANDIDATES])
            message = "이름 재확인의 팀·계급·번호/금액이 다르거나 대응 행이 없거나 중복됩니다. 원본에서 이름과 행을 확인하세요."
            if names:
                message += f" 같은 근거의 후보: {names}" + (
                    f" 외 {len(candidates) - MAX_NAME_CANDIDATES}명"
                    if len(candidates) > MAX_NAME_CANDIDATES
                    else ""
                )
        result.append(require_name_review(row, message, candidates))
    unmatched = [row for row in checked if id(row) not in matched]
    if notices is not None and unmatched:
        label = "개인번호 명단" if roster else "지급표"
        notices.append(
            f"{label} 이름 재확인에서 기존 행과 대응하지 못한 {len(unmatched)}행이 있습니다. "
            "아래 원문을 대조하세요. 이 결과로 요청서 행을 추가하거나 이름을 바꾸지 않았습니다."
            + EVIDENCE_MARKER
            + json.dumps(
                {
                    f"{label} 이름 재판독 미대응 행": [
                        _evidence(row) | ({"원문": row.source_line} if row.source_line else {})
                        for row in unmatched
                    ]
                },
                ensure_ascii=False,
            )
        )
    return result
