# Runs once inside a Windows Sandbox while the image is built (scripts/build_image.py).
# Everything downloaded is pinned and checked. No secrets are written.
param([Parameter(Mandatory)][string]$CuaVersion, [Parameter(Mandatory)][int]$ViewPort)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$work = 'C:\build'; $app = 'C:\desktop'
New-Item -ItemType Directory -Force $work, $app | Out-Null

function Get-Checked($Url, $Out, $Sha256) {
    Invoke-WebRequest -UseBasicParsing $Url -OutFile $Out
    $got = (Get-FileHash $Out -Algorithm SHA256).Hash
    if ($got -ne $Sha256) { throw "sha256 mismatch for ${Url}: $got" }
}
function Assert-Signed($Path, $Signer) {
    $sig = Get-AuthenticodeSignature $Path
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notlike "*$Signer*") {
        throw "bad signature on ${Path}: $($sig.Status) $($sig.SignerCertificate.Subject)"
    }
    "signed: $Path ($($sig.SignerCertificate.Subject))"
}

# --- Cua Driver: no telemetry, no autostart daemon. The installer checks the release's SHA256SUMS.
foreach ($name in 'CUA_DRIVER_RS_TELEMETRY_ENABLED', 'CUA_TELEMETRY_ENABLED') {
    [Environment]::SetEnvironmentVariable($name, 'false', 'Machine'); Set-Item "env:$name" 'false'
}
[Environment]::SetEnvironmentVariable('DO_NOT_TRACK', '1', 'Machine'); $env:DO_NOT_TRACK = '1'
Invoke-WebRequest -UseBasicParsing https://cua.ai/driver/install.ps1 -OutFile $work\cua.ps1
$ErrorActionPreference = 'Continue'
powershell -NoProfile -ExecutionPolicy Bypass -File $work\cua.ps1 -Release $CuaVersion -NoAutoStart 2>&1 |
    Out-String | Write-Output
if ($LASTEXITCODE) { throw "cua-driver installer exited $LASTEXITCODE" }
$cua = "$env:LOCALAPPDATA\Programs\Cua\cua-driver\bin\cua-driver.exe"
$version = (& $cua --version | Out-String).Trim()
& $cua telemetry disable | Out-String
& $cua telemetry reset-id 2>&1 | Out-String
& $cua autostart disable 2>&1 | Out-String
$ErrorActionPreference = 'Stop'
if ($version -ne "cua-driver $CuaVersion") { throw "wanted cua-driver $CuaVersion, got '$version'" }
Assert-Signed $cua 'Cua AI, Inc.'
Get-ScheduledTask | Where-Object TaskName -like 'cua-*' | Unregister-ScheduledTask -Confirm:$false
Get-Process cua-* -ErrorAction SilentlyContinue | Stop-Process -Force

# --- TightVNC: loopback only, and it drops all remote input, so the live view can't click or type.
# No VNC password: Modal's connect token guards the only way in.
Get-Checked https://www.tightvnc.com/download/2.8.85/tightvnc-2.8.85-gpl-setup-64bit.msi $work\vnc.msi `
    D8FBED7B27EBAB86DF6F780F6E86F723668F3715CEE521CCAA4568812AEF5F3E
Assert-Signed $work\vnc.msi 'GlavSoft'
$msi = @('/i', "$work\vnc.msi", '/quiet', '/norestart', 'ADDLOCAL=Server',
    'SERVER_REGISTER_AS_SERVICE=1', 'SERVER_ADD_FIREWALL_EXCEPTION=0')
$options = @{ AcceptHttpConnections = 0; AllowLoopback = 1; LoopbackOnly = 1; BlockRemoteInput = 1
    UseVncAuthentication = 0; UseControlAuthentication = 0; AlwaysShared = 1; RemoveWallpaper = 0 }
foreach ($o in $options.GetEnumerator()) {
    $key = $o.Key.ToUpper(); $msi += "SET_$key=1", "VALUE_OF_$key=$($o.Value)"
}
$p = Start-Process msiexec -ArgumentList $msi -Wait -PassThru
if ($p.ExitCode -notin 0, 3010) { throw "TightVNC installer exited $($p.ExitCode)" }
$vnc = Get-ItemProperty 'HKLM:\SOFTWARE\TightVNC\Server'
if ($vnc.LoopbackOnly -ne 1 -or $vnc.BlockRemoteInput -ne 1) { throw 'TightVNC is not view-only on loopback' }
Set-Service tvnserver -StartupType Automatic

