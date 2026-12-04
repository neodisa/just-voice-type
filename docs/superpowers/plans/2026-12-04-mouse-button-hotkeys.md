# Mouse Button Hotkeys Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The mouse Back (button 4) and Forward (button 5) side buttons can be the dictation key or the call key, with the same gestures as a keyboard key, and their own action is swallowed while Voice Type is enabled.

**Architecture:** A new module `mouse_hotkey.py` holds a hashable `MouseButton` token and a `MouseHotkeys` class that runs a `pynput.mouse.Listener` with `darwin_intercept`. The intercept reads the real button number from the raw CGEvent (pynput reports every extra button as `middle`), swallows the assigned button and hands press/release to a dispatcher thread, which calls the same `on_press` / `on_release` as the keyboard listener. The tap exists only while a mouse button is assigned.

**Tech Stack:** Python 3.13, `unittest`, pynput 1.8.2, PyObjC Quartz.

**Spec:** `docs/superpowers/specs/2026-12-04-mouse-button-hotkeys-design.md`

**Run tests:** from the repo root, `.venv/bin/python -m unittest discover -s tests` (baseline on 04.12.2026: 529 tests, OK). One module: `.venv/bin/python -m unittest tests.test_mouse_hotkey -v`.

---

## File Structure

| File | Change |
|---|---|
| `mouse_hotkey.py` (new) | `MouseButton`, `NAMES`, `parse`, `is_mouse`, event-type constants, `decide`, `button_is_down`, `MouseHotkeys`, the pynput listener subclass |
| `voice_type.py` | `parse_hotkey` accepts mouse names; `_hotkey_is_down` for the watchdog; one `MouseHotkeys` in `run_app`, synced on start and on key changes; `--hotkey` help |
| `settings_model.py` | `mouse4` / `mouse5` in `HOTKEYS` with a separator; `{key}` fill names a mouse key in the right grammatical case |
| `i18n.py` | `settings.key.mouse4/5`, `key.mouse4/5` in ru and en |
| `README.md` | dictation keys list, troubleshooting row |
| `tests/test_mouse_hotkey.py` (new), `tests/test_voice_type.py`, `tests/test_settings_model.py`, `tests/test_i18n.py`, `tests/test_config.py` | tests |

---

### Task 1: `MouseButton`, names, `decide`

**Files:**
- Create: `mouse_hotkey.py`
- Test: `tests/test_mouse_hotkey.py`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_mouse_hotkey.py`:

```python
import unittest

import mouse_hotkey as mh


class TestNames(unittest.TestCase):
    def test_parse_mouse_names(self):
        self.assertEqual(mh.parse("mouse4"), mh.MouseButton(3))
        self.assertEqual(mh.parse(" MOUSE5 "), mh.MouseButton(4))

    def test_parse_other_names_is_none(self):
        self.assertIsNone(mh.parse("f13"))
        self.assertIsNone(mh.parse("mouse3"))
        self.assertIsNone(mh.parse(""))

    def test_is_mouse(self):
        self.assertTrue(mh.is_mouse(mh.MouseButton(3)))
        self.assertFalse(mh.is_mouse("mouse4"))
        self.assertFalse(mh.is_mouse(None))

    def test_token_is_hashable_and_compares_by_number(self):
        self.assertEqual({mh.MouseButton(3): "back"}[mh.MouseButton(3)], "back")
        self.assertNotEqual(mh.MouseButton(3), mh.MouseButton(4))
        self.assertNotEqual(mh.MouseButton(3), 3)


