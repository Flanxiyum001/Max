# Windows App Guide

Open the native MAX dashboard on Windows, then **Dot → Windows App Guide**.
Select **Find open apps**, choose one window, and select **Read selected app**.
MAX reads named controls through Windows UI Automation, not screenshots. It reads
up to 60 visible, supported controls in one process, skips password fields and
does not read text-entry values. The guide does not run in regular calls or in
the background.

- **Ask MAX for guidance** sends the question and bounded control names to the
  existing verified-local model path. There is no cloud fallback, and answers
  are not written to Dot history. Local model or OS diagnostic logs remain
  outside MAX's control.
- **Activate selected button…** is for an enabled native Button with
  InvokePattern. Review the exact button, app and window, then confirm once.
  MAX rejects expired selections and re-resolves the process, window and
  control before invoking. This does not grant ongoing permission or dispatch
  model-generated actions. Windows acknowledging Invoke does not prove the
  app completed what you intended.
- Close the guide to stop starting new operations. A confirmed action already
  sent to Windows cannot be recalled. If invocation times out, check the
  target app before retrying.

This is a first Windows implementation, not full Skydive parity. No continuous
capture, background listening, automatic typing, keyboard/mouse automation, app
switching, or screenshot fallback is built into the guide. Existing local
screen vision is separate and unchanged. Elevated apps, cross-process children,
some browser controls, games, and custom-rendered interfaces may not be visible.
Use only trusted apps; accessible labels are app-provided data, not an authority
to execute commands. Confirm no sensitive actions you do not understand.

## Verify on Windows

Open a mundane app such as Calculator and find its named buttons. Ask for
guidance with the existing local model configured. Cancel one activation and
confirm it does not run. Confirm a digit once and check the display. Close and
reopen the target app after inspection and check stale activation is rejected.
Repeat without local model configured: inspection should work, guidance should
not call a cloud provider. Roll back by reverting the feature commit.
