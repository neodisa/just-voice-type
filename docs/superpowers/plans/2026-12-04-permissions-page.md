# Permissions Page Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A «Разрешения» page in the Settings window that shows every macOS permission Voice Type needs with a live status and one button each, opens by itself at launch while a required permission is missing, and offers a restart once a hotkey permission was granted.

**Architecture:** A new pure-plus-guarded-native module `permissions.py` reads statuses, performs requests and builds the restart command. `Notifier` gains a cached notification authorization status. `settings_model` turns statuses into a `data.permissions` block; the SwiftUI helper renders it as a new `Section.permissions`; `voice_type.run_app` refreshes statuses in the slow tick, opens the page at launch, handles the two new actions and shows «Нужны разрешения…» in the menu.

**Tech Stack:** Python 3.13, pyobjc (AVFoundation, Quartz, ApplicationServices, UserNotifications), rumps, SwiftUI helper (`native/settings/*.swift`, built by `scripts/build_settings.sh`), unittest.

Spec: `docs/superpowers/specs/2026-12-04-permissions-page-design.md`.

Tests: `.venv/bin/python -m unittest discover -s tests` (no pytest). One module: `.venv/bin/python -m unittest tests.test_permissions -v`.

Every commit message ends with a blank line and `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Stage files by name, never `git add -A`.

## File map

- Create `permissions.py` — ids, statuses, pure logic, guarded native checks/requests, restart command.
- Create `tests/test_permissions.py`.
- Modify `notifier.py` — `auth_status`, `refresh_auth()`; test in `tests/test_notifier.py`.
- Modify `menubar_icon.py` — `Snapshot.perm_missing`, kind `permissions`; test in `tests/test_menubar_icon.py`.
- Modify `i18n.py` — `status.permissions`, `settings.nav.permissions`, `settings.perm.*` (ru + en).
- Modify `settings_model.py` — `View.permissions`, `View.permissions_restart`, `_permissions()`, `data.permissions`; tests in `tests/test_settings_model.py`.
- Modify `native/settings/PROTOCOL.md`, `native/settings/demo-state.json`.
- Modify Swift: `Store.swift`, `Protocol.swift`, `RootView.swift`, `Render.swift`; create `PermissionsSection.swift`.
- Modify `voice_type.py` — startup, slow tick, snapshot, settings view, actions, status line.
- Modify `README.md`.

---

### Task 1: `permissions.py` — pure logic

**Files:**
- Create: `permissions.py`
- Test: `tests/test_permissions.py`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_permissions.py`:

```python
import unittest

import permissions as P

G, M, U = P.GRANTED, P.MISSING, P.UNKNOWN


def st(**kw):
    base = {p: G for p in P.ORDER}
    base["system_audio"] = U
    base.update(kw)
    return base


class TestPure(unittest.TestCase):
    def test_order_is_required_then_optional(self):
        self.assertEqual(P.ORDER, ("microphone", "input_monitoring", "accessibility",
                                   "notifications", "system_audio"))
        self.assertEqual(P.REQUIRED, P.ORDER[:3])

    def test_missing_required_keeps_order_and_ignores_optional(self):
        s = st(accessibility=M, microphone=M, notifications=M)
        self.assertEqual(P.missing_required(s), ["microphone", "accessibility"])

    def test_next_missing(self):
        self.assertEqual(P.next_missing(st(input_monitoring=M, accessibility=M)), "input_monitoring")
        self.assertIsNone(P.next_missing(st()))
        self.assertIsNone(P.next_missing(st(notifications=M)))

    def test_unknown_never_opens_the_page(self):
        self.assertFalse(P.should_open_at_launch(st(microphone=U, accessibility=U)))
        self.assertFalse(P.should_open_at_launch({}))
        self.assertTrue(P.should_open_at_launch(st(accessibility=M)))

    def test_needs_restart_only_for_hotkey_permissions_granted_later(self):
        self.assertTrue(P.needs_restart(st(input_monitoring=M), st()))
        self.assertTrue(P.needs_restart(st(accessibility=M), st()))
        self.assertFalse(P.needs_restart(st(microphone=M), st()))
        self.assertFalse(P.needs_restart(st(input_monitoring=M), st(input_monitoring=M)))
        self.assertFalse(P.needs_restart(st(input_monitoring=U), st()))
        self.assertFalse(P.needs_restart({}, st()))

    def test_pane_urls(self):
        sec = "x-apple.systempreferences:com.apple.preference.security?"
        self.assertEqual(P.pane_url("microphone"), sec + "Privacy_Microphone")
        self.assertEqual(P.pane_url("input_monitoring"), sec + "Privacy_ListenEvent")
        self.assertEqual(P.pane_url("accessibility"), sec + "Privacy_Accessibility")
        self.assertEqual(P.pane_url("system_audio"), sec + "Privacy_ScreenCapture")
        n = "x-apple.systempreferences:com.apple.Notifications-Settings.extension"
        self.assertEqual(P.pane_url("notifications", "com.justvoicetype.app"),
                         n + "?id=com.justvoicetype.app")
        self.assertEqual(P.pane_url("notifications"), n)

    def test_restart_command_waits_for_this_process_then_opens_the_bundle(self):
        cmd = P.restart_command(4242, "/Applications/Just Voice Type.app", ["/py", "voice_type.py"])
        self.assertEqual(cmd[:2], ["/bin/sh", "-c"])
        self.assertIn("kill -0 4242", cmd[2])
        self.assertTrue(cmd[2].endswith("exec /usr/bin/open -a '/Applications/Just Voice Type.app'"))

    def test_restart_command_without_a_bundle_reruns_the_same_argv(self):
        cmd = P.restart_command(7, None, ["/venv/bin/python", "voice_type.py", "--hotkey", "f13"])
        self.assertTrue(cmd[2].endswith("exec /venv/bin/python voice_type.py --hotkey f13"))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m unittest tests.test_permissions -v`
