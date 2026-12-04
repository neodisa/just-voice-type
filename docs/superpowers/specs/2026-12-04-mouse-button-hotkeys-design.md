# Mouse side buttons as the dictation or call key

Date: 04.12.2026. Branch `feat/call-speakers-mouse-keys`. Approved in chat on 04.12.2026.

## Problem

The dictation key and the call key can only be keyboard keys (Right/Left
Option, Fn, Cmd, Ctrl, Shift, F13–F19). The user wants to dictate with a side
button of a regular mouse (no vendor utility such as Logi Options+).

`pynput.mouse` on macOS cannot do this out of the box: its `Button` enum has
only `left`, `right` and `middle`, and every `kCGEventOtherMouseDown/Up`
(middle, button 4, button 5, …) is reported as `Button.middle`. The real
button number is only in the raw event (`kCGMouseEventButtonNumber`).

## Goal

- In **Settings → General → Dictation key** and **Settings → Calls → Call
  key**, the list has two more entries: the mouse **Back** button (button 4)
  and the mouse **Forward** button (button 5).
- An assigned mouse button behaves exactly like an assigned key: hold to
  dictate, double-tap for hands-free, tap to stop; toggle for the call key.
- The assigned button's own action is swallowed while Voice Type is enabled:
  the browser does not go Back while you dictate. When Voice Type is paused,
  the button works as usual.

Out of scope: the middle button / wheel click (swallowing it breaks
open-in-new-tab and similar), left and right buttons, buttons 6+, mouse
chords, vendor utilities that remap buttons before macOS sees them.

## Config

- New hotkey names: `mouse4` (CoreGraphics button number 3, Back) and
  `mouse5` (button number 4, Forward). Valid for `hotkey` and `call_hotkey`
  in `config.json` and for the `--hotkey` CLI flag.
- The existing rule stays: dictation and call key must differ.
- An unknown name still falls back to the default key, as today.

## Components

### `mouse_hotkey.py` (new)

Pure parts, unit-tested:

- `MouseButton(number: int)`: frozen dataclass, hashable. It is the hotkey
  token for a mouse button, the counterpart of a `pynput.keyboard.Key`.
- `NAMES = {"mouse4": 3, "mouse5": 4}`; `parse(name) -> MouseButton | None`;
  `is_mouse(key) -> bool`.
- `decide(event_type, button_number, buttons, enabled) -> action`, where
  action is `("press", n)`, `("release", n)` or `None` (pass the event
  through). Only `kCGEventOtherMouseDown` / `kCGEventOtherMouseUp` of a
  number in `buttons` while `enabled` are taken. Drag events
  (`kCGEventOtherMouseDragged`) always pass through, so moving the mouse with
  the button held still moves the pointer.

Native part:

- `MouseHotkeys(on_press, on_release, enabled, log)` wraps a
  `pynput.mouse.Listener` with `darwin_intercept`. The listener subclass
  narrows the event mask to `kCGEventOtherMouseDown` / `kCGEventOtherMouseUp`
  (pynput's default mask includes every mouse move and scroll, which in an
  active tap would run the pointer through Python) and skips pynput's own
  event parsing, which the intercept does not need.
- `set_buttons(numbers: set[int])`: with a non-empty set it starts the
  listener (if not running) and swaps the set atomically; with an empty set it
  stops the listener. So no mouse event tap exists unless a mouse button is
  assigned.
- A listener counts as running only if its tap was created. After `start()`
  the code waits up to 1 s for the tap (never pynput's `wait()`, which has no
  timeout); without a tap (no Accessibility) it logs, drops the listener and
  tries again on the next `set_buttons`. A listener whose thread died is
  replaced the same way.
- Each listener gets its own intercept closure that passes events through
  once that listener has been replaced, so a tap still shutting down cannot
  deliver a press twice.
- Press and release stay paired. A release is swallowed (and `on_release`
  fired) only if its press was swallowed, whatever the settings are by then;
  a release whose press went to the app passes through. When the listener is
  torn down while a button is held, `on_release` is fired for it.
- The intercept callback runs inside the system event tap and must return at
  once. It reads `kCGMouseEventButtonNumber`, calls `decide`, puts the action
  on a queue and returns `None` (swallow) or the event (pass through). Any
  exception inside returns the event unchanged: a bug must never break the
  user's mouse.
