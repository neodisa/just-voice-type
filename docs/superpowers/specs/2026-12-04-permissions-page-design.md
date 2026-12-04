# Permissions page: guide the user through every macOS permission

Date: 04.12.2026. Branch `feat/permissions-page`. Approved in chat on 04.12.2026.

## Problem

Voice Type needs several macOS permissions, and today it asks for them in
scattered ways:

- at startup it raises the Accessibility system dialog
  (`ensure_accessibility(prompt=True)`) and, 2.5 s later, the microphone
  dialog (`_bootstrap_mic`);
- it never asks for **Input Monitoring**, though the dictation key needs it:
  pynput's keyboard listener creates a listen-only event tap, which macOS
  allows only with Input Monitoring;
- the startup log says the hotkey needs Accessibility, which is wrong for
  the keyboard key;
- notifications are requested once; if they were denied, nothing tells the
  user;
- nothing shows which permissions are missing. The user finds out when the
  key does nothing.

Every update of an ad-hoc signed build is a new app for macOS, so the user
goes through all of this again after each release (stable signing was
considered and declined for now). The goal is to make granting everything
quick and obvious.

## Goal

A **«Разрешения»** page in the Settings window:

- lists every permission with a live status and an action button;
- leads the user: the first missing required permission has the primary
  button;
- opens by itself at launch when a required permission is missing;
- is reachable any time from the Settings sidebar and from the menu.

Out of scope: stable code signing, a welcome tour, Screen Recording (the app
does not capture the screen).

## Permissions

| id | title (ru) | why (ru, row hint) | required | status source |
|---|---|---|---|---|
| `microphone` | Микрофон | диктовка и звонки | yes | `AVCaptureDevice.authorizationStatusForMediaType_("soun")` |
| `input_monitoring` | Мониторинг ввода | клавиша диктовки и звонка | yes | `Quartz.CGPreflightListenEventAccess()` |
| `accessibility` | Универсальный доступ | вставка текста, кнопки мыши | yes | `AXIsProcessTrustedWithOptions({prompt: False})` |
| `notifications` | Уведомления | звонки, загрузка модели, ошибки | no | `UNUserNotificationCenter.getNotificationSettingsWithCompletionHandler_` (async, cached) |
| `system_audio` | Системный звук | запись собеседника в звонках | no | none: macOS has no public check |

English titles: Microphone, Input Monitoring, Accessibility, Notifications,
System audio.

A status is one of:

- `granted`;
- `missing` (not determined, denied or restricted; the button handles each
  case);
- `unknown` (the check failed, or there is no check: `system_audio` is always
  `unknown`).

A failed check never raises and never counts as `missing`, so a broken API
can't make the page pop up at every launch.

## Actions (the row button)

Each button calls `permissions.request(id)`:

- `microphone`: if the status is not determined, the system dialog
  (`requestAccessForMediaType_completionHandler_`); otherwise (denied) open
  System Settings → Privacy & Security → Microphone.
- `input_monitoring`: in the app bundle and while the permission is missing
  (checked at click time with `CGPreflightListenEventAccess`), first run
  `tccutil reset ListenEvent <bundle id>`: the build is ad-hoc signed, so an
  earlier build leaves an entry that System Settings shows as on but macOS no
  longer applies to the new build, and flipping the switch cannot fix it. Then
  `CGRequestListenEventAccess()` (adds Voice Type to the list; the first time
  macOS also shows its own dialog), then open the Input Monitoring page.
- `accessibility`: in the app bundle and while the permission is missing
  (checked at click time with `AXIsProcessTrustedWithOptions`), first run
  `tccutil reset Accessibility <bundle id>`, for the same stale-entry reason as
  above. Then `AXIsProcessTrustedWithOptions({prompt: True})` (adds the app to
  the list; first time a system dialog), then open the Accessibility page.
  A granted permission is never reset, nor when the check fails; the reset runs
  only for the app's own bundle id (`permissions.APP_BUNDLE_ID`), so not when
  running from source or under another app's bundle such as Python.app.
