"""guardian_log.py — локальний структурований JSONL-журнал Guardian."""

from datetime import datetime, timezone
import json
from pathlib import Path


class Journal:
    """Записує UTC, подію, профіль та явно передані діагностичні поля."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __call__(self, event: str, profile: str, **details) -> None:
        """Додає один JSON-запис; не пише command line або credentials."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(
            utc=datetime.now(timezone.utc).isoformat(), event=event,
            profile=profile, **details,
        )
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
