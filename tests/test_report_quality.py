"""R17/R18/R23/S05/S10/S11 월간 합계·대량 기록 보존·과거 조회의 회귀."""

import io
import json
import re
from contextlib import closing
from html import unescape

import pytest
from openpyxl import load_workbook
from sqlalchemy import event, func, insert, select

from app.models import BalanceRecord, BalanceRevision, MonthlySnapshot, Person
from app.services import stats
from app.services.balance import create_monthly_snapshot
from app.services.history import record_data
from app.services.observations import latest_observations, observation_events
from tests.factories import make_person, make_team
from tests.monthly_helpers import review_fields
from tests.test_history_reports import adjustment, moment, operation, record


def test_monthly_link_and_export_keep_shared_totals(auth_client, db):
    regular = make_person(db, "1", "합성일반")
    shared = make_person(db, None, "합성공용", point_no="00000002", account_type="shared")
    record(db, regular, "2026-08", amount=100)
    record(db, shared, "2026-08", amount=300)
    record(db, shared, "2026-09", amount=500, carry=10)
    home = auth_client.get("/monthly")
    links = re.findall(r'<a href="(/dashboard\?month=[^"]+)">([0-9-]+)</a>', home.text)
    assert len(links) == 2
    for link, month in links:
        page = auth_client.get(unescape(link))
        expected = 400 if month == "2026-08" else 510
        assert page.context["summary"].total_balance == expected
        assert page.context["summary"].workforce_count == int(month == "2026-08")
        export = auth_client.get(page.context["export_url"])
        with closing(load_workbook(io.BytesIO(export.content))) as workbook:
            assert dict(workbook["요약"].values)["확인된 잔액 합계"] == expected


def test_named_no_team_and_unassigned_are_separate_in_dashboard_and_excel(auth_client, db):
    team = make_team(db, "팀 없음")
    named = make_person(db, "1", "합성등록팀", team=team)
    unassigned = make_person(db, "2", "합성미배정")
    make_person(db, "3", "합성미관측")
    record(db, named, "2026-08", amount=100)
    record(db, unassigned, "2026-08", amount=300)
    page = auth_client.get("/dashboard?month=2026-08")
    assert [(t.name, t.count, t.total_balance) for t in page.context["teams"]] == [
        ("팀 없음", 1, 100),
        ("팀 없음 (미배정)", 1, 300),
    ]
    assert [(t.name, t.count, t.total_balance) for t in page.context["holding_teams"]] == [
        ("팀 없음", 1, 100),
        ("팀 없음 (미배정)", 2, 300),
    ]
    export = auth_client.get(page.context["export_url"])
    with closing(load_workbook(io.BytesIO(export.content))) as workbook:
        for title in ["팀별", "팀별 전체"]:
            data = list(workbook[title].iter_rows(min_row=2, values_only=True))
            assert [(row[0], row[6]) for row in data] == [
                ("팀 없음", 100),
                ("팀 없음 (미배정)", 300),
            ]
    assert stats.report(db, "2026-08", team_name="팀 없음").summary.total_balance == 100
    assert stats.report(db, "2026-08", team_name="").summary.total_balance == 300
    record(db, unassigned, "2026-09", amount=200)
    september = stats.report(db, "2026-09")
    assert [t.name for t in september.active_teams] == ["팀 없음 (미배정)"]
    assert [t.name for t in september.holding_teams] == ["팀 없음", "팀 없음 (미배정)"]


def test_unobserved_status_is_unknown_in_as_of_report(auth_client, db):
    person = make_person(db, "1", "합성미관측", status="inactive")
    record(db, person, "2026-12", amount=0, carry=150)
    page = auth_client.get("/dashboard?month=2026-11&scope=as_of")
    row = page.context["persons"][0]
    assert row.status == "unknown" and row.total is None
    table = page.text.split('id="person-stats"')[1].split("</table>")[0]
    assert "상태 미확인" in table and "비재직" not in table
    export = auth_client.get(page.context["export_url"])
    with closing(load_workbook(io.BytesIO(export.content))) as workbook:
        assert workbook["인원"]["G2"].value == "unknown"
    assert stats.report(db, "2026-12").rows[0].status == "inactive"


