# Builds dist\NTTW-Netboot-Setup.exe with IExpress, which is built into Windows.
# The Setup.exe unpacks the files and runs install.ps1 (which downloads Python and the boot loaders).
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$files = 'install.ps1', 'netboot.py', 'app.py', 'app.html', 'arch-dualboot.sh', 'direct-cable.ps1', 'start.ps1', 'start.bat', 'uninstall.ps1', 'vbox-test-vm.ps1',
         'README.md', 'INSTRUCTIONS.txt', 'LICENSE'

$dist = Join-Path $here 'dist'
$stage = Join-Path ([IO.Path]::GetTempPath()) 'nttw-setup-stage'
Remove-Item -Recurse -Force $stage -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $dist, $stage | Out-Null
foreach ($f in $files) { Copy-Item (Join-Path $here $f) $stage }

$target = Join-Path $dist 'NTTW-Netboot-Setup.exe'
Remove-Item -Force $target -ErrorAction SilentlyContinue
$sed = Join-Path $stage 'setup.sed'
$lines = @(
    '[Version]', 'Class=IEXPRESS', 'SEDVersion=3',
    '[Options]', 'PackagePurpose=InstallApp', 'ShowInstallProgramWindow=1', 'HideExtractAnimation=1',
    'UseLongFileName=1', 'InsideCompressed=0', 'CAB_FixedSize=0', 'CAB_ResvCodeSigning=0', 'RebootMode=N',
    'InstallPrompt=%InstallPrompt%', 'DisplayLicense=%DisplayLicense%', 'FinishMessage=%FinishMessage%',
    'TargetName=%TargetName%', 'FriendlyName=%FriendlyName%', 'AppLaunched=%AppLaunched%',
    'PostInstallCmd=%PostInstallCmd%', 'AdminQuietInstCmd=%AdminQuietInstCmd%',
    'UserQuietInstCmd=%UserQuietInstCmd%', 'SourceFiles=SourceFiles',
    '[Strings]', 'InstallPrompt=', 'DisplayLicense=', 'FinishMessage=',
    "TargetName=$target", 'FriendlyName=NTTW Netboot Setup',
    'AppLaunched=powershell.exe -NoProfile -ExecutionPolicy Bypass -File install.ps1',
    'PostInstallCmd=<None>',
    'AdminQuietInstCmd=powershell.exe -NoProfile -ExecutionPolicy Bypass -File install.ps1 -Quiet',
    'UserQuietInstCmd=powershell.exe -NoProfile -ExecutionPolicy Bypass -File install.ps1 -Quiet'
)
for ($i = 0; $i -lt $files.Count; $i++) { $lines += "FILE$i=`"$($files[$i])`"" }
$lines += '[SourceFiles]', "SourceFiles0=$stage\", '[SourceFiles0]'
for ($i = 0; $i -lt $files.Count; $i++) { $lines += "%FILE$i%=" }
Set-Content -Path $sed -Value $lines -Encoding ASCII

$p = Start-Process "$env:SystemRoot\System32\iexpress.exe" -ArgumentList '/N', '/Q', $sed -Wait -PassThru
if ($p.ExitCode -ne 0 -or -not (Test-Path $target)) { throw "IExpress failed (exit code $($p.ExitCode))" }

# Also a plain zip of the same files, for people who prefer to unpack it themselves.
$zip = Join-Path $dist 'NTTW-Netboot.zip'
Remove-Item -Force $zip -ErrorAction SilentlyContinue
Compress-Archive -Path ($files | ForEach-Object { Join-Path $stage $_ }) -DestinationPath $zip
Remove-Item -Recurse -Force $stage
Get-Item $target, $zip | ForEach-Object { '{0}  {1:N0} KB' -f $_.FullName, ($_.Length / 1KB) }