class TestDecide(unittest.TestCase):
    def test_down_and_up_of_assigned_button(self):
        self.assertEqual(mh.decide(mh.OTHER_DOWN, 3, {3}, True), ("press", 3))
        self.assertEqual(mh.decide(mh.OTHER_UP, 3, {3}, True), ("release", 3))

    def test_unassigned_button_passes(self):
        self.assertIsNone(mh.decide(mh.OTHER_DOWN, 4, {3}, True))

    def test_paused_passes(self):
        self.assertIsNone(mh.decide(mh.OTHER_DOWN, 3, {3}, False))

    def test_drag_passes(self):
        self.assertIsNone(mh.decide(mh.OTHER_DRAGGED, 3, {3}, True))

    def test_constants_match_quartz(self):
        try:
            import Quartz
        except ImportError:
            self.skipTest("pyobjc Quartz not installed")
        self.assertEqual(mh.OTHER_DOWN, Quartz.kCGEventOtherMouseDown)
        self.assertEqual(mh.OTHER_UP, Quartz.kCGEventOtherMouseUp)
        self.assertEqual(mh.OTHER_DRAGGED, Quartz.kCGEventOtherMouseDragged)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_mouse_hotkey -v`
Expected: ERROR, `ModuleNotFoundError: No module named 'mouse_hotkey'`.

- [ ] **Step 3: Implement**

Create `mouse_hotkey.py`:

```python
"""Боковые кнопки мыши как клавиша диктовки или звонка.

pynput на macOS отдаёт все дополнительные кнопки (среднюю, 4-ю, 5-ю…) как
одну `Button.middle`, поэтому настоящий номер кнопки берём из сырого CGEvent
(`kCGMouseEventButtonNumber`) в перехватчике `darwin_intercept`. Назначенная
кнопка поглощается (браузер не уходит «Назад» во время диктовки), остальные
события мыши проходят как есть.

Чистые части (токен, имена, `decide`) не трогают Quartz и тестируются
без него.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class MouseButton:
    """Токен хоткея-кнопки мыши — аналог pynput.keyboard.Key."""

    number: int  # номер кнопки CoreGraphics: 3 = «Назад», 4 = «Вперёд»


# имя в config.json → номер кнопки CoreGraphics (человеческая «кнопка 4» = 3)
NAMES = {"mouse4": 3, "mouse5": 4}

# типы CGEvent (значения Quartz; сверяются в тестах)
OTHER_DOWN = 25  # kCGEventOtherMouseDown
OTHER_UP = 26  # kCGEventOtherMouseUp
OTHER_DRAGGED = 27  # kCGEventOtherMouseDragged


def parse(name: str) -> Optional[MouseButton]:
    number = NAMES.get((name or "").strip().lower())
    return MouseButton(number) if number is not None else None


def is_mouse(key) -> bool:
    return isinstance(key, MouseButton)


def decide(event_type: int, number: int, buttons, enabled: bool):
    """Что делать с событием мыши: ("press", n), ("release", n) или None —
    пропустить как есть. Берём только нажатие/отпускание назначенной кнопки
    и только пока Voice Type не на паузе; перетаскивание всегда проходит,
    иначе курсор не двигался бы с зажатой кнопкой."""
    if not enabled or number not in buttons:
        return None
    if event_type == OTHER_DOWN:
        return ("press", number)
    if event_type == OTHER_UP:
        return ("release", number)
    return None
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_mouse_hotkey -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add mouse_hotkey.py tests/test_mouse_hotkey.py
git commit -m "feat: mouse button hotkey token, names and event decision"
```

---

### Task 2: `MouseHotkeys` and `button_is_down`

**Files:**
- Modify: `mouse_hotkey.py`
- Test: `tests/test_mouse_hotkey.py`

- [ ] **Step 1: Write the failing tests**

In `tests/test_mouse_hotkey.py`, replace the import block

```python
import unittest

import mouse_hotkey as mh
```

with

```python
import threading
import unittest

import mouse_hotkey as mh
```

and add before `if __name__ == "__main__":`:

```python
class _FakeListener:
    def __init__(self, intercept):
        self.intercept = intercept
        self.started = False
        self.stopped = False
        self.enabled = True
        self.reenabled = 0

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def ensure_enabled(self):
        if self.enabled:
            return False
        self.enabled = True
        self.reenabled += 1
        return True


class TestMouseHotkeys(unittest.TestCase):
    def make(self, enabled=True, reader=lambda event: event, factory=None):
        self.pressed, self.released, self.logs = [], [], []
        self.got = threading.Event()
        self.listeners = []

        def on_press(key):
            self.pressed.append(key)
            self.got.set()

        def on_release(key):
            self.released.append(key)
            self.got.set()

        def default_factory(intercept):
            lst = _FakeListener(intercept)
            self.listeners.append(lst)
            return lst

        self.flag = {"on": enabled}
        return mh.MouseHotkeys(
            on_press,
            on_release,
            enabled=lambda: self.flag["on"],
            log=self.logs.append,
            listener_factory=factory or default_factory,
            button_reader=reader,
        )

    def test_no_listener_until_a_button_is_assigned(self):
        m = self.make()
        m.set_buttons(set())
        self.assertFalse(m.running)
        self.assertEqual(self.listeners, [])
        m.set_buttons({3})
        self.assertTrue(m.running)
        self.assertTrue(self.listeners[0].started)

    def test_empty_set_stops_the_listener(self):
        m = self.make()
        m.set_buttons({3})
        m.set_buttons(set())
        self.assertFalse(m.running)
        self.assertTrue(self.listeners[0].stopped)

    def test_changing_buttons_keeps_one_listener(self):
        m = self.make()
        m.set_buttons({3})
        m.set_buttons({3, 4})
        self.assertEqual(len(self.listeners), 1)
        self.assertEqual(m.buttons, frozenset({3, 4}))

    def test_assigned_button_is_swallowed_and_dispatched(self):
        m = self.make()
        m.set_buttons({3})
        self.assertIsNone(m._intercept(mh.OTHER_DOWN, 3))
        self.assertTrue(self.got.wait(1.0))
        self.assertEqual(self.pressed, [mh.MouseButton(3)])

    def test_release_is_dispatched(self):
        m = self.make()
        m.set_buttons({4})
        self.assertIsNone(m._intercept(mh.OTHER_UP, 4))
        self.assertTrue(self.got.wait(1.0))
        self.assertEqual(self.released, [mh.MouseButton(4)])

    def test_unassigned_button_passes_through(self):
        m = self.make()
        m.set_buttons({3})
        self.assertEqual(m._intercept(mh.OTHER_DOWN, 4), 4)
        self.assertFalse(self.got.wait(0.2))

    def test_paused_passes_through(self):
        m = self.make(enabled=False)
        m.set_buttons({3})
        self.assertEqual(m._intercept(mh.OTHER_DOWN, 3), 3)

    def test_other_event_types_pass_without_reading(self):
        def reader(event):
            raise AssertionError("must not read the button of a move event")

        m = self.make(reader=reader)
        m.set_buttons({3})
        self.assertEqual(m._intercept(5, "move"), "move")  # kCGEventMouseMoved

    def test_reader_error_passes_the_event(self):
        def reader(event):
            raise RuntimeError("bad event")

        m = self.make(reader=reader)
        m.set_buttons({3})
        self.assertEqual(m._intercept(mh.OTHER_DOWN, "ev"), "ev")

    def test_disabled_tap_is_reenabled_and_logged(self):
        m = self.make()
        m.set_buttons({3})
        self.listeners[0].enabled = False
        m._check_tap()
        self.assertEqual(self.listeners[0].reenabled, 1)
        self.assertTrue(any("re-enabled" in s for s in self.logs))

    def test_listener_start_failure_is_logged(self):
        def factory(intercept):
            raise RuntimeError("no accessibility")

        m = self.make(factory=factory)
        m.set_buttons({3})
        self.assertFalse(m.running)
        self.assertTrue(any("no accessibility" in s for s in self.logs))


class TestButtonIsDown(unittest.TestCase):
    def test_returns_bool_or_none_never_raises(self):
        self.assertIn(mh.button_is_down(3), (True, False, None))
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_mouse_hotkey -v`
Expected: the new tests ERROR with `AttributeError: module 'mouse_hotkey' has no attribute 'MouseHotkeys'` / `'button_is_down'`.

- [ ] **Step 3: Implement**

In `mouse_hotkey.py`, replace

```python
from dataclasses import dataclass
from typing import Optional
```

with

```python
import queue
import threading
from dataclasses import dataclass
from typing import Callable, Optional
```

Add after the event-type constants:

```python
# как часто (в простое) проверять, не выключил ли macOS наш event tap
TAP_CHECK_SEC = 2.0
```

Append to the end of `mouse_hotkey.py`:

```python
def button_is_down(number: int) -> Optional[bool]:
    """Физически ли кнопка мыши нажата прямо сейчас (опрос HID через Quartz).
    Независимый от event tap источник правды для watchdog. None = не знаем."""
    try:
        from Quartz import CGEventSourceButtonState, kCGEventSourceStateHIDSystemState

        return bool(CGEventSourceButtonState(kCGEventSourceStateHIDSystemState, number))
    except Exception:
        return None


def _event_button_number(event) -> int:
    import Quartz

    return int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGMouseEventButtonNumber))


def _default_listener(intercept):
    import Quartz
    from pynput import mouse

    class _Listener(mouse.Listener):
        """pynput Listener под наш перехват.

        - Слушает только нажатие/отпускание «других» кнопок. Штатная маска
          pynput включает каждое движение мыши и прокрутку; в активном tap
          это гоняло бы курсор через Python и могло его тормозить.
        - Не разбирает события сам: кнопки решает `darwin_intercept`, а
          штатный разбор pynput читает координаты даже у служебного события
          «tap выключен», где это может упасть и остановить слушатель.
        - Помнит свой event tap: macOS выключает tap, если обработчик однажды
          затормозил, — тогда включаем его снова."""

        _EVENTS = Quartz.CGEventMaskBit(Quartz.kCGEventOtherMouseDown) | Quartz.CGEventMaskBit(
            Quartz.kCGEventOtherMouseUp
        )
        tap = None

        def _handle_message(self, proxy, event_type, event, refcon, injected):
            return None

        def _create_event_tap(self):
            self.tap = super()._create_event_tap()
            return self.tap

        def ensure_enabled(self) -> bool:
            """True, если tap был выключен и его пришлось включить."""
            if self.tap is None or Quartz.CGEventTapIsEnabled(self.tap):
                return False
            Quartz.CGEventTapEnable(self.tap, True)
            return True

    lst = _Listener(darwin_intercept=intercept)
    lst.daemon = True
    return lst


class MouseHotkeys:
    """Перехват назначенных кнопок мыши → on_press / on_release(MouseButton).

    Event tap создаётся только пока назначена хотя бы одна кнопка. Сам
    перехватчик работает внутри системного tap и обязан вернуться сразу:
    он лишь решает судьбу события и кладёт действие в очередь, а колбэки
    зовёт отдельный поток `mouse-hotkey`."""

    def __init__(
        self,
        on_press: Callable,
        on_release: Callable,
        enabled: Callable[[], bool],
        log: Callable[[str], None] = print,
        listener_factory=None,
        button_reader=None,
    ) -> None:
        self._on_press = on_press
        self._on_release = on_release
        self._enabled = enabled
        self._log = log
        self._listener_factory = listener_factory or _default_listener
        self._read_button = button_reader or _event_button_number
        self._buttons = frozenset()
        self._listener = None
        self._lock = threading.Lock()
        self._queue: "queue.Queue" = queue.Queue()
        threading.Thread(target=self._dispatch, name="mouse-hotkey", daemon=True).start()

    @property
    def buttons(self) -> frozenset:
        return self._buttons

    @property
    def running(self) -> bool:
        return self._listener is not None

    def set_buttons(self, numbers) -> None:
        """Назначить кнопки; пустой набор снимает перехват мыши совсем."""
        new = frozenset(numbers)
        with self._lock:
            self._buttons = new
            if new and self._listener is None:
                try:
                    lst = self._listener_factory(self._intercept)
                    lst.start()
                    self._listener = lst
                    self._log(f"[mouse] listening for buttons {sorted(new)}")
                except Exception as e:
                    self._listener = None
                    self._log(f"[!] mouse hotkey listener failed: {e}")
            elif not new and self._listener is not None:
                try:
                    self._listener.stop()
                except Exception:
                    pass
                self._listener = None
                self._log("[mouse] listener stopped")

    def stop(self) -> None:
        self.set_buttons(())

    def _intercept(self, event_type, event):
        """Внутри системного event tap: None — поглотить, event — пропустить.
        Любая ошибка пропускает событие: баг не должен ломать мышь."""
        try:
            if event_type not in (OTHER_DOWN, OTHER_UP):
                return event
            action = decide(
                event_type, self._read_button(event), self._buttons, bool(self._enabled())
            )
            if action is None:
                return event
            self._queue.put(action)
            return None
        except Exception:
            return event

    def _dispatch(self) -> None:
        while True:
            try:
                kind, number = self._queue.get(timeout=TAP_CHECK_SEC)
            except queue.Empty:
                self._check_tap()
                continue
            callback = self._on_press if kind == "press" else self._on_release
            try:
                callback(MouseButton(number))
            except Exception as e:
                self._log(f"[!] mouse hotkey: {e}")

    def _check_tap(self) -> None:
        ensure = getattr(self._listener, "ensure_enabled", None)
        if ensure is None:
            return
        try:
            if ensure():
                self._log("[mouse] event tap was disabled by macOS — re-enabled")
        except Exception:
            pass
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_mouse_hotkey -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add mouse_hotkey.py tests/test_mouse_hotkey.py
git commit -m "feat: MouseHotkeys — intercept assigned mouse buttons, re-enable a disabled tap"
```

---

### Task 3: `parse_hotkey` and the watchdog

**Files:**
- Modify: `voice_type.py` (imports ~line 47; `parse_hotkey` ~line 1192; new `_hotkey_is_down` after `_key_is_down` ~line 1242; `watchdog` dict ~line 1387; watchdog check ~line 2187; calibration ~line 2973)
- Test: `tests/test_voice_type.py`

- [ ] **Step 1: Write the failing tests**

At the top of `tests/test_voice_type.py`, after `import voice_type`, add (skip any line that is already there):

```python
import unittest.mock as um

import mouse_hotkey
```

Append before the end of the file (or before `if __name__ == "__main__":` if present):

```python
class TestMouseHotkeyParsing(unittest.TestCase):
    def test_mouse_names_parse_to_tokens(self):
        self.assertEqual(voice_type.parse_hotkey("mouse4"), mouse_hotkey.MouseButton(3))
        self.assertEqual(voice_type.parse_hotkey("mouse5"), mouse_hotkey.MouseButton(4))

    def test_unknown_name_still_raises(self):
        try:
            with self.assertRaises(ValueError):
                voice_type.parse_hotkey("mouse9")
        except SystemExit:
            self.skipTest("pynput not installed")


class TestHotkeyIsDown(unittest.TestCase):
    def test_mouse_button_polls_button_state(self):
        with um.patch.object(mouse_hotkey, "button_is_down", lambda n: n == 3):
            self.assertTrue(voice_type._hotkey_is_down(mouse_hotkey.MouseButton(3)))
            self.assertFalse(voice_type._hotkey_is_down(mouse_hotkey.MouseButton(4)))

    def test_keyboard_key_polls_key_state(self):
        class FakeKey:
            vk = 61

        with um.patch.object(voice_type, "_key_is_down", lambda vk: vk == 61):
            self.assertTrue(voice_type._hotkey_is_down(FakeKey()))

    def test_key_without_keycode_is_unknown(self):
        self.assertIsNone(voice_type._hotkey_is_down(object()))
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_voice_type -v`
Expected: `TestMouseHotkeyParsing` ERRORs with `ValueError: Unknown hotkey: mouse4`; `TestHotkeyIsDown` ERRORs with `AttributeError: ... '_hotkey_is_down'`.

- [ ] **Step 3: Import the module**

In `voice_type.py`, after `import mic_users`, add:

```python
import mouse_hotkey
```

- [ ] **Step 4: `parse_hotkey`**

Replace

```python
def parse_hotkey(name: str):
    keyboard = _require("pynput.keyboard", "pynput").keyboard  # type: ignore
```

with

```python
def parse_hotkey(name: str):
    mouse = mouse_hotkey.parse(name)
    if mouse is not None:
        return mouse  # mouse4 / mouse5 — токен кнопки мыши
    keyboard = _require("pynput.keyboard", "pynput").keyboard  # type: ignore
```

- [ ] **Step 5: `_hotkey_is_down`**

Directly after the `_key_is_down` function (it ends with `return None` inside `except Exception:`), add:

```python
def _hotkey_is_down(key) -> Optional[bool]:
    """Нажата ли сейчас клавиша или кнопка мыши хоткея (опрос HID).
    None — проверить не удалось, тогда watchdog этой клавише не верит."""
    if mouse_hotkey.is_mouse(key):
        return mouse_hotkey.button_is_down(key.number)
    vk = _hotkey_vk(key)
    return _key_is_down(vk) if vk is not None else None
```

- [ ] **Step 6: Watchdog uses the key, not the keycode**

Replace

```python
        "vk": None, "trusted": False, "misses": 0, "stop_at": None,
```

with

```python
        "key": None, "trusted": False, "misses": 0, "stop_at": None,
```

Replace

```python
                if _key_is_down(watchdog["vk"]) is False:
```

with

```python
                if _hotkey_is_down(watchdog["key"]) is False:
```

Replace

```python
                vk = _hotkey_vk(key) if key is not None else None
                watchdog["vk"] = vk
                watchdog["trusted"] = vk is not None and _key_is_down(vk) is True
```

with

```python
                watchdog["key"] = key
                watchdog["trusted"] = key is not None and _hotkey_is_down(key) is True
```

- [ ] **Step 7: Check no `watchdog["vk"]` is left**

Run: `grep -n 'watchdog\["vk"\]' voice_type.py`
Expected: no output.

- [ ] **Step 8: Run the tests**

Run: `.venv/bin/python -m unittest discover -s tests`
Expected: OK.

- [ ] **Step 9: Commit**

```bash
git add voice_type.py tests/test_voice_type.py
git commit -m "feat: mouse4/mouse5 hotkey names; watchdog polls mouse buttons too"
```

---

### Task 4: Run the mouse listener in the app

`run_app` is one large closure, so this wiring has no unit test of its own; Tasks 1–3 cover the parts and Task 7 is the manual check.

**Files:**
- Modify: `voice_type.py` (`run_app`: `apply_hotkey` ~line 1477, `apply_call_hotkey` ~line 1497, after `on_release` ~line 3027, keyboard listener start ~line 3145; `--hotkey` argument ~line 3211)

- [ ] **Step 1: Create the instance and the sync helper**

In `run_app`, directly above the line

```python
    # ── определение звонков: кто держит микрофон (mic_users + call_detect) ──
```

insert:

```python
    # кнопки мыши как хоткей: свой перехват событий мыши, только пока кнопка
    # назначена; нажатия идут в те же on_press / on_release, что и клавиатура
    mouse_keys = mouse_hotkey.MouseHotkeys(
        on_press, on_release, enabled=lambda: enabled["value"], log=log
    )

    def sync_mouse_buttons():
        mouse_keys.set_buttons({
            k.number
            for k in (hotkey_obj_holder["key"], call_hotkey_obj_holder["key"])
            if mouse_hotkey.is_mouse(k)
        })

```

- [ ] **Step 2: Start it with the keyboard listener**

Replace

```python
    listener = keyboard.Listener(on_press=on_press, on_release=on_release)
    listener.daemon = True
    listener.start()
```

with

```python
    listener = keyboard.Listener(on_press=on_press, on_release=on_release)
    listener.daemon = True
    listener.start()
    sync_mouse_buttons()
```

- [ ] **Step 3: Re-sync on key changes**

In `apply_hotkey`, replace

```python
        hotkey_obj_holder["key"] = new_key
        persist()
        log(f"[i] Hotkey set: {name}")
```

with

```python
        hotkey_obj_holder["key"] = new_key
        sync_mouse_buttons()
        persist()
        log(f"[i] Hotkey set: {name}")
```

In `apply_call_hotkey`, replace

```python
        call_hotkey_obj_holder["key"] = new_key
        persist()
        log(f"[i] Call hotkey set: {name}")
```

with

```python
        call_hotkey_obj_holder["key"] = new_key
        sync_mouse_buttons()
        persist()
        log(f"[i] Call hotkey set: {name}")
```

(`apply_hotkey` is defined earlier in `run_app` than `sync_mouse_buttons`, but it only runs from the settings window, after startup has reached Step 1, so the closure name is bound by then.)

- [ ] **Step 4: `--hotkey` help**

Replace

```python
    ap.add_argument("--hotkey", default="right_option")
```

with

```python
    ap.add_argument(
        "--hotkey",
        default="right_option",
        help="right_option, left_option, fn, right_shift, f13..f19, "
        "mouse4 (mouse Back), mouse5 (mouse Forward).",
    )
```

- [ ] **Step 5: Compile and run the suite**

Run: `.venv/bin/python -m py_compile voice_type.py && .venv/bin/python -m unittest discover -s tests`
Expected: no output from `py_compile`; tests OK.

- [ ] **Step 6: Commit**

```bash
git add voice_type.py
git commit -m "feat: mouse side buttons drive dictation and call gestures"
```

---

### Task 5: Settings pickers and labels

**Files:**
- Modify: `settings_model.py` (`HOTKEYS` line 22; `_key_picker` ~line 151; `_strings` ~line 403)
- Modify: `i18n.py` (`ru` and `en`: after `"key.fn"`, after `"settings.key.right_shift"`)
- Test: `tests/test_settings_model.py`, `tests/test_i18n.py`

- [ ] **Step 1: Write the failing tests**

In `tests/test_settings_model.py`, inside `class TestGeneral(Base):` add:

```python
    def test_hotkey_picker_lists_mouse_buttons(self):
        p = build(view(hotkey="right_option", call_hotkey="f13"))["data"]["general"]["hotkey"]
        opt = {o["value"]: o for o in p["options"]}
        self.assertEqual(opt["mouse4"]["label"], "кнопка мыши «Назад»")
        self.assertEqual(opt["mouse5"]["label"], "кнопка мыши «Вперёд»")
        self.assertTrue(opt["mouse4"]["separator_before"])
        self.assertFalse(opt["mouse5"]["separator_before"])

    def test_mouse_button_taken_by_call_key_is_disabled(self):
        p = build(view(hotkey="right_option", call_hotkey="mouse5"))["data"]["general"]["hotkey"]
        opt = {o["value"]: o for o in p["options"]}
        self.assertTrue(opt["mouse5"]["disabled"])
        self.assertEqual(opt["mouse5"]["note"], "звонки")

    def test_calls_caption_names_a_mouse_key_in_the_accusative(self):
        s = build(view(call_hotkey="mouse5"))["strings"]
        self.assertIn("Нажмите кнопку мыши «Вперёд»", s["calls.empty.caption"])
```

In `class TestValidateSet(Base):`, add:

```python
    def test_mouse_hotkeys(self):
        self.assertEqual(self.ok("hotkey", "mouse4"), "mouse4")
        self.assertEqual(self.ok("call_hotkey", "mouse5"), "mouse5")
        self.bad("call_hotkey", "mouse4", hotkey="mouse4")
```

In `tests/test_i18n.py`, add a test method to the class that holds `test_t_formats_in_current_language`:

```python
    def test_mouse_key_names(self):
        i18n.set_language("ru")
        self.assertEqual(i18n.key_name("mouse4"), "кнопку мыши «Назад»")
        i18n.set_language("en")
        self.assertEqual(i18n.key_name("mouse5"), "mouse Forward button")
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_settings_model tests.test_i18n -v`
Expected: FAIL / ERROR (`KeyError: 'mouse4'`, validation returns «invalid», `key_name` returns `mouse4`).

- [ ] **Step 3: i18n strings**

In `i18n.py`, `ru` dict, after `"key.fn": "Fn",` add:

```python
        # винительный падеж: «удерживайте …», «нажмите …»
        "key.mouse4": "кнопку мыши «Назад»",
        "key.mouse5": "кнопку мыши «Вперёд»",
```

after `"settings.key.right_shift": "правый Shift",` add:

```python
        "settings.key.mouse4": "кнопка мыши «Назад»",
        "settings.key.mouse5": "кнопка мыши «Вперёд»",
```

`en` dict, after `"key.fn": "Fn",` add:

```python
        "key.mouse4": "mouse Back button",
        "key.mouse5": "mouse Forward button",
```

after `"settings.key.right_shift": "right Shift",` add:

```python
        "settings.key.mouse4": "mouse Back button",
        "settings.key.mouse5": "mouse Forward button",
```

- [ ] **Step 4: `settings_model.py`**

Add `import mouse_hotkey` to the imports (after `import model_catalog`).

Replace

```python
HOTKEYS = (
    "right_option", "left_option", "fn", "right_cmd", "left_cmd", "right_ctrl",
    "right_shift", "f13", "f14", "f15", "f16", "f17", "f18", "f19",
)
```

with

```python
HOTKEYS = (
    "right_option", "left_option", "fn", "right_cmd", "left_cmd", "right_ctrl",
    "right_shift", "f13", "f14", "f15", "f16", "f17", "f18", "f19",
    "mouse4", "mouse5",
)
# с этих пунктов в списке клавиш начинается новая группа
KEY_GROUP_STARTS = ("f13", "mouse4")
```

In `_key_picker`, replace

```python
                separator_before=name == "f13",
```

with

```python
                separator_before=name in KEY_GROUP_STARTS,
```

In `_strings`, replace

```python
        "{key}": key_label(v.call_hotkey),
```

with

```python
        # «Нажмите {key}…»: у кнопки мыши подпись из списка («кнопка мыши …»)
        # не склоняется, берём имя в винительном падеже
        "{key}": (
            i18n.key_name(v.call_hotkey)
            if mouse_hotkey.parse(v.call_hotkey)
            else key_label(v.call_hotkey)
        ),
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_settings_model tests.test_i18n -v`
Expected: all PASS, including the existing `test_hotkey_picker_marks_call_key` (`f13` still starts a group) and `test_same_keys_in_every_language`.

- [ ] **Step 6: Run the full suite and commit**

Run: `.venv/bin/python -m unittest discover -s tests`
Expected: OK. In particular `tests/test_settings_contract.py` and `tests/test_settings_helper.py` still pass: the Swift helper draws whatever options Python sends.

```bash
git add settings_model.py i18n.py tests/test_settings_model.py tests/test_i18n.py
git commit -m "feat: mouse Back / Forward in the dictation and call key pickers"
```

---

### Task 6: Config keeps mouse keys

`config.load` already accepts any non-empty string for `hotkey` / `call_hotkey`; this test pins that down for the new names.

**Files:**
- Test: `tests/test_config.py`

- [ ] **Step 1: Write the test**

In `tests/test_config.py`, in the class that holds `test_save_then_load_roundtrip`, add:

```python
    def test_mouse_hotkeys_roundtrip(self):
        config.save({"hotkey": "mouse4", "call_hotkey": "mouse5"})
        cfg = config.load()
        self.assertEqual(cfg["hotkey"], "mouse4")
        self.assertEqual(cfg["call_hotkey"], "mouse5")

    def test_equal_mouse_keys_are_separated(self):
        config.save({"hotkey": "mouse4", "call_hotkey": "mouse4"})
        cfg = config.load()
        self.assertEqual(cfg["hotkey"], "mouse4")
        self.assertNotEqual(cfg["call_hotkey"], "mouse4")
```

- [ ] **Step 2: Run it**

Run: `.venv/bin/python -m unittest tests.test_config -v`
Expected: PASS without code changes. If `test_mouse_hotkeys_roundtrip` fails, `config.load` filters hotkey names: extend that filter with `mouse4` / `mouse5` and run again.

- [ ] **Step 3: Commit**

```bash
git add tests/test_config.py
git commit -m "test: config keeps mouse hotkey names"
```

---

### Task 7: README and manual check

**Files:**
- Modify: `README.md` (Features → Push-to-talk bullet, line 19; Troubleshooting table)

- [ ] **Step 1: README**

Replace

```
- ⌨️ **Push-to-talk** on any system key — switch it in **Settings → General** (Right Option, Left Option, Fn, Cmd, Ctrl, Shift, F13–F19), applied instantly, no restart.
```

with

```
- ⌨️ **Push-to-talk** on any system key or a mouse side button — switch it in **Settings → General** (Right Option, Left Option, Fn, Cmd, Ctrl, Shift, F13–F19, mouse **Back** / **Forward**), applied instantly, no restart. An assigned mouse button no longer navigates Back/Forward while Voice Type is on; pause the app and it works as usual.
```

In the Troubleshooting table, after the row `| Icon shows but the hotkey is dead | … |`, add:

```
| Mouse button assigned but nothing happens | A mouse utility (Logi Options+, SteerMouse, BetterTouchTool…) may turn side buttons into keystrokes before macOS sees them — set them back to plain Back/Forward there. Accessibility must be granted, as for the keyboard key. |
```

- [ ] **Step 2: Commit**

```bash
git add README.md
git commit -m "docs: README for mouse button hotkeys"
```

- [ ] **Step 3: Manual check (the user runs it)**

Quit the installed Just Voice Type first, then from the repo root:

```bash
.venv/bin/python voice_type.py
```

1. **Settings → General → Dictation key** → *кнопка мыши «Назад»*. The menu status line says «Готов · удерживайте кнопку мыши «Назад»».
2. In Chrome and Safari, hold Back and speak: text is inserted, the page does not go back.
3. Double-tap Back: hands-free (∞ on the icon); a single tap stops it.
4. **Settings → Calls → Call key** → *кнопка мыши «Вперёд»*: a tap starts a call recording, another tap stops it.
5. Pause Voice Type from the menu: Back navigates the browser again.
6. Switch the dictation key back to Right Option and the call key to F13: the log shows `[mouse] listener stopped`, and Back/Forward work as usual.
