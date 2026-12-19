"""여러 비교를 한 번에 검수해도 각 입력과 승인 범위가 유지되어야 한다."""

import json

import pytest
from sqlalchemy import event, func, select

from app import db as database
from app.models import BalanceRecord, MonthlyDraft, Person
from tests.factories import make_person, make_team
from tests.monthly_helpers import review_fields


def comparisons(client, db, size=2):
    team = make_team(db, "등록팀")
    fields = {"month": "2026-08"}
    for i in range(size):
        person = make_person(
            db, f"{100 + i}", f"합성{i}", point_no=f"{100 + i:08d}", grade="소방장", team=team
        )
        for k, v in {
            "row_id": f"row-{i}",
            "account_type": "person",
            "point_no": "",
            "personal_no": person.personal_no,
            "name": person.name,
            "team": "변경팀",
            "grade": "소방사",
            "amount": "200",
            "carry": str(i),
            "note": "\n가\n\n나\n",
        }.items():
            fields[f"{k}_{i}"] = v
    page = client.post("/monthly/review", data=fields)
    assert page.status_code == 200
    return review_fields(page)


def staged(n=2):
    return {
        f"pending_choice_row-{i}:{field}": side
        for i in range(n)
        for field, side in (("team", "current"), ("grade", "incoming"))
    }


def test_batch_applies_once_in_one_round_trip_only_affecting_master_on_confirm(auth_client, db):
    form = comparisons(auth_client, db, 33)
    reads = 0

    def capture(conn, cursor, statement, params, context, executemany):
        nonlocal reads
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            reads += 1

    event.listen(database.engine, "before_cursor_execute", capture)
    try:
        response = auth_client.post(
            "/monthly/choose", data={**form, **staged(33), "apply_choices": "yes"}
        )
    finally:
        event.remove(database.engine, "before_cursor_execute", capture)
    assert [h.status_code for h in response.history] == [303]
    assert response.status_code == 200 and reads <= 50
    fields = review_fields(response)
    assert fields["review_token"] and int(fields["draft_version"]) == int(form["draft_version"]) + 1
    for i in range(33):
        assert fields[f"team_{i}"] == "등록팀" and fields[f"grade_{i}"] == "소방사"
        assert fields[f"note_{i}"] == "\n가\n\n나\n" and fields[f"carry_{i}"] == str(i)
    assert not staged(33).keys() & fields.keys()
    assert set(db.scalars(select(Person.grade))) == {"소방장"}
    done = auth_client.post(
        "/monthly/confirm", data={**fields, "ack_warnings": "yes"}, follow_redirects=False
    )
    assert done.status_code == 303
    db.expire_all()
    assert set(db.scalars(select(Person.grade))) == {"소방사"}
    assert db.scalar(select(func.count(BalanceRecord.id))) == 33


def test_stage_survives_autosave_and_can_be_changed_or_cancelled(auth_client, db):
    form = comparisons(auth_client, db)
    fields = {**form, **staged()}
    saved = auth_client.post("/drafts/save", data=fields)
    assert saved.status_code == 200
    url = "/drafts/" + fields["draft_id"]
    resumed = review_fields(auth_client.get(url))
    assert not resumed["review_token"] and resumed["team_0"] == "변경팀"
    assert staged().items() <= resumed.items()
    resumed["pending_choice_row-0:team"] = "incoming"
    resumed.pop("pending_choice_row-1:team")
    partial = auth_client.post("/monthly/choose", data={**resumed, "apply_choices": "yes"})
    after = review_fields(partial)
    assert after["team_0"] == "변경팀" and not after["review_token"]
    ready = auth_client.post(
        "/monthly/choose", data={**after, "profile_choice": "row-1:team:current"}
    )
    assert review_fields(ready)["review_token"]


