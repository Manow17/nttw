# Removes what NTTW Netboot set up: firewall rules and the network share.
# With -RemoveFiles (used by Settings > Apps and the Start menu) it also removes the program,
# its shortcuts and downloaded/prepared files. Your ISO files are kept unless you say otherwise.
param([string]$ShareName = 'NTTW', [switch]$RemoveFiles)

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
if ($RemoveFiles -and ((Test-Path (Join-Path $here '.git')) -or -not (Test-Path (Join-Path $here 'python\python.exe')))) {
    Write-Host "Not deleting files: $here is not an installed copy (it is a source folder)." -ForegroundColor Yellow
    $RemoveFiles = $false
}
$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$needAdmin = [bool](Get-NetFirewallRule -Group 'NTTW Netboot' -ErrorAction SilentlyContinue) -or
             [bool](Get-CimInstance Win32_Share -Filter "Name='$ShareName'" -ErrorAction SilentlyContinue) -or
             [bool](Get-LocalUser -Name 'NTTW-Installer' -ErrorAction SilentlyContinue)
if (-not $isAdmin -and $needAdmin) {
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-ShareName', $ShareName)
    if ($RemoveFiles) { $argList += '-RemoveFiles' }
    # Shortcuts and the Apps entry belong to this user, so remove them before elevating.
    if ($RemoveFiles) {
        Remove-Item -Recurse -Force (Join-Path ([Environment]::GetFolderPath('Programs')) 'NTTW Netboot') -ErrorAction SilentlyContinue
        Remove-Item -Force (Join-Path ([Environment]::GetFolderPath('Desktop')) 'NTTW Netboot.lnk') -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\NTTW-Netboot' -ErrorAction SilentlyContinue
    }
    try { Start-Process powershell -Verb RunAs -ArgumentList $argList -Wait } catch {
        Write-Host 'Administrator rights are needed to remove the firewall rules and the share.' -ForegroundColor Yellow
    }
    exit
}

Write-Host 'Uninstalling NTTW Netboot...' -ForegroundColor Cyan
Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*$here*netboot.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

if ($needAdmin) {
    Get-NetFirewallRule -Group 'NTTW Netboot' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    Write-Host '  removed firewall rules'
    if (Get-SmbShare -Name $ShareName -ErrorAction SilentlyContinue) {
        Remove-SmbShare -Name $ShareName -Force
        Write-Host "  removed share $ShareName"
    }
    if (Get-LocalUser -Name 'NTTW-Installer' -ErrorAction SilentlyContinue) {
        Remove-LocalUser -Name 'NTTW-Installer'
        Remove-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList' `
            -Name 'NTTW-Installer' -ErrorAction SilentlyContinue
        Write-Host '  removed the NTTW-Installer account'
    }
}

if ($RemoveFiles) {
    Remove-Item -Recurse -Force (Join-Path ([Environment]::GetFolderPath('Programs')) 'NTTW Netboot') -ErrorAction SilentlyContinue
    Remove-Item -Force (Join-Path ([Environment]::GetFolderPath('Desktop')) 'NTTW Netboot.lnk') -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\NTTW-Netboot' -ErrorAction SilentlyContinue

    $isos = @(Get-ChildItem (Join-Path $here 'isos') -Filter *.iso -File -ErrorAction SilentlyContinue)
    $keepIsos = $true
    if ($isos.Count) {
        $answer = Read-Host "Also delete the $($isos.Count) ISO file(s) in $here\isos? [y/N]"
        $keepIsos = $answer -notmatch '^(y|yes)$'
    }
    Set-Location $env:TEMP
    Get-ChildItem $here -Force | Where-Object { -not ($keepIsos -and $_.Name -eq 'isos') } |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    if ($keepIsos -and $isos.Count) {
        Get-ChildItem (Join-Path $here 'isos') -Exclude *.iso | Remove-Item -Force -ErrorAction SilentlyContinue
        Write-Host "  kept your ISO files in $here\isos"
    } else {
        Remove-Item -Recurse -Force $here -ErrorAction SilentlyContinue
    }
    Write-Host '  removed program files and shortcuts'
}
Write-Host 'Done.' -ForegroundColor Green
Start-Sleep -Seconds 3
