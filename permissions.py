"""Разрешения macOS, которые нужны Voice Type, и логика страницы
«Разрешения»: чего не хватает, что делать дальше, как перезапуститься.

Чистые функции здесь — без pyobjc; проверки и запросы (ниже, в задаче 2)
обёрнуты так, что никогда не бросают исключений."""
from __future__ import annotations

import shlex
from typing import Mapping, Optional, Sequence

GRANTED, MISSING, UNKNOWN = "granted", "missing", "unknown"
REQUIRED = ("microphone", "input_monitoring", "accessibility")
OPTIONAL = ("notifications", "system_audio")
ORDER = REQUIRED + OPTIONAL
# перехват клавиши и кнопок мыши создаётся при запуске: выданные позже
# разрешения до него не доходят — нужен перезапуск
RESTART_NEEDED = ("input_monitoring", "accessibility")
# окно настроек закрыто — статусы нужны только строке меню
CLOSED_REFRESH_SEC = 5.0

_PRIVACY = "x-apple.systempreferences:com.apple.preference.security?"
_PANES = {
    "microphone": _PRIVACY + "Privacy_Microphone",
    "input_monitoring": _PRIVACY + "Privacy_ListenEvent",
    "accessibility": _PRIVACY + "Privacy_Accessibility",
    "system_audio": _PRIVACY + "Privacy_ScreenCapture",
}
_NOTIFICATIONS = "x-apple.systempreferences:com.apple.Notifications-Settings.extension"


def missing_required(st: Mapping[str, str]) -> "list[str]":
    """Обязательные разрешения со статусом missing, по порядку страницы."""
    return [p for p in REQUIRED if st.get(p) == MISSING]


def next_missing(st: Mapping[str, str]) -> Optional[str]:
    """Чью кнопку сделать главной: первое недостающее обязательное."""
    m = missing_required(st)
    return m[0] if m else None


def should_open_at_launch(st: Mapping[str, str]) -> bool:
    """unknown не считается: сломанная проверка не должна открывать окно
    при каждом запуске."""
    return bool(missing_required(st))


def needs_restart(at_start: Mapping[str, str], now: Mapping[str, str]) -> bool:
    return any(at_start.get(p) == MISSING and now.get(p) == GRANTED for p in RESTART_NEEDED)


def pane_url(pid: str, bundle_id: Optional[str] = None) -> str:
    if pid == "notifications":
        return f"{_NOTIFICATIONS}?id={bundle_id}" if bundle_id else _NOTIFICATIONS
    return _PANES[pid]


def restart_command(pid: int, app_path: Optional[str], argv: Sequence[str]) -> "list[str]":
    """Команда, которая дождётся выхода процесса `pid` и запустит приложение
    заново. Ждать обязательно: лаунчер бандла выходит сразу, если старая
    копия ещё жива (защита от двух экземпляров)."""
    wait = f"while /bin/kill -0 {int(pid)} 2>/dev/null; do /bin/sleep 0.2; done; "
    if app_path:
        target = f"/usr/bin/open -a {shlex.quote(app_path)}"
    else:
        target = shlex.join(list(argv))
    return ["/bin/sh", "-c", wait + "exec " + target]
