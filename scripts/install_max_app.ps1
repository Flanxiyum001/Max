# Creates "MAX" shortcuts that open the MAX web orb as a standalone Edge app window.
param(
    [string]$Url = "https://max-orb.onrender.com",
    [switch]$Uninstall
)
$ErrorActionPreference = "Stop"

if ($Url -notmatch '^https://[A-Za-z0-9.-]+(:443)?/?$') {
    Write-Host "[MAX] MAX_APP_URL must be an https:// address with no path." ; exit 2
}

$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\MAX.lnk"
$desktop = Join-Path ([Environment]::GetFolderPath("Desktop")) "MAX.lnk"

if ($Uninstall) {
    Remove-Item -Force -ErrorAction SilentlyContinue $startMenu, $desktop
    Write-Host "[MAX] Removed the MAX app shortcuts." ; exit 0
}

$edge = @(
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "$env:LOCALAPPDATA\Microsoft\Edge\Application\msedge.exe"
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $edge) {
    Write-Host "[MAX] Microsoft Edge was not found. Install Edge, then run this again." ; exit 3
}

# A dedicated profile keeps MAX's login, microphone permission and window size separate.
$profile = Join-Path $env:LOCALAPPDATA "MAX\app-window"
New-Item -ItemType Directory -Force -Path $profile | Out-Null

$shell = New-Object -ComObject WScript.Shell
foreach ($path in @($startMenu, $desktop)) {
    $link = $shell.CreateShortcut($path)
    $link.TargetPath = $edge
    $link.Arguments = "--app=$Url --user-data-dir=`"$profile`" --no-first-run --window-size=480,760"
    $link.Description = "MAX personal assistant"
    $link.IconLocation = "$edge,0"
    $link.Save()
}
Write-Host "[MAX] Installed. Open MAX from the Start menu or your desktop."
Write-Host "[MAX] First launch: log in with your passcode and allow the microphone once."
