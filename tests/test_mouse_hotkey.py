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
