"""분석 화면의 인사이트 통계 (DB 없이 순수 함수): 초기하 꼬리, 수축한 공백률, 로버스트 이상치, BH 보정, 주간 흐름."""

from datetime import datetime, timedelta, timezone
from math import comb

from idea_radar.web import data

NOW = datetime.now(timezone.utc)


def _row(i, **kw):
    base = {"id": i, "display_name": f"C{i}", "rec": None, "first_seen_at": NOW - timedelta(days=i % 50),
            "theme_id": None, "category": "AI·데이터", "country": "US", "customer": "B2B", "one_liner": "x",
            "round_key": "seed", "round": "시드", "amount_usd": None, "kr_similar": None, "investors": []}
    return base | kw


def test_hyper_tail_matches_direct_sum():
    # N=20, 산업 K=5, 나라 n=6에서 그 산업이 3곳 이상일 확률
    want = sum(comb(5, i) * comb(15, 6 - i) for i in range(3, 6)) / comb(20, 6)
    assert abs(data._hyper_tail(3, 6, 5, 20) - want) < 1e-12
    assert data._hyper_tail(0, 6, 5, 20) == 1.0


def test_opportunity_shrinks_small_groups_toward_overall_rate():
    rows = []
    # 큰 묶음: 20곳 중 비교 10곳, 없음 5곳 / 작은 묶음: 3곳 중 비교 2곳, 없음 2곳 (원래 100%)
    for i in range(20):
        rows.append(_row(i, category="큰", kr_similar="없음" if i < 5 else ("비슷함" if i < 10 else None)))
    for i in range(20, 23):
        rows.append(_row(i, category="작은", kr_similar="없음" if i < 22 else None))
    for i in range(23, 40):
        rows.append(_row(i, category="그외", kr_similar="비슷함"))
    op = data._opportunity(rows, {})
    pts = {p["name"]: p for p in op["points"]}
    small = pts["작은"]
    assert small["raw"] == 1.0 and small["gap"] < 0.75          # 2곳만 보고 100%라고 하지 않는다
    assert small["hi"] - small["lo"] > pts["큰"]["hi"] - pts["큰"]["lo"]   # 표본이 작으면 구간이 넓다
    assert op["by"] == "산업" and 0 < op["p0"] < 1


def test_outliers_use_median_and_mad_per_stage():
    rows = [_row(i, amount_usd=1_000_000 * (1 + (i % 3) * 0.2)) for i in range(8)]
    rows.append(_row(99, amount_usd=30_000_000, display_name="Huge"))
    ol = data._outliers(rows)
    assert [o["name"] for o in ol["top"]] == ["Huge"] and ol["top"][0]["ratio"] > 20
    assert data._outliers(rows[:3]) is None                     # 단계마다 5곳 미만이면 그리지 않는다


def test_specialization_keeps_only_bh_significant_pairs():
    rows = [_row(i, country="EG", category="에너지") for i in range(8)]
    rows += [_row(100 + i, country="US", category="AI" if i % 2 else "핀테크") for i in range(40)]
    rows += [_row(200 + i, country="EG", category="AI") for i in range(2)]
    rows += [_row(300 + i, country="US", category="에너지") for i in range(2)]
    sp = data._specialization(rows)
    top = sp["rows"][0]
    assert (top["country"], top["category"]) == ("EG", "에너지") and top["q"] < 0.1 and top["lq"] > 3
    assert all(x["q"] >= x["p"] for x in sp["rows"])            # 보정한 값은 원래 p보다 작지 않다


def test_weekly_counts_recent_weeks_and_insights_read_results():
    rows = [_row(i, category="뜨는", first_seen_at=NOW - timedelta(days=i % 10)) for i in range(12)]
    rows += [_row(50 + i, category="지는", first_seen_at=NOW - timedelta(days=35 + i % 10)) for i in range(6)]
    fl = data._weekly(rows, {})
    by = {r["name"]: r for r in fl["rows"]}
    assert by["뜨는"]["ratio"] > 1.5 and by["지는"]["ratio"] < 0.67 and sum(by["뜨는"]["weeks"]) == 12
    rows += [_row(70 + i, investors=["Acme VC", "acme  vc"]) for i in range(3)]   # 같은 회사의 중복 표기는 한 번
    iv = data._investors(rows, {})
    assert iv["rows"][0]["name"] == "Acme VC" and iv["rows"][0]["n"] == 3
    lines = data.insights({"investors": iv, "outliers": None, "opportunity": None, "momentum": {}, "specialization": None})
    assert lines == ["가장 자주 보인 투자자는 Acme VC(3곳)이다. 주로 AI·데이터."]