- `notifications`: open System Settings → Notifications → Voice Type (the
  app already asks once at startup, in `Notifier.start`).
- `system_audio`: open the Screen & System Audio Recording page. The row text
  says that macOS asks on the first call recording; the button is there for a
  user who once pressed «Не разрешать».

System Settings URLs (`x-apple.systempreferences:…`):

| id | URL |
|---|---|
| microphone | `com.apple.preference.security?Privacy_Microphone` |
| input_monitoring | `com.apple.preference.security?Privacy_ListenEvent` |
| accessibility | `com.apple.preference.security?Privacy_Accessibility` |
| notifications | `com.apple.Notifications-Settings.extension?id=<bundle id>` |
| system_audio | `com.apple.preference.security?Privacy_ScreenCapture` |

They are opened with `/usr/bin/open`. The manual check confirms each one on
the current macOS; a wrong one falls back to the Privacy & Security root.

## The page

Two groups, «Обязательные» and «Необязательные», each a list of rows:

- status mark: ✓ granted, ✕ missing, – unknown;
- title and the one-line hint;
- a button on the right, hidden when granted: «Разрешить» for `missing`,
  «Открыть настройки» for `unknown` (`system_audio`, or a failed check).
  The `system_audio` hint reads «голос собеседника в звонках; macOS спросит
  при первой записи звонка».
- **Guidance:** the first missing required row (order: microphone, input
  monitoring, accessibility) gets the primary (accent) button; all other
  buttons are plain.
- When all required permissions are granted, a line above the groups reads
  «Всё готово — можно диктовать».
- **Restart:** the keyboard listener (and the mouse-button tap) are created
  at startup, so a permission granted later does not reach them. If
  `input_monitoring` or `accessibility` was not granted when the app started
  and is granted now, a notice with the button «Перезапустить Voice Type»
  appears at the top of the page. It starts a detached `/bin/sh` that waits
  for this process to exit and then runs `open -a <app>` (inside a bundle) or
  the same command line (otherwise), and exits. Waiting matters: the bundle
  launcher quits at once while another copy is still running. It does not go
  through the crash-recovery restart budget of `mic_recovery`. For Input
  Monitoring macOS also offers its own «Закрыть и открыть снова».

The sidebar item «Разрешения» shows a dot while a required permission is
missing.

## Live status

- While the Settings window is open, statuses are re-read every second
  (the preflight calls are cheap) and pushed with the existing per-tick state
  push, so a switch turned on in System Settings shows ✓ within a second.
- While it is closed, they are re-read every 5 s (for the menu line).
- Notifications are async: each refresh starts a query and the page shows the
  last answer (`unknown` until the first answer arrives).

## Launch

- At startup the app reads all statuses. If any required one is `missing`,
  Settings opens on «Разрешения» once the menubar app is running.
- The startup system dialogs go away: no `ensure_accessibility(prompt=True)`
  at launch, and `_bootstrap_mic` only logs the status. Dialogs appear only
  when the user presses a button, so they never stack on top of each other.
- Fallback: if the Settings helper is not available (no
  `JustVoiceTypeSettings` binary, e.g. a stripped dev setup), startup keeps
  today's behaviour: the Accessibility prompt and the microphone request.
- The startup log names what is actually missing, e.g.
  `[!] missing permissions: input_monitoring, accessibility`.
- If the user closes the page with something still missing, it does not
  reopen until the next launch (except after a restart in the middle of the
  flow, see below).
- If the app restarts within 10 minutes of the last Permissions page click, the page
  opens again even when nothing required is missing, so the user sees the
  result and can finish the optional rows. Two cases: macOS «Закрыть и
  открыть снова» after Input Monitoring is switched on, and our own restart
  button. Any page button (request or restart) writes a marker file
  `perm-flow` (the time as text) in the config dir, before the restart; at
  startup it is read once and deleted whatever its age, so it is one-shot. The 10 minutes are counted from the last click on the
  page, not from the restart: the user may still need to switch the permission
  on in System Settings (Touch ID or password) before macOS offers the
  restart. If the marker write fails, the only effect is that the page does
  not come back after the restart.