Expected: `ModuleNotFoundError: No module named 'permissions'`.

- [ ] **Step 3: Write the module**

Create `permissions.py`:

```python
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
```

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m unittest tests.test_permissions -v`
Expected: all 8 tests OK.

- [ ] **Step 5: Commit**

```bash
git add permissions.py tests/test_permissions.py
git commit -m "feat: permissions module — statuses, next step, restart command"
```

---

### Task 2: native checks, requests, relaunch; notification status

**Files:**
- Modify: `permissions.py` (append)
- Modify: `notifier.py` (`Notifier.__init__`, new `refresh_auth`)
- Test: `tests/test_permissions.py`, `tests/test_notifier.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_permissions.py` (before the `if __name__` block):

```python
def boom():
    raise RuntimeError("no pyobjc")


class TestCheckAll(unittest.TestCase):
    def check(self, mic=lambda: 3, listen=lambda: True, ax=lambda: True, notifications=G):
        return P.check_all(notifications, mic=mic, listen=listen, ax=ax)

    def test_all_granted(self):
        self.assertEqual(self.check(), {"microphone": G, "input_monitoring": G,
                                        "accessibility": G, "notifications": G,
                                        "system_audio": U})

    def test_microphone_raw_values(self):
        for raw, want in ((0, M), (1, M), (2, M), (3, G), (9, U)):
            self.assertEqual(self.check(mic=lambda r=raw: r)["microphone"], want, raw)

    def test_false_is_missing_and_an_exception_is_unknown(self):
        s = self.check(listen=lambda: False, ax=boom, mic=boom)
        self.assertEqual((s["input_monitoring"], s["accessibility"], s["microphone"]), (M, U, U))

    def test_notifications_value_passes_through_or_becomes_unknown(self):
        self.assertEqual(self.check(notifications=M)["notifications"], M)
        self.assertEqual(self.check(notifications="weird")["notifications"], U)


class TestRequest(unittest.TestCase):
    def setUp(self):
        self.opened, self.asked, self.logs = [], [], []

    def request(self, pid, mic=lambda: 2, bundle_id="com.justvoicetype.app"):
        P.request(
            pid, bundle_id=bundle_id, log=self.logs.append, open_url=self.opened.append,
            mic=mic, ask_mic=lambda: self.asked.append("mic"),
            askers={"input_monitoring": lambda: self.asked.append("listen"),
                    "accessibility": lambda: self.asked.append("ax")},
        )

    def test_microphone_never_asked_shows_the_system_dialog_only(self):
        self.request("microphone", mic=lambda: 0)
        self.assertEqual((self.asked, self.opened), (["mic"], []))

    def test_microphone_denied_opens_its_pane(self):
        self.request("microphone", mic=lambda: 2)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.opened, [P.pane_url("microphone")])

    def test_hotkey_permissions_register_the_app_then_open_the_pane(self):
        self.request("input_monitoring")
        self.request("accessibility")
        self.assertEqual(self.asked, ["listen", "ax"])
        self.assertEqual(self.opened, [P.pane_url("input_monitoring"), P.pane_url("accessibility")])

    def test_optional_ones_open_their_pane(self):
        self.request("notifications")
        self.request("system_audio")
        self.assertEqual(self.opened, [P.pane_url("notifications", "com.justvoicetype.app"),
                                       P.pane_url("system_audio")])

    def test_unknown_id_is_logged_and_does_nothing(self):
        self.request("camera")
        self.assertEqual((self.asked, self.opened), ([], []))
        self.assertTrue(any("camera" in line for line in self.logs))

    def test_a_failing_native_call_is_logged_not_raised(self):
        P.request("accessibility", log=self.logs.append, open_url=self.opened.append,
                  askers={"accessibility": boom})
        self.assertEqual(self.opened, [])
        self.assertTrue(any("accessibility" in line for line in self.logs))


class TestRelaunch(unittest.TestCase):
    def test_spawns_the_waiting_command_and_exits(self):
        spawned, exits = [], []
        ok = P.relaunch_now(app_path="/Applications/X.app", pid=11, argv=["/py"],
                            spawn=spawned.append, exit=exits.append, log=lambda s: None)
        self.assertTrue(ok)
        self.assertEqual(spawned, [P.restart_command(11, "/Applications/X.app", ["/py"])])
        self.assertEqual(exits, [0])

    def test_spawn_failure_keeps_running(self):
        exits, logs = [], []
        ok = P.relaunch_now(app_path=None, pid=11, argv=["/py"], spawn=boom,
                            exit=exits.append, log=logs.append)
        self.assertFalse(ok)
        self.assertEqual(exits, [])
        self.assertTrue(logs)
```

In `tests/test_notifier.py`, add a new test class at the end of the file (before the `if __name__` block, if any). Read the file first and reuse its imports; the class needs `import notifier` and `import unittest`:

```python
class _Settings:
    def __init__(self, status):
        self._s = status

    def authorizationStatus(self):
        return self._s


class _SettingsCenter:
    def __init__(self, status):
        self.status = status

    def getNotificationSettingsWithCompletionHandler_(self, handler):
        handler(_Settings(self.status))


