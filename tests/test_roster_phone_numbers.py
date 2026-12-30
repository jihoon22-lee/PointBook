"""휴대전화 전체가 적힌 명단에서 뒷 4자리만 개인번호로 쓰고 전체 번호는 남기지 않는다."""

import json

import httpx
import pytest
from sqlalchemy import func, select

from app.ai.gemini import GeminiProvider
from app.ai.openai import OpenAIProvider
from app.ai.rows import PHONE_ISSUE, parse_rows
from app.models import BalanceRecord, MonthlyDraft
from app.services import vision
from app.services.import_notes import split_notice
from app.services.paired_images import merge_roster
from app.services.parsing import stored_row
from app.services.roster_recovery import can_recover_roster
from tests.factories import make_person, make_team
from tests.monthly_helpers import review_fields
from tests.test_gemini import PNG, envelope

MESSAGE = "4자리 개인번호를 한 명도 읽지 못했습니다"


def item(name="합성가", number="010-0000-0018", **values):
    return {
        "point_no": "",
        "personal_no": number,
        "name": name,
        "team": "1팀",
        "grade": "소방교",
        "amount": "",
        "note": "",
        "account_type": "person",
        **values,
    }


def saved_text(row):
    values = stored_row(row)
    values.pop("row_id")  # 무작위 16진수에 우연히 같은 숫자가 들어갈 수 있다.
    return json.dumps(values, ensure_ascii=False)


def read(*items, **options):
    return parse_rows(json.dumps(list(items), ensure_ascii=False), **options)


@pytest.mark.parametrize(
    "number",
    [
        "0018",
        "010-0000-0018",
        "01000000018",
        "010 0000 0018",
        "010.0000.0018",
        "(010) 0000-0018",
        "010–0000–0018",
        " 010-0000-0018 ",
    ],
)
def test_four_digits_or_full_mobile_number_become_personal_number(number):
    (row,) = read(item(number=number), roster=True)
    assert row.personal_no.strip() == "0018" and not row.source_issue
    assert json.loads(row.source_line)["personal_no"].strip() == "0018"


@pytest.mark.parametrize(
    "number",
    [
        "010-123-4567",  # 한 자리를 놓친 판독
        "010-1234-56789",
        "O10-1234-5678",
        "010-12?4-5678",
        "010-1X34-5678",
        "1234-5678",
        "02-1234-5678",
        "010-1234-5678 / 010-8765-4321",
    ],
)
def test_unclear_phone_number_is_masked_and_left_for_review(number):
    (row,) = read(item(number=number), roster=True)
    stored = saved_text(row)
    assert number not in stored and "1234" not in stored and "123-" not in stored
    assert sum(char.isdigit() for char in row.personal_no) == 4
    assert PHONE_ISSUE in row.source_issue
    paired = merge_roster(
        read(item(number="", amount="500")), [row, *read(item("합성나"), roster=True)]
    )
    assert paired.rows[0].personal_no == ""
    assert "개인번호 4자리를 읽지 못했습니다" in paired.rows[0].source_issue


def test_phone_number_in_any_roster_field_is_not_stored():
    (row,) = read(
        item(
            name="합성가 010-1234-5678",
            note="비상 010-1234-5678\n야간 1234-5678",
            point_no="01012345678",
            extra={"연락처": ["010-1234-5678", 1012345678]},
        ),
        roster=True,
    )
    assert "1234" not in saved_text(row)
    assert row.note.count("5678") == 2 and "\n" in row.note


def test_short_numbers_and_point_number_in_roster_are_unchanged():
    (row,) = read(item(number="18", point_no="0000-0018", note="33/34"), roster=True)
    assert (row.personal_no, row.point_no, row.note) == ("18", "0000-0018", "33/34")


@pytest.mark.parametrize("names_only", [False, True])
def test_payment_table_shortens_only_a_full_mobile_personal_number(names_only):
    phone, other = read(
        item(amount="500", note="문의 02-1234-5678"),
        item(number="00000018", amount="500"),
        names_only=names_only,
    )
    assert phone.personal_no == "0018" and "0000-0018" not in phone.source_line
    assert phone.note == "문의 02-1234-5678"
    assert other.personal_no == "00000018"


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_both_providers_ask_for_printed_number_and_return_last_four(provider):
    prompts = []

    def respond(request):
        body = json.loads(request.content)
        rows = [item()]
        if provider == "gemini":
            prompts.append(body["contents"][0]["parts"][0]["text"])
            return httpx.Response(200, json=envelope(json.dumps(rows)))
        prompts.append(body["messages"][0]["content"][0]["text"])
        content = json.dumps({"rows": rows})
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        )

    make = GeminiProvider if provider == "gemini" else OpenAIProvider
    client = make("synthetic", transport=httpx.MockTransport(respond))
    first = client.extract_roster(PNG, "roster.png")
    second = client.extract_names(PNG, "roster.png", roster=True)
    assert [row.personal_no for row in (*first, *second)] == ["0018", "0018"]
    assert all("휴대전화 전체 번호" in prompt for prompt in prompts)


