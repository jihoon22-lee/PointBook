"""R15~R19. 오래된 팀 화면, 이력 표시, 원장과 최신 정정판 대사 회귀."""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event, func, select

from app.models import BalanceRecord, BalanceRevision, LedgerOperation, MonthlySnapshot, Team
from app.services.history import record_data
from app.services.integrity import apply_repair, inspect_ledger, repair_plan
from app.services.ledger import adjustment_plan, ledger_version, start_write
from tests.factories import make_person, make_team
from tests.test_ledger_corrections import apply, correction, setup_ledger
from tests.test_legacy_status import legacy_record
from tests.test_profiles import _apply, _edit_form, _new_form, form_values


@pytest.mark.parametrize("action", ["color", "delete"])
@pytest.mark.parametrize("version", ["", "wrong", "0"])
def test_team_writes_require_a_valid_version(auth_client, db, action, version):
    team = make_team(db, "합성 보존팀")
    data = {"color": "#abcdef"}
    if version:
        data["base_version"] = version
    response = auth_client.post(f"/teams/{team.id}/{action}", data=data, follow_redirects=False)
    assert response.status_code == 409
    db.refresh(team)
    assert team.color == "#4a7dbd"
    assert ledger_version(db) == 1
    assert db.scalar(select(func.count(LedgerOperation.id))) == 0


@pytest.mark.parametrize("action", ["color", "delete"])
def test_old_tab_cannot_change_reused_team_id(auth_client, db, action):
    team_id = make_team(db, "합성 구팀").id
    base = str(ledger_version(db))
    deleted = auth_client.post(
        f"/teams/{team_id}/delete", data={"base_version": base}, follow_redirects=False
    )
    assert deleted.status_code == 303
    auth_client.post("/teams", data={"name": "합성 새팀", "color": "#112233"})
    current = db.scalar(select(Team).where(Team.name == "합성 새팀"))
    assert current.id == team_id
    member = make_person(db, "101", "합성인원", team=current)
    version = ledger_version(db)
    response = auth_client.post(
        f"/teams/{team_id}/{action}",
        data={"base_version": base, "color": "#ffffff"},
        headers={"Accept": "application/json"} if action == "color" else {},
        follow_redirects=False,
    )
    assert response.status_code == 409
    if action == "color":
        assert "다시" in response.json()["error"]
    db.refresh(current)
    db.refresh(member)
    assert (current.name, current.color, member.team_id) == ("합성 새팀", "#112233", team_id)
    assert ledger_version(db) == version
    assert db.scalar(select(func.count(LedgerOperation.id))) == 1


def test_page_version_and_color_response_protect_all_teams(auth_client, db):
    first = make_team(db, "첫팀")
    second = make_team(db, "다음팀")
    before = form_values(auth_client.get("/teams"))["base_version"]
    response = auth_client.post(
        f"/teams/{first.id}/color",
        data={"color": "#123abc", "base_version": before},
        headers={"Accept": "application/json"},
    )
    version = response.json()["base_version"]
    assert int(version) == int(before) + 1
    assert auth_client.get("/teams").text.count(f'name="base_version" value="{version}"') == 4
    assert (
        auth_client.post(f"/teams/{second.id}/delete", data={"base_version": before}).status_code
        == 409
    )
    assert (
        auth_client.post(
            f"/teams/{second.id}/delete", data={"base_version": version}, follow_redirects=False
        ).status_code
        == 303
    )


