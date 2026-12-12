"""재생은 키가 없으면 DB를 건드리기 전에 멈춘다."""

import pytest

from idea_radar import config, replay


def test_replay_stops_before_db_without_key():
    s = config.Settings(raw={"db": {"dsn": "host=/nonexistent dbname=nope"}}, secrets={})
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        replay.run(s, here=True, log=lambda _: None)