- A daemon thread `mouse-hotkey` takes actions from the queue and calls
  `on_press(MouseButton(n))` / `on_release(MouseButton(n))`.
- A slow or stalled callback makes macOS disable the tap
  (`kCGEventTapDisabledByTimeout`). The listener subclass keeps the tap
  reference from `_create_event_tap`. macOS passes the disable event to the
  callback, which asks the dispatcher to check at once; the dispatcher also
  checks `CGEventTapIsEnabled` whenever it has been idle for 2 s, and
  re-enables the tap. The re-enable is logged.
- `button_is_down(number) -> bool | None`:
  `Quartz.CGEventSourceButtonState(kCGEventSourceStateHIDSystemState, n)`,
  `None` on any error.

### `voice_type.py`

- `parse_hotkey(name)` returns `mouse_hotkey.parse(name)` for mouse names, a
  keyboard `Key` otherwise.
- One `MouseHotkeys` instance is created at startup with the same
  `on_press` / `on_release` as the keyboard listener and
  `enabled=lambda: enabled["value"]`. Since those callbacks compare the token
  with `hotkey_obj_holder["key"]` and `call_hotkey_obj_holder["key"]`, the
  gesture recognizer and the call toggle work unchanged.
- At startup and in `apply_hotkey` / `apply_call_hotkey`, the set of assigned
  mouse buttons is recomputed from both holders and passed to `set_buttons`.
- The stuck-recording watchdog uses `_hotkey_is_down(key) -> bool | None`
  instead of `_hotkey_vk` + `_key_is_down`: a keyboard key goes through the
  existing vk poll, a `MouseButton` through `button_is_down`. Calibration
  («trusted» only if the poll reports the key down right after a real press)
  is unchanged.

### Settings and labels

- `settings_model.HOTKEYS` gets `"mouse4"` and `"mouse5"` at the end, with a
  separator before `"mouse4"`. The «taken by the other key» rule covers them
  like any key.
- i18n keys `settings.key.mouse4` / `settings.key.mouse5` (picker labels,
  lowercase like «правый Option»): «кнопка мыши «Назад»» / «кнопка мыши
  «Вперёд»», and "mouse Back button" / "mouse Forward button".
- `key.mouse4` / `key.mouse5` (`i18n.key_name`, used in «удерживайте …»,
  «нажмите …»): the accusative «кнопку мыши «Назад»» / «кнопку мыши
  «Вперёд»»; in English the same as the picker label.
- The `{key}` fill in settings strings («Нажмите {key} или…») uses
  `i18n.key_name` for a mouse key, so the case is right; keyboard keys keep
  `key_label` as today.
- The SwiftUI helper needs no change: the picker is drawn from the options the
  Python model sends.

## Permissions and errors

- An active (non-listen-only) event tap needs Accessibility, which Voice Type
  already requires for the keyboard hotkey. No new prompt.
- If the tap cannot be created, the listener logs it once; the mouse button
  then does nothing and keeps its usual action. Keyboard keys are unaffected.
- A vendor utility that turns side buttons into keystrokes before macOS sees
  them makes the mouse entries useless. This is noted in the README.

## Testing

Unit tests:

- `tests/test_mouse_hotkey.py`: `parse` / `is_mouse`; token equality and
  hashing; `decide` for down/up of an assigned button, an unassigned button,
  drag events, `enabled=False`; `set_buttons` starts and stops a fake listener
  and swaps the set; the intercept returns the event unchanged when the
  button reader raises.
- `tests/test_voice_type.py`: `parse_hotkey("mouse4")`.
- `tests/test_settings_model.py`: the pickers list the mouse entries with the
  separator; a mouse button taken by the other key is disabled.
- `tests/test_i18n.py`: the new keys exist in both languages.
- `tests/test_config.py`: `mouse4` / `mouse5` survive load and save; equal
  dictation and call keys are still separated.

Manual check with a real mouse:
- hold Back in Chrome and Safari: dictation records, the page does not go
  back;
- double-tap Back: hands-free, a single tap stops it;
- assign Forward as the call key: tap starts and stops a call recording;
- pause Voice Type: Back navigates again;
- switch the dictation key back to Right Option: the mouse tap is gone and
  Back works as usual.

## README

Add the mouse buttons to the list of dictation keys and a line about vendor
utilities that remap side buttons.
