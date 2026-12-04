"""예전 이중 판독의 저장 형식으로 재대조한다. 실제 인식 결과나 외부 서비스는 쓰지 않는다."""

import json
from dataclasses import asdict, replace

import pytest

from app.services.import_notes import EVIDENCE_MARKER, join_notices
from app.services.paired_images import merge_roster
from app.services.parsing import RawRequestRow
from app.services.roster_recovery import can_recover_roster, recover_roster

OLD_ISSUE = (
    "이름 재확인의 행 수·팀·계급·번호/금액이 다르거나 중복됩니다. 원본에서 이름과 행을 확인하세요."
)


def payment(**fields):
    return RawRequestRow(
        **{"name": "합성가", "grade": "소방교", "team": "1팀", "amount": "500", **fields}
    )


def primary(**fields):
    return payment(
        **{
            "amount": "",
            "personal_no": "0003",
            "source_issue": OLD_ISSUE,
            "source_warning": OLD_ISSUE,
            **fields,
        }
    )


def secondary(**fields):
    return {
        "name": "합성가",
        "grade": "교",
        "team": "1팀 팀원",
        "personal_no": "0003",
        "amount": "",
        "point_no": "",
        **fields,
    }


def draft(payments=None, first=None, second=None):
    merged = merge_roster(
        payments if payments is not None else [payment()],
        first if first is not None else [primary()],
    )
    checks = [secondary()] if second is None else second

    def section(key, records):
        return (
            "기존 판독과 대조 필요"
            + EVIDENCE_MARKER
            + json.dumps({key: records}, ensure_ascii=False)
        )

    notice = join_notices(
        section("지급표 이름 재판독 미대응 행", [secondary()]),
        section("개인번호 명단 이름 재판독 미대응 행", checks),
        merged.import_notice,
    )
    return merged.rows, notice


def test_unique_old_evidence_recovers_only_number_and_obsolete_warning():
    rows, notice = draft(second=[secondary(name="", personal_no=""), secondary()])
    row = replace(rows[0], amount="777", carry="0", note="수정\n\n값")
    assert can_recover_roster(notice)
    result = recover_roster([row], notice)
    assert asdict(result[0]) == {
        **asdict(row),
        "personal_no": "0003",
        "source_warning": "",
        "source_issue": "",
    }
    assert not row.personal_no
    assert recover_roster(result, notice) == result


@pytest.mark.parametrize("acknowledged", [False, True])
def test_independent_payment_warning_and_user_review_survive(acknowledged):
    reason = "지급표의 이름을 직접 확인하세요."
    rows, notice = draft(payments=[payment(source_issue=reason, source_warning=reason)])
    if acknowledged:
        rows[0].source_issue = ""
    result = recover_roster(rows, notice)[0]
    assert result.personal_no == "0003"
    assert result.source_issue == ("" if acknowledged else reason)
    assert result.source_warning == reason


@pytest.mark.parametrize(
    "change",
    [
        {"name": "수정자"},
        {"grade": "소방장"},
        {"team": "다른팀"},
        {"personal_no": "9988"},
        {"point_no": "00000300"},
        {"link_state": "new"},
        {"profile_review": "existing"},
        {"account_type": "shared"},
        {"source_issue": "지급표에서 다른 오류 발견"},
    ],
)
def test_prior_edits_and_conflicting_issue_are_preserved(change):
    rows, notice = draft()
    edited = replace(rows[0], **change)
    assert recover_roster([edited], notice) == [edited]


@pytest.mark.parametrize(
    "which",
    [
        "duplicate_first",
        "duplicate_second",
        "duplicate_payment",
        "wrong_number",
        "wrong_team",
        "wrong_grade",
        "missing_second",
        "other_first_issue",
        "changed_snapshot",
    ],
)
def test_conflict_or_missing_corroboration_keeps_number_blank(which):
    payments, first, second = [payment()], [primary()], [secondary()]
    if which == "duplicate_first":
        first.append(primary())
    elif which == "duplicate_second":
        second.append(secondary())
    elif which == "duplicate_payment":
        payments.append(payment())
    elif which == "wrong_number":
        second[0]["personal_no"] = "0044"
    elif which == "wrong_team":
        first[0].team = "2팀"
    elif which == "wrong_grade":
        first[0].grade = "소방장"
    elif which == "missing_second":
        second[0]["name"] = "합성나"
    elif which == "other_first_issue":
        first[0].source_issue = "AI 자료형 오류 " + OLD_ISSUE
    rows, notice = draft(payments, first, second)
    if which == "changed_snapshot":
        rows[0].source_line = rows[0].source_line.replace("0003", "0044")
    result = recover_roster(rows, notice)
    assert all(not row.personal_no and row.source_warning for row in result)
    assert recover_roster(result, notice) == result