def test_one_of_two_concurrent_team_changes_can_use_the_same_version(auth_client, db):
    team_id = make_team(db, "합성 동시팀").id
    fields = form_values(auth_client.get("/teams"))

    def submit(action):
        return auth_client.raw_request(
            "POST",
            f"/teams/{team_id}/{action}",
            data={
                "base_version": fields["base_version"],
                "csrf_token": fields["csrf_token"],
                "color": "#ff7700",
            },
            follow_redirects=False,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        color, delete = pool.map(submit, ["color", "delete"])
    assert sorted([color.status_code, delete.status_code]) == [303, 409]
    assert ledger_version(db) == int(fields["base_version"]) + 1
    db.expire_all()
    team = db.get(Team, team_id)
    if color.status_code == 303:
        assert team.color == "#ff7700"
        assert db.scalar(select(func.count(LedgerOperation.id))) == 0
    else:
        assert team is None
        assert db.scalar(select(func.count(LedgerOperation.id))) == 1


def test_existing_shared_account_keeps_grade_when_moving_teams(auth_client, db):
    team = make_team(db, "이동할 팀")
    person = make_person(
        db, "", "합성 공용", grade="소방교", point_no="00000003", account_type="shared"
    )
    person.personal_no = None
    person.current_carry_balance = 77
    db.commit()
    path = f"/people/{person.id}/edit"
    data = _edit_form(auth_client, person, team_id=str(team.id))
    preview = auth_client.post(path, data=data)
    assert _apply(auth_client, path, data, preview).status_code == 303
    db.refresh(person)
    assert (person.grade, person.team_id, person.current_carry_balance) == ("소방교", team.id, 77)
    clear = _edit_form(auth_client, person, grade="")
    assert _apply(auth_client, path, clear, auth_client.post(path, data=clear)).status_code == 303
    db.refresh(person)
    assert person.grade == ""


def test_new_profile_audit_shows_absent_before_and_initial_amount(auth_client, db):
    data = _new_form(auth_client, carry_balance="700", amount="300")
    preview = auth_client.post("/people/new", data=data)
    assert _apply(auth_client, "/people/new", data, preview).status_code == 303
    op = db.scalar(select(LedgerOperation))
    detail = auth_client.get("/ledger/operations/" + op.request_key)
    assert detail.status_code == 200
    assert "신규" in detail.text and "1,000원" in detail.text
    assert "합성 인원" in detail.text


def test_correction_and_adjustment_identify_current_owner_including_number_reuse(auth_client, db):
    person, _ = setup_ledger(db)
    corrected = apply(db, correction(db, person))
    adjusted = apply(
        db,
        adjustment_plan(
            db,
            person_id=person.id,
            total="2250",
            reason="합성 보정",
            note="보정 첫 줄\n\n합성 다음 줄",
            request_key=uuid.uuid4().hex,
        ),
    )
    old_point = person.point_no
    person.point_no = "00002222"
    person.name = "합성 현재"
    db.commit()
    make_person(db, "3333", "합성 별개", point_no=old_point)
    for operation in [corrected, adjusted]:
        before = operation.detail_json
        page = auth_client.get(operation.result_url)
        assert page.status_code == 200
        assert "합성 현재(0000 2222)" in page.text and "합성 별개" not in page.text
        db.refresh(operation)
        assert before == operation.detail_json
        if operation.kind == "adjustment":
            assert "2,250" in page.text and "보정 첫 줄\n\n합성 다음 줄" in page.text
        else:
            assert "2026-05" in page.text and "2026-07" in page.text


def test_repair_detail_shows_person_and_current_balance_changes(auth_client, db):
    person, records = setup_ledger(db)
    records[1].usage = 1234
    person.current_amount = 8900
    db.commit()
    plan = repair_plan(db, reason="합성 대조", request_key=uuid.uuid4().hex)
    start_write(db)
    url = apply_repair(db, plan, plan.token, 1)
    db.commit()
    page = auth_client.get(url)
    assert page.status_code == 200
    assert "합성정정(0000 8101)" in page.text
    assert "9,000원" in page.text and "130원" in page.text
    assert "1,234" in page.text


@pytest.mark.parametrize("field", ["amount", "note", "observed_at", "profile_data", "version"])
def test_changed_record_input_blocks_repair_even_when_arithmetic_agrees(auth_client, db, field):
    person, records = setup_ledger(db)
    record = records[-1]
    if field == "amount":
        record.amount = person.current_amount = 150
        record.total = record.carry_balance + record.amount
    elif field == "note":
        record.note = "다른 비고"
    elif field == "observed_at":
        record.observed_at = None
    elif field == "profile_data":
        record.profile_data = "{}"
    else:
        record.version += 1
    db.commit()
    page = auth_client.get("/ledger/integrity")
    assert "정정판" in page.text and "합성정정(0000 8101)" in page.text
    assert not page.context["report"].healthy
    assert 'action="/ledger/repair/preview"' not in page.text
    person.current_amount += 1
    db.commit()
    with pytest.raises(ValueError, match="자동 계산 복구"):
        repair_plan(db, reason="계산 대조", request_key=uuid.uuid4().hex)


def test_missing_revision_blocks_repair_without_creating_an_original(client, db):
    person = make_person(db, "4444", "합성 미확인")
    snap = MonthlySnapshot(month="2026-01")
    db.add(BalanceRecord(snapshot=snap, person_id=person.id, amount=100, total=100))
    db.commit()
    report = inspect_ledger(db)
    assert report.blocking and "정정판" in report.blocking[0]
    assert db.scalar(select(func.count(BalanceRevision.id))) == 0


@pytest.mark.parametrize(
    ("stamp", "micros", "blocked"),
    [
        ("2026-01-02T00:00:00.1", 100000, False),
        ("2026-01-02 00:00:00.100", 100000, False),
        ("2026-01-02T00:00:00.100000", 100000, False),
        ("2026-01-02T00:00:00", 0, False),
        ("2026-01-02T00:00:01.1", 100000, True),
        ("2026-01-02T00:00:00.1000001", 100000, True),
        ("2026-13-02T00:00:00.1", 100000, True),
        (None, 100000, True),
    ],
)
def test_revision_compares_the_instant_not_the_timestamp_format(
    client, db, monkeypatch, stamp, micros, blocked
):
    from app.services import history
    from tests.test_history_reports import moment, record

    person = make_person(db, "740", "합성시각")
    person.current_amount = 100
    db.commit()
    monkeypatch.setattr(
        history,
        "record_data",
        lambda row, month=None: {**record_data(row, month), "observed_at": stamp},
    )
    record(db, person, "2026-01", amount=100, at=moment(2026, 1, 2).replace(microsecond=micros))
    assert bool(inspect_ledger(db).blocking) is blocked


@pytest.mark.parametrize("corruption", ["newer", "invalid", "total", "version", "profile"])
def test_latest_revision_is_checked_even_for_valid_ledger(client, db, corruption):
    _, records = setup_ledger(db)
    record = records[0]
    data = record_data(record)
    if corruption != "newer":
        record.version = 2
    if corruption != "version":
        data["version"] = 2
    if corruption == "total":
        data["total"] = 555
    if corruption == "profile":
        data["profile"] = []
    db.add(
        BalanceRevision(
            record_id=record.id,
            version=2,
            data_json="bad" if corruption == "invalid" else json.dumps(data),
            source="synthetic",
        )
    )
    db.commit()
    report = inspect_ledger(db)
    assert not report.healthy
    assert report.blocking and "정정판" in report.blocking[0]


def test_changed_original_between_review_and_repair_is_not_refrozen(auth_client, db):
    _, records = setup_ledger(db)
    records[0].usage = 900
    db.commit()
    values = form_values(auth_client.get("/ledger/integrity"))
    values["reason"] = "합성 복구 확인"
    preview = auth_client.post("/ledger/repair/preview", data=values)
    assert preview.status_code == 200
    records[0].note = "외부 변경 보존"
    db.commit()
    response = auth_client.post("/ledger/repair/apply", data=form_values(preview))
    assert response.status_code in {400, 409}
    assert "정정판" in response.text
    db.refresh(records[0])
    assert (records[0].note, records[0].usage) == ("외부 변경 보존", 900)
    assert db.scalar(select(func.count(BalanceRevision.id))) == 3
    assert db.scalar(select(func.count(LedgerOperation.id))) == 0


def test_multiple_unknown_records_use_one_revision_query(client, db):
    person = make_person(db, "105", "합성 미확인")
    for month in ("2025-04", "2025-08", "2026-01"):
        legacy_record(db, person, month, 0, source="unknown")
    queries = []

    def count_queries(conn, cursor, statement, params, context, executemany):
        if "balance_revisions" in statement:
            queries.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", count_queries)
    try:
        report = inspect_ledger(db)
    finally:
        event.remove(engine, "before_cursor_execute", count_queries)
    assert report.healthy and report.unknown_history == 3
    assert len(queries) == 1


def test_historical_payment_status_is_compared_without_rewriting_baseline(client, db):
    person = make_person(db, "101", "합성 이관", status="active")
    legacy_record(db, person, "2025-04", 0, source="master_at_migration")
    revision = db.scalar(select(BalanceRevision))
    before = revision.data_json
    assert json.loads(before)["profile"]["status"] == "active"
    assert inspect_ledger(db).healthy
    db.refresh(revision)
    assert before == revision.data_json


@pytest.mark.parametrize("corruption", ["duplicate", "nested", "constant"])
def test_ambiguous_json_does_not_pass_revision_check(client, db, corruption):
    _, records = setup_ledger(db)
    rec = records[0]
    rec.version += 1
    data = json.dumps(record_data(rec))
    if corruption == "duplicate":
        data = '{"amount":900,' + data[1:]
    elif corruption == "nested":
        data = data.replace('"profile": {', '"profile": {"name":"중복",')
    else:
        data = '{"invalid":NaN,' + data[1:]
    db.add(
        BalanceRevision(record_id=rec.id, version=rec.version, data_json=data, source="synthetic")
    )
    db.commit()
    assert inspect_ledger(db).blocking


def test_concurrent_writer_returns_conflict_without_an_incorrect_success(auth_client, db):
    from sqlalchemy import update

    from app.models import LedgerState

    engine = db.get_bind()
    reads = 0

    def concurrent(conn, cursor, statement, params, context, many):
        nonlocal reads
        if "SELECT ledger_state.version" in statement:
            reads += 1
            if reads == 2:
                with engine.begin() as writer:
                    writer.execute(
                        update(LedgerState)
                        .where(LedgerState.id == 1)
                        .values(version=LedgerState.version + 1)
                    )

    event.listen(engine, "before_cursor_execute", concurrent)
    try:
        response = auth_client.get("/ledger/integrity")
    finally:
        event.remove(engine, "before_cursor_execute", concurrent)
    assert response.status_code == 409 and "다시 검사" in response.text
    assert "검사 통과" not in response.text and reads == 2


@pytest.mark.parametrize("accept", ["application/json", "text/html"])
def test_team_color_write_conflict_rolls_back_without_disclosing_error(
    auth_client, db, monkeypatch, accept
):
    from sqlalchemy.exc import OperationalError

    team = make_team(db, "합성충돌팀")
    original = team.color
    version = ledger_version(db)

    def fail_after_change(session):
        session.flush()
        raise OperationalError("synthetic private detail", {}, RuntimeError())

    monkeypatch.setattr("app.routers.teams._bump_ledger_version", fail_after_change)
    response = auth_client.post(
        f"/teams/{team.id}/color",
        data={"color": "#bcbeeb", "base_version": str(version)},
        headers={"Accept": accept},
    )
    assert response.status_code == 409 and "충돌" in response.text
    assert "synthetic private detail" not in response.text
    db.refresh(team)
    assert team.color == original and ledger_version(db) == version
