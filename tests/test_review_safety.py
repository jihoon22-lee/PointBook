"""합성 요청서에서 입력→자동 저장→재검수→확정의 실제 HTTP 경계를 검증한다."""

import json

import pytest
from sqlalchemy import func, select

from app.models import BalanceRecord, LedgerOperation, MonthlyDraft, Person
from tests.factories import make_person
from tests.monthly_helpers import review_fields
from tests.test_ledger_corrections import apply, correction, setup_ledger
from tests.test_review_performance import request_data
from tests.test_xlsx import workbook_data


def _post_sheet(client, data):
    return client.post(
        "/monthly/upload",
        data={"month": "2026-08"},
        files={"file": ("request.xlsx", data)},
    )


@pytest.mark.parametrize("state", ["new", ""])
@pytest.mark.parametrize(
    "change", [{"point_no_0": "00000022"}, {"name_0": "합성다른이름"}, {"personal_no_0": "0022"}]
)
def test_issued_account_must_not_inherit_a_different_targets_carry(auth_client, db, state, change):
    original = review_fields(
        auth_client.post("/monthly/review", data={**request_data(), "link_state_0": state})
    )
    original.update(change)
    second = auth_client.post("/monthly/review", data=original)
    fields = review_fields(second)
    assert fields["carry_0"] == ""
    assert fields["note_0"] == original["note_0"] and fields["amount_0"] == "100"
    assert "이전 입력" in second.text and "35" in second.text
    assert auth_client.post("/monthly/confirm", data=fields).status_code == 400
    assert db.scalar(select(func.count(BalanceRecord.id))) == 0
    fields.update(carry_0="0", ack_warnings="yes")
    assert (
        auth_client.post("/monthly/confirm", data=fields, follow_redirects=False).status_code == 303
    )
    assert db.scalar(select(BalanceRecord.carry_balance)) == 0


def test_new_number_first_issue_and_equivalent_separators_preserve_carry(auth_client):
    form = {**request_data(), "link_state_0": "new", "point_no_0": ""}
    fields = review_fields(auth_client.post("/monthly/review", data=form))
    for number in ("00000011", "0000-0011", "0000 0011"):
        fields["point_no_0"] = number
        fields = review_fields(auth_client.post("/monthly/review", data=fields))
        assert fields["carry_0"] == "35" and fields["review_token"]


def test_identity_change_reports_saved_values_and_retains_old_carry(auth_client, db):
    make_person(db, "0011", "합성대원", grade="")
    next_person = make_person(db, "0022", "합성다른대원", grade="")
    fields = review_fields(
        auth_client.post("/monthly/review", data={**request_data(), "point_no_0": ""})
    )
    fields.update(name_0=next_person.name, personal_no_0=next_person.personal_no, carry_0="99")
    saved = auth_client.post("/drafts/save", data=fields)
    assert saved.status_code == 200
    patch = saved.json()["row_updates"][fields["row_id_0"]]
    assert patch["point_no"] == next_person.point_no and patch["carry"] == ""
    assert "다시 입력" in patch["reason"]
    page = auth_client.get("/drafts/" + fields["draft_id"])
    assert review_fields(page)["carry_0"] == ""
    assert "이전 입력" in page.text and "99" in page.text


@pytest.mark.parametrize(
    "field", ["amount", "carry", "personal_no", "point_no", "team", "name", "grade"]
)
def test_single_line_inputs_preserve_embedded_newline_until_edited(auth_client, db, field):
    original = request_data()
    key = field + "_0"
    original[key] = "12\n34" if field != "point_no" else "0000\n0011"
    first = auth_client.post("/monthly/review", data=original)
    assert first.status_code == 400
    values = review_fields(first)
    assert values[key] == original[key] and not values["review_token"]
    assert f'<textarea data-field="{field}"' in first.text
    again = auth_client.post("/monthly/review", data=values)
    assert again.status_code == 400
    fields = review_fields(again)
    assert fields[key] == original[key] and not fields["review_token"]
    fields[key] = request_data()[key]
    corrected = auth_client.post("/monthly/review", data=fields)
    assert corrected.status_code == 200
    assert review_fields(corrected)["review_token"]
    assert db.scalar(select(Person)) is None


