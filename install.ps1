# NTTW Netboot installer (Windows 10/11). Installs for the current user, no admin rights needed.
# It brings its own Python, so nothing else has to be installed first.
#
#   From a download:  double-click NTTW-Netboot-Setup.exe   (or run this file)
#   One line:         irm https://raw.githubusercontent.com/Manow17/nttw/main/install.ps1 | iex
param(
    [string]$InstallDir = "$env:LOCALAPPDATA\Programs\NTTW-Netboot",
    [switch]$NoShortcuts,
    [switch]$Quiet
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # makes Invoke-WebRequest much faster
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Repo = 'Manow17/nttw'
$Version = '1.3'
$PythonVersion = '3.13.3'
$AppFiles = 'netboot.py', 'app.py', 'app.html', 'arch-dualboot.sh', 'direct-cable.ps1', 'start.ps1', 'start.bat', 'uninstall.ps1', 'vbox-test-vm.ps1', 'README.md', 'INSTRUCTIONS.txt', 'LICENSE'

function Write-Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Get-Download($url, $dest) { Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing }

try {
    Write-Host ''
    Write-Host "NTTW Netboot $Version - install operating systems over the network instead of USB" -ForegroundColor Green
    Write-Host ''

    # --- Where do the program files come from? ----------------------------------------
    $tmp = Join-Path ([IO.Path]::GetTempPath()) ("nttw-install-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force $tmp | Out-Null
    $src = $PSScriptRoot
    if (-not $src -or -not (Test-Path (Join-Path $src 'netboot.py'))) {
        Write-Step "Downloading NTTW Netboot from github.com/$Repo"
        Get-Download "https://github.com/$Repo/archive/refs/heads/main.zip" "$tmp\src.zip"
        Expand-Archive "$tmp\src.zip" "$tmp\src" -Force
        $src = (Get-ChildItem "$tmp\src" -Directory | Select-Object -First 1).FullName
    }

    # --- Stop a running copy, then copy the program -----------------------------------
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($InstallDir, 'OrdinalIgnoreCase') } |
        ForEach-Object { Write-Step 'Stopping the running NTTW Netboot'; Stop-Process -Id $_.ProcessId -Force }

    Write-Step "Installing to $InstallDir"
    New-Item -ItemType Directory -Force $InstallDir, "$InstallDir\isos" | Out-Null
    foreach ($f in $AppFiles) {
        $p = Join-Path $src $f
        if (Test-Path $p) { Copy-Item $p $InstallDir -Force }
    }
    Set-Content -Encoding utf8 "$InstallDir\isos\PUT-ISO-FILES-HERE.txt" `
        'Copy .iso files (Windows, Ubuntu, Debian, Fedora, Arch, ...) into this folder. NTTW Netboot picks them up automatically, even while it is running.'

    # --- Private Python runtime ---------------------------------------------------------
    $py = "$InstallDir\python\python.exe"
    $have = if (Test-Path $py) { (& $py -c 'import sys;print("%d.%d.%d" % sys.version_info[:3])') } else { '' }
    if ($have -ne $PythonVersion) {
        Write-Step "Downloading Python $PythonVersion (private copy, about 11 MB)"
        Get-Download "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip" "$tmp\python.zip"
        if (Test-Path "$InstallDir\python") { Remove-Item -Recurse -Force "$InstallDir\python" }
        Expand-Archive "$tmp\python.zip" "$InstallDir\python" -Force
    }

    # --- Boot loaders -------------------------------------------------------------------
    Write-Step 'Downloading the network boot loaders (iPXE, wimboot, netboot.xyz)'
    & $py "$InstallDir\netboot.py" setup
    if ($LASTEXITCODE -ne 0) { throw 'Could not download the boot loaders. Check the internet connection and run the installer again.' }

    # --- Shortcuts ----------------------------------------------------------------------
    if (-not $NoShortcuts) {
        Write-Step 'Creating Start menu and desktop shortcuts'
        $shell = New-Object -ComObject WScript.Shell
        $menu = Join-Path ([Environment]::GetFolderPath('Programs')) 'NTTW Netboot'
        New-Item -ItemType Directory -Force $menu | Out-Null
        $icon = "$env:SystemRoot\System32\imageres.dll,170"
        function New-Shortcut($path, $target, $arguments, $description, $iconLocation) {
            $s = $shell.CreateShortcut($path)
            $s.TargetPath = $target
            if ($arguments) { $s.Arguments = $arguments }
            $s.WorkingDirectory = $InstallDir
            $s.Description = $description
            if ($iconLocation) { $s.IconLocation = $iconLocation }
            $s.Save()
        }
        $ps = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
        # Not hidden: the admin prompt only comes to the front for a program with a visible window.
        $startArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$InstallDir\start.ps1`""
        New-Shortcut "$menu\NTTW Netboot.lnk" $ps $startArgs 'Start the network boot server' $icon
        New-Shortcut "$menu\ISO folder.lnk" "$InstallDir\isos" $null 'Put .iso files here' "$env:SystemRoot\System32\imageres.dll,3"
        New-Shortcut "$menu\Create VirtualBox test PC.lnk" $ps "-NoProfile -NoExit -ExecutionPolicy Bypass -File `"$InstallDir\vbox-test-vm.ps1`"" 'Create a VirtualBox VM that installs from NTTW' $null
        New-Shortcut "$menu\Instructions.lnk" "$env:SystemRoot\notepad.exe" "`"$InstallDir\INSTRUCTIONS.txt`"" 'How to use NTTW Netboot' $null
        New-Shortcut "$menu\Uninstall NTTW Netboot.lnk" $ps "-NoProfile -ExecutionPolicy Bypass -File `"$InstallDir\uninstall.ps1`" -RemoveFiles" 'Remove NTTW Netboot' $null
        New-Shortcut (Join-Path ([Environment]::GetFolderPath('Desktop')) 'NTTW Netboot.lnk') $ps $startArgs 'Start the network boot server' $icon
    }

    # --- Settings > Apps entry ----------------------------------------------------------
    $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\NTTW-Netboot'
    New-Item -Force $key | Out-Null
    $size = [int]((Get-ChildItem -Recurse -File $InstallDir -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -notlike "$InstallDir\isos\*" -and $_.FullName -notlike "$InstallDir\data\cache\*" -and $_.FullName -notlike "$InstallDir\data\windows\*" } |
        Measure-Object Length -Sum).Sum / 1KB)
    $values = @{
        DisplayName = 'NTTW Netboot'; DisplayVersion = $Version; Publisher = 'NTTW'
        InstallLocation = $InstallDir; DisplayIcon = "$env:SystemRoot\System32\imageres.dll,170"
        URLInfoAbout = "https://github.com/$Repo"
        UninstallString = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$InstallDir\uninstall.ps1`" -RemoveFiles"
    }
    foreach ($k in $values.Keys) { Set-ItemProperty $key $k $values[$k] }
    Set-ItemProperty $key EstimatedSize $size -Type DWord
    Set-ItemProperty $key NoModify 1 -Type DWord
    Set-ItemProperty $key NoRepair 1 -Type DWord

    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    Write-Host ''
    Write-Host 'Installed.' -ForegroundColor Green
    if (-not $Quiet) {
        Write-Host ''
        Write-Host 'NTTW Netboot is opening now. Click YES when Windows asks for permission.' -ForegroundColor Yellow
        Write-Host 'Then pick the operating system you want to install.'
        Start-Process powershell -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$InstallDir\start.ps1`""
        Start-Sleep -Seconds 4
    }
}
catch {
    Write-Host ''
    Write-Host "Installation failed: $($_.Exception.Message)" -ForegroundColor Red
    if (-not $Quiet) { Read-Host 'Press Enter to close' | Out-Null }
    if ($PSCommandPath) { exit 1 }   # run as a file; under `irm | iex` keep the user's window open
}