class TestAuthStatus(unittest.TestCase):
    def test_unknown_without_a_center(self):
        n = notifier.Notifier(log=lambda s: None)
        n.refresh_auth()
        self.assertEqual(n.auth_status, "unknown")

    def test_maps_authorization_status(self):
        for raw, want in ((0, "missing"), (1, "missing"), (2, "granted"),
                          (3, "granted"), (4, "granted")):
            n = notifier.Notifier(log=lambda s: None)
            n.use_center(_SettingsCenter(raw))
            n.refresh_auth()
            self.assertEqual(n.auth_status, want, raw)

    def test_a_failing_query_keeps_the_last_value(self):
        class Broken:
            def getNotificationSettingsWithCompletionHandler_(self, handler):
                raise RuntimeError("x")

        n = notifier.Notifier(log=lambda s: None)
        n.use_center(Broken())
        n.refresh_auth()
        self.assertEqual(n.auth_status, "unknown")
```

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m unittest tests.test_permissions tests.test_notifier -v`
Expected: `AttributeError: module 'permissions' has no attribute 'check_all'` (and `request`, `relaunch_now`), and `'Notifier' object has no attribute 'refresh_auth'`.

- [ ] **Step 3: Implement**

Append to `permissions.py` (add `import os`, `import subprocess`, `import sys` and `from typing import Callable, Dict, Optional` at the top, merged with the existing imports):

```python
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


def request(
    pid: str,
    *,
    bundle_id: Optional[str] = None,
    log: Callable[[str], None] = print,
    open_url: Callable[[str], None] = _open_url,
    mic: Callable[[], int] = _mic_raw,
    ask_mic: Callable[[], None] = _ask_mic,
    askers: Optional[Dict[str, Callable[[], None]]] = None,
) -> None:
    """Кнопка строки: системный диалог или нужная страница настроек."""
    askers = _ASKERS if askers is None else askers
    if pid not in ORDER:
        log(f"[perm] unknown permission: {pid}")
        return
    try:
        if pid == "microphone" and mic() == 0:
            ask_mic()  # ещё не спрашивали — хватит системного диалога
            return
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
    log: Callable[[str], None] = print,
) -> bool:
    """Запустить ждущую команду и выйти. False — запустить не удалось,
    приложение продолжает работать."""
    if app_path is _AUTO:
        import login_item

        app_path = login_item.app_bundle_path()
    pid = os.getpid() if pid is None else pid
    argv = [sys.executable, *list(sys.orig_argv)[1:]] if argv is None else list(argv)
    cmd = restart_command(pid, app_path, argv)
    spawn = spawn or (lambda c: subprocess.Popen(c, start_new_session=True))
    try:
        spawn(cmd)
    except Exception as e:
        log(f"[perm] relaunch failed: {type(e).__name__}: {e}")
        return False
    log("[perm] relaunching to pick up new permissions")
    exit(0)
    return True
```

In `notifier.py`, in `Notifier.__init__` after `self.handlers: … = {}` add:

```python
        # granted | missing | unknown — для страницы «Разрешения»;
        # обновляет refresh_auth() (ответ macOS приходит асинхронно)
        self.auth_status = "unknown"
```

and add this method right after `use_center`:

```python
    def refresh_auth(self) -> None:
        """Запросить статус разрешения на уведомления; ответ запишется в
        auth_status. Без центра (не внутри бандла) остаётся unknown."""
        if self._center is None:
            return

        def done(settings):
            try:
                raw = int(settings.authorizationStatus())
            except Exception:
                return
            # UNAuthorizationStatus: 0 не спрашивали, 1 запрещено,
            # 2 разрешено, 3 provisional, 4 ephemeral
            self.auth_status = "granted" if raw in (2, 3, 4) else "missing"

        try:
            self._center.getNotificationSettingsWithCompletionHandler_(done)
        except Exception as e:
            self._log(f"[notify] settings query failed: {e}")
```

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m unittest tests.test_permissions tests.test_notifier -v`
Expected: all OK. Then the full suite: `.venv/bin/python -m unittest discover -s tests` → `OK`.

- [ ] **Step 5: Commit**

```bash
git add permissions.py notifier.py tests/test_permissions.py tests/test_notifier.py
git commit -m "feat: permission checks and requests, relaunch, notification status"
```

---

### Task 3: menu status «Нужны разрешения…»

**Files:**
- Modify: `menubar_icon.py` (`Snapshot`, `kind`, `_DOTS`)
- Modify: `i18n.py` (`status.permissions` in ru and en, next to `status.paused`)
- Test: `tests/test_menubar_icon.py`

- [ ] **Step 1: Write the failing tests**

Append a class to `tests/test_menubar_icon.py` (the file already has `import i18n` and `import menubar_icon as mi`):

```python
class TestPermissionsStatus(unittest.TestCase):
    def setUp(self):
        i18n.set_language("ru")

    def tearDown(self):
        i18n.set_language("en")

    def test_idle_with_missing_permission(self):
        s = mi.Snapshot(perm_missing=True)
        self.assertEqual(mi.kind(s), "permissions")
        st = mi.status(s)
        self.assertEqual((st.dot, st.text), ("error", "Нужны разрешения…"))

    def test_activity_and_pause_win(self):
        self.assertEqual(mi.kind(mi.Snapshot(perm_missing=True, state="recording")), "recording")
        self.assertEqual(mi.kind(mi.Snapshot(perm_missing=True, call_state="recording")), "call_recording")
        self.assertEqual(mi.kind(mi.Snapshot(perm_missing=True, model_loading=True)), "loading_model")
        self.assertEqual(mi.kind(mi.Snapshot(perm_missing=True, enabled=False)), "paused")

    def test_english(self):
        i18n.set_language("en")
        self.assertEqual(mi.status(mi.Snapshot(perm_missing=True)).text, "Permissions needed…")
