---
name: review-pr
description: Code review the person asks for outside a publication - an open PR by number or link (GitHub, or a workplace system the setup adds), a commit or a range of commits, or the committed changes of the current branch. Runs the same reviewer, prompt and checklist as review_evidence.py publish and prints the findings; records nothing and posts nothing.
argument-hint: [PR number or link, commit, from..to]
allowed-tools: Bash(python3 ~/.claude/hooks/review_pr.py *)
---

# Review a PR on request

1. Go to the working copy of the PR's repository (a clone for a GitHub PR; the session's working copy for a
   workplace system). A PR the copy does not belong to is refused with both names.
2. Run `python3 ~/.claude/hooks/review_pr.py "<number or link>"` (quoted: a bare `#7` is a shell comment). In git it also
   takes a commit (`<hash>`, `HEAD~1`) or a range (`<from>..<to>`). Without an argument it reviews the current branch
   from the publication base (commit first); check out a branch named by the person to review it. `--requirements <file>` gives the reviewer a ticket text instead of the
   PR description. A review takes minutes: run it in the background and wait for it.
3. A system without throwaway copies checks the PR out in the working copy itself and puts the previous branch back
   afterwards; it refuses a copy with uncommitted changes. Do not stash or discard the person's changes to get past
   that: report the refusal.
4. Show the findings in chat in the REV-1 format: priority, file:line, the defect and when it shows; a confirmed
   proof is marked. Exit code 1 means the review was not done: report why.
5. Posting findings to the PR, or using another review tool, only when the person asks for it explicitly.