def test_dashboard_default_month_and_export_respect_cutoff(auth_client, db):
    person = make_person(db, "1", "합성기준")
    record(db, person, "2026-01", amount=100)
    late = operation(db, "synthetic-late")
    record(db, person, "2026-02", amount=300, op=late)
    adjustment(db, person, "2026-03", 900, moment(2026, 3, 4))
    page = auth_client.get("/dashboard?operation_id=0")
    assert page.context["selected"] == "2026-01"
    assert page.context["months"] == page.context["chart"]["labels"] == ["2026-01"]
    assert page.context["summary"].total_balance == 100
    export = auth_client.get(page.context["export_url"])
    with closing(load_workbook(io.BytesIO(export.content))) as workbook:
        assert dict(workbook["요약"].values)["확인된 잔액 합계"] == 100
    explicit = auth_client.get("/dashboard?operation_id=0&month=2026-03&scope=as_of")
    assert explicit.context["selected"] == "2026-03"
    assert explicit.context["summary"].total_balance == 100
    assert explicit.context["chart"]["labels"] == ["2026-01"]


def test_latest_and_previous_monthly_skip_adjustments_and_later_operations(client, db):
    person = make_person(db, "1", "합성기준")
    record(db, person, "2026-01", amount=100, provenance="legacy_import")
    adjusted = adjustment(db, person, "2026-03", 80, moment(2026, 3, 4))
    march = record(
        db, person, "2026-03", amount=0, at=moment(2026, 3, 5), provenance="legacy_import"
    )
    late = operation(db, "synthetic-insert")
    record(db, person, "2026-02", amount=0, provenance="legacy_import", op=late)
    for cutoff, previous in [
        (None, "inactive"),
        (adjusted.operation_id, "active"),
        (late.id, "inactive"),
    ]:
        events = observation_events(db, operation_id=cutoff)
        filtered = observation_events(db, month="2026-03", operation_id=cutoff)
        assert filtered == [e for e in events if e.month == "2026-03"]
        assert filtered[-1].record_id == march.id
        assert filtered[-1].previous_monthly_status == previous
    for cutoff in (None, adjusted.operation_id, late.id):
        args = {"operation_id": cutoff, "person_ids": [person.id]}
        latest = latest_observations(db, before_at=moment(2026, 3, 5), **args)
        assert latest[person.id].adjustment_id == adjusted.id
        latest = latest_observations(db, through_month="2026-02", before_month="2026-03", **args)
        assert latest[person.id].month == (
            "2026-01" if cutoff == adjusted.operation_id else "2026-02"
        )


def _seed_people(db):
    data = [
        {"id": i, "name": f"합성{i}", "personal_no": str(i), "point_no": f"{i:08d}"}
        for i in range(1, 1001)
    ]
    db.execute(insert(Person), data)
    db.commit()
    return data


