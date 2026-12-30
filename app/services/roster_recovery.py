"""기존 사진 초안에 함께 저장된 첫 명단과 독립 재판독 근거로 개인번호를 다시 대조한다."""

import json
import re
from collections import Counter, defaultdict
from dataclasses import replace

from app.services.identifiers import normalize_point_no
from app.services.import_notes import split_notice
from app.services.name_checks import normalized_grade
from app.services.parsing import ROW_FIELDS, RawRequestRow

_SECOND_ROSTER = "개인번호 명단 이름 재판독 미대응 행"
_SECOND_PAYMENT = "지급표 이름 재판독 미대응 행"
# 이 형식의 예전 초안만 복구한다. 서로 다른 이름, 호출 실패, 자료형 오류 등은 유지한다.
_COUNT_ISSUE = (
    "이름 재확인의 행 수·팀·계급·번호/금액이 다르거나 중복됩니다. 원본에서 이름과 행을 확인하세요."
)
_MERGE_ISSUE = "개인번호 명단과 팀·계급·이름이 다르거나 중복/불완전합니다. 후보를 확인해 개인번호를 입력하세요."
_MANUAL = "저장된 지급표와 두 명단 판독에서 한 사람으로 대조할 수 없습니다. 원본을 확인해 개인번호를 입력하세요."


def _json(text: str) -> object:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _records(value: object, fields: tuple[str, ...]) -> list[dict[str, str]] | None:
    if not isinstance(value, list) or not all(
        isinstance(item, dict) and all(isinstance(item.get(field), str) for field in fields)
        for item in value
    ):
        return None
    return value


def _documents(notice: str) -> tuple[list[dict[str, str]], list[dict[str, str]]] | None:
    _, evidence = split_notice(notice)
    first = second = None
    for line in evidence.split("\n"):
        doc = _json(line)
        if isinstance(doc, dict) and set(doc) == {_SECOND_PAYMENT}:
            continue
        if isinstance(doc, dict) and set(doc) == {_SECOND_ROSTER} and second is None:
            second = _records(
                doc[_SECOND_ROSTER], ("team", "grade", "name", "personal_no", "point_no", "amount")
            )
            if second is None:
                return None
        elif isinstance(doc, list) and first is None:
            first = _records(doc, (*ROW_FIELDS, "source_issue", "source_line"))
            if first is None:
                return None
        else:
            return None
    return (first, second) if first and second else None


def can_recover_roster(import_notice: str) -> bool:
    documents = _documents(import_notice)
    # 번호를 읽지 못한 명단은 다시 대조해도 보완할 값이 없다.
    return documents is not None and any(
        re.fullmatch(r"[0-9]{4}", row["personal_no"].strip()) for row in documents[0]
    )


def _by_identity(records: list[dict[str, str]]) -> dict[tuple[str, str], list[dict[str, str]]]:
    result: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    for record in records:
        result[record["name"].strip(), record["personal_no"].strip()].append(record)
    return result


def _hidden_checks(unused: list[dict[str, str]]) -> tuple[set[tuple[str, str]], set[str]]:
    # 전역 미대응 행에는 다른 첫 판독 행에 대응된 2차 후보가 빠진다.
    # 구버전에서 대응에 문제가 있는 명단 행은 모두 미사용 명단에 보관되었다.
    seen: set[tuple[str, str]] = set()
    incomplete: set[str] = set()
    for first in unused:
        if first["source_issue"] in ("", _COUNT_ISSUE):
            continue
        stored = _json(first["source_line"])
        if isinstance(stored, dict):
            candidates = _records(stored.get("이름 재확인 후보"), ("name", "personal_no"))
            if candidates and stored.get("후보 수") == len(candidates):
                seen.update(_by_identity(candidates))
                continue
        # 표시 한도로 후보가 생략되었거나 원문에서 유일성을 확인할 수 없다.
        # 포인트번호로 대응된 행에서는 2차의 개인번호가 달라질 수도 있다.
        incomplete.add("*" if first["point_no"].strip() else first["personal_no"].strip())
    return seen, incomplete


