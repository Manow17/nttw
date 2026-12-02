# NTTW Netboot

**Install Windows or Linux on a PC without a USB stick.** Your Windows PC serves the installer
over the network, and the other PC starts it from its network card.

## Install

1. Download **[NTTW-Netboot-Setup.exe](https://github.com/Manow17/nttw/releases/latest/download/NTTW-Netboot-Setup.exe)** and run it.
   (If Windows says "Windows protected your PC", click **More info > Run anyway**.)

Or paste this into PowerShell:

```powershell
irm https://raw.githubusercontent.com/Manow17/nttw/main/install.ps1 | iex
```

You don't need anything else; the installer brings its own Python. When it finishes, the
NTTW app opens.

## Use

1. Open **NTTW Netboot** and click **Yes** when Windows asks.
2. Click the operating system you want: **Ubuntu**, **Linux Mint**, **Debian**, **Arch Linux**, or
   **Windows 11**. NTTW downloads it (checked against the official checksum) and prepares it.
   ISO files already in your Downloads folder show up too.
3. When the app says **ready**, connect the other PC to your network **with a cable**. Turn it
   on, tap its boot-menu key (**F12**, F11, F10, F8 or Esc), and choose **Network / PXE**.
4. The other PC starts the installer by itself, once. After the install, it boots its own disk,
   even if it starts from the network again.

**Arch Linux** starts on a text screen: type `archinstall` and answer its questions. The other
PC needs internet during the install, so plug its cable into your router.

### Keep Windows (dual boot)

To install Arch **next to** Windows, tick **Keep Windows on the other PC (dual boot)** on the Arch
card.

1. **On the other PC, in Windows:** right-click Start, open **Disk Management**, right-click **C:**,
   choose **Shrink Volume**, enter **50000**, and click **Shrink**.
2. Network-boot it as usual. The installer asks for a user name and password, shows what it will
   do, and waits for you to type **YES**.
3. After the restart, a menu lets you pick **Arch Linux** or **Windows**, and it remembers your last
   choice.

What it promises:
- **Free space only:** it installs only into the free space, and never deletes, moves, or formats
  a Windows partition.
- **Windows' EFI partition:** it reuses it without formatting, and adds its own files next to
  Windows'.
- **Refuses rather than guesses:** without Windows or enough free space, it stops and changes
  nothing.

Tested in VirtualBox on a real Windows 11 install. Every Windows partition and boot file was
byte-for-byte identical afterwards, and both systems started from the menu.

**Doesn't boot?** Turn off **Secure Boot** and turn on **Network boot / PXE** in the other PC's
BIOS/UEFI settings.

For Windows 11, Microsoft only allows downloads from its website. Click **Get it from
Microsoft** in the app, download the ISO, and NTTW picks it up from your Downloads folder.
Windows Setup then connects to your PC by itself, through a limited account that NTTW enables
only while it runs.

## Try it in VirtualBox first

Run **Start menu > NTTW Netboot > Create VirtualBox test PC**, then start the VM **NTTW Test PC**
in VirtualBox. NTTW serves every network adapter at once, including VirtualBox's, so the VM
boots the OS you picked.

---

## Details

### What works

| ISO | How it boots |
|---|---|
| **Windows 10 / 11** | Setup starts over the network and reads its files from a read-only share on your PC. It signs in with the limited `NTTW-Installer` account, which gets a new password every run and is disabled when NTTW stops. The first time, NTTW copies the ISO's contents (about 8 GB). |
| **Ubuntu, Mint, Pop!_OS, Zorin...** | The ISO is loaded into RAM, so the PC needs more RAM than the ISO size. |
| **Debian Live, Kali, Arch, Fedora, Rocky, Alma** | Each boots with its own network method. |
| **Other ISOs** | Shown to the PC as a CD drive. Works for many, not all. |
| **netboot.xyz** (menu entry) | Hundreds of Linux installers and tools straight from the internet. |

### Networks

* **Normal network with a router (default):** NTTW only adds boot information, and your router
  keeps handing out addresses. Nothing to configure.
* **Direct cable between two PCs:** start with `start.bat --full-dhcp`. Don't use this on a
  network that has a router.
* **Your own DHCP server:** use `--no-dhcp` and point next-server/filename at this PC
  (`undionly.kpxe` for BIOS, `snponly.efi` for UEFI, `http://<ip>:8080/boot.ipxe` for iPXE).

### Options

`start.bat` (or `start.ps1`) passes its options on to `netboot.py serve`:

| Option | Meaning |
|---|---|
| `--ip 192.168.1.20` | Which network adapter to serve on, if the PC has several. |
| `--full-dhcp` | Also hand out IP addresses (direct cable only). |
| `--no-dhcp` | No DHCP at all. |
| `--efi ipxe` | Use iPXE's own network drivers on UEFI, if the default doesn't work. |
| `--timeout 30` | Seconds before the menu boots the local disk. |
| `--http-port 8080`, `--share NTTW` | HTTP port and Windows share name. |

### Troubleshooting

* **"No boot filename received" / PXE-E53:** NTTW isn't running or can't be reached. Check the
  IP it shows; use `--ip` if the PC has several network adapters.
* **"could not open a network port":** another DHCP/TFTP program is running (mobile hotspot,
  Tftpd64, WDS).
* **Windows Setup can't reach the share:** use a password, not a PIN, and an account of your PC.
* **VirtualBox UEFI VMs:** the network adapter must be **virtio-net** (`vbox-test-vm.ps1` sets
  this up).

### How it works

`netboot.py` (Python standard library only) runs a proxyDHCP server, a TFTP server and an
HTTP server. Clients get iPXE, then an iPXE menu built from the ISOs in `isos`. Windows boots
via wimboot, Linux via its kernel and initrd, and other ISOs via iPXE `sanboot`. The boot loaders
(iPXE, wimboot, netboot.xyz) are downloaded from their official sites at install time.

### Uninstall

Use **Settings > Apps > NTTW Netboot > Uninstall**. It removes the program, the firewall rules
and the share, and asks before deleting your ISOs.

### Build the installer

```powershell
.\build-setup.ps1    # creates dist\NTTW-Netboot-Setup.exe and dist\NTTW-Netboot.zip
```

MIT license.