@pytest.mark.parametrize("existing", [True, False])
def test_confirm_1000_accounts_bounds_database_calls(auth_client, db, existing):
    payload = {"month": "2026-03"}
    people = (
        _seed_people(db)
        if existing
        else [
            {"point_no": f"{i:08d}", "personal_no": str(i), "name": f"합성{i}"}
            for i in range(1, 1001)
        ]
    )
    for index, person in enumerate(people):
        for name in ("name", "point_no", "personal_no"):
            payload[f"{name}_{index}"] = person[name]
        payload[f"account_type_{index}"] = "person"
        payload[f"carry_{index}"] = "0"
        payload[f"amount_{index}"] = str(index + 1)
        if not existing:
            if index % 5 == 0:
                payload[f"account_type_{index}"] = "shared"
                payload[f"personal_no_{index}"] = ""
            else:
                payload[f"team_{index}"] = f"합성팀{index % 10}"
    review = auth_client.post("/monthly/review", data=payload)
    assert review.status_code == 200
    fields = review_fields(review)
    fields["ack_warnings"] = "yes"
    calls = []

    def capture(conn, cursor, sql, parameters, context, many):
        calls.append(sql.split()[0].upper())

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        response = auth_client.raw_request(
            "POST", "/monthly/confirm", data=fields, follow_redirects=False
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert response.status_code == 303
    writes = sum(command in {"INSERT", "DELETE", "UPDATE"} for command in calls)
    print(f"synthetic confirm population=1000 SQL calls={len(calls)} DML calls={writes}")
    assert 0 < writes <= len(calls) <= 50
    assert db.scalar(select(func.count()).select_from(BalanceRevision)) == 1000
    assert stats.report(db, "2026-03", account_type="all").summary.total_balance == 500500
    if not existing:
        assert (
            db.scalar(
                select(func.count(Person.id)).where(
                    Person.personal_no.is_(None),
                    Person.account_type == "shared",
                    Person.team_id.is_(None),
                )
            )
            == 200
        )
        assert db.scalar(select(func.count(Person.id)).where(Person.team_id.is_not(None))) == 800


def test_snapshot_batches_writes_and_preserves_record_identity_and_revisions(client, db):
    _seed_people(db)
    prior = record(db, db.get(Person, 3), "2026-01", amount=50)
    prior_id = prior.id
    op = operation(db, "synthetic-batch")
    records = [
        BalanceRecord(
            person_id=i,
            amount=i,
            carry_balance=70,
            usage=-20 if i == 3 else 0,
            total=i + 70,
            note=f"합성{i}\n\n끝",
        )
        for i in reversed(range(1, 1001))
    ]
    writes = []

    def capture(conn, cursor, sql, parameters, context, many):
        if sql.lstrip().upper().startswith(("INSERT", "DELETE", "UPDATE")):
            writes.append(sql.split()[2])

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        snapshot = create_monthly_snapshot(db, "2026-03", records, operation_id=op.id, commit=False)
        db.flush()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    op_id = op.id
    db.commit()
    assert len(writes) <= 50, len(writes)
    print(f"synthetic monthly population=1000 DML calls={len(writes)}")
    assert len(snapshot.records) == 1000
    rows = db.execute(
        select(BalanceRecord, BalanceRevision)
        .join(BalanceRevision, BalanceRevision.record_id == BalanceRecord.id)
        .where(BalanceRecord.snapshot_id == snapshot.id)
    ).all()
    assert len(rows) == 1000
    for row, revision in rows:
        assert row is records[1000 - row.person_id]
        assert row.id != prior_id and row.person_id == row.amount
        assert revision.operation_id == op_id and revision.version == row.version == 1
        assert json.loads(revision.data_json) == record_data(row)
    assert stats.report(db, "2026-03", operation_id=op_id - 1).rows == []
    assert stats.report(db, "2026-03", operation_id=op_id).summary.total_usage == -20


def test_failed_bulk_revision_write_rolls_back_whole_month(client, db):
    people = [make_person(db, str(i)) for i in (1, 2)]
    records = [BalanceRecord(person_id=p.id, amount=100, total=100) for p in people]

    def reject_revision(conn, cursor, sql, parameters, context, many):
        if sql.startswith("INSERT INTO balance_revisions"):
            raise RuntimeError("합성 정정판 저장 실패")

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", reject_revision)
    try:
        with pytest.raises(RuntimeError, match="합성 정정판"):
            create_monthly_snapshot(db, "2026-03", records, commit=False)
        db.rollback()
    finally:
        event.remove(engine, "before_cursor_execute", reject_revision)
    for model in (MonthlySnapshot, BalanceRecord, BalanceRevision):
        assert db.scalar(select(func.count()).select_from(model)) == 0


def test_empty_team_names_remain_distinct_from_unassigned(auth_client, db):
    make_team(db, "팀 없음")
    make_team(db, "팀 없음 (미배정)")
    person = make_person(db, "201", "미배정합성")
    record(db, person, "2026-08", amount=125)
    page = auth_client.get("/dashboard?month=2026-08")
    assert [t.name for t in page.context["teams"]] == ["팀 없음 (미배정 2)"]
    assert stats.report(db, "2026-08").holding_teams[0].name == "팀 없음 (미배정 2)"
    assert stats.report(db, "2026-08", team_name="팀 없음").summary.total_balance == 0


def test_report_cutoff_cannot_refer_to_future_work(auth_client, db):
    record(db, make_person(db, "42", "합성"), "2026-08", amount=100)
    for path in ["/dashboard", "/dashboard/export.xlsx"]:
        assert auth_client.get(path + "?month=2026-08&operation_id=1000").status_code == 400
        assert auth_client.get(path + "?month=2026-08&operation_id=0").status_code == 200
