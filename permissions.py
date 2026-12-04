"""Разрешения macOS, которые нужны Voice Type, и логика страницы
«Разрешения»: чего не хватает, что делать дальше, как перезапуститься.

Чистые функции здесь — без pyobjc; проверки и запросы (ниже, в задаче 2)
обёрнуты так, что никогда не бросают исключений."""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from typing import Callable, Dict, Mapping, Optional, Sequence

GRANTED, MISSING, UNKNOWN = "granted", "missing", "unknown"
REQUIRED = ("microphone", "input_monitoring", "accessibility")
OPTIONAL = ("notifications", "system_audio")
ORDER = REQUIRED + OPTIONAL
# перехват клавиши и кнопок мыши создаётся при запуске: выданные позже
# разрешения до него не доходят — нужен перезапуск
RESTART_NEEDED = ("input_monitoring", "accessibility")
# окно настроек закрыто — статусы нужны только строке меню
CLOSED_REFRESH_SEC = 5.0
OPEN_REFRESH_SEC = 1.0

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


def should_open_at_launch(st: Mapping[str, str], resume: bool = False) -> bool:
    """unknown не считается: сломанная проверка не должна открывать окно
    при каждом запуске. resume — перезапуск посреди прохода по странице
    (см. take_flow): страница возвращается, даже если всё уже выдано."""
    return resume or bool(missing_required(st))


# Перезапуск посреди прохода: macOS сам предлагает «Закрыть и открыть снова»
# после выдачи Input Monitoring, плюс наша кнопка перезапуска. Перед любым
# действием на странице пишем в файл время; при старте читаем один раз.
FLOW_TTL_SEC = 600.0


def mark_flow(path: str, now: float, log: Optional[Callable[[str], None]] = None) -> None:
    """Не бросает: не записалось — страница просто не вернётся после рестарта."""
    try:
        with open(path, "w") as f:
            f.write(repr(float(now)))
    except Exception as e:
        if log:
            log(f"[perm] flow marker not written: {type(e).__name__}: {e}")


def take_flow(path: str, now: float, log: Optional[Callable[[str], None]] = None) -> bool:
    """Читает маркер и удаляет его (одноразовый). True — маркер свежий
    (не старше FLOW_TTL_SEC); пустой, битый или из будущего — нет."""
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        return False
    except Exception as e:
        if log:
            log(f"[perm] flow marker unreadable: {type(e).__name__}: {e}")
        text = ""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except Exception as e:
        if log:
            log(f"[perm] flow marker not removed: {type(e).__name__}: {e}")
    try:
        age = now - float(text.strip())
    except (ValueError, OverflowError):
        return False
    return 0.0 <= age <= FLOW_TTL_SEC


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
    # не дольше ~10 с: зависший старый процесс не должен навсегда оставить
    # приложение незапущенным
    wait = (f"i=0; while /bin/kill -0 {int(pid)} 2>/dev/null && [ $i -lt 50 ]; "
            "do /bin/sleep 0.2; i=$((i+1)); done; ")
    if app_path:
        target = f"/usr/bin/open -a {shlex.quote(app_path)}"
    else:
        target = shlex.join(list(argv))
    return ["/bin/sh", "-c", wait + "exec " + target]


# ── проверки (pyobjc; каждая обёрнута) ────────────────────────────────────
def _mic_raw() -> int:
    import AVFoundation  # type: ignore

    return int(AVFoundation.AVCaptureDevice.authorizationStatusForMediaType_("soun"))


def _listen_ok() -> bool:
    import Quartz  # type: ignore

    return bool(Quartz.CGPreflightListenEventAccess())


def _ax_ok() -> bool:
    from ApplicationServices import (  # type: ignore
        AXIsProcessTrustedWithOptions,
        kAXTrustedCheckOptionPrompt,
    )

    return bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: False}))


def _mic_status(raw: int) -> str:
    # AVAuthorizationStatus: 0 не спрашивали, 1 restricted, 2 denied, 3 authorized
    if raw == 3:
        return GRANTED
    if raw in (0, 1, 2):
        return MISSING
    return UNKNOWN


def _flag(fn: Callable[[], bool]) -> str:
    try:
        return GRANTED if fn() else MISSING
    except Exception:
        return UNKNOWN


def check_all(
    notifications: str = UNKNOWN,
    *,
    mic: Callable[[], int] = _mic_raw,
    listen: Callable[[], bool] = _listen_ok,
    ax: Callable[[], bool] = _ax_ok,
) -> Dict[str, str]:
    """Статус каждого разрешения. Никогда не бросает. `notifications` —
    готовое значение из Notifier.auth_status (запрос асинхронный)."""
    try:
        m = _mic_status(mic())
    except Exception:
        m = UNKNOWN
    return {
        "microphone": m,
        "input_monitoring": _flag(listen),
        "accessibility": _flag(ax),
        "notifications": notifications if notifications in (GRANTED, MISSING, UNKNOWN) else UNKNOWN,
        "system_audio": UNKNOWN,  # у macOS нет публичной проверки
    }


