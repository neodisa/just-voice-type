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

import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional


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

# как часто (в простое) проверять, не выключил ли macOS наш event tap
TAP_CHECK_SEC = 2.0
# служебные события, которыми macOS сообщает, что выключил наш tap
TAP_DISABLED = (0xFFFFFFFE, 0xFFFFFFFF)  # kCGEventTapDisabledByTimeout / ByUserInput
# сколько ждать, пока поток слушателя создаст tap (или не сможет)
LISTENER_START_SEC = 1.0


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
    зовёт отдельный поток `mouse-hotkey`. `enabled` вызывается внутри системного
    tap и должен быть мгновенным (без блокировок)."""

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
        # кнопки, чьё нажатие мы поглотили и ждём отпускания (поток tap)
        self._held: "set[int]" = set()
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
        """Назначить кнопки; пустой набор снимает перехват мыши совсем.
        Умерший слушатель (tap не создался, поток упал) заменяется новым."""
        new = frozenset(numbers)
        with self._lock:
            self._buttons = new
            if self._listener is not None and not self._alive(self._listener):
                self._stop_listener()
            if new and self._listener is None:
                self._listener = self._start_listener()
                if self._listener is not None:
                    self._log(f"[mouse] listening for buttons {sorted(new)}")
            elif not new and self._listener is not None:
                self._stop_listener()
                self._log("[mouse] listener stopped")

    @staticmethod
    def _alive(lst) -> bool:
        is_alive = getattr(lst, "is_alive", None)
        return True if is_alive is None else bool(is_alive())

    def _start_listener(self):
        """Запустить слушатель; None — если tap не создался."""
        box = {}

        def intercept(event_type, event):
            # события tap, который уже заменён и ещё не остановился, пропускаем:
            # иначе одно нажатие пришло бы дважды
            if self._listener is not box.get("lst"):
                return event
            return self._intercept(event_type, event)

        try:
            lst = self._listener_factory(intercept)
            box["lst"] = lst
            lst.start()
        except Exception as e:
            self._log(f"[!] mouse hotkey listener failed: {e}")
            return None
        if not hasattr(lst, "tap"):
            return lst  # слушатель без tap (подставной в тестах)
        deadline = time.monotonic() + LISTENER_START_SEC
        while lst.tap is None and self._alive(lst) and time.monotonic() < deadline:
            time.sleep(0.01)
        if lst.tap is None:
            self._log("[!] mouse hotkey: no event tap (Accessibility not granted?)")
            try:
                lst.stop()
            except Exception:
                pass
            return None
        return lst

    def _stop_listener(self) -> None:
        lst, self._listener = self._listener, None
        try:
            lst.stop()
        except Exception:
            pass
        # кнопку держали, когда перехват сняли: её отпускание до нас уже не
        # дойдёт — отпускаем сами, чтобы удержание не залипло
        for number in sorted(self._held):
            self._queue.put(("release", number))
        self._held.clear()

    def stop(self) -> None:
        self.set_buttons(())

    def _intercept(self, event_type, event):
        """Внутри системного event tap: None — поглотить, event — пропустить.
        Отпускание идёт парой к нажатию: поглощаем его, только если поглотили
        нажатие, и тогда отдаём release при любых настройках. Любая ошибка
        пропускает событие: баг не должен ломать мышь."""
        try:
            if event_type in TAP_DISABLED:
                self._queue.put(("recheck", 0))
                return event
            if event_type not in (OTHER_DOWN, OTHER_UP):
                return event
            number = self._read_button(event)
            if event_type == OTHER_UP:
                if number in self._held:
                    self._held.discard(number)
                    self._queue.put(("release", number))
                    return None
                return event
            action = decide(event_type, number, self._buttons, bool(self._enabled()))
            if action is None:
                return event
            self._held.add(number)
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
            try:
                if kind == "recheck":
                    self._check_tap()
                    continue
                callback = self._on_press if kind == "press" else self._on_release
                callback(MouseButton(number))
            except Exception as e:
                try:
                    self._log(f"[!] mouse hotkey: {e}")
                except Exception:
                    pass

    def _check_tap(self) -> None:
        ensure = getattr(self._listener, "ensure_enabled", None)
        if ensure is None:
            return
        try:
            if ensure():
                self._log("[mouse] event tap was disabled by macOS — re-enabled")
        except Exception:
            pass
