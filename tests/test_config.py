from idea_radar import config


def test_parse_secrets():
    text = """
# 주석
ANTHROPIC_API_KEY=sk-test
export LANGSMITH_API_KEY="ls-test"
KIPRIS_SERVICE_KEY='kp=with=equals'
잘못된 줄
"""
    assert config.parse_secrets(text) == {
        "ANTHROPIC_API_KEY": "sk-test",
        "LANGSMITH_API_KEY": "ls-test",
        "KIPRIS_SERVICE_KEY": "kp=with=equals",
    }


def test_load_env_overrides(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("ANTHROPIC_API_KEY=from-file\nOPENALEX_API_KEY=oa\n")
    monkeypatch.setenv("IDEA_RADAR_SECRETS_FILE", str(secrets))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    monkeypatch.setenv("IDEA_RADAR_DSN", "postgres:///x")
    s = config.load()
    assert s.secret("ANTHROPIC_API_KEY") == "from-env"
    assert s.secret("OPENALEX_API_KEY") == "oa"
    assert s.secret("KIPRIS_SERVICE_KEY") is None
    assert s.dsn == "postgres:///x"
    assert "from-env" not in repr(s)


def test_settings_file_has_required_values():
    s = config.load()
    assert s["llm"]["stage_a"]["model"] == "claude-haiku-5-5"
    assert s["agent"]["model"] == "claude-sonnet-5-5"
    assert s["net"]["min_interval_sec"] >= 3
