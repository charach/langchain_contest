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
    settings = config.load()
    with_prefs = replay._estimate(settings, [{"prefs": {}}])
    assert with_prefs == float(settings["prefs"]["estimate_usd"]) > 0
