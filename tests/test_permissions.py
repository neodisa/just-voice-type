import os
import re
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock

import login_item
import permissions as P

G, M, U = P.GRANTED, P.MISSING, P.UNKNOWN


class RealTccutilCalled(BaseException):
    """BaseException: `except Exception` в request() её не проглотит, тест упадёт."""


def _forbid_real_tccutil(*args, **kwargs):
    raise RealTccutilCalled(f"a test reached the real tccutil: {args!r}")


_REAL_TCC_RESET = P._tcc_reset
_patches = []


def setUpModule():
    # Страховка: настоящий `tccutil reset` стёр бы живые разрешения на этом Mac.
    # Забытая инъекция checks/reset в тесте -> громкое падение, а не сброс.
    for target in (mock.patch.object(P, "_tcc_reset", _forbid_real_tccutil),
                   mock.patch.object(P.subprocess, "run", _forbid_real_tccutil)):
        target.start()
        _patches.append(target)


def tearDownModule():
    while _patches:
        _patches.pop().stop()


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

    def test_resume_opens_the_page_even_when_nothing_is_missing(self):
        self.assertTrue(P.should_open_at_launch(st(), resume=True))
        self.assertFalse(P.should_open_at_launch(st(), resume=False))
        self.assertFalse(P.should_open_at_launch(st(microphone=U), resume=False))

    def test_flow_marker_within_ttl_resumes(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "perm-flow")
            P.mark_flow(path, now=1000.0)
            self.assertTrue(P.take_flow(path, now=1000.0 + P.FLOW_TTL_SEC))

    def test_flow_marker_after_ttl_does_not_resume(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "perm-flow")
            P.mark_flow(path, now=1000.0)
            self.assertFalse(P.take_flow(path, now=1000.0 + P.FLOW_TTL_SEC + 1))
            self.assertFalse(os.path.exists(path))

    def test_flow_marker_is_one_shot(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "perm-flow")
            P.mark_flow(path, now=1000.0)
            self.assertTrue(P.take_flow(path, now=1001.0))
            self.assertFalse(os.path.exists(path))
            self.assertFalse(P.take_flow(path, now=1001.0))

    def test_flow_marker_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(P.take_flow(os.path.join(d, "nope"), now=1.0))

    def test_flow_marker_garbage_and_future_are_removed_without_resume(self):
        with tempfile.TemporaryDirectory() as d:
            for i, text in enumerate(("", "abc", "nan", "5000.0")):
                path = os.path.join(d, f"m{i}")
                with open(path, "w") as f:
                    f.write(text)
                self.assertFalse(P.take_flow(path, now=1000.0), text)
                self.assertFalse(os.path.exists(path), text)

    def test_flow_marker_write_error_is_swallowed_and_logged(self):
        logs = []
        with tempfile.TemporaryDirectory() as d:
            bad = os.path.join(d, "no-such-dir", "perm-flow")
            P.mark_flow(bad, now=1.0, log=logs.append)
        self.assertEqual(len(logs), 1)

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

    def test_restart_command_caps_the_wait(self):
        cmd = P.restart_command(4242, None, ["/py"])
        self.assertIn("-lt 50", cmd[2])

    def test_restart_command_quoting_round_trips_through_a_shell_split(self):
        path = "/Apps/It's $HOME; x.app"
        cmd = P.restart_command(1, path, ["/py"])
        self.assertEqual(shlex.split(cmd[2].split("exec ", 1)[1]),
                         ["/usr/bin/open", "-a", path])
        argv = ["/py thon", "a b", "it's", "$X;y"]
        cmd = P.restart_command(1, None, argv)
        self.assertEqual(shlex.split(cmd[2].split("exec ", 1)[1]), argv)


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

    def test_real_natives_smoke(self):
        # только preflight/status-вызовы — диалогов не показывают
        s = P.check_all()
        self.assertEqual(list(s), list(P.ORDER))
        self.assertTrue(set(s.values()) <= {G, M, U})


def tccutil_missing(*a):
    raise OSError("tccutil gone")


