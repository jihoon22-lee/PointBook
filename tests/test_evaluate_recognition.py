"""오프라인 판독 채점기의 합성 정답, 행 대응, 공개 요약 계약을 검증한다."""

import json
from collections import Counter

import pytest

from app.services.parsing import ROW_FIELDS
from scripts.evaluate_recognition import CONDITIONS, generate_truth, main, score, self_check


@pytest.fixture(scope="module")
def truth():
    return generate_truth()


def test_synthetic_dataset_is_balanced_and_reproducible(truth):
    assert truth == generate_truth()
    assert Counter(page["condition"] for page in truth.values()) == dict.fromkeys(CONDITIONS, 25)
    for page in truth.values():
        rows = page["rows"]
        assert len(rows) == len({row["point_no"] for row in rows}) == 20
        assert all(set(row) == set(ROW_FIELDS) for row in rows)
        assert all(len(row["point_no"]) == 8 and row["point_no"].isdigit() for row in rows)
        assert any(row["point_no"].startswith("0") for row in rows)
        assert any(row["personal_no"].startswith("0") for row in rows)
        assert any(row["account_type"] == "shared" and not row["personal_no"] for row in rows)
        assert len({row["name"] for row in rows}) < len(rows)


def test_synthetic_controls_have_known_denominators_and_no_latency(truth):
    controls = self_check(truth)
    perfect = controls["perfect"]
    assert perfect["matched_rows"] == 2000
    assert perfect["exact_row_pct"] == 100
    assert perfect["field_accuracy_pct"] == dict.fromkeys(ROW_FIELDS, 100)
    assert perfect["latency_samples"] == 0 and perfect["latency_p95_ms"] is None
    errors = controls["injected_errors"]
    assert errors["extra_rows"] == errors["missing_rows"] == 100
    assert errors["row_recall_pct"] == errors["row_precision_pct"] == 95
    assert errors["exact_row_pct"] == 80
    for key in ROW_FIELDS:
        expected = 90 if key in {"point_no", "amount", "personal_no"} else 95
        assert errors["field_accuracy_pct"][key] == expected


def test_no_positional_match_or_duplicate_credit_when_reading_is_incomplete(truth):
    name, page = next(iter(truth.items()))
    a, b, c = page["rows"][:3]
    ref = {name: {"condition": "clear", "rows": [a, b, c]}}
    rows = [c, c, {"name": a["name"], "team": a["team"]}, {**b, "point_no": a["point_no"]}]
    result = score(ref, {name: {"rows": rows}})["overall"]
    assert result["matched_rows"] == 1
    assert result["missing_rows"] == 2 and result["extra_rows"] == 3
    assert result["row_recall_pct"] == 33.33 and result["row_precision_pct"] == 25


def test_ambiguous_pair_is_not_linked_and_absent_fields_are_not_empty_strings(truth):
    name, page = next(iter(truth.items()))
    a, b, shared = page["rows"][0], page["rows"][1], page["rows"][-1]
    b = {**b, "name": a["name"], "personal_no": a["personal_no"]}
    ref = {name: {"condition": "clear", "rows": [a, b, shared]}}
    prediction = [{"point_no": shared["point_no"], "name": shared["name"]}, {**a, "point_no": ""}]
    result = score(ref, {name: {"rows": prediction}})["overall"]
    assert result["matched_rows"] == 1 and result["exact_row_pct"] == 0
    assert result["field_accuracy_pct"]["personal_no"] == 0


def test_wrong_account_type_cannot_rescue_an_unrecognized_point_number(truth):
    name, page = next(iter(truth.items()))
    row = {**page["rows"][0], "point_no": "", "account_type": "shared"}
    result = score({name: page}, {name: {"rows": [row]}})["overall"]
    assert result["matched_rows"] == 0 and result["extra_rows"] == 1


def test_missing_pages_are_counted_and_p95_uses_only_known_page_times(truth):
    predictions = {
        name: {"rows": page["rows"], "latency_ms": i + 1}
        for i, (name, page) in enumerate(list(truth.items())[:20])
    }
    report = score(truth, predictions)
    assert report["overall"]["missing_rows"] == 1600
    assert report["overall"]["latency_samples"] == 20
    assert report["overall"]["latency_p95_ms"] == 19
    for condition in CONDITIONS:
        assert report["by_condition"][condition]["row_recall_pct"] == 20
        assert report["by_condition"][condition]["latency_samples"] == 5


@pytest.mark.parametrize("latency", [-1, True, float("nan"), float("inf"), "50"])
def test_invalid_latency_rejected(truth, latency):
    with pytest.raises(ValueError):
        score(truth, {next(iter(truth)): {"rows": [], "latency_ms": latency}})


def test_cli_never_echoes_rows_or_error_contents(tmp_path, capsys, truth):
    reference, local = tmp_path / "reference.json", tmp_path / "local.json"
    reference.write_text(json.dumps(truth))
    name, page = next(iter(truth.items()))
    row = {**page["rows"][0], "note": "합성 비공개 원문"}
    local.write_text(json.dumps({name: {"rows": [row]}}))
    args = ["score", str(reference), str(local)]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["overall"]["matched_rows"] == 1
    assert all(token not in out for token in [row["note"], row["point_no"], row["name"], name])
    for raw in ["합성 비공개", '{"합성 비공개": 0}', '{"합성 비공개": 1, "합성 비공개": 2}']:
        local.write_text(raw)
        assert main(args) != 0
        output = capsys.readouterr()
        assert "합성 비공개" not in output.out + output.err