@pytest.mark.parametrize("action", ["correct", "ack"])
def test_numeric_id_needs_field_correction_or_explicit_ack(auth_client, db, action):
    make_person(db, "0012", "합성", grade="", point_no="00000101")
    make_person(db, "12", "합성", grade="", point_no="00000102")
    data = workbook_data(version="2", rows=[[1, "person", "", "합성", "", 100, 12, "", 0]])
    first = _post_sheet(auth_client, data)
    assert first.status_code == 400
    fields = review_fields(first)
    fields["source_issue_0"] = ""
    fields["note_0"] = "다른 셀 수정"
    save = auth_client.post("/drafts/save", data=fields)
    assert save.status_code == 200
    fields["draft_version"] = save.json()["draft_version"]
    same = auth_client.post("/monthly/review", data=fields)
    assert same.status_code == 400 and "G5" in same.text
    values = review_fields(same)
    assert not values["review_token"] and not values["point_no_0"]
    if action == "correct":
        values["personal_no_0"] = "0012"
    else:
        values["confirm_personal_no_0"] = "yes"
    ready = auth_client.post("/monthly/review", data=values)
    assert ready.status_code == 200
    result = review_fields(ready)
    assert result["review_token"] and not result["source_issue_0"]
    assert result["point_no_0"] == ("00000101" if action == "correct" else "00000102")


def test_formula_text_and_identity_checked_separately_across_autosave(auth_client, db):
    data = workbook_data(
        rows=[[1, "person", "", "합성", "", 100, 12, "00000101", "", 0]],
        modify=lambda wb: setattr(wb["요청서"]["I5"], "value", "=1+2"),
    )
    fields = review_fields(_post_sheet(auth_client, data))
    fields["personal_no_0"] = "0012"
    saved = auth_client.post("/drafts/save", data=fields)
    assert saved.status_code == 200
    fields["draft_version"] = saved.json()["draft_version"]
    fields["confirm_note_0"] = "yes"
    unresolved = auth_client.post("/monthly/review", data=fields)
    assert unresolved.status_code == 400 and "I5" in unresolved.text
    values = review_fields(unresolved)
    assert values["note_0"] == "=1+2" and not values["review_token"]
    values["note_0"] = "확인한 값"
    ready = auth_client.post("/monthly/review", data=values)
    assert review_fields(ready)["review_token"]
    row = json.loads(db.get(MonthlyDraft, values["draft_id"]).payload_json)["rows"][0]
    assert "=1+2" in row["source_line"]
    assert not row["source_issue"]


def test_no_backup_aborts_monthly_and_preserves_active_draft(auth_client, db, monkeypatch):
    fields = review_fields(auth_client.post("/monthly/review", data=request_data()))
    monkeypatch.setattr("app.routers.monthly.backup_database", lambda: None)
    r = auth_client.post("/monthly/confirm", data=fields)
    assert r.status_code == 409 and "백업" in r.text
    assert review_fields(r)["carry_0"] == "35"
    assert db.get(MonthlyDraft, fields["draft_id"]).status == "active"
    assert db.scalar(select(LedgerOperation)) is None
    assert db.scalar(select(Person)) is None


def test_no_backup_aborts_correction(client, db, monkeypatch):
    from app.services.backup import BackupError

    person, records = setup_ledger(db)
    monkeypatch.setattr("app.services.ledger.backup_database", lambda: None)
    with pytest.raises(BackupError):
        apply(db, correction(db, person))
    db.rollback()
    assert records[0].amount == 100 and db.scalar(select(LedgerOperation)) is None


