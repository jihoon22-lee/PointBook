"""사진 판독 원문이 남은 기존 초안의 재대조를 HTTP 저장/재개 경계에서 확인한다."""

import json
from dataclasses import replace

from sqlalchemy import func, select

from app.models import BalanceRecord, LedgerOperation, MonthlyDraft
from app.services.drafts import draft_payload
from app.services.import_notes import EVIDENCE_MARKER, join_notices
from app.services.paired_images import merge_roster
from app.services.parsing import RawRequestRow
from tests.factories import make_person, make_team
from tests.monthly_helpers import review_fields


def test_recover_selected_photo_draft_preserves_manual_rows_and_edits(auth_client, db):
    team = make_team(db)
    payments = [
        RawRequestRow(name=f"합성인원{i}", team=team.name, grade="소방위", amount="500", carry="0")
        for i in range(5)
    ]
    legacy_warning = "이름 재확인의 행 수·팀·계급·번호/금액이 다르거나 중복됩니다. 원본에서 이름과 행을 확인하세요."
    roster = []
    checked = []
    for i, row in enumerate(payments):
        number = f"{i:04d}"
        person = make_person(db, personal_no=number, name=row.name, team=team)
        record = replace(
            row,
            personal_no=number,
            amount="",
            source_issue=legacy_warning,
            source_warning=legacy_warning,
        )
        roster.append(record)
        checked.append(
            {
                "name": row.name,
                "team": team.name + " 근무",
                "grade": row.grade,
                "personal_no": number,
                "point_no": "",
                "amount": "",
            }
        )
        if i < 2:
            row.point_no = person.point_no
            row.personal_no = number
            row.link_state = f"manual:{person.point_no}"
    # 한 사람만 독립 판독 번호가 다르다.
    checked[-1]["personal_no"] = "9876"
    paired = merge_roster(payments, roster)
    notice = join_notices(
        "명단 재판독 근거"
        + EVIDENCE_MARKER
        + json.dumps({"개인번호 명단 이름 재판독 미대응 행": checked}, ensure_ascii=False),
        paired.import_notice,
    )
    # 수동으로 연결한 두 행은 관리자가 원문 대조도 마쳤다.
    for row in paired.rows[:2]:
        row.source_issue = ""
    fields = {"month": "2026-12", "input_source": "image", "import_notice": notice}
    payload = draft_payload("2026-12", paired.rows)
    for i, stored in enumerate(payload["rows"]):
        fields.update({f"{key}_{i}": value for key, value in stored.items()})
    saved = auth_client.post(
        "/drafts/save", data={**fields, "request_key": "synthetic-roster-draft"}
    )
    assert saved.status_code == 200
    url = "/drafts/" + saved.json()["draft_id"]
    opened = auth_client.get(url)
    assert "저장된 명단 다시 대조" in opened.text
    values = review_fields(opened)
    # 브라우저가 재대조 버튼을 누를 때 먼저 multipart로 자동 저장한다.
    browser_form = {key: value.replace("\n", "\r\n") for key, value in values.items()}
    autosaved = auth_client.post("/drafts/save", data=browser_form)
    assert autosaved.status_code == 200
    values["draft_version"] = str(autosaved.json()["draft_version"])
    values.update(carry_0="123", amount_2="100", note_2="합성\n\n비고")
    recovered = auth_client.post("/monthly/recover-roster", data=values)
    assert recovered.status_code == 200
    assert "자동 연결 2명 · 연결 확인 필요 1명" in recovered.text
    reopened = review_fields(auth_client.get(url))
    for i in (0, 1):
        assert reopened[f"link_state_{i}"] == values[f"link_state_{i}"]
    assert reopened["carry_0"] == "123"
    assert reopened["amount_2"] == "100" and reopened["note_2"] == "합성\n\n비고"
    assert reopened["personal_no_4"] == "" and reopened["source_warning_4"]
    assert auth_client.post("/monthly/recover-roster", data=values).status_code == 409
    second = auth_client.post("/monthly/recover-roster", data=reopened)
    assert second.status_code == 200
    assert "자동 연결 2명 · 연결 확인 필요 1명" in second.text
    for i in range(5):
        assert review_fields(second)[f"row_id_{i}"] == values[f"row_id_{i}"]
    assert db.scalar(select(func.count(MonthlyDraft.id))) == 1
    assert db.scalar(select(func.count(BalanceRecord.id))) == 0
    assert db.scalar(select(func.count(LedgerOperation.id))) == 0