## Menu

While a required permission is missing and the app is idle, the first menu
line (status line) reads «Нужны разрешения…» with the error dot, and choosing
it opens the page. Recording, transcribing, calls and model loading keep
their own status lines (they take priority).

## Components

- `permissions.py` (new):
  - pure, unit-tested: `REQUIRED`, `OPTIONAL`, `ORDER`, `next_missing(st)`,
    `should_open_at_launch(st)` (any required `missing`),
    `needs_restart(at_start, now)`, `pane_url(id, bundle_id)`;
  - native, each call guarded: `check_all() -> dict[id, status]`,
    `request(id)`, `refresh_notifications()` (async, updates a cached value);
  - `restart_command(pid, app_path, argv)` (pure) and `relaunch_now()` for
    the restart button.
- `notifier.py`: `auth_status` and `refresh_auth()` (async
  `getNotificationSettings`), read by `check_all`.
- `menubar_icon.py`: `Snapshot.perm_missing`; `kind()` returns
  `"permissions"` when idle with a required permission missing; status text
  `status.permissions`, dot `error`.
- `settings_model.py`: `View.permissions`, `View.permissions_restart`;
  `_permissions(v)` builds `data.permissions`:
  `{"ready": bool, "attention": bool, "restart": bool, "rows": [{"id",
  "status", "required", "primary", "button"}]}` where `button` is
  `"allow"`, `"open"` or `null`, and `attention` (a required permission is
  missing) drives the sidebar dot.
- `voice_type.py`: statuses at startup and in the tick; the launch decision;
  the menu line action; settings actions `perm_request` `{id}` and
  `perm_restart`; startup prompts removed (with the fallback); the corrected
  log line.
- Swift helper: `Section.permissions`, a sidebar item with a dot,
  `PermissionsSection.swift` built from the existing row and button
  components.
- `i18n.py`: `settings.nav.permissions`, `settings.perm.*`,
  `status.permissions`, ru and en.
- `native/settings/PROTOCOL.md` and `demo-state.json`: the new section, the
  `data.permissions` block, the two actions.

## Errors

- Every native call is wrapped: an exception gives `unknown` (check) or a log
  line (request); the page and the app keep working.
- `open` failing for a pane URL is logged; the page stays as is.
- A relaunch that fails to spawn is logged and the app keeps running; the
  button stays.

## Testing

Unit tests:

- `tests/test_permissions.py`: `next_missing`, `should_open_at_launch`
  (`unknown` never opens the page), `needs_restart`, `pane_url`; `check_all`
  maps raw API values (mic 0/1/2/3, booleans, notification statuses, an
  exception) to statuses with the native calls patched.
- `tests/test_settings_model.py`: the `permissions` block: order, groups,
  primary on the first missing required row only, `ready`, `restart`, button
  kinds.
- `tests/test_menubar_icon.py`: `kind` gives `permissions` when idle and
  missing, and recording/calls still win.
- `tests/test_i18n.py`: new keys in both languages.
- `tests/test_settings_contract.py`: `demo-state.json` matches the new state.

Manual check on a real Mac:

1. `tccutil reset All com.justvoicetype.app`, then launch the app: Settings
   opens on «Разрешения», all required rows are ✕, the microphone row has the
   primary button.
2. Press each «Разрешить»: the right System Settings page opens (or the
   system dialog); turning the switch on flips the row to ✓ within a second,
   and the primary button moves to the next row.
3. After Input Monitoring and Accessibility, «Перезапустить Voice Type»
   appears; it relaunches, and the hotkey works.
4. Close the page with a permission missing: the menu line reads «Нужны
   разрешения…» and opens the page.
5. Launch with everything granted: the page does not open, the menu shows
   the usual «Готов» line.
