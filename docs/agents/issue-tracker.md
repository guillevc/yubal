# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues. Use the `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --json number,title,body,labels,comments`.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments`, with appropriate label and state filters.
- **Blocking**: use GitHub's native issue dependencies. Add blockers with `gh issue create --blocked-by <n>,<n>` or `gh issue edit <child> --add-blocked-by <blocker>`. If unavailable, put `Blocked by: #<n>` at the top of the child body.
- **Comments, labels, and closing**: use `gh issue comment`, `gh issue edit --add-label` / `--remove-label`, and `gh issue close`.
- Infer the repo from `git remote -v`. Before the first issue write in a session, verify the target with `gh repo view --json nameWithOwner`. File issues only in this repo.

## Pull requests as a triage surface

**No.** Triage GitHub issues only unless this setting is changed.

## Skill routing

When a skill says “publish to the issue tracker,” create a GitHub issue. When it says “fetch the relevant ticket,” read it with `gh issue view`.

## Wayfinding

- **Map**: one issue labeled `wayfinder:map`, with Notes / Decisions-so-far / Fog.
- **Child tickets**: link them as sub-issues of the map. Use `Part of #<parent>` in the body if sub-issues are unavailable.
- **Blocking**: use native GitHub issue dependencies.
- **Claim**: assign the issue to `@me`.
- **Resolve**: comment with the outcome, close the issue, then append a context pointer to the map’s Decisions-so-far.
