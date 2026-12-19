"""월간 요청서와 현재 프로필의 차이 및 명시적인 선택을 보존한다."""

from dataclasses import dataclass, replace
from typing import Any

from itsdangerous import BadSignature, URLSafeSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload
from starlette.datastructures import FormData

from app.config import get_settings
from app.models import Person
from app.services.identifiers import normalize_point_no
from app.services.parsing import RawRequestRow

PROFILE_FIELDS = ("name", "personal_no", "team", "grade", "account_type")


def _serializer() -> URLSafeSerializer:
    return URLSafeSerializer(get_settings().secret_key, salt="monthly-profile-choices-v1")


def values(row: RawRequestRow) -> dict[str, str]:
    return {key: str(getattr(row, key)).strip() for key in PROFILE_FIELDS}


def current_values(person: Person) -> dict[str, str]:
    return {
        "name": person.name.strip(),
        "personal_no": (person.personal_no or "").strip(),
        "team": person.team.name if person.team else "",
        "grade": person.grade or "",
        "account_type": person.account_type,
    }


def decode(row: RawRequestRow) -> dict[str, Any] | None:
    if not row.profile_review or row.profile_review.startswith("issued:"):
        return None
    try:
        state = _serializer().loads(row.profile_review)
    except BadSignature:
        return None
    if not isinstance(state, dict) or state.get("row_id") != row.row_id:
        return None
    return state


def expected_values(state: dict[str, Any]) -> dict[str, str]:
    return {
        key: state["base"][key]
        if state["choices"].get(key) == "current"
        else state["incoming"][key]
        for key in PROFILE_FIELDS
    }


def original_values(row: RawRequestRow, state: dict[str, Any]) -> dict[str, str]:
    actual, expected = values(row), expected_values(state)
    return {
        key: actual[key] if actual[key] != expected[key] else state["incoming"][key]
        for key in PROFILE_FIELDS
    }


def reset_target(row: RawRequestRow) -> None:
    state = decode(row)
    if state:
        for key, value in original_values(row, state).items():
            setattr(row, key, value)
    row.profile_review = ""


@dataclass(frozen=True)
class ManualLink:
    row_id: str
    person_id: int
    version: int
    point_no: str

    def apply(self, db: Session, rows: list[RawRequestRow]) -> list[RawRequestRow]:
        """화면에서 고른 계정과 포인트번호를 쓰기 잠금 안에서 다시 대조한다."""
        current = db.execute(
            select(Person.version, Person.point_no).where(Person.id == self.person_id)
        ).one_or_none()
        if current is None or current.version != self.version or current.point_no != self.point_no:
            raise ValueError("선택한 인원 정보가 변경되었습니다. 다시 검수하여 후보를 확인하세요.")
        selected = [row for row in rows if row.row_id == self.row_id]
        if len(selected) != 1:
            raise ValueError("연결할 요청서 행을 확인하세요.")
        row = replace(selected[0])
        state = decode(row)
        if not state or state["person_id"] != self.person_id or state["point_no"] != self.point_no:
            reset_target(row)
        row.point_no, row.link_state, row.carry = self.point_no, f"manual:{self.point_no}", ""
        return [row if raw.row_id == self.row_id else raw for raw in rows]


def prepare(row: RawRequestRow, person: Person) -> dict[str, dict[str, Any]]:
    base, actual = current_values(person), values(row)
    state = decode(row)
    if state and (state["person_id"] != person.id or state["point_no"] != person.point_no):
        if state["point_no"] == person.point_no:
            raise ValueError("이 번호에 연결된 인원이 바뀌었습니다. 연결 대상을 다시 확인하세요.")
        reset_target(row)
        actual, state = values(row), None
        row.carry = ""
    unchanged = state is not None and state["base"] == base and expected_values(state) == actual
    if state is None:
        state = {
            "row_id": row.row_id,
            "person_id": person.id,
            "point_no": person.point_no,
            "base": base,
            "incoming": actual,
            "choices": {},
        }
    elif not unchanged:
        expected = expected_values(state)
        incoming = original_values(row, state)
        edited = {key for key in PROFILE_FIELDS if actual[key] != expected[key]}
        if any(key in edited for key in ("name", "personal_no")):
            row.carry = ""
        choices = dict(state["choices"])
        if state["base"] != base:
            choices = {}
            row.carry = ""
        else:
            for key in edited:
                choices.pop(key, None)
        state.update(base=base, incoming=incoming, choices=choices)
    for key, value in (actual if unchanged else expected_values(state)).items():
        setattr(row, key, value)
    if not unchanged:
        row.profile_review = _serializer().dumps(state)
    return {
        key: {
            "current": base[key],
            "incoming": state["incoming"][key],
            "choice": state["choices"].get(key, ""),
            "pending": key not in state["choices"],
            "incoming_allowed": key != "account_type",
        }
        for key in PROFILE_FIELDS
        if base[key] != state["incoming"][key]
    }