```

If the file imports the module under another name, use that name. If `i18n.set_language` is not how other tests switch language, copy the pattern the file (or `tests/test_i18n.py`) uses.

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m unittest tests.test_menubar_icon -v`
Expected: `TypeError: ... unexpected keyword argument 'perm_missing'`.

- [ ] **Step 3: Implement**

`menubar_icon.py`:
- in `class Snapshot`, after the last field, add
  `    perm_missing: bool = False  # не хватает обязательного разрешения`
- in `kind()`, replace the tail

```python
    if not s.enabled:
        return "paused"
    return "ready"
```

with

```python
    if not s.enabled:
        return "paused"
    if s.perm_missing:
        return "permissions"
    return "ready"
```

- in `_DOTS` add `"permissions": "error",`.

`i18n.py`: after `"status.paused": "На паузе",` add `"status.permissions": "Нужны разрешения…",`; after `"status.paused": "Paused",` add `"status.permissions": "Permissions needed…",`.

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m unittest tests.test_menubar_icon tests.test_i18n -v`, then the full suite → `OK`.

- [ ] **Step 5: Commit**

```bash
git add menubar_icon.py i18n.py tests/test_menubar_icon.py
git commit -m "feat: menu status line says when permissions are missing"
```

---

### Task 4: `data.permissions` in the settings model, strings, protocol

**Files:**
- Modify: `settings_model.py` (`import permissions`, `View`, new `_permissions`, `build`)
- Modify: `i18n.py` (`settings.nav.permissions`, `settings.perm.*`, ru + en)
- Modify: `native/settings/PROTOCOL.md`, `native/settings/demo-state.json`
- Test: `tests/test_settings_model.py`

- [ ] **Step 1: Write the failing tests**

Add a class to `tests/test_settings_model.py` (the file has `view(**kw)`, `build(v=None, **kw)` and `class Base(unittest.TestCase)`; read them first):

```python
import permissions as P


def perms(**kw):
    s = {p: P.GRANTED for p in P.ORDER}
    s["system_audio"] = P.UNKNOWN
    s.update(kw)
    return s


class TestPermissions(Base):
    def block(self, **kw):
        return build(view(**kw))["data"]["permissions"]

    def test_rows_in_order_with_groups(self):
        rows = self.block(permissions=perms())["rows"]
        self.assertEqual([r["id"] for r in rows], list(P.ORDER))
        self.assertEqual([r["required"] for r in rows], [True, True, True, False, False])

    def test_buttons_follow_status(self):
        rows = {r["id"]: r for r in self.block(permissions=perms(accessibility=P.MISSING))["rows"]}
        self.assertIsNone(rows["microphone"]["button"])
        self.assertEqual(rows["accessibility"]["button"], "allow")
        self.assertEqual(rows["system_audio"]["button"], "open")

    def test_only_the_first_missing_required_row_is_primary(self):
        b = self.block(permissions=perms(input_monitoring=P.MISSING, accessibility=P.MISSING,
                                         notifications=P.MISSING))
        self.assertEqual([r["id"] for r in b["rows"] if r["primary"]], ["input_monitoring"])
        self.assertTrue(b["attention"])
        self.assertFalse(b["ready"])

    def test_ready_when_all_required_granted(self):
        b = self.block(permissions=perms(notifications=P.MISSING))
        self.assertTrue(b["ready"])
        self.assertFalse(b["attention"])
        self.assertEqual([r for r in b["rows"] if r["primary"]], [])

    def test_unknown_required_is_neither_ready_nor_attention(self):
        b = self.block(permissions=perms(microphone=P.UNKNOWN))
        self.assertFalse(b["ready"])
        self.assertFalse(b["attention"])

    def test_empty_statuses_are_unknown(self):
        b = self.block()
        self.assertEqual({r["status"] for r in b["rows"]}, {P.UNKNOWN})
        self.assertEqual({r["button"] for r in b["rows"]}, {"open"})

    def test_restart_flag(self):
        self.assertTrue(self.block(permissions=perms(), permissions_restart=True)["restart"])
        self.assertFalse(self.block(permissions=perms())["restart"])

    def test_strings_for_the_page(self):
        s = build(view())["strings"]
        for pid in P.ORDER:
            self.assertIn(f"perm.{pid}", s)
            self.assertIn(f"perm.{pid}.hint", s)
        for k in ("nav.permissions", "perm.title", "perm.lede", "perm.ready", "perm.allow",
                  "perm.open", "perm.restart", "perm.restart.text", "perm.group.required",
                  "perm.group.optional", "perm.status.granted", "perm.status.missing",
                  "perm.status.unknown"):
            self.assertIn(k, s)
```

If `view(**kw)` does not forward arbitrary `View` fields, extend the call the way other tests in the file set fields.

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m unittest tests.test_settings_model -v`
Expected: `KeyError: 'permissions'` / `TypeError` for the unknown `View` fields.

- [ ] **Step 3: Implement**

`settings_model.py`:
- add `import permissions` next to the other module imports;
- in `class View`, after `logs_available: bool = True`, add

```python
    permissions: dict = field(default_factory=dict)  # id → granted|missing|unknown
    permissions_restart: bool = False  # хоткей-разрешение выдано после запуска
```

- add the builder (next to `_about`):

