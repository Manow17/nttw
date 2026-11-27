# NTTW Netboot launcher for Windows: opens the NTTW app window.
# It asks once for administrator rights (needed for the network ports, the firewall and the
# Windows installer share), runs the server in a minimised window, and opens the app.
# Extra arguments are passed to `netboot.py app`, e.g.:  .\start.ps1 --full-dhcp --ip 192.168.50.1
param(
    [switch]$Elevated,
    [string]$Token,
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$ServerArgs
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$tokenFile = Join-Path $here 'data\ui-token'
$port = 8080
for ($i = 0; $i -lt $ServerArgs.Count - 1; $i++) {
    if ($ServerArgs[$i] -eq '--http-port') { $port = [int]$ServerArgs[$i + 1] }
}

function Show-Message($text, $icon = 'Information') {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show($text, 'NTTW Netboot', 'OK', $icon) | Out-Null
}
function Test-Running {
    try { (Invoke-RestMethod "http://127.0.0.1:$port/api/ping" -TimeoutSec 2).app -eq 'nttw' } catch { $false }
}
function Open-AppWindow($tok) {
    $url = "http://127.0.0.1:$port/app#t=$tok"
    $edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
              "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($edge) { Start-Process $edge -ArgumentList "--app=$url", '--window-size=1180,860' }
    else { Start-Process $url }
}

# ---------------------------------------------------------------- normal start (not elevated)
if (-not $Elevated) {
    # This window must stay visible: Windows only brings the admin prompt to the front for a
    # program that has a visible window. It closes by itself once the app is open.
    $Host.UI.RawUI.WindowTitle = 'NTTW Netboot'
    Write-Host ''
    Write-Host '  Starting NTTW Netboot ...' -ForegroundColor Cyan
    if ((Test-Running) -and (Test-Path $tokenFile)) {   # already running: just show the window again
        Open-AppWindow (Get-Content $tokenFile -Raw).Trim()
        exit
    }
    $tok = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
    New-Item -ItemType Directory -Force (Split-Path $tokenFile) | Out-Null
    Set-Content -Path $tokenFile -Value $tok -NoNewline
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-Elevated', '-Token', $tok)
    if ($ServerArgs) { $argList += $ServerArgs }     # (adding $null would make Start-Process fail)
    Write-Host ''
    Write-Host '  Click YES when Windows asks for permission.' -ForegroundColor Yellow
    Write-Host '  (NTTW needs it to answer network-boot requests from your other PC.)'
    try {
        Start-Process powershell -Verb RunAs -WindowStyle Minimized -ArgumentList $argList
    } catch {
        if ($_.Exception.Message -match 'cancel') {
            Show-Message "NTTW needs administrator rights to answer network-boot requests. Start it again and click Yes." 'Warning'
        } else {
            Show-Message "NTTW could not start: $($_.Exception.Message)" 'Error'
        }
        exit 1
    }
    Write-Host ''
    Write-Host '  Opening the NTTW window ...'
    for ($i = 0; $i -lt 240; $i++) {                    # first start also downloads the boot loaders
        if (Test-Running) { Open-AppWindow $tok; exit }
        Start-Sleep -Milliseconds 500
    }
    Show-Message "NTTW did not start. Open the 'NTTW Netboot' window in the taskbar to see why." 'Error'
    exit 1
}

# ---------------------------------------------------------------- elevated part: the server
$Host.UI.RawUI.WindowTitle = 'NTTW Netboot - close this window to stop NTTW'
Set-Location $here

$py = $null; $pyArgs = @()
$bundled = Join-Path $here 'python\python.exe'   # private copy from the installer
if (Test-Path $bundled) { $py = $bundled }
elseif (Get-Command py -ErrorAction SilentlyContinue) { $py = 'py'; $pyArgs = @('-3') }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $py = 'python' }
if (-not $py) {
    Show-Message 'Python is missing. Run the NTTW installer again.' 'Error'
    exit 1
}
$pythonExe = (& $py @pyArgs -c 'import sys; print(sys.executable)').Trim()

# Firewall: DHCP requests come from 0.0.0.0 (the PC has no address yet), so port 67 accepts any source.
function Set-NttwRule($Name, $Protocol, $Ports, $Remote) {
    Get-NetFirewallRule -DisplayName $Name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName $Name -Group 'NTTW Netboot' -Direction Inbound -Action Allow `
        -Protocol $Protocol -LocalPort $Ports -RemoteAddress $Remote -Profile Any | Out-Null
}
try {
    Set-NttwRule 'NTTW Netboot DHCP' UDP 67 Any
    Set-NttwRule 'NTTW Netboot proxyDHCP+TFTP' UDP @(69, 4011) LocalSubnet
    Set-NttwRule 'NTTW Netboot HTTP' TCP $port LocalSubnet
    Get-NetFirewallRule -DisplayName 'NTTW Netboot Python' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName 'NTTW Netboot Python' -Group 'NTTW Netboot' -Direction Inbound -Action Allow `
        -Program $pythonExe -RemoteAddress LocalSubnet -Profile Any | Out-Null
} catch {
    Write-Host "Warning: could not set up the firewall: $($_.Exception.Message)" -ForegroundColor Yellow
}

& $py @pyArgs (Join-Path $here 'netboot.py') app --no-window --token $Token @ServerArgs
if ($LASTEXITCODE) {
    Write-Host ''
    Write-Host 'NTTW stopped because of the problem shown above.' -ForegroundColor Red
    Read-Host 'Press Enter to close'
}