@pytest.mark.parametrize("initial_amount", ["100", "12\n34"])
def test_first_connection_after_unlinked_identity_edit_drops_old_carry(
    auth_client, db, initial_amount
):
    person = make_person(db, "0022", "대상변경", point_no="00000022", grade="")
    original = {**request_data(), "point_no_0": "", "amount_0": initial_amount}
    fields = review_fields(auth_client.post("/monthly/review", data=original))
    fields.update(name_0=person.name, personal_no_0=person.personal_no, amount_0="100")
    response = auth_client.post("/monthly/review", data=fields)
    revised = review_fields(response)
    assert revised["point_no_0"] == person.point_no and revised["carry_0"] == ""
    assert "이전 입력" in response.text
    assert auth_client.post("/monthly/confirm", data=revised).status_code == 400
    assert db.scalar(select(BalanceRecord)) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"fork": "yes"},
        {"row_id_0": "changed-identifier"},
        {"row_id_0": "", "input_source": "manual"},
    ],
)
def test_unresolved_sheet_checks_survive_fork_and_cannot_move_to_another_row(
    auth_client, db, changes
):
    make_person(db, "0012", "합성", grade="", point_no="00000101")
    make_person(db, "12", "합성", grade="", point_no="00000102")
    first = _post_sheet(
        auth_client,
        workbook_data(version="2", rows=[[1, "person", "", "합성", "", 100, 12, "", 0]]),
    )
    fields = review_fields(first)
    original = fields["draft_id"]
    fields.update(source_issue_0="", **changes)
    result = auth_client.post("/drafts/save", data=fields)
    if "fork" in changes:
        assert result.status_code == 200
        assert result.json()["draft_id"] != original
        reopened = auth_client.get("/drafts/" + result.json()["draft_id"])
        after = review_fields(reopened)
        assert "G5" in after["source_issue_0"] and not after["review_token"]
        assert not after["point_no_0"]
    else:
        assert result.status_code == 409
    assert db.scalar(select(BalanceRecord)) is None


@pytest.mark.parametrize("when", ["lock", "after"])
def test_reused_point_never_silently_binds_to_different_person(auth_client, db, monkeypatch, when):
    from sqlalchemy.orm import Session

    from app import db as db_module
    from app.services import drafts

    a = make_person(db, "0011", "합성대원", point_no="00000011", grade="")
    b = make_person(db, "0011", "합성대원", point_no="00000022", grade="")
    ids = a.id, b.id
    fields = review_fields(
        auth_client.post("/monthly/review", data={**request_data(), "point_no_0": ""})
    )
    fields.update(link_row=fields["row_id_0"], link_person_0=f"{a.id}:{a.version}")
    start = drafts.start_write

    def switch():
        with Session(db_module.engine) as other:
            before, after = [other.get(Person, pid) for pid in ids]
            before.point_no = "00000999"
            before.version += 1
            other.flush()
            after.point_no = "00000011"
            after.version += 1
            other.commit()

    def switch_and_lock(session):
        switch()
        start(session)

    if when == "lock":
        monkeypatch.setattr(drafts, "start_write", switch_and_lock)
    response = auth_client.post("/monthly/link", data=fields)
    if when == "lock":
        assert response.status_code == 409
        assert db.get(MonthlyDraft, fields["draft_id"]).version == int(fields["draft_version"])
    else:
        assert response.status_code == 200
        switch()
        response = auth_client.get("/drafts/" + fields["draft_id"])
        assert "다시 확인" in response.text
    result = review_fields(response)
    assert not result["review_token"] and not result["point_no_0"]
    assert db.scalar(select(BalanceRecord)) is None