def test_row_only_or_document_only_and_malformed_evidence_cannot_fill_a_number():
    rows, notice = draft()
    for partial in (
        "",
        "단일 사진",
        notice.rsplit("\n", 1)[0],
        notice + "\nnot JSON",
        notice + "\n" + notice.rsplit("\n", 1)[-1],
    ):
        assert not can_recover_roster(partial)
        assert recover_roster(rows, partial) == rows
    assert not recover_roster([replace(rows[0], source_line="{}")], notice)[0].personal_no


def test_shuffled_drafts_recover_independently_with_unmatched_row_retained():
    rows, notice = draft(
        [payment(), payment(name="합성나")],
        [primary(), primary(name="합성나", personal_no="0010")],
        [secondary(name="다른이", personal_no="0010"), secondary()],
    )
    result = recover_roster(rows[::-1], notice)
    assert [(r.name, r.personal_no) for r in result] == [("합성나", ""), ("합성가", "0003")]
    assert result[0].source_issue


@pytest.mark.parametrize(
    "points,expected",
    [
        (("0012-3456", "00123456"), "0003"),
        (("00123456", "00999999"), ""),
        (("", "00123456"), ""),
        (("잘못된번호", "잘못된번호"), ""),
    ],
)
def test_point_evidence_conflicts_stay_manual(points, expected):
    rows, notice = draft(
        first=[primary(point_no=points[0])], second=[secondary(point_no=points[1])]
    )
    assert recover_roster(rows, notice)[0].personal_no == expected


@pytest.mark.parametrize("source", ["{", '{"name":"다른이"}', '{"이름 재확인 후보": []}'])
def test_damaged_or_conflicting_raw_roster_evidence_stays_manual(source):
    rows, notice = draft(first=[primary(source_line=source)])
    assert not recover_roster(rows, notice)[0].personal_no


@pytest.mark.parametrize("same_name", [True, False])
def test_unique_identity_allows_same_name_or_reused_personal_number(same_name):
    second_name = "합성가" if same_name else "합성인"
    second_number = "0090" if same_name else "0003"
    rows, notice = draft(
        [payment(), payment(name=second_name, team="2팀")],
        [primary(), primary(name=second_name, team="2팀", personal_no=second_number)],
        [secondary(), secondary(name=second_name, team="2팀 팀원", personal_no=second_number)],
    )
    assert [r.personal_no for r in recover_roster(rows, notice)] == ["0003", second_number]


def test_duplicate_identity_remains_ambiguous_even_with_different_teams():
    rows, notice = draft(
        [payment(), payment(team="2팀")], [primary(), primary(team="2팀")], [secondary()]
    )
    assert all(not r.personal_no for r in recover_roster(rows, notice))


def test_matching_identity_in_unmatched_subset_cannot_hide_an_already_used_duplicate():
    other = primary(team="2팀", source_issue="", source_warning="")
    rows, notice = draft([payment(), payment(team="2팀")], [primary(), other], [secondary()])
    assert rows[1].personal_no == "0003"
    assert not recover_roster(rows, notice)[0].personal_no


@pytest.mark.parametrize(
    "candidate_name,count,expected",
    [
        ("합성가", 1, ""),
        ("합성나", 1, "0003"),
        ("합성나", 7, ""),
    ],
)
def test_global_unmatched_read_is_checked_against_hidden_candidates(
    candidate_name, count, expected
):
    other = primary(
        name="합성다",
        team="2팀",
        source_issue="이름 확인: 처음 인식과 재판독이 다릅니다.",
        source_line=json.dumps(
            {"이름 재확인 후보": [secondary(name=candidate_name, team="2팀")], "후보 수": count},
            ensure_ascii=False,
        ),
    )
    rows, notice = draft([payment()], [primary(), other], [secondary()])
    assert recover_roster(rows, notice)[0].personal_no == expected