def _profile(name: str, team: str, grade: str) -> tuple[str, str, str]:
    return name.strip(), team.strip(), normalized_grade(grade)


def _same_point(first: str, second: str) -> bool:
    if not first.strip() and not second.strip():
        return True
    try:
        return normalize_point_no(first) == normalize_point_no(second)
    except ValueError:
        return False


def _matches_first_read(first: dict[str, str]) -> bool:
    # 원문을 포함한 예전 응답은 중간에 다른 이름 후보가 감싸거나 증거가 훼손되면 사용하지 않는다.
    if not first["source_line"]:
        return True
    raw = _json(first["source_line"])
    if not isinstance(raw, dict) or set(raw) - set(ROW_FIELDS):
        return False
    return all(
        ("" if raw.get(key) is None else raw[key]) == first[key]
        for key in ("name", "grade", "team", "personal_no", "point_no")
    )


def recover_roster(rows: list[RawRequestRow], import_notice: str) -> list[RawRequestRow]:
    """외부 AI와 DB 없이 대조하며 사람 선택·수정값·기존 원문을 보존한다."""
    documents = _documents(import_notice)
    if documents is None:
        return rows
    unused, checked = documents
    first_by_identity, second_by_identity = _by_identity(unused), _by_identity(checked)
    hidden, incomplete = _hidden_checks(unused)
    payment_counts = Counter(_profile(row.name, row.team, row.grade) for row in rows)
    result = []
    for row in rows:
        if row.link_state or row.profile_review or row.point_no or row.personal_no:
            result.append(row)
            continue
        evidence = _json(row.source_line)
        if not isinstance(evidence, dict):
            result.append(row)
            continue
        payment = _records([evidence.get("지급표")], (*ROW_FIELDS, "source_issue"))
        candidates = _records(
            evidence.get("개인번호 명단 후보"), (*ROW_FIELDS, "source_issue", "source_line")
        )
        if not payment or candidates is None:
            result.append(row)
            continue
        original = payment[0]
        key = _profile(row.name, row.team, row.grade)
        if (
            row.account_type != "person"
            or original["account_type"] != "person"
            or original["personal_no"]
            or original["point_no"]
            or _profile(original["name"], original["team"], original["grade"]) != key
        ):
            result.append(row)
            continue
        name = key[0]
        matches = [
            candidate
            for candidate in candidates
            if _profile(candidate["name"], candidate["team"], candidate["grade"]) == key
        ]
        first = matches[0] if len(matches) == 1 else {}
        number = first.get("personal_no", "").strip()
        identity = name, number
        checks = second_by_identity.get(identity, [])
        if (
            not all(key)
            or payment_counts[key] != 1
            or not first
            or first_by_identity.get(identity) != [first]
            or _by_identity(candidates).get(identity) != [first]
            or first["account_type"] != "person"
            or first["source_issue"] != _COUNT_ISSUE
            or _profile(name, first["team"], first["grade"]) != key
            or not re.fullmatch(r"[0-9]{4}", number)
            or not _matches_first_read(first)
            or identity in hidden
            or "*" in incomplete
            or number in incomplete
            or len(checks) != 1
            or not _same_point(first["point_no"], checks[0]["point_no"])
        ):
            warning = row.source_warning or _MANUAL
            result.append(replace(row, source_warning=warning))
            continue
        # 다른 오류와 사용자가 이미 재검수하여 해제한 상태를 그대로 둔다.
        old_blocker = _MERGE_ISSUE + "\n명단의 이름 재확인: " + _COUNT_ISSUE
        original_issue = original["source_issue"]
        combined = " ".join(filter(None, (original_issue, old_blocker)))
        # 브라우저는 multipart 폼의 LF를 CRLF로 제출한다.
        issue = row.source_issue.replace("\r\n", "\n").replace("\r", "\n")
        if issue not in ("", combined):
            result.append(row)
            continue
        warning = row.source_warning.replace("\r\n", "\n").replace("\r", "\n")
        warning = warning.removesuffix(old_blocker).rstrip("\n")
        result.append(
            replace(
                row,
                personal_no=number,
                source_issue=original_issue if row.source_issue else "",
                source_warning=warning,
            )
        )
    return result
