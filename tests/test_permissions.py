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
