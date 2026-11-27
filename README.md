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

You don't need anything else; the installer brings its own Python.

## Use

1. Put `.iso` files in the ISO folder (**Start menu > NTTW Netboot > ISO folder**).
2. Start **NTTW Netboot** and click **Yes** on the admin prompt.
3. Connect the other PC to the same network **with a cable**.
4. Turn it on, press its boot-menu key (**F12**, F11, F8 or Esc) and choose **Network / PXE**.
5. Pick your OS in the blue NTTW menu.

**Doesn't boot?** Turn off **Secure Boot** and turn on **Network boot / PXE** in the other PC's
BIOS/UEFI settings.

## Try it in VirtualBox first

Run **Start menu > NTTW Netboot > Create VirtualBox test PC**. This creates the VM
**NTTW Test PC**, which has no ISO attached and boots from the network. Start NTTW with the
command the script prints, then start the VM.

---

## Details

### What works

| ISO | How it boots |
|---|---|
| **Windows 10 / 11** | Setup starts over the network and reads its files from a share on your PC. When it asks for a login, use an account of **your PC** (`PCNAME\user`, or `MicrosoftAccount\you@example.com` with the account password, not a PIN). |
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
