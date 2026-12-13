"""재생은 키가 없으면 DB를 건드리기 전에 멈춘다."""

import pytest

from idea_radar import config, replay


def test_replay_stops_before_db_without_key():
    s = config.Settings(raw={"db": {"dsn": "host=/nonexistent dbname=nope"}}, secrets={})
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        replay.run(s, here=True, log=lambda _: None)


def test_scenario_steps_are_known_and_estimated():
    """시나리오 단계 이름과 회사 id가 맞고, 취향 정리(prefs) 단계도 예산 추정에 든다 (2026-12-13). API를 부르지 않는다.
    (예제 시나리오에서는 prefs 단계를 뺐다: 거절 한 번에 에이전트가 비슷한 후보를 스스로 침묵해 두 번째 거절이 생기지 않는다)"""
    import json

    import yaml

    from idea_radar import examples
    steps = yaml.safe_load(replay.SCENARIO.read_text(encoding="utf-8"))["steps"]
    known = {"explore", "validate", "idea", "approval", "approve", "reject", "prefs", "match-watch", "run-events"}
    assert {name for s in steps for name in s} <= known
    ledger = json.loads((examples.EXAMPLES_DIR / "ledger.json").read_text(encoding="utf-8"))
    ids = {c["id"] for c in ledger["companies"]}
    assert all(s["explore"]["company_id"] in ids for s in steps if "explore" in s)
    assert sum("idea" in s for s in steps) == 2
    # 2026-12-13 저녁: 카드가 내 아이디어를 만들지 않는다. 첫 직접 등록 전에는 기술 조사(validate) 단계가 없고,
    # 거절 대상은 카드 확정 제안(card)이다. 기술 조사는 직접 등록한 두 아이디어마다 한 번
    first_idea = next(i for i, s in enumerate(steps) if "idea" in s)
    before = [s["run-events"]["kinds"] for s in steps[:first_idea] if "run-events" in s]
    assert before == [["techcheck"]]
    assert [s["reject"]["kinds"] for s in steps if "reject" in s] == [["card"]]
    assert sum(s.get("run-events", {}).get("kinds") == ["validate"] for s in steps) == 2
    settings = config.load()
    with_prefs = replay._estimate(settings, [{"prefs": {}}])
    assert with_prefs == float(settings["prefs"]["estimate_usd"]) > 0
