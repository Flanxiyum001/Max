# Desktop context: Hyprland, private windows, workspace preview (issue #37, first slice)

Builds on the awareness feature (#132), which already samples the foreground
app on Windows for MAX's own-PC sessions and never for cloud models.

## Hyprland
`awareness.hyprland_foreground()` runs `hyprctl activewindow -j` (fixed argv,
no shell, 2 s timeout, 64 KB cap) when `HYPRLAND_INSTANCE_SIGNATURE` is set,
and uses only `class` and `title`. `default_probe()` picks Windows or Hyprland.

## Private windows
Password managers (KeePassXC, Bitwarden, 1Password, ...), private/InPrivate/
incognito browsing, and sign-in, password or bank pages are reported only as
"a private window", with no title, before anything reaches the model.

## Workspace profile (phase B, inert)
`workspace.json` in the data folder describes editor, terminal folder, up to 5
log files and a loopback Postgres. The read-only `workspace.preview` tool says
what *would* be opened and whether paths exist. Nothing is launched. Known keys
only, editors from an allowlist, every path resolved (symlinks too) inside the
home folder, Postgres host must be loopback. Registered only where awareness is
(own PC, not cloud).

## Not done
Push-to-talk consent window and activity indicator, UI Automation on Windows,
game/lock-screen detection, actually launching a workspace (needs #32/#33),
and physical Windows 11 / Hyprland verification.
