"""配置加载：config.toml + .env。"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
PHOTOS_REAL = ROOT / "photos" / "real"
PHOTOS_GEN = ROOT / "photos" / "generated"
FACTS_FILE = DATA / "facts.md"
DB_FILE = DATA / "twin.sqlite3"
LOG_DIR = DATA / "logs"


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


@dataclass
class Config:
    raw: dict
    contacts: list = field(default_factory=list)

    def __getitem__(self, k):
        return self.raw[k]

    def get(self, section: str, key: str, default=None):
        return self.raw.get(section, {}).get(key, default)

    @property
    def api_key(self) -> str:
        return os.environ.get(self.get("llm", "api_key_env", "MODELSCOPE_API_TOKEN"), "")


def load(path: Path | None = None) -> Config:
    _load_env(ROOT / ".env")
    path = path or ROOT / "config.toml"
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    for d in (DATA, PHOTOS_REAL, PHOTOS_GEN, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)
    return Config(raw=raw, contacts=raw.get("contact", []))
