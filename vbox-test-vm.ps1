# Creates a VirtualBox VM that installs its operating system from NTTW Netboot -
# a safe way to try NTTW before using it on a real PC. No ISO or USB is attached to the VM.
#
#   .\vbox-test-vm.ps1                      UEFI VM "NTTW Test PC" (4 GB RAM, 64 GB disk)
#   .\vbox-test-vm.ps1 -Firmware bios       legacy BIOS VM
#   .\vbox-test-vm.ps1 -Start               create and start it right away
param(
    [string]$Name = 'NTTW Test PC',
    [ValidateSet('efi', 'bios')][string]$Firmware = 'efi',
    [int]$MemoryMB = 4096,
    [int]$Cpus = 2,
    [int]$DiskGB = 64,
    [switch]$Start
)
$ErrorActionPreference = 'Stop'

$vb = @("$env:VBOX_MSI_INSTALL_PATH\VBoxManage.exe", "$env:ProgramFiles\Oracle\VirtualBox\VBoxManage.exe") |
    Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $vb) {
    Write-Host 'VirtualBox is not installed. Get it from https://www.virtualbox.org/wiki/Downloads' -ForegroundColor Red
    exit 1
}
function VBox {
    # VBoxManage writes progress bars to stderr; judge success by the exit code only.
    $ErrorActionPreference = 'Continue'
    $out = & $vb @args 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE) { throw "VBoxManage $($args[0]) failed: $($out -join ' ')" }
    $out
}

if ((VBox list vms) -match [regex]::Escape("`"$Name`"")) {
    Write-Host "A VM called '$Name' already exists. Start it from VirtualBox, or pick another -Name." -ForegroundColor Yellow
    exit 1
}

# --- Host-only network: the VM and this PC talk over it, isolated from your LAN ----------
function Get-HostOnly {
    $cur = @{}; $list = @()
    foreach ($line in (VBox list hostonlyifs)) {
        if ($line -match '^Name:\s+(.+)$') { $cur = @{ Name = $Matches[1].Trim() }; $list += $cur }
        elseif ($line -match '^IPAddress:\s+(.+)$') { $cur.IP = $Matches[1].Trim() }
        elseif ($line -match '^Status:\s+(.+)$') { $cur.Status = $Matches[1].Trim() }
    }
    $list | Where-Object { $_.Status -eq 'Up' } | Select-Object -First 1
}
$hostOnly = Get-HostOnly
if (-not $hostOnly) {
    Write-Host 'Creating a VirtualBox host-only network (Windows may ask for permission)...'
    VBox hostonlyif create | Out-Null
    $hostOnly = Get-HostOnly
    if (-not $hostOnly) { throw 'Could not create a host-only network. Create one in VirtualBox > Network Manager.' }
}
$dhcpOn = $false
$dhcp = (VBox list dhcpservers) -join "`n"
foreach ($block in ($dhcp -split "(?m)^(?=NetworkName:)")) {
    if ($block -match [regex]::Escape($hostOnly.Name) -and $block -match '(?m)^Enabled:\s+Yes') { $dhcpOn = $true }
}

# --- The VM -------------------------------------------------------------------------------
Write-Host "Creating VM '$Name' ($Firmware, $MemoryMB MB RAM, $DiskGB GB disk)..."
VBox createvm --name $Name --ostype Other_64 --register | Out-Null
$common = @('--memory', $MemoryMB, '--cpus', $Cpus, '--firmware', $Firmware,
    '--graphicscontroller', 'vmsvga', '--vram', 128, '--usbohci', 'on', '--mouse', 'usbtablet',
    '--boot1', 'net', '--boot2', 'disk', '--boot3', 'none', '--boot4', 'none',
    '--nic1', 'hostonly', '--hostonlyadapter1', $hostOnly.Name)
if ($Firmware -eq 'efi') {
    # VirtualBox UEFI can only network-boot from virtio-net; Windows Setup needs the Intel NIC.
    # The NAT card gives installers internet access (Arch, for example, downloads its packages).
    VBox modifyvm $Name @common --nictype1 virtio `
        --nic2 hostonly --hostonlyadapter2 $hostOnly.Name --nictype2 82540EM `
        --nic3 nat --nictype3 82540EM --tpm-type 2.0 | Out-Null
} else {
    VBox modifyvm $Name @common --nictype1 82540EM --nic2 nat --nictype2 82540EM | Out-Null
}
$cfg = (VBox showvminfo $Name --machinereadable) -join "`n"
$vmDir = Split-Path -Parent ([regex]::Match($cfg, '(?m)^CfgFile="(.+)"$').Groups[1].Value -replace '\\\\', '\')
$disk = Join-Path $vmDir "$Name.vdi"
VBox storagectl $Name --name SATA --add sata --controller IntelAhci --portcount 2 | Out-Null
VBox createmedium disk --filename $disk --size ($DiskGB * 1024) --format VDI | Out-Null
VBox storageattach $Name --storagectl SATA --port 0 --device 0 --type hdd --medium $disk | Out-Null

$serveArgs = "--ip $($hostOnly.IP)" + $(if ($dhcpOn) { '' } else { ' --full-dhcp' })
Write-Host ''
Write-Host "Done. VM '$Name' boots from the network first, then from its own disk." -ForegroundColor Green
Write-Host ''
Write-Host 'To try it:'
Write-Host "  1. Start NTTW for the VM network:   start.bat $serveArgs"
Write-Host "  2. Start the VM '$Name' in VirtualBox and pick an entry in the NTTW menu."
Write-Host '     After installing, let the menu time out (or choose "Boot from the local disk").'
if ($Start) { VBox startvm $Name | Out-Null }
