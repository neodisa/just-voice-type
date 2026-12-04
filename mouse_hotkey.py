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