@pytest.mark.parametrize("change", ["duplicate", "master", "issued", "moved"])
def test_reopen_preserves_reset_carry_through_next_save(auth_client, db, change):
    from app.services.absent_carries import preserved_entries

    form = request_data()
    if change != "issued":
        person = make_person(db, "0011", "합성대원", point_no="00000011", grade="")
    if change == "duplicate":
        form["point_no_0"] = ""
    start = review_fields(auth_client.post("/monthly/review", data=form))
    if change == "duplicate":
        make_person(db, "0011", "합성대원", grade="", point_no="00000022")
    elif change == "issued":
        make_person(db, "0011", "합성대원", grade="", point_no="00000011")
    else:
        if change == "moved":
            person.point_no = "00001234"
        else:
            person.grade = "소방장"
        person.version += 1
        db.commit()
    opened = auth_client.get("/drafts/" + start["draft_id"])
    fields = review_fields(opened)
    assert fields["carry_0"] == "" and "이전 입력" in opened.text
    if change == "moved":
        assert not fields["point_no_0"] and not fields["review_token"]
    fields["note_0"] = "추가 입력"
    assert auth_client.post("/drafts/save", data=fields).status_code == 200
    stored = json.loads(db.get(MonthlyDraft, start["draft_id"]).payload_json)
    assert [e["value"] for e in preserved_entries(stored["preserved_absent_carries"])] == ["35"]


def test_partial_sheet_checks_not_revived_by_fork(auth_client):
    data = workbook_data(
        rows=[[1, "person", "", "합성", "", 100, 12, "00000101", "", 0]],
        modify=lambda wb: setattr(wb["요청서"]["I5"], "value", "=4"),
    )
    form = review_fields(_post_sheet(auth_client, data))
    form.update(confirm_personal_no_0="yes")
    partial = auth_client.post("/monthly/review", data=form)
    assert partial.status_code == 400 and 'name="confirm_personal_no_0"' not in partial.text
    assert "G5:" not in review_fields(partial)["source_issue_0"]
    fork = auth_client.post("/drafts/save", data={**review_fields(partial), "fork": "yes"})
    opened = auth_client.get("/drafts/" + fork.json()["draft_id"])
    values = review_fields(opened)
    assert 'name="confirm_personal_no_0"' not in opened.text
    values["note_0"] = "직접 확인"
    assert review_fields(auth_client.post("/monthly/review", data=values))["review_token"]


def test_deleted_row_checkbox_never_confirms_next_numeric_cell(auth_client, db):
    make_person(db, "12", "합성", grade="", point_no="00000102")
    data = workbook_data(
        version="2",
        rows=[
            [1, "person", "", "다른합성", "", 100, 23, "", 0],
            [2, "person", "", "합성", "", 100, 12, "", 0],
        ],
    )
    fields = review_fields(_post_sheet(auth_client, data))
    sparse = {k: v for k, v in fields.items() if not k.endswith("_0")}
    sparse["confirm_personal_no_0"] = "yes"
    checked = auth_client.post("/monthly/review", data=sparse)
    row = review_fields(checked)
    assert checked.status_code == 400 and not row["review_token"] and not row["point_no_0"]
    assert "G6:" in row["source_issue_0"]


def test_second_save_with_superseded_identity_does_not_revive_reset_amount(auth_client):
    form = review_fields(auth_client.post("/monthly/review", data=request_data()))
    form["name_0"] = "바뀐이름"
    save = auth_client.post("/drafts/save", data=form)
    assert save.json()["row_updates"][form["row_id_0"]]["carry"] == ""
    form["draft_version"] = str(save.json()["draft_version"])
    form["team_0"] = "다른팀"
    again = auth_client.post("/drafts/save", data=form)
    assert again.status_code == 200
    restored = review_fields(auth_client.get("/drafts/" + form["draft_id"]))
    assert restored["carry_0"] == "" and restored["team_0"] == "다른팀"
    restored["carry_0"] = "88"
    assert auth_client.post("/drafts/save", data=restored).status_code == 200
    assert review_fields(auth_client.get("/drafts/" + form["draft_id"]))["carry_0"] == "88"


