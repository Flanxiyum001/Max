# M47 — Remote coding flow (first slice)

Ask MAX — from the phone, web orb or desktop — to change one of **your own
repositories on your PC**, review the exact diff, and only then let it commit.

## Turning it on

Set `MAX_CODING_REPOS` on the PC that runs MAX (not the cloud orb host) to the
absolute paths of the repos it may touch, separated by `os.pathsep`. The tools
appear only when MAX runs with host tools, outside cloud mode, and at least one
listed path is a git repo.

## Flow

1. `coding.task_start(repo, title)`: creates `max/task-<id>` from the repo's
   current `HEAD` in its own `git worktree` under
   `<data_dir>/coding-tasks/<id>`. Your checkout and branch are never touched.
2. `coding.task_read` / `coding.task_search`: read-only.
3. `coding.task_edit` / `coding.task_write`: confined edits (no dotfiles,
   secrets, absolute paths, `..`, or symlink escape).
4. `coding.task_verify`: `pytest`, `ruff` or `mypy` in an offline container (45 s).
5. `coding.task_diff`: full diff + `diff_sha256`. MAX shows this to you.
6. `coding.task_commit(task, diff_sha256)`: commits **only** if the worktree
   still matches the diff you saw; otherwise `diff_changed_since_review`.
7. `coding.task_discard`: removes the worktree and branch.

Start, edit, write, verify, commit and discard are EFFECTFUL: each needs your
MAX Trust approval, from the device you are on.

## Safety

* Git runs with hooks, fsmonitor and signing disabled, transport protocols
  forbidden, inherited `GIT_*` variables cleared, and no prompts. Repo hooks
  never run, even on commit.
* At most 8 open tasks. The 400 KB patch ceiling is an outer bound.
  Preview and commit both reject binary changes and reviews exceeding 8,000
  characters including the digest and stats. Split larger tasks into smaller
  changes. Git text conversion is disabled and full object IDs bind the review
  to the staged files. Refresh any review made before this change.
* Nothing is pushed, merged or deployed. A draft PR is a separate owner step.

## Not in this slice

* Pushing the task branch and opening a draft PR from the phone (with passkey
  step-up from #33).
* A web orb panel listing tasks and diffs, and a real Windows/Hyprland proof.

## Prepare the local verifier

Use a local Docker engine with Linux containers and the default context.
From the repository root in Bash or cmd.exe, build the trusted image once.

```sh
docker build -t max-task-verify:1 - < Dockerfile.verify
```

In PowerShell use `Get-Content -Raw Dockerfile.verify | docker build -t max-task-verify:1 -`.
The build needs package access. Verification never pulls an image or falls
back to host Python. The image includes only the runners and their dependencies.
For project-specific imports, review and install dependencies in the image at
build time. Treat control of the image tag and Docker daemon as trusted.

Each approved coding.task_verify mounts the entire task tree read-only.
Keep private data out of the tree. Files must be readable by UID 65534.
Tests needing writes should use /tmp (64 MiB). The process has one CPU,
512 MiB of RAM, 64 processes and no external network. Output is untrusted
and limited to the last 200 log lines and 8,000 characters. Exit status
comes from Docker. If cleanup fails, inspect stopped max-verify- containers.
This boundary applies only to coding.task_verify. Other local workspace
tools retain their existing behavior.