```python
def _permissions(v: View) -> dict:
    st = v.permissions or {}
    first = permissions.next_missing(st)
    rows = []
    for pid in permissions.ORDER:
        status = st.get(pid, permissions.UNKNOWN)
        if status == permissions.GRANTED:
            button = None
        elif status == permissions.MISSING:
            button = "allow"
        else:  # unknown: проверить нельзя — можно хотя бы открыть настройки
            button = "open"
        rows.append({
            "id": pid,
            "status": status,
            "required": pid in permissions.REQUIRED,
            "primary": pid == first,
            "button": button,
        })
    return {
        "ready": all(st.get(p) == permissions.GRANTED for p in permissions.REQUIRED),
        "attention": bool(permissions.missing_required(st)),
        "restart": bool(v.permissions_restart),
        "rows": rows,
    }
```

- in `build()`, inside `"data"`, after `"terms": …,` add `"permissions": _permissions(v),`.

`i18n.py` — in the ru `STRINGS` block, next to the other `settings.nav.*` keys add `"settings.nav.permissions": "Разрешения",`; then add this group (ru) near the `settings.about.*` keys:

```python
        "settings.perm.title": "Разрешения",
        "settings.perm.lede": "macOS спрашивает о каждом разрешении отдельно. Нажмите «Разрешить» и включите Voice Type в открывшемся окне — статус здесь обновится сам.",
        "settings.perm.ready": "Всё готово — можно диктовать",
        "settings.perm.group.required": "Обязательные",
        "settings.perm.group.optional": "Необязательные",
        "settings.perm.allow": "Разрешить",
        "settings.perm.open": "Открыть настройки",
        "settings.perm.restart": "Перезапустить Voice Type",
        "settings.perm.restart.text": "Разрешение включено. Перезапустите Voice Type, чтобы клавиша заработала.",
        "settings.perm.status.granted": "разрешено",
        "settings.perm.status.missing": "не разрешено",
        "settings.perm.status.unknown": "не проверить",
        "settings.perm.microphone": "Микрофон",
        "settings.perm.microphone.hint": "диктовка и звонки",
        "settings.perm.input_monitoring": "Мониторинг ввода",
        "settings.perm.input_monitoring.hint": "клавиша диктовки и звонка",
        "settings.perm.accessibility": "Универсальный доступ",
        "settings.perm.accessibility.hint": "вставка текста, кнопки мыши",
        "settings.perm.notifications": "Уведомления",
        "settings.perm.notifications.hint": "звонки, загрузка модели, ошибки",
        "settings.perm.system_audio": "Системный звук",
        "settings.perm.system_audio.hint": "голос собеседника в звонках; macOS спросит при первой записи звонка",
```

and in the en block `"settings.nav.permissions": "Permissions",` plus:

```python
        "settings.perm.title": "Permissions",
        "settings.perm.lede": "macOS asks about each permission separately. Click Allow and switch Voice Type on in the window that opens — the status here updates by itself.",
        "settings.perm.ready": "All set — you can dictate",
        "settings.perm.group.required": "Required",
        "settings.perm.group.optional": "Optional",
        "settings.perm.allow": "Allow",
        "settings.perm.open": "Open Settings",
        "settings.perm.restart": "Restart Voice Type",
        "settings.perm.restart.text": "Permission granted. Restart Voice Type so the key starts working.",
        "settings.perm.status.granted": "allowed",
        "settings.perm.status.missing": "not allowed",
        "settings.perm.status.unknown": "can't check",
        "settings.perm.microphone": "Microphone",
        "settings.perm.microphone.hint": "dictation and calls",
        "settings.perm.input_monitoring": "Input Monitoring",
        "settings.perm.input_monitoring.hint": "the dictation and call key",
        "settings.perm.accessibility": "Accessibility",
        "settings.perm.accessibility.hint": "pasting text, mouse buttons",
        "settings.perm.notifications": "Notifications",
        "settings.perm.notifications.hint": "calls, model download, errors",
        "settings.perm.system_audio": "System audio",
        "settings.perm.system_audio.hint": "the other side of a call; macOS asks on the first call recording",
```

`native/settings/PROTOCOL.md`:
- in the `focus` row, add `"permissions"` to the section list;
- in the `action` names table add two rows:
  `| \`perm_request\` | \`id\`: \`microphone\` \| \`input_monitoring\` \| \`accessibility\` \| \`notifications\` \| \`system_audio\` | — |` and `| \`perm_restart\` | — | — |`;
- in the `data` block, after `terms`, add:

```
permissions
  ready            bool             all required permissions granted
  attention        bool             a required one is missing (dot on the sidebar item)
  restart          bool             a hotkey permission was granted after launch → show Restart
  rows             [{id, status: "granted"|"missing"|"unknown", required, primary, button: "allow"|"open"|null}]
                   order: microphone, input_monitoring, accessibility, notifications, system_audio
```

`native/settings/demo-state.json`:
- in `"data"`, after `"terms"`, add

```json
    "permissions": {
      "ready": false,
      "attention": true,
      "restart": false,
      "rows": [
        {"id": "microphone", "status": "granted", "required": true, "primary": false, "button": null},
        {"id": "input_monitoring", "status": "missing", "required": true, "primary": true, "button": "allow"},
        {"id": "accessibility", "status": "missing", "required": true, "primary": false, "button": "allow"},
        {"id": "notifications", "status": "granted", "required": false, "primary": false, "button": null},
        {"id": "system_audio", "status": "unknown", "required": false, "primary": false, "button": "open"}
      ]
    },
```

