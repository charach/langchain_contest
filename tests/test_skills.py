"""스킬 머리말(YAML)이 깨지면 deepagents가 그 스킬을 조용히 건너뛴다 (2026-12-13 prior-art에서 실제로 일어남)."""

from pathlib import Path

import yaml

from idea_radar import config


def test_skill_frontmatter_parses():
    skills = sorted((config.ROOT / "agent" / "skills").glob("*/SKILL.md"))
    assert skills
    for p in skills:
        text = p.read_text(encoding="utf-8")
        assert text.startswith("---\n"), p
        meta = yaml.safe_load(text.split("---", 2)[1])
        assert isinstance(meta, dict) and meta.get("name") == Path(p).parent.name, p
        assert meta.get("description"), p
