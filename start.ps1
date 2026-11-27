# NTTW Netboot launcher for Windows.
# Opens the firewall for the local network, offers to share the Windows installer
# folder (needed only for Windows ISOs), then starts the network boot server.
# Any extra arguments are passed to `netboot.py serve`, e.g.:  .\start.ps1 --full-dhcp
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$ServerArgs)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Asking for administrator rights (needed for the firewall and the share)...'
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-NoExit', '-File', "`"$PSCommandPath`"") + $ServerArgs
    Start-Process powershell -Verb RunAs -ArgumentList $argList
    exit
}
Set-Location $here
$Host.UI.RawUI.WindowTitle = 'NTTW Netboot'

# --- Python -------------------------------------------------------------------
$py = $null; $pyArgs = @()
$bundled = Join-Path $here 'python\python.exe'   # private copy from the installer
if (Test-Path $bundled) { $py = $bundled }
elseif (Get-Command py -ErrorAction SilentlyContinue) { $py = 'py'; $pyArgs = @('-3') }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $py = 'python' }
if (-not $py) {
    Write-Host 'Python 3 is required. Install it from https://www.python.org/downloads/ and run this again.' -ForegroundColor Red
    exit 1
}
$pythonExe = (& $py @pyArgs -c 'import sys; print(sys.executable)').Trim()

# --- HTTP port (follows --http-port if given) ---------------------------------
$httpPort = 8080
for ($i = 0; $i -lt $ServerArgs.Count - 1; $i++) {
    if ($ServerArgs[$i] -eq '--http-port') { $httpPort = [int]$ServerArgs[$i + 1] }
}

# --- Firewall -----------------------------------------------------------------
function Set-NttwRule($Name, $Protocol, $Ports, $Remote) {
    Get-NetFirewallRule -DisplayName $Name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName $Name -Group 'NTTW Netboot' -Direction Inbound -Action Allow `
        -Protocol $Protocol -LocalPort $Ports -RemoteAddress $Remote -Profile Any | Out-Null
}
# DHCP requests come from 0.0.0.0 (the client has no address yet), so port 67 accepts any source.
Set-NttwRule 'NTTW Netboot DHCP' UDP 67 Any
Set-NttwRule 'NTTW Netboot proxyDHCP+TFTP' UDP @(69, 4011) LocalSubnet
Set-NttwRule 'NTTW Netboot HTTP' TCP $httpPort LocalSubnet
# TFTP answers from random ports; allow the Python process itself on the local subnet.
Get-NetFirewallRule -DisplayName 'NTTW Netboot Python' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName 'NTTW Netboot Python' -Group 'NTTW Netboot' -Direction Inbound -Action Allow `
    -Program $pythonExe -RemoteAddress LocalSubnet -Profile Any | Out-Null
Write-Host "Firewall: inbound DHCP/TFTP/HTTP allowed from the local network (rule group 'NTTW Netboot')."

# --- Windows installer share (only needed for Windows ISOs) -------------------
$winDir = Join-Path $here 'data\windows'
New-Item -ItemType Directory -Force $winDir | Out-Null
$shareName = 'NTTW'
for ($i = 0; $i -lt $ServerArgs.Count - 1; $i++) {
    if ($ServerArgs[$i] -eq '--share') { $shareName = $ServerArgs[$i + 1] }
}
if (-not (Get-SmbShare -Name $shareName -ErrorAction SilentlyContinue)) {
    Write-Host ''
    Write-Host 'Windows ISOs install over a read-only network share of data\windows.'
    $answer = Read-Host "Create the read-only share \\$env:COMPUTERNAME\$shareName now? [Y/n]"
    if ($answer -notmatch '^(n|no)$') {
        $everyone = (New-Object Security.Principal.SecurityIdentifier 'S-1-1-0').Translate([Security.Principal.NTAccount]).Value
        New-SmbShare -Name $shareName -Path $winDir -ReadAccess $everyone `
            -Description 'NTTW Netboot - Windows installers (read-only)' | Out-Null
        Set-NttwRule 'NTTW Netboot SMB' TCP 445 LocalSubnet
        Write-Host "Shared $winDir as \\$env:COMPUTERNAME\$shareName (read-only; sign-in with an account of this PC)."
    }
}

# --- Run ----------------------------------------------------------------------
Write-Host ''
& $py @pyArgs (Join-Path $here 'netboot.py') serve @ServerArgs