@pytest.mark.parametrize("kind,field", [("correct", "carry"), ("adjust", "total")])
def test_correction_without_snapshot_reports_reason_and_preserves_input(
    auth_client, db, monkeypatch, kind, field
):
    from tests.test_profiles import form_values

    person, records = setup_ledger(db)
    url = f"/ledger/{kind}/{person.id}"
    fields = form_values(auth_client.get(url))
    fields.update(reason="합성 사유", **{field: "123"})
    reviewed = form_values(auth_client.post(url + "/preview", data=fields))
    monkeypatch.setattr("app.services.ledger.backup_database", lambda: None)
    response = auth_client.post(url + "/apply", data=reviewed)
    assert response.status_code == 409 and "백업" in response.text
    assert form_values(response)[field] == "123"
    assert records[0].amount == 100 and db.scalar(select(LedgerOperation)) is None


def test_reentered_carry_after_new_account_was_registered_survives_save(auth_client, db):
    fields = review_fields(auth_client.post("/monthly/review", data=request_data()))
    make_person(db, "0011", "합성대원", point_no="00000011", grade="")
    url = "/drafts/" + fields["draft_id"]
    reopened = review_fields(auth_client.get(url))
    assert reopened["carry_0"] == ""
    reopened["carry_0"] = "85"
    saved = auth_client.post("/drafts/save", data=reopened)
    assert saved.status_code == 200
    assert review_fields(auth_client.get(url))["carry_0"] == "85"


def test_legacy_sheet_resumes_coordinate_without_cell_checks(auth_client, db):
    from app.services.drafts import DraftError, verify_draft_for_confirm

    data = workbook_data(rows=[[1, "person", "", "합성", "", 100, "0012", 12, "", 0]])
    fields = review_fields(_post_sheet(auth_client, data))
    draft = db.get(MonthlyDraft, fields["draft_id"])
    with pytest.raises(DraftError, match="Excel"):
        verify_draft_for_confirm(
            db,
            draft_id=draft.id,
            owner_id=draft.owner_id,
            version=str(draft.version),
            request_key=draft.request_key,
        )
    legacy = json.loads(draft.payload_json)
    legacy.pop("cell_checks")
    draft.payload_json = json.dumps(legacy)
    db.commit()
    opened = auth_client.get("/drafts/" + draft.id)
    assert 'name="confirm_point_no_0"' in opened.text
    fields = review_fields(opened)
    fields.update(point_no_0="00000012")
    checked = auth_client.post("/monthly/review", data=fields)
    assert checked.status_code == 200 and review_fields(checked)["review_token"]


def test_sheet_sequence_formula_must_be_fixed_in_file(auth_client):
    data = workbook_data(modify=lambda book: setattr(book["요청서"]["A5"], "value", "=1+1"))
    first = _post_sheet(auth_client, data)
    for _ in range(2):
        assert first.status_code == 400 and "원본 파일에서 수정" in first.text
        values = review_fields(first)
        assert "=1+1" in values["source_line_0"] and not values["review_token"]
        first = auth_client.post("/monthly/review", data={**values, "confirm_sequence_0": "yes"})


def test_fork_expired_draft_uses_only_preserved_screen_values(auth_client, db):
    from datetime import timedelta

    from app.models import utcnow

    form = review_fields(auth_client.post("/monthly/review", data=request_data()))
    original = db.get(MonthlyDraft, form["draft_id"])
    original.expires_at = utcnow() - timedelta(seconds=5)
    db.commit()
    fork = auth_client.post("/drafts/save", data={**form, "fork": "yes", "note_0": "새 입력"})
    assert fork.status_code == 200 and fork.json()["draft_id"] != original.id
    assert (
        review_fields(auth_client.get("/drafts/" + fork.json()["draft_id"]))["note_0"] == "새 입력"
    )
    assert (
        auth_client.post(
            "/drafts/save", data={**form, "fork": "yes", "draft_id": "missing-id"}
        ).status_code
        == 404
    )