- in `"strings"`, add every new `settings.*` key above **without** the `settings.` prefix, with the ru text (e.g. `"nav.permissions": "Разрешения"`, `"perm.title": "Разрешения"`, …).

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m unittest tests.test_settings_model tests.test_settings_contract tests.test_i18n -v`, then the full suite → `OK`. The contract test compares the Python snapshot with `demo-state.json`; it must pass with the new block.

- [ ] **Step 5: Commit**

```bash
git add settings_model.py i18n.py native/settings/PROTOCOL.md native/settings/demo-state.json tests/test_settings_model.py
git commit -m "feat: permissions block in the settings state, strings, protocol"
```

---

### Task 5: the «Разрешения» page in the SwiftUI helper

**Files:**
- Modify: `native/settings/Store.swift` (`enum Section`)
- Modify: `native/settings/Protocol.swift` (data types, `AppData`)
- Modify: `native/settings/RootView.swift` (sidebar item with a dot, `MainPane` switch, `NavKey`)
- Modify: `native/settings/Render.swift` (render variant)
- Create: `native/settings/PermissionsSection.swift`

No unit tests for SwiftUI here; the check is a build, the protocol self-test in the suite, and a rendered PNG.

- [ ] **Step 1: Section and data types**

`Store.swift`: change the enum to

```swift
enum Section: String, CaseIterable, Identifiable {
    case general, recognition, calls, terms, permissions, about
    var id: String { rawValue }
}
```

`Protocol.swift`: before `struct AppData`, add

```swift
struct PermissionRow: Decodable, Equatable, Identifiable {
    let id: String            // microphone | input_monitoring | accessibility | notifications | system_audio
    let status: String        // granted | missing | unknown
    let required: Bool
    let primary: Bool
    let button: String?       // allow | open | nil (granted)
}

struct PermissionsData: Decodable, Equatable {
    let ready: Bool
    let attention: Bool
    let restart: Bool
    let rows: [PermissionRow]
}
```

and in `struct AppData` add, after `let terms: TermsData`:

```swift
    let permissions: PermissionsData?   // optional: an older Python sends none
```

- [ ] **Step 2: Sidebar item and section switch**

`RootView.swift`:
- in `Sidebar.body`, after `nav(.terms, "nav.terms", badge: termsBadge)`, add
  `nav(.permissions, "nav.permissions", alert: store.snap?.data.permissions?.attention == true)`;
- change the helper to

```swift
    private func nav(_ sec: Section, _ key: String, badge: String? = nil, alert: Bool = false) -> some View {
        NavKey(label: store.s(key), badge: badge, selected: store.section == sec, alert: alert) {
            store.select(sec)
        }
    }
```

- in `NavKey`, add `var alert = false` right after `let selected: Bool`, and change the LED fill to
  `.fill(selected ? T.accent : (alert ? T.warn : T.idleLED))`;
- in `MainPane.content`, add `case .permissions: PermissionsSection()` before `case .about`.

- [ ] **Step 3: The page**

Create `native/settings/PermissionsSection.swift`:

```swift
// «Разрешения»: every macOS permission with a live status and one button.
// Python decides everything (status, which button, which one is primary);
// a click sends `perm_request {id}` or `perm_restart`.

import SwiftUI

struct PermissionsSection: View {
    @EnvironmentObject private var store: Store

    var body: some View {
        if let p = store.snap?.data.permissions {
            SectionHeader(title: store.s("perm.title"), lede: store.s("perm.lede"))
                .padding(.bottom, 26)

            if p.restart {
                Box { RestartRow() }.padding(.bottom, 8)
            } else if p.ready {
                Box { ReadyRow() }.padding(.bottom, 8)
            }

            group("perm.group.required", p.rows.filter { $0.required })
            group("perm.group.optional", p.rows.filter { !$0.required })
        }
    }

    @ViewBuilder
    private func group(_ title: String, _ rows: [PermissionRow]) -> some View {
        GroupHeader(store.s(title))
        Box {
            ForEach(Array(rows.enumerated()), id: \.element.id) { i, row in
                if i > 0 { RowSep() }
                PermissionRowView(row: row)
            }
        }
    }
}

private struct PermissionRowView: View {
    @EnvironmentObject private var store: Store
    let row: PermissionRow

    var body: some View {
        HStack(alignment: .center, spacing: 0) {
            mark
                .font(.system(size: 12, weight: .semibold))
                .frame(width: 16)
                .padding(.leading, 14)
                .accessibilityLabel(store.s("perm.status.\(row.status)"))
            SettingRow(label: store.s("perm.\(row.id)"), caption: store.s("perm.\(row.id).hint")) {
                if let b = row.button {
                    ConsoleButton(title: store.s(b == "allow" ? "perm.allow" : "perm.open"),
                                  icon: b == "open" ? "arrow.up.right" : nil,
                                  kind: row.primary ? .primary : .normal) {
                        store.action("perm_request", ["id": row.id])
                    }
                }
            }
        }
    }

    @ViewBuilder private var mark: some View {
        switch row.status {
        case "granted": Image(systemName: "checkmark").foregroundColor(T.ok)
        case "missing": Image(systemName: "xmark").foregroundColor(T.danger)
        default: Image(systemName: "minus").foregroundColor(T.ink3)
        }
    }
}

private struct RestartRow: View {
    @EnvironmentObject private var store: Store