def test_numberless_roster_is_explained_once_instead_of_on_every_row():
    payments = read(*(item(name, "", amount="500") for name in ("합성가", "합성나", "합성다")))
    for row in payments:
        row.source_issue = ""
    paired = merge_roster(payments, read(item("합성가", ""), item("합성나", ""), roster=True))
    assert all(not row.source_issue and not row.source_warning for row in paired.rows)
    assert all(json.loads(row.source_line)["지급표"] for row in paired.rows)
    summary, evidence = split_notice(paired.import_notice)
    assert summary.count(MESSAGE) == 1 and "합성가" not in summary
    assert "합성가" in evidence


@pytest.mark.parametrize("number", [{"personal_no": "0018"}, {"point_no": "00000018"}])
def test_numbered_payment_row_still_warns_when_roster_could_not_be_compared(number):
    # 번호가 있는 행은 연결되어 확정할 수 있으므로 명단과 대조하지 못했음을 행에서 확인한다.
    payments = read({**item(number="", amount="500"), **number})
    paired = merge_roster(payments, read(item(number=""), roster=True))
    assert "개인번호 4자리를 읽지 못했습니다" in paired.rows[0].source_issue
    assert MESSAGE in paired.import_notice


class PhoneRoster:
    supports_name_recheck = True
    numbers = (("합성가", "010-7777-0018"), ("합성나", "010-7777-0027"))

    def limited(self, seconds):
        return self

    def extract_table(self, image_bytes, filename):
        return read(*(item(name, "", amount="500") for name, _no in self.numbers))

    def extract_roster(self, image_bytes, filename):
        return read(*(item(name, no) for name, no in self.numbers), roster=True)

    def extract_names(self, image_bytes, filename, *, roster=False):
        if roster:
            return self.extract_roster(image_bytes, filename)
        return self.extract_table(image_bytes, filename)


def upload(client):
    return client.post(
        "/monthly/upload",
        data={"month": "2026-10"},
        files={"file": ("payment.png", PNG), "roster_file": ("roster.png", PNG)},
    )


def test_phone_roster_links_people_and_draft_never_holds_full_number(auth_client, db, monkeypatch):
    team = make_team(db, name="1팀")
    for name, number in (("합성가", "0018"), ("합성나", "0027")):
        make_person(db, name=name, personal_no=number, team=team, grade="소방교")
    monkeypatch.setattr(vision, "get_provider", PhoneRoster)
    response = upload(auth_client)
    values = review_fields(response)
    assert [values[f"personal_no_{i}"] for i in range(2)] == ["0018", "0027"]
    assert all(values[f"link_state_{i}"].startswith("auto:") for i in range(2))
    assert not any(values[f"source_issue_{i}"] for i in range(2))
    for text in (response.text, db.scalar(select(MonthlyDraft.payload_json))):
        assert "7777-00" not in text and "777700" not in text


def test_numberless_roster_upload_shows_one_notice_and_stays_unlinked(auth_client, db, monkeypatch):
    class Numberless(PhoneRoster):
        numbers = (("합성가", ""), ("합성나", ""))

    monkeypatch.setattr(vision, "get_provider", Numberless)
    values = review_fields(upload(auth_client))
    assert values["import_notice"].startswith("개인번호 명단에서 " + MESSAGE)
    assert not any(values[f"source_issue_{i}"] or values[f"point_no_{i}"] for i in range(2))
    # 번호가 없는 명단은 다시 대조해도 채울 값이 없다.
    assert not can_recover_roster(values["import_notice"])
    # 이월 누락이 아니라 연결되지 않은 행 때문에 확정이 막히는지 확인한다.
    values.update(carry_0="0", carry_1="0")
    reviewed = auth_client.post("/monthly/review", data=values)
    assert reviewed.text.count("기존 인원 연결 또는 신규 선택") >= 2
    confirmed = auth_client.post(
        "/monthly/confirm",
        data={**review_fields(reviewed), "ack_warnings": "yes"},
        follow_redirects=False,
    )
    assert confirmed.status_code >= 400
    assert "기존 인원 연결 또는 신규 선택" in confirmed.text
    assert db.scalar(select(func.count(BalanceRecord.id))) == 0
