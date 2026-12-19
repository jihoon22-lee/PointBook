"""합성 월간 업무 반복 측정. 별도로 pytest tests/benchmark_workflow.py -s 로 실행한다."""

import gc
import json
import math
import statistics
import time
from collections import Counter, defaultdict

import pytest
from sqlalchemy import event, func, select

from app.models import BalanceRecord, BalanceRevision
from tests.monthly_helpers import review_fields
from tests.test_workflow_scale import seed_workflow

ROUNDS = 20
SIZES = (200, 1000)


@pytest.fixture(scope="module")
def results():
    samples = defaultdict(list)
    yield samples
    for (population, name), rows in samples.items():
        if len(rows) != ROUNDS:
            continue
        wall = sorted(row["wall_ms"] for row in rows)
        summary = {
            "population": population,
            "name": name,
            "samples": len(rows),
            "median_ms": round(statistics.median(wall), 2),
            "p95_ms": wall[math.ceil(0.95 * len(wall)) - 1],
            "max_ms": wall[-1],
            "cpu_median_ms": round(statistics.median(row["cpu_ms"] for row in rows), 2),
            "max_reads": max(row["reads"] for row in rows),
            "max_writes": max(row["writes"] for row in rows),
        }
        print("POINTBOOK_SUMMARY", json.dumps(summary))


@pytest.mark.parametrize(
    "iteration,population",
    [(i, n) for i in range(ROUNDS + 1) for n in (SIZES if i % 2 else SIZES[::-1])],
)
def test_monthly_workflow_sample(auth_client, db, results, iteration, population):
    """매 회 독립 DB에서 실제 인증·CSRF·리디렉션·백업을 포함한 HTTP 요청을 측정한다."""
    data = seed_workflow(auth_client, db, population)
    commands = Counter()
    engine = db.get_bind()

    def capture(connection, cursor, statement, parameters, context, many):
        commands[statement.lstrip().split(" ", 1)[0].upper()] += 1

    def measure(name, method, url, **kwargs):
        commands.clear()
        started, cpu = time.perf_counter(), time.process_time()
        response = auth_client.raw_request(method, url, **kwargs)
        row = {
            "wall_ms": round((time.perf_counter() - started) * 1000, 2),
            "cpu_ms": round((time.process_time() - cpu) * 1000, 2),
            "reads": commands["SELECT"] + commands["WITH"],
            "writes": commands["INSERT"] + commands["UPDATE"] + commands["DELETE"],
        }
        assert response.status_code == (303 if name == "confirm" else 200)
        if iteration:
            results[population, name].append(row)
            print(
                "POINTBOOK_SAMPLE",
                json.dumps(
                    {
                        "iteration": iteration,
                        "population": population,
                        "name": name,
                        **row,
                    }
                ),
            )
        return response

    gc.collect()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        page = measure("review", "POST", "/monthly/review", data=data)
        fields = review_fields(page)
        assert fields["review_token"] and fields[f"carry_{population - 1}"] == "50"
        # 짧은 다수 행은 브라우저와 같은 URL 인코딩이다. 긴 비고는 별도 대용량 시나리오에서 확인한다.
        saved = measure(
            "save",
            "POST",
            "/drafts/save",
            data=fields,
            headers={"X-CSRF-Token": fields["csrf_token"]},
        ).json()
        assert saved["draft_review_state"] == "reviewed" and not saved.get("row_updates")
        fields["draft_version"] = str(saved["draft_version"])
        dashboard = measure("dashboard", "GET", "/dashboard?month=2026-08&account_type=all")
        assert dashboard.context["summary"].total_balance == population * 100
        report = measure("export", "GET", "/dashboard/export.xlsx?month=2026-08&account_type=all")
        assert report.content.startswith(b"PK")
        fields["ack_warnings"] = "yes"
        measure("confirm", "POST", "/monthly/confirm", data=fields, follow_redirects=False)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    for model in (BalanceRecord, BalanceRevision):
        assert db.scalar(select(func.count(model.id))) == 25 * population
