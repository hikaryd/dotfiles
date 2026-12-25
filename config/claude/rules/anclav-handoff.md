## Mac handoff from anclav VM

Applies only when working inside the Linux `anclav` VM (`~/work/`).

- Sibling git worktrees under `~/work/` do not sync their working trees to macOS, but commits and branches sync through the shared `.git` directory.
- Before asking the user to build, run, or manually verify changes from a worktree on macOS:
  - Commit all changes to a named branch (use a clear WIP commit if work is still in progress) so macOS receives them automatically.
  - Give the exact one-liner to check it out on macOS: `awt <project> <branch>` (or `awt -u` if they are already in `<project>-mac`).
- When saving screenshots, reports, or other artifacts outside the synced project folder for the user to view on macOS, mention the path and that they can browse/open it via `afiles <dir>`.