    var body: some View {
        HStack(alignment: .center, spacing: 20) {
            Text(store.s("perm.restart.text"))
                .foregroundColor(T.ink)
                .type(.ui, 13.5)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            ConsoleButton(title: store.s("perm.restart"), icon: "arrow.clockwise", kind: .primary) {
                store.action("perm_restart")
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(T.accentBg)
    }
}

private struct ReadyRow: View {
    @EnvironmentObject private var store: Store

    var body: some View {
        HStack(alignment: .center, spacing: 10) {
            Image(systemName: "checkmark.circle.fill").foregroundColor(T.ok)
            Text(store.s("perm.ready")).foregroundColor(T.ink).type(.ui, 13.5)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }
}
```

`SectionHeader` is declared with `title`, optional `count`, `countIsVersion` and `lede`; if its memberwise init needs `count:` explicitly, pass `count: nil`. Match `GroupHeader(_:)`, `Box`, `RowSep`, `SettingRow`, `ConsoleButton` and `.type(...)` to their declarations in `Components.swift` / `Theme.swift` if the compiler disagrees.

`Render.swift`: in the variants list, after `Variant(name: "about", section: .about),` add `Variant(name: "permissions", section: .permissions),`.

- [ ] **Step 4: Build and render**

Run: `./scripts/build_settings.sh`
Expected: no errors, `native/JustVoiceTypeSettings` rebuilt.

Run: `mkdir -p /private/tmp/claude-502/s/307005590464/scratchpad/render && native/JustVoiceTypeSettings --render-dir /private/tmp/claude-502/s/307005590464/scratchpad/render --state native/settings/demo-state.json`
Expected: `permissions.png` among the outputs. Open it (Read tool) and check: two groups, ✓/✕/– marks, «Разрешить» on input monitoring is the primary (light) button, accessibility's is plain, system audio has «Открыть настройки», the sidebar «Разрешения» item has the warm dot.

Run the full Python suite (it runs the helper's protocol self-test): `.venv/bin/python -m unittest discover -s tests` → `OK`.

- [ ] **Step 5: Commit**

```bash
git add native/settings/Store.swift native/settings/Protocol.swift native/settings/RootView.swift native/settings/Render.swift native/settings/PermissionsSection.swift
git commit -m "feat: Permissions page in the settings window"
```

Do not commit `native/JustVoiceTypeSettings` or the rendered PNGs (check `git status`; the binary is ignored or untracked — leave it out).

---

### Task 6: wire it into the app

**Files:**
- Modify: `voice_type.py` (`import permissions`; startup block around `ensure_accessibility(prompt=True)`; `_bootstrap_mic`; `settings_view`; `run_settings_action`; `VoiceTypeApp._make_status_item`, `_snapshot`, `_on_tick`, `_slow_tick`)

The wiring lives inside `run_app` closures and has no unit tests; the checks are `py_compile`, the full suite and the manual check in Task 7.

- [ ] **Step 1: State and startup**

Add `import permissions` to the module imports (alphabetical, next to `import notifier`).

In `run_app`, replace the block

```python
    # Запрашиваем доступ к Accessibility сразу — иначе хоткей молча не работает.
    if not ensure_accessibility(prompt=True):
        print(
            "[!] No Accessibility permission. Enable Voice Type in "
            "System Settings → Privacy & Security → Accessibility "
            "and relaunch the app.",
            file=sys.stderr,
        )
```

with

```python
    # Разрешения: статусы при запуске (для «нужен перезапуск») и текущие.
    # Системные диалоги больше не всплывают сами — их вызывают кнопки на
    # странице «Разрешения», которая откроется на первом тике, если чего-то
    # не хватает. Без хелпера окна настроек — как раньше: диалоги сразу.
    perm_start = permissions.check_all()
    perm_ctx = {"start": perm_start, "now": dict(perm_start), "checked_at": time.time(),
                "launch_done": False}
    _missing = permissions.missing_required(perm_start)
    if _missing:
        log(f"[!] missing permissions: {', '.join(_missing)}", err=True)
    perm_prompts_at_start = settings_bridge.helper_path() is None
    if perm_prompts_at_start:
        ensure_accessibility(prompt=True)
```

(`log(..., err=True)` is the existing logger used elsewhere in `run_app`; if its signature differs, match it. `time` and `settings_bridge` are already imported at module level — check, and import if not.)

In `_bootstrap_mic`, change

```python
            if int(st) != 3:
```

to

```python
            if int(st) != 3 and perm_prompts_at_start:
```

so the microphone dialog comes from the page's button, except in the no-helper fallback.

- [ ] **Step 2: Refresh, launch, restart flag**

Add a helper in `run_app`, right before `def settings_view(snap):`:

```python
    def refresh_permissions(now, force=False):
        """Перечитать статусы: каждый медленный тик, пока открыто окно
        настроек, иначе раз в CLOSED_REFRESH_SEC (нужны только строке меню)."""
        every = 0.0 if settings_bridge_obj.is_open() else permissions.CLOSED_REFRESH_SEC
        if not force and now - perm_ctx["checked_at"] < every:
            return
        perm_ctx["checked_at"] = now
        _notifier.refresh_auth()  # ответ придёт асинхронно, к следующему разу
        perm_ctx["now"] = permissions.check_all(_notifier.auth_status)
```

In `settings_view`, add to the `settings_model.View(...)` call:

```python
            permissions=dict(perm_ctx["now"]),
            permissions_restart=permissions.needs_restart(perm_ctx["start"], perm_ctx["now"]),
```

In `VoiceTypeApp._snapshot`, add to the `menubar_icon.Snapshot(...)` call:

```python
                perm_missing=bool(permissions.missing_required(perm_ctx["now"])),
```

In `VoiceTypeApp._slow_tick`, right before the line `snap = self._snapshot(now)` that precedes `settings_bridge_obj.poll()`, insert:

```python
            # разрешения: свежие статусы; на первом тике — открыть страницу,
            # если не хватает обязательного (один раз за запуск)
            refresh_permissions(now)
            if not perm_ctx["launch_done"]:
                perm_ctx["launch_done"] = True
                if permissions.should_open_at_launch(perm_ctx["now"]) and settings_bridge_obj.available():
                    open_settings("permissions")
```

- [ ] **Step 3: Actions from the page**

In `run_settings_action`, add two branches before the final `else` that logs unknown actions:

```python
        elif name == "perm_request":
            pid = a.get("id")
            app_path = login_item.app_bundle_path()
            bid = login_item.bundle_id(app_path) if app_path else None
            permissions.request(pid, bundle_id=bid, log=log)
            log(f"[perm] request: {pid}")
            refresh_permissions(time.time(), force=True)
        elif name == "perm_restart":
            if not permissions.relaunch_now(log=log):
                notify("Voice Type", i18n.t("notify.relaunch_failed"))
```

Add `"notify.relaunch_failed"` to both languages in `i18n.py`, next to the other `notify.*` keys: ru «Не удалось перезапустить Voice Type — закройте его из меню и откройте снова.», en "Couldn't restart Voice Type — quit it from the menu and open it again.".

- [ ] **Step 4: Clickable status line**

In `VoiceTypeApp`, add a method next to `_make_status_item`:

```python
        def _status_callback(self, snap):
            """Строка статуса кликабельна, только когда зовёт на страницу
            «Разрешения»; в остальных состояниях она — просто надпись."""
            if menubar_icon.kind(snap) == "permissions":
                return lambda _: open_settings("permissions")
            return None
```

In `_make_status_item`, replace

```python
            st = menubar_icon.status(self._snapshot(time.time()))
            item = rumps.MenuItem(st.text)
            item.set_callback(None)
```

with

```python
            snap = self._snapshot(time.time())
            st = menubar_icon.status(snap)
            item = rumps.MenuItem(st.text)
            item.set_callback(self._status_callback(snap))
```

and update its docstring to «Строка статуса сверху меню; кликабельна, когда не хватает разрешений.».

In `_on_tick`, inside `if self._status_item is not None and st != self._status_shown:`, after `set_status_line(...)` add:

```python
                self._status_item.set_callback(self._status_callback(snap))
```

- [ ] **Step 5: Check and commit**

Run: `.venv/bin/python -m py_compile voice_type.py && .venv/bin/python -m unittest discover -s tests`
Expected: no output from py_compile; suite `OK`.

Check `grep -n "No Accessibility permission" voice_type.py` returns nothing.

```bash
git add voice_type.py i18n.py
git commit -m "feat: open the Permissions page at launch, refresh statuses, restart"
```

---

### Task 7: README and the manual check

**Files:**
- Modify: `README.md`

- [ ] **Step 1: README**

In the feature list, after the «Push-to-talk» bullet, add:

```markdown
- 🔐 **Permissions page** — **Settings → Permissions** lists Microphone, Input Monitoring, Accessibility, Notifications and System audio with a live ✓/✕ and one button each: it shows the system dialog or opens the exact System Settings page. It opens by itself at launch while something required is missing — handy after every update, when macOS asks again — and offers **Restart Voice Type** once the hotkey permissions are on.
```

In the install steps (the line starting `3. Grant **Microphone**, **Accessibility** and **Input Monitoring**`), replace the beginning up to «then quit it from the menubar and start it again.» with:
`3. On first launch Voice Type opens **Settings → Permissions**: click **Allow** on each row and switch *Just Voice Type* on in the page that opens, then click **Restart Voice Type**.`
Keep the rest of that line (notifications) as it is.

In the troubleshooting table, change the row `| Icon shows but the hotkey is dead | … |` to:
`| Icon shows but the hotkey is dead | Open **Settings → Permissions**: Input Monitoring and Accessibility must be ✓, then **Restart Voice Type**. Running from source: grant them to Terminal (or the launcher) and restart it. |`

- [ ] **Step 2: Commit**

```bash
git add README.md
git commit -m "docs: README — the Permissions page"
```

- [ ] **Step 3: Manual check (with the user)**

Build the app from the branch: `python3 scripts/build_dmg.py --no-dmg` (builds `dist/Just Voice Type.app` from HEAD). Quit any running Voice Type. Then:

1. `tccutil reset All com.justvoicetype.app`, then `open "dist/Just Voice Type.app"`: Settings opens on «Разрешения»; required rows ✕; the microphone row has the primary button; the sidebar item has the warm dot; the menu's first line reads «Нужны разрешения…».
2. Microphone «Разрешить» → the system dialog; allow → ✓ within a second; the primary button moves to Input Monitoring.
3. Input Monitoring and Accessibility «Разрешить» → the right System Settings page opens with Voice Type in the list; switching on flips the row to ✓; «Перезапустить Voice Type» appears.
4. «Перезапустить Voice Type» → the app quits and starts again; the page does not open; the hotkey dictates.
5. Notifications row: the button opens Notifications → Voice Type. System audio row: the button opens Screen & System Audio Recording.
6. Close Settings while something is missing: the menu line «Нужны разрешения…» opens the page.

Note: TCC keys an ad-hoc signed app by its exact build, so these grants belong to the test build. The installed `/Applications` copy needs its permissions again (on its own page) after the next release is installed.
