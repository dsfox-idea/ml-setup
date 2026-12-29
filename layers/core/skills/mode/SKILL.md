---
name: mode
description: Switch how ml-setup sets up Claude Code - classic (the setup's rules, hooks, StateM, task-pane and bg-watch) native (Claude Code's own plan mode, /code-review and permissions, with task-pane) or fast (native without pull requests, small reviewed commits go straight to main in personal repositories) - or show the current mode. Use for "/mode", "switch to native", "fast mode", "back to classic".
argument-hint: [classic|native|fast]
allowed-tools: Bash({{setup_command}} *)
---

# Switch the setup mode

1. With an argument `classic`, `native` or `fast`: run `{{setup_command}} mode <argument> --agent claude`. It changes the rules in
   `~/.claude/CLAUDE.md`, the hooks and permissions in `~/.claude/settings.json` and the setup's plugins, and prints
   what changed. This skill changes only Claude Code. Codex has its own $mode skill.
2. Without an argument: run `{{setup_command}} status` and say which mode its summary shows.
3. Retell the report in a few lines. A step that failed is named there with a hint; running the same command
   again finishes the rest.
4. Say that the new mode takes effect in a new Claude Code session: this one keeps the rules it started with.
5. Command not found: the setup was moved or removed. Find its folder (ask the person where it is when
   you cannot) and run `setup.sh mode <mode>` from there yourself.
