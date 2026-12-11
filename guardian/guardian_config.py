"""guardian_config.py — профілі Guardian та атомарне збереження RUN/STOP.

G01: конфігурація не містить облікових даних та не активує реальні процеси.
"""

from dataclasses import asdict, dataclass, replace
from enum import StrEnum
import json
import ntpath
import os
from pathlib import Path
import tempfile


class Intent(StrEnum):
    """Намір оператора, незалежний від фактичного стану процесу."""

    RUN = "RUN"
    STOP = "STOP"


def executable_key(path: str) -> str:
    """Нормалізує абсолютний шлях, з урахуванням регістру Windows."""
    drive, _ = ntpath.splitdrive(path)
    if drive and ntpath.isabs(path):
        return ntpath.normcase(ntpath.normpath(path))
    if os.path.isabs(path):
        return os.path.normcase(os.path.normpath(path))
    raise ValueError("Executable path must be absolute")


@dataclass(frozen=True)
class Profile:
    """Політика одного контрольованого застосунку."""

    name: str
    executable: str | None
    enabled: bool = False
    auto_start: bool = False
    auto_recover: bool = False
    initial_intent: Intent = Intent.STOP
    missing_grace: int = 30
    startup_grace: int = 60
    retry_base: int = 15
    retry_cap: int = 120
    max_attempts: int = 3
    stable_seconds: int = 120

    def __post_init__(self) -> None:
        """Відхиляє неоднозначні або небезпечні параметри."""
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Profile name is required")
        for key in ("enabled", "auto_start", "auto_recover"):
            if type(getattr(self, key)) is not bool:
                raise ValueError(f"{key} must be boolean")
        if self.executable is not None:
            executable_key(self.executable)
        if self.enabled and not self.executable:
            raise ValueError("Enabled profile requires executable")
        if not isinstance(self.initial_intent, Intent):
            raise ValueError("Invalid initial intent")
        for key in (
            "missing_grace", "startup_grace", "retry_base", "retry_cap",
            "max_attempts", "stable_seconds",
        ):
            value = getattr(self, key)
            if type(value) is not int or value < 1:
                raise ValueError(f"{key} must be a positive integer")
        if self.retry_cap < self.retry_base or self.max_attempts > 20:
            raise ValueError("Invalid retry limits")


def load_profiles(path: Path) -> dict[str, Profile]:
    """Читає сувору версіоновану схему профілів без секретів."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if set(data) != {"schema_version", "profiles"} or data["schema_version"] != 1:
        raise ValueError("Unsupported Guardian config")
    result = {}
    paths = set()
    for item in data["profiles"]:
        entry = dict(item)
        entry["initial_intent"] = Intent(entry.get("initial_intent", "STOP"))
        profile = Profile(**entry)
        if profile.name in result:
            raise ValueError("Duplicate profile name")
        if profile.executable:
            key = executable_key(profile.executable)
            if key in paths:
                raise ValueError("Duplicate executable path")
            paths.add(key)
        result[profile.name] = profile
    if not result:
        raise ValueError("No profiles configured")
    return result


PROFILE_NAMES = ('IB_GATEWAY', 'TWS', 'LGE')


def validate_executable_paths(paths: dict[str, str | None]) -> None:
    """Перевіряє локальні Windows EXE-шляхи та відсутність дублікатів."""
    if set(paths) != set(PROFILE_NAMES):
        raise ValueError('Expected IB_GATEWAY, TWS and LGE profiles')
    keys = set()
    for value in paths.values():
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError('Expected a Windows executable path')
        drive, tail = ntpath.splitdrive(value)
        if not drive or not tail.startswith(('\\', '/')):
            raise ValueError('Expected an absolute Windows executable path')
        if ntpath.splitext(value)[1].casefold() != '.exe':
            raise ValueError('Expected an EXE file path')
        key = executable_key(value)
        if key in keys:
            raise ValueError('Duplicate executable path')
        keys.add(key)


def windows_path(path: str) -> str:
    """Уніфікує роздільники Windows без зміни регістру або компонентів."""
    return path.replace('/', '\\')


def save_executable_paths(path: Path, paths: dict[str, str | None]) -> None:
    """Атомарно зберігає шляхи, не змінюючи політик наявних профілів."""
    validate_executable_paths(paths)
    paths = {name: windows_path(value) if value is not None else None
             for name, value in paths.items()}
    if path.exists():
        profiles = load_profiles(path)
        if set(profiles) != set(PROFILE_NAMES):
            raise ValueError('Unexpected profiles in configuration')
        profiles = {
            name: replace(profiles[name], executable=paths[name])
            for name in PROFILE_NAMES
        }
    else:
        # Перший запис шляхів не є дозволом на автоматичний запуск.
        profiles = {name: Profile(name, paths[name]) for name in PROFILE_NAMES}
    data = {
        'schema_version': 1,
        'profiles': [asdict(profile) for profile in profiles.values()],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class IntentStore:
    """Зберігає намір атомарно; пошкоджений файл не запускає програми."""

    def __init__(self, path: Path, profiles: dict[str, Profile]) -> None:
        self.path = path
        self.profiles = profiles

    def load(self) -> dict[str, Intent]:
        """Завантажує збережений намір або явно задані початкові значення."""
        if not self.path.exists():
            return {name: p.initial_intent for name, p in self.profiles.items()}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if set(data) != {"schema_version", "intents"} or data["schema_version"] != 1:
            raise ValueError("Unsupported intent store")
        if set(data["intents"]) != set(self.profiles):
            raise ValueError("Intent profiles mismatch")
        return {name: Intent(value) for name, value in data["intents"].items()}

    def save(self, intents: dict[str, Intent]) -> None:
        """Замінює файл лише після повного запису нового стану."""
        if set(intents) != set(self.profiles):
            raise ValueError("Intent profiles mismatch")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"schema_version": 1, "intents": intents}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
