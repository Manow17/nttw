# NTTW Netboot - "direct cable" mode, for when there is only one network cable:
# the cable goes from this PC straight into the other PC (no router in between).
#
#   direct-cable.ps1          START: give this PC's wired port a fixed address and run NTTW so it
#                             also hands out addresses. This PC has NO internet while it runs.
#   direct-cable.ps1 -Stop    STOP: stop NTTW and put the wired port back to automatic (internet back).
#
# Only the IPv4 address of the wired port is changed; DNS and everything else stay as they are.
param([switch]$Stop, [switch]$Test)

$IP = '192.168.50.1'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$stateFile = Join-Path $here 'data\direct-cable.json'

$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"")
    if ($Stop) { $argList += '-Stop' }
    Start-Process powershell -Verb RunAs -ArgumentList $argList
    exit
}
$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'NTTW direct cable'

function Stop-Nttw {
    try {
        $tok = (Get-Content (Join-Path $here 'data\ui-token') -Raw).Trim()
        Invoke-RestMethod http://127.0.0.1:8080/api/quit -Method Post -Headers @{ 'X-NTTW-Token' = $tok } `
            -ContentType 'application/json' -Body '{}' -TimeoutSec 5 | Out-Null
        Start-Sleep -Seconds 4
    } catch { }
}

function Get-WiredAdapter {
    if (Test-Path $stateFile) {
        $saved = (Get-Content $stateFile -Raw | ConvertFrom-Json).Adapter
        $a = Get-NetAdapter -Name $saved -ErrorAction SilentlyContinue
        if ($a) { return $a }
    }
    Get-NetAdapter -Physical | Where-Object { $_.MediaType -eq '802.3' } | Select-Object -First 1
}

function Restore-Adapter($alias) {
    Remove-NetIPAddress -InterfaceAlias $alias -IPAddress $IP -Confirm:$false -ErrorAction SilentlyContinue
    Set-NetIPInterface -InterfaceAlias $alias -AddressFamily IPv4 -Dhcp Enabled
    Remove-Item $stateFile -Force -ErrorAction SilentlyContinue
    ipconfig /renew "$alias" | Out-Null
}

function Set-DirectAddress($alias) {
    New-Item -ItemType Directory -Force (Split-Path $stateFile) | Out-Null
    @{ Adapter = $alias } | ConvertTo-Json | Set-Content $stateFile
    Set-NetIPInterface -InterfaceAlias $alias -AddressFamily IPv4 -Dhcp Disabled
    Get-NetIPAddress -InterfaceAlias $alias -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
    Remove-NetRoute -InterfaceAlias $alias -DestinationPrefix '0.0.0.0/0' -Confirm:$false -ErrorAction SilentlyContinue
    New-NetIPAddress -InterfaceAlias $alias -IPAddress $IP -PrefixLength 24 | Out-Null
}

$nic = Get-WiredAdapter
if (-not $nic) { Write-Host 'No wired network port found on this PC.' -ForegroundColor Red; Read-Host 'Press Enter'; exit 1 }
$alias = $nic.Name

if ($Test) {   # used while building NTTW: switch to direct mode and straight back
    Set-DirectAddress $alias
    $got = (Get-NetIPAddress -InterfaceAlias $alias -AddressFamily IPv4).IPAddress
    $dhcp = (Get-NetIPInterface -InterfaceAlias $alias -AddressFamily IPv4).Dhcp
    Restore-Adapter $alias
    Start-Sleep -Seconds 5
    $back = (Get-NetIPAddress -InterfaceAlias $alias -AddressFamily IPv4).IPAddress
    "direct: $got (DHCP $dhcp) | restored: $back (DHCP $((Get-NetIPInterface -InterfaceAlias $alias -AddressFamily IPv4).Dhcp))" |
        Set-Content (Join-Path $here 'data\direct-cable-test.txt')
    exit
}

if ($Stop) {
    Write-Host 'Stopping NTTW and switching the network port back to normal ...'
    Stop-Nttw
    Restore-Adapter $alias
    Write-Host ''
    Write-Host '  Done. Plug the cable back into your router - your internet is back.' -ForegroundColor Green
    Start-Sleep -Seconds 8
    exit
}

Write-Host ''
Write-Host '  NTTW direct cable mode' -ForegroundColor Cyan
Write-Host "  Your PC's network port ($alias) gets the fixed address $IP."
Write-Host '  Your PC has NO internet until you run "NTTW direct cable STOP".' -ForegroundColor Yellow
Stop-Nttw
Set-DirectAddress $alias
Write-Host ''
Write-Host '  Starting NTTW ...'
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $here 'start.ps1') --full-dhcp --ip $IP
Write-Host ''
Write-Host '  Now plug the cable from this PC into the laptop, and boot the laptop from the network.' -ForegroundColor Green
Start-Sleep -Seconds 10