# --- websockify, in its own Python. uv checks the hashes of what it downloads.
Get-Checked https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-pc-windows-msvc.zip $work\uv.zip `
    4599E5FCAB7F4EB1C1524C2EAD0A95F825971B5D32015CDC22477193B4B7E27F
Expand-Archive $work\uv.zip $work\uv -Force
$env:UV_PYTHON_PREFERENCE = 'only-managed'; $env:UV_PYTHON_INSTALL_DIR = "$app\python"
$env:UV_CACHE_DIR = "$work\cache"; $env:UV_LINK_MODE = 'copy'
$ErrorActionPreference = 'Continue'
& $work\uv\uv.exe venv --python 3.12 $app\venv 2>&1 | Out-String
if ($LASTEXITCODE) { throw 'uv venv failed' }
& $work\uv\uv.exe pip install --python $app\venv websockify==0.13.0 2>&1 | Out-String
if ($LASTEXITCODE) { throw 'websockify install failed' }
$ErrorActionPreference = 'Stop'
New-NetFirewallRule -DisplayName live-view -Direction Inbound -Protocol TCP -LocalPort $ViewPort -Action Allow | Out-Null

# --- Edge: no first run, sign-in, sync, restore or promotion popups.
$edge = 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
if (-not (Test-Path $edge)) { throw 'Edge is missing from the base image' }
$key = 'HKLM:\SOFTWARE\Policies\Microsoft\Edge'
New-Item -Force $key | Out-Null
$policies = @{ HideFirstRunExperience = 1; BrowserSignin = 0; SyncDisabled = 1; RestoreOnStartup = 5
    HideRestoreDialogEnabled = 1; DefaultBrowserSettingEnabled = 0; AutoImportAtFirstRun = 4
    PasswordManagerEnabled = 0; AutofillAddressEnabled = 0; AutofillCreditCardEnabled = 0
    TranslateEnabled = 0; HubsSidebarEnabled = 0; Microsoft365CopilotChatIconEnabled = 0
    ShowRecommendationsEnabled = 0
    PromotionalTabsEnabled = 0; SpotlightExperiencesAndRecommendationsEnabled = 0
    EdgeShoppingAssistantEnabled = 0; PersonalizationReportingEnabled = 0; DiagnosticData = 0
    StartupBoostEnabled = 0; BackgroundModeEnabled = 0; DefaultNotificationsSetting = 2
    DefaultGeolocationSetting = 2; UserFeedbackAllowed = 0 }
foreach ($o in $policies.GetEnumerator()) {
    New-ItemProperty $key -Name $o.Key -Value $o.Value -PropertyType DWord -Force | Out-Null
}

# --- Long-lived processes run as tasks: anything started by exec dies with that exec.
$me = "$env:USERDOMAIN\$env:USERNAME"
$as = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Highest
$set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$at = New-ScheduledTaskTrigger -AtLogOn -User $me
# pythonw has no console window for the agent to close. Its log would hold connect tokens, so drop it.
$view = New-ScheduledTaskAction -Execute $app\venv\Scripts\pythonw.exe `
    -Argument "-m websockify --log-file NUL 0.0.0.0:$ViewPort 127.0.0.1:5900"
$browse = New-ScheduledTaskAction -Execute $edge -Argument '--no-first-run --start-maximized about:blank'
Register-ScheduledTask desktop-view -Action $view -Principal $as -Settings $set -Trigger $at -Force | Out-Null
Register-ScheduledTask desktop-edge -Action $browse -Principal $as -Settings $set -Trigger $at -Force | Out-Null

# --- Prove both start, then close Edge cleanly so its profile is warm and has nothing to restore.
Start-ScheduledTask desktop-view; Start-ScheduledTask desktop-edge
$end = (Get-Date).AddSeconds(60)
while (-not ((Get-NetTCPConnection -State Listen -LocalPort $ViewPort -ErrorAction SilentlyContinue) -and
        (Get-Process msedge -ErrorAction SilentlyContinue | Where-Object MainWindowHandle))) {
    if ((Get-Date) -gt $end) { throw 'the live view or Edge did not start' }
    Start-Sleep -Milliseconds 500
}
Start-Sleep 10
Get-Process msedge | Where-Object MainWindowHandle | ForEach-Object { $_.CloseMainWindow() | Out-Null }
Start-Sleep 3
Stop-ScheduledTask desktop-edge; Stop-ScheduledTask desktop-view
Get-Process msedge -ErrorAction SilentlyContinue | Stop-Process -Force
Set-Location C:\
Remove-Item $work -Recurse -Force
'BUILD OK'
