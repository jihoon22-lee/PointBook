"""한글 가상 요청서 생성과 로컬 판독 JSON 채점. AI 호출이나 장부 접근은 하지 않는다."""

import argparse
import json
import math
import random
import sys
from collections import Counter
from pathlib import Path
from typing import Any

# 앱이나 .env를 불러오지 않고 실행한다. ROW_FIELDS와의 일치는 테스트에서 확인한다.
FIELDS = ("point_no", "personal_no", "name", "team", "grade", "amount", "note", "account_type")
CONDITIONS = ("clear", "perspective", "low_light", "occluded")
Row = dict[str, str]
Pages = dict[str, dict[str, Any]]


def generate_truth() -> Pages:
    rng = random.Random(20261219)
    points = iter(rng.sample(range(1_000_000, 100_000_000), 1900))
    pages: Pages = {}
    for page, leading in enumerate(rng.sample(range(1, 1_000_000), 100)):
        numbers = [rng.randrange(1, 1000), *rng.sample(range(1000, 10000), 18)]
        rows = []
        for i in range(20):
            shared = i == 19
            name = rng.choice("김이최한오배서") + rng.choice(("하람", "다온", "지우", "가온"))
            rows.append(
                {
                    "point_no": f"{leading if i == 0 else next(points):08d}",
                    "personal_no": "" if shared else f"{numbers[i]:04d}",
                    "name": "공용계정" if shared else "강나래" if i < 2 else name,
                    "team": "" if shared else ("구조팀", "구급팀", "행정팀", "안전팀")[i // 5],
                    "grade": "" if shared else rng.choice(("소방사", "소방교", "소방장", "소방위")),
                    "amount": str(rng.randrange(0, 200) * 500),
                    "note": rng.choice(("", "", "야간", "교육", "추가 지급")),
                    "account_type": "shared" if shared else "person",
                }
            )
        pages[f"sheet-{page + 1:03}.png"] = {"condition": CONDITIONS[page % 4], "rows": rows}
    return pages


def render(directory: Path, truth: Pages, font_path: Path) -> None:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    font = ImageFont.truetype(str(font_path), 25)
    title = ImageFont.truetype(str(font_path), 38)
    if directory.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("저장소 외부 경로를 사용하세요.")
    directory.mkdir(mode=0o700)
    edges = (44, 116, 268, 424, 570, 726, 882, 1082, 1260, 1396)
    headers = ("순번", "팀", "이름", "계급", "금액(원)", "개인번호", "포인트번호", "비고", "유형")
    for index, (filename, page) in enumerate(truth.items()):
        image = Image.new("L", (1440, 1330), 255)
        draw = ImageDraw.Draw(image)
        draw.text((720, 62), "가상소방서 월간 포인트 충전 요청서", fill=20, font=title, anchor="mm")
        draw.text(
            (720, 116),
            f"합성 평가용  ·  2026년 {index % 12 + 1}월  ·  제{index + 1}호",
            fill=45,
            font=font,
            anchor="mm",
        )
        draw.rectangle((44, 160, 1396, 210), fill=222)
        for x in edges:
            draw.line((x, 160, x, 1210), fill=62, width=2)
        for i in range(22):
            y = 160 + 50 * i
            draw.line((44, y, 1396, y), fill=62, width=2)
        table = [headers]
        for i, row in enumerate(page["rows"], 1):
            kind = "공용" if row["account_type"] == "shared" else "일반"
            table.append(
                (
                    str(i),
                    row["team"],
                    row["name"],
                    row["grade"],
                    row["amount"],
                    row["personal_no"],
                    row["point_no"],
                    row["note"],
                    kind,
                )
            )
        for i, cells in enumerate(table):
            for j, value in enumerate(cells):
                center = ((edges[j] + edges[j + 1]) // 2, 185 + i * 50)
                draw.text(center, value, fill=15, font=font, anchor="mm")
        total = sum(int(row["amount"]) for row in page["rows"])
        draw.text((1396, 1260), f"합계 20건   {total:,}원", fill=20, font=font, anchor="rm")
        if page["condition"] == "perspective":
            image = image.transform(
                image.size,
                Image.Transform.PERSPECTIVE,
                (1.06, 0.035, -70, -0.036, 1.08, -35, -0.00005, 0),
                resample=Image.Resampling.BICUBIC,
                fillcolor=125,
            )
        elif page["condition"] == "low_light":
            image = image.filter(ImageFilter.GaussianBlur(1.2)).point(lambda x: 20 + x * 0.32)
        elif page["condition"] == "occluded":
            y = 235 + ((index // 4) % 17) * 50
            draw.polygon([(628, y - 9), (683, y - 15), (701, y + 13), (652, y + 14)], fill=138)
            draw.rectangle((952, y + 86, 1012, y + 114), fill=153)
        image.save(directory / filename)
    (directory / "truth.json").write_text(json.dumps(truth, ensure_ascii=False), encoding="utf-8")


def _match(expected: list[Row], predicted: list[Row]) -> list[tuple[Row, Row]]:
    """행 순서를 강제하지 않고 동일 정답을 한 번만 인정한다."""
    points = {row["point_no"]: row for row in expected}
    pairs = {(row["name"], row["personal_no"]): row for row in expected}
    counts = Counter((row["name"], row["personal_no"]) for row in expected)
    used: set[str] = set()
    matches = []
    for read in predicted:
        point = points.get(read.get("point_no", ""))
        pair = (read.get("name", ""), read.get("personal_no", ""))
        owner = pairs.get(pair) if all(pair) and counts[pair] == 1 else None
        if point and owner and point is not owner:
            continue
        if not point and (not owner or read.get("account_type") != owner["account_type"]):
            continue
        target = point or owner
        if target is None or target["point_no"] in used:
            continue
        if not any(read.get(k) and read[k] == target[k] for k in ("name", "personal_no")):
            continue
        matches.append((target, read))
        used.add(target["point_no"])
    return matches


def _metrics(truth: Pages, predictions: Pages) -> dict[str, Any]:
    expected = predicted = matched = exact = 0
    correct: Counter[str] = Counter()
    times = []
    for filename, page in truth.items():
        result = predictions.get(filename, {"rows": []})
        expected += len(page["rows"])
        predicted += len(result["rows"])
        for ref, read in _match(page["rows"], result["rows"]):
            matched += 1
            hits = [key for key in FIELDS if read.get(key) == ref[key]]
            correct.update(hits)
            exact += len(hits) == len(FIELDS)
        if result.get("latency_ms") is not None:
            times.append(result["latency_ms"])
    times.sort()
    return {
        "pages": len(truth),
        "expected_rows": expected,
        "predicted_rows": predicted,
        "matched_rows": matched,
        "missing_rows": expected - matched,
        "extra_rows": predicted - matched,
        "row_recall_pct": round(100 * matched / expected, 2),
        "row_precision_pct": round(100 * matched / predicted, 2) if predicted else None,
        "exact_row_pct": round(100 * exact / expected, 2),
        "field_accuracy_pct": {k: round(100 * correct[k] / expected, 2) for k in FIELDS},
        "latency_samples": len(times),
        "latency_p95_ms": times[math.ceil(len(times) * 0.95) - 1] if times else None,
    }


def _validate(pages: Pages, *, reference: bool) -> None:
    if not isinstance(pages, dict) or (reference and not pages):
        raise ValueError
    for page in pages.values():
        if not isinstance(page, dict) or not isinstance(page.get("rows"), list):
            raise TypeError
        rows = page["rows"]
        for row in rows:
            if not isinstance(row, dict) or not all(isinstance(v, str) for v in row.values()):
                raise ValueError
            if reference and (row.keys() != set(FIELDS) or not row["point_no"]):
                raise ValueError
        if reference:
            if not rows or page.get("condition") not in CONDITIONS:
                raise ValueError
            if len({row["point_no"] for row in rows}) != len(rows):
                raise ValueError
        value = page.get("latency_ms")
        if value is not None and (
            type(value) not in {int, float} or not math.isfinite(value) or value < 0
        ):
            raise ValueError


def score(truth: Pages, predictions: Pages) -> dict[str, Any]:
    _validate(truth, reference=True)
    _validate(predictions, reference=False)
    if predictions.keys() - truth.keys():
        raise ValueError
    groups = {}
    for condition in CONDITIONS:
        subset = {name: page for name, page in truth.items() if page["condition"] == condition}
        if subset:
            groups[condition] = _metrics(subset, predictions)
    return {"overall": _metrics(truth, predictions), "by_condition": groups}


def self_check(truth: Pages) -> dict[str, Any]:
    faults = {}
    for name, page in truth.items():
        rows = [row.copy() for row in page["rows"]]
        rows[1] = rows[0].copy()
        rows[2]["amount"] = "?"
        rows[3]["point_no"] = ""
        rows[4]["personal_no"] = ""
        faults[name] = {"rows": rows}
    return {
        "perfect": score(truth, truth)["overall"],
        "injected_errors": score(truth, faults)["overall"],
    }


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("generate", help="새 폴더에 100장과 정답을 만들고 자체 검증")
    make.add_argument("directory", type=Path)
    make.add_argument(
        "--font", type=Path, default=Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")
    )
    evaluate = commands.add_parser("score", help="로컬 판독 JSON 채점")
    evaluate.add_argument("truth", type=Path)
    evaluate.add_argument("predictions", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            truth = generate_truth()
            render(args.directory, truth, args.font)
            result = {"mode": "synthetic_self_check", **self_check(truth)}
        else:
            truth, predictions = (
                json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
                for path in (args.truth, args.predictions)
            )
            result = {"mode": "local_predictions", **score(truth, predictions)}
    except (OSError, ImportError, TypeError, ValueError, RecursionError, OverflowError):
        print(
            "생성 실패. Pillow와 한글 글꼴, 저장소 밖의 새 경로를 확인하세요."
            if args.command == "generate"
            else "채점 실패. 두 JSON의 형식과 문서 구성을 확인하세요.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
