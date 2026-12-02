"""Action guidance selected when freezing the task role prompts."""

DEVICE_ACTION_SECTIONS = {
    False: {
        'planner': {
            'app_routing': """When another app is only the starting context, plan to open the target directly.
For `target_app`, prefer the app's name or alias from the request (such as Camera),
not a package guessed from memory. Runtime resolves names to installed packages
before binding skills. A package copied from the user or current evidence is
also allowed after installation validation; an unresolved name requires correction.""",
        },
        'executor': {
            'app_opening': """If exact foreground identity and the required landing state already match, stop
at that boundary. Otherwise use `launch(app=name_or_package)` directly; do not
navigate Home or search launcher icons to find an app you can launch.

A resolver miss dispatches nothing. Use its `resolution_ticket` with
`search_installed_apps`, select the intended installed package and resubmit.
If none is supported, request `replan`. After dispatch, inspect feedback and the
current state rather than repeating the launch automatically.""",
            'text_and_scroll': """- `type` inserts at the cursor. `replace_text(index, text)` focuses a supported
  indexed editable and replaces its full value; submit the target and final text
  together. For an already focused field, omit index.
  If targeted input is unsupported, focus separately. A focus failure with clear
  and input `not_attempted` leaves the old value intact. Recover from the current
  field and reported input steps; do not substitute `type` for replacement unless
  the field is empty or insertion is intended.
  `exact_match` confirms visible text only, not that the record was saved or sent;
  a newline in the text does not establish submission.
- For clipboard paste, `long-press` the field, then select the Paste option.
""",
            'native_click_evidence': """effect. `native_action_performed=true` means Android handled the original node's
click, not that the intended result occurred. If `node_click_status=outcome_unknown`,""",
        },
    },
    True: {
        'planner': {
            'app_routing': """When the device supports app launch and another app is only the starting context,
plan to open the target directly. For a device bound to one foreground window,
keep stages within that window.
For `target_app`, prefer the app's name or alias from the request. Use an app ID
only from the user or current device evidence. Devices with installed-app
resolution validate the app before binding its skills. For a bound desktop window,
use the observed app ID to select an app-owned skill. Describe a target without a
verified app identity in the stage goal and use generic skills where helpful.""",
        },
        'executor': {
            'app_opening': """If exact foreground identity and the required landing state already match, stop
at that boundary. Use `launch(app=name_or_id)` directly when the action
schema offers launch. Request replan if the task needs another app and the
device is restricted to its current window.

A resolver miss dispatches nothing. When `search_installed_apps` is available,
use the `resolution_ticket` to select the intended installed app and resubmit.
If none is supported, request `replan`. After dispatch, inspect feedback and the
current state rather than repeating the launch automatically.""",
            'text_and_scroll': """- `type` inserts at the cursor or replaces the current selection. When the schema
  offers the index parameter, `replace_text(index, text)` focuses a supported
  indexed editable and sets its full value. For an already focused field, omit
  index if the device offers replacement.
  If targeted input is unsupported, focus separately. A focus failure with clear
  and input `not_attempted` leaves the old value intact. Recover from the current
  field and reported input steps; do not substitute `type` for replacement unless
  the field is empty or insertion is intended.
  `exact_match` confirms visible text only, not that the record was saved or sent;
  a newline in the text does not establish submission.
- Use advertised text limits and keyboard shortcuts. For clipboard paste, use a
  supported paste shortcut or the application's Paste menu, such as the menu
  opened by a long press on a touch device. If scroll offers an anchor, use the
  current image point inside the intended scrollable pane.
""",
            'native_click_evidence': """effect. `native_action_performed=true` records that the driver handled the original
node's click. Verify the intended result in the observation. If `node_click_status=outcome_unknown`,""",
        },
    },
}
