# HTTP Shortcuts fixtures

- `shortcuts-v90.json` — an HTTP Shortcuts export at version 90, the oldest
  the app still imports without migrating (its `COMPATIBILITY_VERSION`), copied
  unchanged from the app's own test resources
  (`HTTPShortcuts/app/src/test/resources/shortcuts-v90.json` on the `develop`
  branch of Waboodoo/HTTP-Shortcuts, read 2026-11-21). MIT-licensed,
  © 2025 Roland Meyer. It holds a Scripting Shortcut, whose script is in
  `codeOnPrepare`, so the tests check that the file `/pair/` hands the phone
  is shaped as the app's own exports are (#132).

  It is the app's own export rather than one captured from a phone: the issue
  asked for one captured during the spike, and the run that built `/pair/`
  had no phone to capture it on.
