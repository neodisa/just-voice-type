import threading
import time
import unittest

import mouse_hotkey as mh


def _wait_until(cond, timeout=1.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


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


class _FakeListener:
    def __init__(self, intercept):
        self.intercept = intercept
        self.started = False
        self.stopped = False
        self.enabled = True
        self.reenabled = 0
        self.alive = True

    def is_alive(self):
        return self.alive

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
        self.assertIsNone(m._intercept(mh.OTHER_DOWN, 4))
        self.assertIsNone(m._intercept(mh.OTHER_UP, 4))
        self.assertTrue(_wait_until(lambda: self.released))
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


    def test_release_pairs_with_swallowed_press_even_after_pause(self):
        m = self.make()
        m.set_buttons({3})
        self.assertIsNone(m._intercept(mh.OTHER_DOWN, 3))
        self.flag["on"] = False
        self.assertIsNone(m._intercept(mh.OTHER_UP, 3))
        self.assertTrue(_wait_until(lambda: self.released))
        self.assertEqual(self.released, [mh.MouseButton(3)])

    def test_release_of_unswallowed_press_passes_through(self):
        m = self.make(enabled=False)
        m.set_buttons({3})
        self.assertEqual(m._intercept(mh.OTHER_DOWN, 3), 3)
        self.flag["on"] = True
        self.assertEqual(m._intercept(mh.OTHER_UP, 3), 3)
        self.assertFalse(_wait_until(lambda: self.released, timeout=0.2))

    def test_unassigning_a_held_button_releases_it(self):
        m = self.make()
        m.set_buttons({3})
        m._intercept(mh.OTHER_DOWN, 3)
        m.set_buttons(set())
        self.assertTrue(_wait_until(lambda: self.released))
        self.assertEqual(self.released, [mh.MouseButton(3)])

    def test_dead_listener_is_replaced(self):
        m = self.make()
        m.set_buttons({3})
        self.listeners[0].alive = False
        m.set_buttons({3})
        self.assertEqual(len(self.listeners), 2)
        self.assertTrue(m.running)

    def test_listener_without_a_tap_is_not_running(self):
        class _Tapless(_FakeListener):
            tap = None

            def is_alive(self):
                return False

        m = self.make(factory=lambda intercept: _Tapless(intercept))
        m.set_buttons({3})
        self.assertFalse(m.running)
        self.assertTrue(any("no event tap" in s for s in self.logs))

    def test_events_from_a_replaced_listener_pass_through(self):
        m = self.make()
        m.set_buttons({3})
        old = self.listeners[0]
        m.set_buttons(set())
        m.set_buttons({3})
        self.assertEqual(old.intercept(mh.OTHER_DOWN, 3), 3)
        self.assertIsNone(self.listeners[1].intercept(mh.OTHER_DOWN, 3))
        self.assertTrue(_wait_until(lambda: self.pressed))
        self.assertEqual(self.pressed, [mh.MouseButton(3)])

    def test_tap_disabled_event_rechecks_at_once(self):
        m = self.make()
        m.set_buttons({3})
        self.listeners[0].enabled = False
        self.assertEqual(self.listeners[0].intercept(mh.TAP_DISABLED[0], "ev"), "ev")
        self.assertTrue(_wait_until(lambda: self.listeners[0].reenabled == 1))

    def test_replacing_a_dead_listener_releases_a_held_button(self):
        m = self.make()
        m.set_buttons({3})
        m._intercept(mh.OTHER_DOWN, 3)
        self.listeners[0].alive = False
        m.set_buttons({3})
        self.assertTrue(_wait_until(lambda: self.released))
        self.assertEqual(self.released, [mh.MouseButton(3)])

    def test_callback_error_keeps_dispatcher_running(self):
        m = self.make()

        def boom(key):
            raise RuntimeError("boom")

        m._on_press = boom
        m.set_buttons({3})
        m._intercept(mh.OTHER_DOWN, 3)
        m._intercept(mh.OTHER_UP, 3)
        self.assertTrue(_wait_until(lambda: self.released))
        self.assertTrue(any("boom" in s for s in self.logs))


class TestButtonIsDown(unittest.TestCase):
    def test_returns_bool_or_none_never_raises(self):
        self.assertIn(mh.button_is_down(3), (True, False, None))


if __name__ == "__main__":
    unittest.main()
