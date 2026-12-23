---
name: mode
description: Show or switch the Codex setup mode. Use for $mode, $mode native, $mode fast or $mode classic.
---

With no argument, run `{{setup_command}} status` and report the Codex mode.
If a switch is incomplete, report the retry command instead of claiming a mode is active.
For classic, native or fast run `{{setup_command}} mode <mode> --agent codex`.
Report any failure and the suggested recovery. After success, start a new Codex
session to load the rules. Leave hook trust decisions to the user.
