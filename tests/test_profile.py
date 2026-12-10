import pytest

from idea_radar import db, ledger, profile


def test_load_and_save(tmp_path, temp_dsn):
    f = tmp_path / "p.yaml"
    f.write_text("interests: [' 물류 ']\nnot_interested: [크립토]\n", encoding="utf-8")
    data = profile.load(f)
    assert data["interests"] == ["물류"] and data["skills"] == []
    with db.connect(temp_dsn) as conn:
        db.migrate(conn)
        profile.save(conn, data)
        profile.save(conn, {**data, "skills": ["백엔드"]})
        assert ledger.get_my_profile(conn)["profile"]["skills"] == ["백엔드"]


def test_rejects_unknown_and_bad(tmp_path):
    f = tmp_path / "p.yaml"
    f.write_text("hobby: [낚시]\n", encoding="utf-8")
    with pytest.raises(ValueError):
        profile.load(f)
    f.write_text("interests: 물류\n", encoding="utf-8")
    with pytest.raises(ValueError):
        profile.load(f)