class TestRequest(unittest.TestCase):
    def setUp(self):
        self.opened, self.asked, self.logs = [], [], []

    def request(self, pid, mic=lambda: 2, bundle_id="com.justvoicetype.app",
                checks=None, reset=None):
        self.calls = []  # общий порядок: reset -> asker -> pane
        self.resets = []

        def fake_reset(service, bid):
            self.calls.append("reset")
            self.resets.append((service, bid))

        checks = {"input_monitoring": lambda: True, "accessibility": lambda: True} \
            if checks is None else checks
        P.request(
            pid, bundle_id=bundle_id, log=self.logs.append,
            open_url=lambda u: (self.calls.append("pane"), self.opened.append(u)),
            mic=mic, ask_mic=lambda: self.asked.append("mic"),
            askers={"input_monitoring": lambda: (self.calls.append("ask"), self.asked.append("listen")),
                    "accessibility": lambda: (self.calls.append("ask"), self.asked.append("ax"))},
            checks=checks, reset=fake_reset if reset is None else reset,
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

    def missing_checks(self):
        return {"input_monitoring": lambda: False, "accessibility": lambda: False}

    def test_accessibility_missing_clears_the_old_entry_before_asking(self):
        self.request("accessibility", checks=self.missing_checks())
        self.assertEqual(self.resets, [("Accessibility", "com.justvoicetype.app")])
        self.assertEqual(self.calls, ["reset", "ask", "pane"])
        self.assertTrue(any("cleared the old accessibility entry" in l for l in self.logs))

    def test_input_monitoring_missing_clears_the_old_entry_before_asking(self):
        self.request("input_monitoring", checks=self.missing_checks())
        self.assertEqual(self.resets, [("ListenEvent", "com.justvoicetype.app")])
        self.assertEqual(self.calls, ["reset", "ask", "pane"])

    def test_granted_at_click_time_is_never_reset(self):
        self.request("accessibility", checks={"accessibility": lambda: True})
        self.assertEqual(self.resets, [])
        self.assertEqual(self.calls, ["ask", "pane"])

    def test_no_bundle_id_means_no_reset(self):
        self.request("accessibility", bundle_id=None, checks=self.missing_checks())
        self.assertEqual(self.resets, [])
        self.assertEqual(self.calls, ["ask", "pane"])

    def test_foreign_bundle_id_is_never_reset(self):
        self.request("accessibility", bundle_id="org.python.python", checks=self.missing_checks())
        self.assertEqual(self.resets, [])
        self.assertEqual(self.calls, ["ask", "pane"])

    def test_nonzero_tccutil_exit_is_logged_as_a_failure_not_cleared(self):
        def failed(service, bid):
            raise subprocess.CalledProcessError(1, ["tccutil"])

        self.request("accessibility", checks=self.missing_checks(), reset=failed)
        self.assertEqual(self.calls, ["ask", "pane"])
        self.assertTrue(any(l.startswith("[perm] reset accessibility") for l in self.logs))
        self.assertFalse(any("cleared" in l for l in self.logs))

    def test_app_bundle_id_matches_build_script(self):
        # разбираем файл, не импортируем: скрипт сборки может иметь побочные эффекты
        path = os.path.join(os.path.dirname(__file__), "..", "scripts", "build_dmg.py")
        with open(path, encoding="utf-8") as f:
            m = re.search(r'^BUNDLE_ID\s*=\s*"([^"]+)"', f.read(), re.M)
        self.assertIsNotNone(m)
        self.assertEqual(P.APP_BUNDLE_ID, m.group(1))

    def test_app_bundle_id_matches_login_item_label(self):
        self.assertEqual(P.APP_BUNDLE_ID, login_item.LABEL)

    def test_failing_check_is_unknown_so_no_reset(self):
        self.request("input_monitoring", checks={"input_monitoring": boom})
        self.assertEqual(self.resets, [])
        self.assertEqual(self.calls, ["ask", "pane"])

    def test_failing_reset_is_logged_and_the_flow_goes_on(self):
        self.request("accessibility", checks=self.missing_checks(), reset=tccutil_missing)
        self.assertEqual(self.calls, ["ask", "pane"])
        self.assertTrue(any(l.startswith("[perm]") and "reset" in l for l in self.logs))

    def test_other_permissions_never_reset(self):
        for pid, mic in (("microphone", lambda: 0), ("microphone", lambda: 2),
                         ("notifications", lambda: 2), ("system_audio", lambda: 2)):
            self.request(pid, mic=mic, checks=self.missing_checks())
            self.assertEqual(self.resets, [], pid)

    def test_tcc_reset_runs_tccutil_quietly(self):
        with mock.patch.object(P.subprocess, "run") as run:
            _REAL_TCC_RESET("Accessibility", "com.example.app")
        run.assert_called_once_with(
            ["/usr/bin/tccutil", "reset", "Accessibility", "com.example.app"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)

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
                  askers={"accessibility": boom}, bundle_id=None)
        self.assertEqual(self.opened, [])
        self.assertTrue(any("accessibility" in line for line in self.logs))

    def test_microphone_status_read_failure_still_opens_the_pane(self):
        self.request("microphone", mic=boom)
        self.assertEqual((self.asked, self.opened), ([], [P.pane_url("microphone")]))
        self.assertFalse(any("request microphone" in line for line in self.logs))


class TestRelaunch(unittest.TestCase):
    def test_spawns_the_waiting_command_and_exits(self):
        spawned, exits = [], []
        ok = P.relaunch_now(app_path="/Applications/X.app", pid=11, argv=["/py"],
                            spawn=spawned.append, exit=exits.append, log=lambda s: None,
                            exists=lambda p: True)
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

    def test_building_the_command_failing_returns_false_and_does_not_exit(self):
        exits, spawned, logs = [], [], []
        ok = P.relaunch_now(app_path=None, pid="x", argv=["/py"], spawn=spawned.append,
                            exit=exits.append, log=logs.append)
        self.assertFalse(ok)
        self.assertEqual((exits, spawned), ([], []))
        self.assertTrue(any(l.startswith("[perm] relaunch failed") for l in logs))

    def test_a_moved_or_trashed_bundle_keeps_running(self):
        exits, spawned, logs = [], [], []
        ok = P.relaunch_now(app_path="/gone/X.app", pid=11, argv=["/py"], spawn=spawned.append,
                            exit=exits.append, log=logs.append, exists=lambda p: False)
        self.assertFalse(ok)
        self.assertEqual((exits, spawned), ([], []))
        self.assertTrue(any("app not found at /gone/X.app" in l for l in logs))

    def test_default_spawn_is_detached(self):
        exits = []
        with mock.patch.object(P.subprocess, "Popen") as popen:
            ok = P.relaunch_now(app_path="/A/X.app", pid=11, argv=["/py"], exit=exits.append,
                                log=lambda s: None, exists=lambda p: True)
        self.assertTrue(ok)
        self.assertEqual(exits, [0])
        self.assertTrue(popen.call_args.kwargs.get("start_new_session"))


if __name__ == "__main__":
    unittest.main()
