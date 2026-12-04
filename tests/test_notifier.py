import os
import tempfile
import unittest

import notifier


class FakeWorkspace:
    def __init__(self):
        self.selected = []
        self.opened = []

    def activateFileViewerSelectingURLs_(self, urls):
        self.selected.append([u.path() for u in urls])

    def openURL_(self, url):
        self.opened.append(url.path())
        return True


class RevealTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.tmp.name, "call.md")
        with open(self.file, "w") as f:
            f.write("x")
        self.ws = FakeWorkspace()

    def tearDown(self):
        self.tmp.cleanup()

    def test_existing_file_is_selected_in_finder(self):
        self.assertTrue(notifier.reveal_in_finder(self.file, workspace=self.ws))
        self.assertEqual(self.ws.selected, [[self.file]])

    def test_missing_file_opens_its_folder(self):
        gone = os.path.join(self.tmp.name, "gone.md")
        self.assertTrue(notifier.reveal_in_finder(gone, workspace=self.ws))
        self.assertEqual(self.ws.opened, [self.tmp.name])

    def test_nothing_to_show(self):
        self.assertFalse(notifier.reveal_in_finder("/nope/nope/x.md", workspace=self.ws))
        self.assertFalse(notifier.reveal_in_finder("", workspace=self.ws))


class ClickTest(unittest.TestCase):
    def setUp(self):
        self.revealed = []

    def test_default_click_reveals_the_path(self):
        notifier.handle_click({"reveal": "/a/b.md"}, notifier.DEFAULT_ACTION, self.revealed.append)
        self.assertEqual(self.revealed, ["/a/b.md"])

    def test_dismiss_does_nothing(self):
        notifier.handle_click({"reveal": "/a/b.md"}, "com.apple.UNNotificationDismissActionIdentifier", self.revealed.append)
        self.assertEqual(self.revealed, [])

    def test_click_without_path_does_nothing(self):
        notifier.handle_click({}, notifier.DEFAULT_ACTION, self.revealed.append)
        notifier.handle_click(None, notifier.DEFAULT_ACTION, self.revealed.append)
        self.assertEqual(self.revealed, [])


class FakeCenter:
    def __init__(self, error=None):
        self.requests = []
        self.removed = []
        self.error = error

    def addNotificationRequest_withCompletionHandler_(self, request, handler):
        self.requests.append(request)
        handler(self.error)

    def removeDeliveredNotificationsWithIdentifiers_(self, idents):
        self.removed.extend(idents)


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.fallen_back = []
        self.n = notifier.Notifier(log=lambda *a: None, fallback=lambda t, m: self.fallen_back.append((t, m)))

    def test_without_a_center_falls_back_to_osascript(self):
        self.n.notify("Voice Type", "hi", reveal="/a.md")
        self.assertEqual(self.fallen_back, [("Voice Type", "hi")])

    def test_start_outside_an_app_bundle_keeps_the_fallback(self):
        self.n.start(bundle_id=lambda: None)
        self.assertFalse(self.n.native)
        self.n.notify("Voice Type", "hi")
        self.assertEqual(len(self.fallen_back), 1)

    def test_start_under_pythons_own_bundle_keeps_the_fallback(self):
        # dev run from the venv: mainBundle is Python.app, not Voice Type.app
        self.n.start(bundle_id=lambda: "org.python.python")
        self.assertFalse(self.n.native)

    def test_native_request_carries_title_body_and_path(self):
        center = FakeCenter()
        self.n.use_center(center)
        self.n.notify("Voice Type", "Call transcribed", reveal="/calls/a.md")
        self.assertEqual(self.fallen_back, [])
        content = center.requests[0].content()
        self.assertEqual((content.title(), content.body()), ("Voice Type", "Call transcribed"))
        self.assertEqual(content.userInfo()["reveal"], "/calls/a.md")

    def test_native_request_without_path_has_no_user_info(self):
        center = FakeCenter()
        self.n.use_center(center)
        self.n.notify("Voice Type", "hi")
        self.assertNotIn("reveal", center.requests[0].content().userInfo() or {})

    def test_refused_request_falls_back(self):
        self.n.use_center(FakeCenter(error="not authorized"))
        self.n.notify("Voice Type", "hi")
        self.assertEqual(self.fallen_back, [("Voice Type", "hi")])


class ActionTest(unittest.TestCase):
    def setUp(self):
        self.revealed, self.got = [], []
        self.handlers = {"record_call": self.got.append}

    def test_action_click_calls_its_handler(self):
        notifier.handle_click({"action": "record_call", "app": "us.zoom.xos"}, notifier.DEFAULT_ACTION,
                              self.revealed.append, self.handlers)
        self.assertEqual(self.got, [{"action": "record_call", "app": "us.zoom.xos"}])

    def test_unknown_action_and_dismiss_do_nothing(self):
        notifier.handle_click({"action": "nope"}, notifier.DEFAULT_ACTION, self.revealed.append, self.handlers)
        notifier.handle_click({"action": "record_call"}, "com.apple.UNNotificationDismissActionIdentifier",
                              self.revealed.append, self.handlers)
        self.assertEqual(self.got, [])

    def test_reveal_still_works_with_handlers(self):
        notifier.handle_click({"reveal": "/a.md"}, notifier.DEFAULT_ACTION, self.revealed.append, self.handlers)
        self.assertEqual((self.revealed, self.got), (["/a.md"], []))


class IdentTest(unittest.TestCase):
    def setUp(self):
        self.n = notifier.Notifier(log=lambda *a: None, fallback=lambda t, m: None)
        self.center = FakeCenter()
        self.n.use_center(self.center)

    def test_identifier_and_user_info(self):
        self.n.notify("Voice Type", "Zoom", ident="call-ask:us.zoom.xos",
                      user_info={"action": "record_call", "app": "us.zoom.xos"})
        r = self.center.requests[0]
        self.assertEqual(r.identifier(), "call-ask:us.zoom.xos")
        self.assertEqual(r.content().userInfo()["action"], "record_call")
        self.assertEqual(r.content().userInfo()["app"], "us.zoom.xos")

    def test_reveal_and_user_info_merge(self):
        self.n.notify("Voice Type", "x", reveal="/a.md", user_info={"k": "v"})
        info = self.center.requests[0].content().userInfo()
        self.assertEqual((info["reveal"], info["k"]), ("/a.md", "v"))

    def test_withdraw(self):
        self.n.withdraw("call-ask:us.zoom.xos")
        self.assertEqual(self.center.removed, ["call-ask:us.zoom.xos"])

    def test_withdraw_without_center_is_a_no_op(self):
        notifier.Notifier(log=lambda *a: None).withdraw("x")

    def test_registered_action_reaches_the_handlers(self):
        got = []
        self.n.on_action("record_call", got.append)
        notifier.handle_click({"action": "record_call"}, notifier.DEFAULT_ACTION, lambda p: None,
                              self.n.handlers)
        self.assertEqual(got, [{"action": "record_call"}])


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
        n.auth_status = "granted"
        n.refresh_auth()
        self.assertEqual(n.auth_status, "granted")

    def test_a_failing_status_read_in_the_callback_keeps_the_value(self):
        class Settings:
            def authorizationStatus(self):
                raise RuntimeError("x")

        class Center:
            def getNotificationSettingsWithCompletionHandler_(self, handler):
                handler(Settings())

        n = notifier.Notifier(log=lambda s: None)
        n.use_center(Center())
        n.auth_status = "granted"
        n.refresh_auth()
        self.assertEqual(n.auth_status, "granted")


if __name__ == "__main__":
    unittest.main()
