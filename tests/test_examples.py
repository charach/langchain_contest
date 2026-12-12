"""예제 장부: 기사 하나에서 가져오는 인용은 합쳐 600자까지, 앞 순위 회사부터."""

import json

from idea_radar import examples


def _m(mid, item, company, quote):
    return {"id": mid, "item_id": item, "company_id": company, "data": {"evidence_quote": quote, "round": "seed"}}


def test_limit_quotes_caps_each_article_and_keeps_ranked_first():
    ms = [_m(1, 10, 101, "a" * 400), _m(2, 10, 102, "b" * 250), _m(3, 10, 103, "c" * 150), _m(4, 11, 104, "d" * 900)]
    quotes = examples.limit_quotes(ms, {103: 0, 102: 1, 101: 2, 104: 3})
    assert quotes[10] == ["c" * 150, "b" * 250]               # 순위 순서, 합계 400 (a를 더하면 800)
    assert quotes[11] == ["d" * examples.QUOTE_MAX]           # 인용 하나는 300자로 자른다
    assert "evidence_quote" not in ms[0]["data"] and ms[0]["data"]["round"] == "seed"
    assert ms[3]["data"]["evidence_quote"] == "d" * examples.QUOTE_MAX


def test_shipped_ledger_respects_quote_limits():
    d = json.loads((examples.EXAMPLES_DIR / "ledger.json").read_text(encoding="utf-8"))
    assert max(len(it["data"].get("body", "")) for it in d["items"]) <= examples.ITEM_QUOTE_MAX
    assert all(len(m["data"].get("evidence_quote") or "") <= examples.QUOTE_MAX for m in d["mentions"])
    bodies = {it["id"]: it["data"].get("body", "") for it in d["items"]}
    assert all(m["data"]["evidence_quote"] in bodies[m["item_id"]] for m in d["mentions"] if m["data"].get("evidence_quote"))