# ── запросы ──────────────────────────────────────────────────────────────
def _open_url(url: str) -> None:
    subprocess.Popen(["/usr/bin/open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _ask_mic() -> None:
    import AVFoundation  # type: ignore

    AVFoundation.AVCaptureDevice.requestAccessForMediaType_completionHandler_("soun", lambda granted: None)


def _ask_listen() -> None:
    import Quartz  # type: ignore

    Quartz.CGRequestListenEventAccess()


def _ask_ax() -> None:
    from ApplicationServices import (  # type: ignore
        AXIsProcessTrustedWithOptions,
        kAXTrustedCheckOptionPrompt,
    )

    AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})


# вызов добавляет Voice Type в список в Системных настройках (в первый раз
# macOS ещё и показывает свой диалог) — иначе включать там нечего
_ASKERS: Dict[str, Callable[[], None]] = {
    "input_monitoring": _ask_listen,
    "accessibility": _ask_ax,
}


# службы TCC, у которых после обновления остаётся запись со старой подписью
TCC_SERVICES = {"input_monitoring": "ListenEvent", "accessibility": "Accessibility"}


# должен совпадать с login_item.LABEL; сбрасываем записи только своего бандла,
# чужие (например org.python.python при запуске из исходников) не трогаем
APP_BUNDLE_ID = "com.justvoicetype.app"


def _tcc_reset(service: str, bundle_id: str) -> None:
    subprocess.run(
        ["/usr/bin/tccutil", "reset", service, bundle_id],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True,
    )


def _clear_stale_entry(
    pid: str,
    bundle_id: Optional[str],
    checks: Optional[Dict[str, Callable[[], bool]]],
    reset: Optional[Callable[[str, str], None]],
    log: Callable[[str], None],
) -> None:
    """Сборка подписана ad-hoc: у каждой версии своя подпись, и macOS держит
    запись прошлой сборки — в настройках переключатель включён, а новой сборке
    он не действует. Пока права нет, убираем старую запись, чтобы asker добавил
    свежую. Рабочее разрешение не трогаем; не бросает."""
    service = TCC_SERVICES.get(pid)
    if not service or bundle_id != APP_BUNDLE_ID:
        return  # из исходников право у терминала/python, а не у нашего бандла
    checks = {"input_monitoring": _listen_ok, "accessibility": _ax_ok} if checks is None else checks
    reset = _tcc_reset if reset is None else reset
    try:
        if checks[pid]():
            return
    except Exception as e:
        log(f"[perm] {pid} check failed, not clearing: {type(e).__name__}: {e}")
        return  # статус неизвестен — ничего не сбрасываем
    try:
        reset(service, bundle_id)
        log(f"[perm] cleared the old {pid.replace('_', ' ')} entry")
    except Exception as e:
        log(f"[perm] reset {pid}: {type(e).__name__}: {e}")


def request(
    pid: str,
    *,
    bundle_id: Optional[str] = None,
    log: Callable[[str], None] = print,
    open_url: Callable[[str], None] = _open_url,
    mic: Callable[[], int] = _mic_raw,
    ask_mic: Callable[[], None] = _ask_mic,
    askers: Optional[Dict[str, Callable[[], None]]] = None,
    checks: Optional[Dict[str, Callable[[], bool]]] = None,
    reset: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Кнопка строки: системный диалог или нужная страница настроек."""
    askers = _ASKERS if askers is None else askers
    if pid not in ORDER:
        log(f"[perm] unknown permission: {pid}")
        return
    try:
        if pid == "microphone":
            try:
                never_asked = mic() == 0
            except Exception as e:
                log(f"[perm] microphone status read failed: {type(e).__name__}: {e}")
                never_asked = False  # считаем «уже спрашивали» — открываем панель
            if never_asked:
                ask_mic()  # ещё не спрашивали — хватит системного диалога
                return
        _clear_stale_entry(pid, bundle_id, checks, reset, log)
        if pid in askers:
            askers[pid]()
        open_url(pane_url(pid, bundle_id))
    except Exception as e:
        log(f"[perm] request {pid}: {type(e).__name__}: {e}")


# ── перезапуск ───────────────────────────────────────────────────────────
_AUTO = object()


def relaunch_now(
    *,
    app_path=_AUTO,
    pid: Optional[int] = None,
    argv: Optional[Sequence[str]] = None,
    spawn: Optional[Callable[[list], object]] = None,
    exit: Callable[[int], object] = os._exit,
    exists: Callable[[str], bool] = os.path.exists,
    log: Callable[[str], None] = print,
) -> bool:
    """Запустить ждущую команду и выйти. False — запустить не удалось,
    приложение продолжает работать. Никогда не бросает."""
    try:
        if app_path is _AUTO:
            import login_item

            app_path = login_item.app_bundle_path()
        if app_path and not exists(app_path):
            # бандл перенесли или удалили: `open -a` в отдельной оболочке
            # упал бы уже после нашего выхода
            log(f"[perm] relaunch: app not found at {app_path}")
            return False
        pid = os.getpid() if pid is None else pid
        argv = [sys.executable, *list(sys.orig_argv)[1:]] if argv is None else list(argv)
        cmd = restart_command(pid, app_path, argv)
        (spawn or (lambda c: subprocess.Popen(c, start_new_session=True)))(cmd)
    except Exception as e:
        log(f"[perm] relaunch failed: {type(e).__name__}: {e}")
        return False
    log("[perm] relaunching to pick up new permissions")
    exit(0)
    return True
