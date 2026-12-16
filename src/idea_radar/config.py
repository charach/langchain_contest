"""설정 읽기: config/settings.yaml + 키 파일(secrets.env).

키 값은 Settings.secrets에만 두고 로그·화면에 내지 않는다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SETTINGS = ROOT / "config" / "settings.yaml"

# 알려진 키 이름. 상태 확인(check)에서 있는지 없는지만 보여 준다.
KNOWN_SECRETS = (
    "ANTHROPIC_API_KEY",
    "LANGSMITH_API_KEY",
    "KIPRIS_SERVICE_KEY",
    "OPENALEX_API_KEY",
    "TELEGRAM_BOT_TOKEN",   # 2026-12-16: 텔레그램 키도 환경 변수로 받는다 (Docker)
    "TELEGRAM_CHAT_ID",
)


@dataclass(frozen=True)
class Settings:
    raw: dict[str, Any]
    secrets: dict[str, str] = field(repr=False)
    root: Path = ROOT

    @property
    def dsn(self) -> str:
        return os.environ.get("IDEA_RADAR_DSN") or self.raw["db"]["dsn"]

    def secret(self, name: str) -> str | None:
        return self.secrets.get(name) or None

    def __getitem__(self, key: str) -> Any:
        return self.raw[key]


def parse_secrets(text: str) -> dict[str, str]:
    """KEY=VALUE 줄을 읽는다. 빈 줄·# 주석은 건너뛰고, 값의 따옴표는 벗긴다."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def load(settings_path: Path | None = None) -> Settings:
    path = settings_path or DEFAULT_SETTINGS
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    secrets_path = Path(
        os.path.expanduser(os.environ.get("IDEA_RADAR_SECRETS_FILE") or raw.get("secrets_file", ""))
    )
    secrets: dict[str, str] = {}
    if secrets_path.is_file():
        secrets = parse_secrets(secrets_path.read_text(encoding="utf-8"))
    # 같은 이름의 환경변수가 먼저다.
    for name in set(secrets) | set(KNOWN_SECRETS):
        if os.environ.get(name):
            secrets[name] = os.environ[name]
    return Settings(raw=raw, secrets=secrets)


def setup_tracing(settings: Settings) -> bool:
    """LangSmith trace를 켠다. 키가 없으면 끈다. langsmith가 환경 변수를 처음 읽기 전에 불러야 한다."""
    key = settings.secret("LANGSMITH_API_KEY")
    if not key:
        os.environ["LANGSMITH_TRACING"] = "false"
        return False
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGSMITH_API_KEY"] = key
    os.environ.setdefault("LANGSMITH_PROJECT", settings["agent"]["langsmith_project"])
    return True