@pytest.mark.parametrize(
    "conflict",
    [
        "stale",
        "duplicate",
        "unseen",
        "input",
        "target",
        "invalid",
        "unknown",
        "missing",
        "ambiguous",
    ],
)
def test_invalid_batch_is_atomic(auth_client, db, conflict):
    fields = comparisons(auth_client, db)
    draft = db.get(MonthlyDraft, fields["draft_id"])
    old = draft.payload_json
    payload = {**fields, **staged(), "apply_choices": "yes"}
    if conflict == "stale":
        person = db.scalar(select(Person).where(Person.name == "합성1"))
        person.grade = "변경된계급"
        person.version += 1
        db.commit()
    elif conflict == "ambiguous":
        make_person(db, "101", "합성1", point_no="00010001")
    elif conflict == "duplicate":
        payload["pending_choice_row-1:team"] = ["current", "incoming"]
    elif conflict == "unseen":
        payload["pending_choice_row-1:name"] = "incoming"
    elif conflict == "input":
        payload["team_1"] = "다시입력"
    elif conflict == "target":
        payload["point_no_1"] = payload["point_no_0"]
    elif conflict == "invalid":
        payload["pending_choice_row-1:grade"] = "both"
    elif conflict == "unknown":
        payload["pending_choice_no-such-row:grade"] = "current"
    else:
        payload = fields
    rejected = auth_client.post("/monthly/choose", data=payload)
    assert rejected.status_code == 409
    assert not review_fields(rejected)["review_token"]
    db.refresh(draft)
    assert draft.payload_json == old
    assert not json.loads(old).get("pending_choices")
    assert db.scalar(select(BalanceRecord.id)) is None


def test_reopen_does_not_carry_staged_choices_over_changed_master(auth_client, db):
    form = comparisons(auth_client, db)
    assert auth_client.post("/drafts/save", data={**form, **staged()}).status_code == 200
    person = db.scalar(select(Person).where(Person.name == "합성1"))
    person.grade = "다른계급"
    person.version += 1
    db.commit()
    resumed = auth_client.get("/drafts/" + form["draft_id"])
    fields = review_fields(resumed)
    assert fields["pending_choice_row-0:team"] == "current"
    assert "pending_choice_row-1:grade" not in fields
    assert not fields["review_token"] and "다시 선택" in resumed.text


def test_invalid_link_preserves_staged_choices_for_next_save(auth_client, db):
    staged_fields = staged()
    fields = {**comparisons(auth_client, db), **staged_fields}
    saved = auth_client.post("/drafts/save", data=fields)
    assert saved.status_code == 200
    fields["draft_version"] = str(saved.json()["draft_version"])
    fields["link_row"] = "row-1"
    result = auth_client.post("/monthly/link", data=fields)
    assert result.status_code == 400
    again = review_fields(result)
    assert staged_fields.items() <= again.items()
    again["amount_0"] = "110"
    assert auth_client.post("/drafts/save", data=again).status_code == 200
    assert (
        staged_fields.items()
        <= review_fields(auth_client.get("/drafts/" + fields["draft_id"])).items()
    )


def test_successful_link_clears_only_that_rows_staged_choices(auth_client, db):
    data = {**comparisons(auth_client, db), **staged()}
    person = db.scalar(select(Person).where(Person.name == "합성1"))
    data.update(link_row="row-1", link_person_1=f"{person.id}:{person.version}")
    linked = auth_client.post("/monthly/link", data=data)
    assert linked.status_code == 200
    fields = review_fields(linked)
    assert "pending_choice_row-1:team" not in fields
    assert fields["pending_choice_row-0:team"] == "current"


def test_previously_reviewed_token_cannot_bypass_an_unapplied_batch(auth_client, db):
    form = comparisons(auth_client, db)
    reviewed = review_fields(
        auth_client.post("/monthly/choose", data={**form, **staged(), "apply_choices": "yes"})
    )
    assert reviewed["review_token"]
    saved = auth_client.post(
        "/drafts/save", data={**reviewed, "pending_choice_row-0:team": "incoming"}
    )
    assert saved.status_code == 200
    reviewed["draft_version"] = str(saved.json()["draft_version"])
    reviewed["ack_warnings"] = "yes"
    rejected = auth_client.post("/monthly/confirm", data=reviewed)
    assert rejected.status_code == 409 and "모아 둔" in rejected.text
    assert db.scalar(select(BalanceRecord)) is None