def choose(row: RawRequestRow, person: Person, field: str, side: str) -> None:
    state = decode(row)
    if (
        state is None
        or state["person_id"] != person.id
        or state["point_no"] != person.point_no
        or normalize_point_no(row.point_no) != person.point_no
        or state["base"] != current_values(person)
        or expected_values(state) != values(row)
    ):
        raise ValueError("비교할 정보가 변경되었습니다. 새로 표시된 값을 확인하고 다시 선택하세요.")
    if field not in PROFILE_FIELDS or side not in {"current", "incoming"}:
        raise ValueError("선택할 항목과 값을 확인하세요.")
    if state["base"][field] == state["incoming"][field]:
        raise ValueError("비교 화면에 표시된 차이 항목만 선택하세요.")
    if (
        field == "account_type"
        and side == "incoming"
        and state["base"][field] != state["incoming"][field]
    ):
        raise ValueError("유형 변경은 인원 편집에서 확인해 주세요.")
    before = values(row)
    state["choices"][field] = side
    for key, value in expected_values(state).items():
        setattr(row, key, value)
    if any(before[key] != values(row)[key] for key in ("name", "personal_no")):
        row.carry = ""
    row.profile_review = _serializer().dumps(state)


def pending_from_form(form: FormData) -> list[str]:
    return [
        f"{key.removeprefix('pending_choice_')}:{side}"
        for key, side in form.multi_items()
        if key.startswith("pending_choice_")
    ]


def select_profiles(
    db: Session, rows: list[RawRequestRow], actions: list[str]
) -> list[RawRequestRow]:
    """기준 인원을 한 번에 읽고 모든 선택이 유효할 때만 결과 행을 반환한다."""
    requested: dict[str, dict[str, str]] = {}
    for action in actions:
        parts = action.split(":")
        if len(parts) != 3:
            raise ValueError("선택할 항목을 확인하세요.")
        row_id, field, side = parts
        choices = requested.setdefault(row_id, {})
        if field in choices:
            raise ValueError("같은 항목을 중복 선택할 수 없습니다.")
        choices[field] = side
    targets = {row.row_id: replace(row) for row in rows if row.row_id in requested}
    if (
        not targets
        or len(targets) != len(requested)
        or len({row.row_id for row in rows}) != len(rows)
    ):
        raise ValueError("선택할 요청서 행을 확인하세요.")
    points = {key: normalize_point_no(row.point_no) for key, row in targets.items()}
    people = {
        person.point_no: person
        for person in db.scalars(
            select(Person)
            .options(joinedload(Person.team))
            .where(Person.point_no.in_(set(points.values())))
        )
    }
    for row_id, choices in requested.items():
        person = people.get(points[row_id])
        if person is None:
            raise ValueError("연결된 인원이 변경되었습니다. 다시 연결하세요.")
        for field, side in choices.items():
            choose(targets[row_id], person, field, side)
    return [targets.get(row.row_id, row) for row in rows]


def visible_choices(
    actions: list[str], submitted: list[RawRequestRow], reviewed: list[RawRequestRow]
) -> dict[str, str]:
    """열어 본 뒤 기준이 달라진 행에는 이전 화면의 선택을 적용하지 않는다."""
    unchanged = {
        old.row_id
        for old, new in zip(submitted, reviewed, strict=True)
        if old.profile_review and old.profile_review == new.profile_review
    }
    return {
        key: side
        for action in actions
        for key, _, side in [action.rpartition(":")]
        if key.partition(":")[0] in unchanged
    }
