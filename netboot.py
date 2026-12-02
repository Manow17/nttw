#!/usr/bin/env python3
"""
NTTW Netboot - install operating systems over the network instead of a USB stick.

Run this on one computer (the "server"). Other computers on the same network
boot from their network card (PXE / UEFI network boot) and get a menu of every
ISO you dropped into the `isos` folder, plus netboot.xyz (hundreds of Linux
distributions and tools straight from the internet).

It contains, in one file and using only the Python standard library:
  * a proxyDHCP server  - adds boot info next to your router's DHCP (no router changes)
  * an optional full DHCP server - for a direct cable between two computers
  * a TFTP server       - hands out the iPXE boot loader
  * an HTTP server      - serves the boot menu, kernels and ISOs (with range requests)
  * an ISO inspector    - detects Windows / Ubuntu / Debian / Arch / Fedora ISOs and
                          prepares the right network-boot method for each

Usage:
  python netboot.py serve            start everything (downloads boot loaders on first run)
  python netboot.py setup [--force]  only download the boot loaders
  python netboot.py scan             only inspect the ISOs in the isos folder
  python netboot.py menu             print the generated iPXE menu
"""

from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.3"
CACHE_VERSION = "1.0"   # bump only when prepared ISO data must be rebuilt
ROOT = Path(__file__).resolve().parent
ISO_DIR = ROOT / "isos"
DATA = ROOT / "data"
BOOT_DIR = DATA / "boot"        # boot loaders (TFTP root, also /boot over HTTP)
CACHE_DIR = DATA / "cache"      # kernels/initrds extracted from ISOs
WIN_DIR = DATA / "windows"      # extracted Windows installers (also shared over SMB)
IS_WINDOWS = os.name == "nt"

# Official boot loader builds. Files are fetched by `setup` (or the first `serve`).
DOWNLOADS = {
    "undionly.kpxe": "https://boot.ipxe.org/undionly.kpxe",                  # BIOS PXE
    "snponly.efi": "https://boot.ipxe.org/x86_64-efi/snponly.efi",           # UEFI x64 (firmware NIC driver)
    "ipxe.efi": "https://boot.ipxe.org/x86_64-efi/ipxe.efi",                 # UEFI x64 (iPXE NIC drivers)
    "snponly-arm64.efi": "https://boot.ipxe.org/arm64-efi/snponly.efi",      # UEFI ARM64
    "wimboot": "https://github.com/ipxe/wimboot/releases/latest/download/wimboot",  # Windows PE loader
    # Online catalogue for BIOS. On UEFI the menu loads netboot.xyz's script into the running
    # iPXE instead: a second iPXE binary would take over the NIC driver and break the first.
    "netboot.xyz.lkrn": "https://boot.netboot.xyz/ipxe/netboot.xyz.lkrn",
}
REQUIRED = ("undionly.kpxe", "snponly.efi")


# --------------------------------------------------------------------------- utils

_log_lock = threading.Lock()


def log(tag: str, msg: str) -> None:
    with _log_lock:
        print(f"{time.strftime('%H:%M:%S')} [{tag:<5}] {msg}", flush=True)


EVENTS: list[dict] = []          # recent client activity, shown in the app
_events_lock = threading.Lock()
_last_event: dict[str, float] = {}


def event(who: str, text: str, dedupe: float = 20) -> None:
    """Record something a network-booting PC did (deduplicated, newest last)."""
    key, now = f"{who}|{text}", time.time()
    with _events_lock:
        if now - _last_event.get(key, 0) < dedupe:
            return
        _last_event[key] = now
        EVENTS.append({"t": now, "who": who, "text": text})
        del EVENTS[:-60]


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def detect_ip() -> str:
    """The IPv4 address of the interface that holds the default route."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))   # no packet is sent for UDP connect
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def all_ips() -> list[str]:
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    ips.discard("127.0.0.1")
    return sorted(ips)


def slugify(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()
    return s[:60] or "image"


def url_path(rel: str) -> str:
    return urllib.parse.quote(rel.replace("\\", "/"), safe="/")


def ci_path(root: Path, *parts: str) -> Path | None:
    """Case-insensitive path lookup (ISO contents vary in case between tools)."""
    cur = root
    for part in parts:
        direct = cur / part
        if direct.exists():
            cur = direct
            continue
        try:
            match = next((c for c in cur.iterdir() if c.name.lower() == part.lower()), None)
        except OSError:
            return None
        if match is None:
            return None
        cur = match
    return cur


def guess_os(name: str) -> str:
    n = name.lower()
    for key, label in (("win", "Windows"), ("ubuntu", "Ubuntu"), ("mint", "Linux Mint"), ("debian", "Debian"),
                       ("fedora", "Fedora"), ("kali", "Kali Linux"), ("arch", "Arch Linux"), ("pop", "Pop!_OS"),
                       ("zorin", "Zorin OS"), ("manjaro", "Manjaro"), ("opensuse", "openSUSE")):
        if key in n:
            return label
    return "Operating system"


def pretty(iso_name: str) -> str:
    stem = re.sub(r"\.iso$", "", iso_name, flags=re.I)
    os_name = guess_os(stem)
    ver = re.search(r"(\d+(?:\.\d+)+|\d{2,})", stem)
    if os_name == "Windows":
        os_name = "Windows 11" if "11" in stem else ("Windows 10" if "10" in stem else "Windows")
        return os_name
    return f"{os_name} {ver.group(1)}" if ver and os_name != "Operating system" else stem


def safe_join(base: Path, rel: str) -> Path | None:
    """Join a client supplied path under base, refusing anything that escapes it."""
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." or ":" in p for p in parts):
        return None
    path = base.joinpath(*parts) if parts else base
    try:
        path.resolve().relative_to(base.resolve())
    except ValueError:
        return None
    return path


# --------------------------------------------------------------------------- setup

def download_boot_files(force: bool = False) -> bool:
    BOOT_DIR.mkdir(parents=True, exist_ok=True)
    ok = True
    for name, url in DOWNLOADS.items():
        dest = BOOT_DIR / name
        if dest.exists() and dest.stat().st_size > 0 and not force:
            continue
        log("SETUP", f"downloading {name} from {url}")
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"nttw-netboot/{VERSION}"})
            with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            head = tmp.read_bytes()[:64].lstrip().lower()
            if tmp.stat().st_size < 4096 or head.startswith((b"<!doctype", b"<html")):
                raise ValueError("server did not return a boot file")
            tmp.replace(dest)
            log("SETUP", f"  ok, {human(dest.stat().st_size)}")
        except Exception as e:  # noqa: BLE001 - report and continue with the others
            tmp.unlink(missing_ok=True)
            log("SETUP", f"  FAILED: {e}")
            if name in REQUIRED:
                ok = False
    return ok


# --------------------------------------------------------------------------- ISOs

@contextmanager
def open_iso(iso: Path):
    """Yield a directory containing the ISO's files (mounted on Windows, extracted elsewhere)."""
    if IS_WINDOWS:
        p = str(iso).replace("'", "''")
        script = (
            f"$p = '{p}'; $was = (Get-DiskImage -ImagePath $p -ErrorAction SilentlyContinue).Attached;"
            "if (-not $was) { Mount-DiskImage -ImagePath $p -StorageType ISO -Access ReadOnly | Out-Null };"
            "$l = $null; for ($n = 0; $n -lt 40 -and -not $l; $n++) {"
            " $l = (Get-DiskImage -ImagePath $p | Get-Volume).DriveLetter; if (-not $l) { Start-Sleep -Milliseconds 250 } };"
            "Write-Output \"$([bool]$was)|$l\""
        )
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, text=True, timeout=120)
        line = (out.stdout.strip().splitlines() or [""])[-1]
        was_attached, _, letter = line.partition("|")
        if not letter.strip():
            raise RuntimeError(f"could not mount ISO: {out.stderr.strip() or out.stdout.strip()}")
        try:
            yield Path(f"{letter.strip()}:\\")
        finally:
            if was_attached != "True":
                subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                                f"Dismount-DiskImage -ImagePath '{p}' | Out-Null"],
                               capture_output=True, timeout=120)
    else:
        sevenz = shutil.which("7z") or shutil.which("7zz") or shutil.which("7za")
        if not sevenz:
            raise RuntimeError("install 7-Zip (7z) so ISOs can be inspected on this OS")
        tmp = Path(tempfile.mkdtemp(prefix="nttw-iso-"))
        try:
            subprocess.run([sevenz, "x", "-y", f"-o{tmp}", str(iso)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            yield tmp
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def detect(root: Path) -> dict:
    """Work out how an ISO can be booted over the network."""
    f = lambda *p: ci_path(root, *p)  # noqa: E731

    wim, sdi = f("sources", "boot.wim"), f("boot", "boot.sdi")
    bcd = f("boot", "bcd") or f("efi", "microsoft", "boot", "bcd")
    if wim and sdi and bcd and (f("setup.exe") or f("sources", "setup.exe")):
        rel = lambda p: p.relative_to(root).as_posix()  # noqa: E731
        return {"type": "windows", "kind": "Windows installer",
                "wim": rel(wim), "sdi": rel(sdi), "bcd": rel(bcd)}

    casper = f("casper")
    if casper and casper.is_dir():
        kernel = next((p for n in ("vmlinuz", "vmlinuz.efi", "hwe-vmlinuz") if (p := ci_path(casper, n))), None)
        initrd = next((p for n in ("initrd", "initrd.lz", "initrd.gz", "initrd.img", "hwe-initrd")
                       if (p := ci_path(casper, n))), None)
        if kernel and initrd:
            return {"type": "casper", "kind": "Ubuntu-family live (loads ISO into RAM)",
                    "copy": [kernel, initrd], "kernel": kernel.name, "initrds": [initrd.name],
                    "args": "boot=casper netboot=url url={iso} ip=dhcp cloud-config-url=/dev/null"}

    live = f("live")
    if live and live.is_dir():
        kernels = sorted(p for p in live.iterdir() if p.name.lower().startswith("vmlinuz"))
        initrds = sorted(p for p in live.iterdir() if p.name.lower().startswith("initrd"))
        squash = ci_path(live, "filesystem.squashfs")
        if kernels and initrds and squash:
            return {"type": "debian-live", "kind": "Debian-family live (Debian, Kali, ...)",
                    "copy": [kernels[-1], initrds[-1], squash],
                    "kernel": kernels[-1].name, "initrds": [initrds[-1].name],
                    "args": "boot=live components fetch={cache}/filesystem.squashfs ip=dhcp"}

    arch_kernel = f("arch", "boot", "x86_64", "vmlinuz-linux")
    if arch_kernel:
        boot = arch_kernel.parent
        initrds = [n for n in ("intel-ucode.img", "amd-ucode.img") if ci_path(boot.parent, n)]
        initrds = [f"arch/boot/{n}" for n in initrds] + ["arch/boot/x86_64/initramfs-linux.img"]
        return {"type": "arch", "kind": "Arch Linux live",
                "copy_tree": "arch", "kernel": "arch/boot/x86_64/vmlinuz-linux", "initrds": initrds,
                # BOOTIF (filled in by iPXE) makes Arch use the network card it booted from.
                "args": "archisobasedir=arch archiso_http_srv={cache}/ ip=dhcp BOOTIF=01-${{netX/mac:hexhyp}}"}

    px, pxi = f("images", "pxeboot", "vmlinuz"), f("images", "pxeboot", "initrd.img")
    if px and pxi:
        if f("images", "install.img") or f("repodata") or f("BaseOS"):
            return {"type": "rhel-install", "kind": "Fedora/RHEL-family installer",
                    "copy_tree": ".", "kernel": "tree/images/pxeboot/vmlinuz",
                    "initrds": ["tree/images/pxeboot/initrd.img"],
                    "args": "inst.repo={cache}/tree ip=dhcp"}
        if f("LiveOS", "squashfs.img"):
            return {"type": "rhel-live", "kind": "Fedora-family live (loads ISO into RAM)",
                    "copy": [px, pxi], "kernel": "vmlinuz", "initrds": ["initrd.img"],
                    "args": "root=live:{iso} rd.live.image rd.neednet=1 ip=dhcp"}

    return {"type": "sanboot", "kind": "generic ISO (emulated CD, works for many but not all)"}


def copy_tree(src: Path, dst: Path, label: str, progress=None) -> None:
    files = []
    for dirpath, _dirs, names in os.walk(src):
        for n in names:
            p = Path(dirpath) / n
            try:
                files.append((p, p.stat().st_size))
            except OSError:
                pass
    total = sum(s for _, s in files) or 1
    done, last = 0, 0.0
    for p, size in files:
        out = dst / p.relative_to(src)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "rb") as fi, open(out, "wb") as fo:
            while chunk := fi.read(8 << 20):
                fo.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
                if time.time() - last > 3:
                    last = time.time()
                    log("ISO", f"  {label}: copying {human(done)} / {human(total)} ({done * 100 // total}%)")
    log("ISO", f"  {label}: copied {human(done)}")


class Library:
    """Keeps the list of bootable entries in sync with the isos folder."""

    SETTINGS = DATA / "settings.json"

    def __init__(self) -> None:
        self.entries: dict[str, dict] = {}
        self.busy: str | None = None
        self.progress: float | None = None      # 0..1 while copying a big ISO
        self.trusted: set[str] = set()          # ISOs the app placed itself (known to be complete)
        self.lock = threading.Lock()
        self.scan_lock = threading.Lock()
        self.client_mac: dict[str, str] = {}    # client IP -> MAC, learned from /menu.ipxe?mac=
        try:
            saved = json.loads(self.SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        self.default_iso: str | None = saved.get("default_iso")
        # PCs (by MAC) that already started the selected OS once. They then boot their own disk
        # by default, so a freshly installed PC never loops back into the installer.
        self.started: dict[str, str] = saved.get("started", {})
        self.options: dict[str, bool] = saved.get("options", {})   # e.g. {"arch_dualboot": True}

    def _save(self) -> None:
        DATA.mkdir(parents=True, exist_ok=True)
        self.SETTINGS.write_text(json.dumps({"default_iso": self.default_iso, "started": self.started,
                                             "options": self.options}), encoding="utf-8")

    def set_option(self, name: str, value: bool) -> None:
        self.options[name] = bool(value)
        self.started = {}            # the install method changed: every PC gets it once again
        self._save()

    def set_default(self, iso_name: str | None) -> None:
        """The ISO that network-booting PCs start automatically (once per PC, after a countdown)."""
        self.default_iso = iso_name
        self.started = {}            # a new choice: every PC gets it once again
        self._save()

    def already_started(self, mac: str | None) -> bool:
        return bool(mac) and self.started.get(mac) == self.default_iso

    def mark_started(self, client_ip: str, iso_name: str) -> None:
        mac = self.client_mac.get(client_ip)
        if mac and iso_name == self.default_iso and self.started.get(mac) != iso_name:
            self.started[mac] = iso_name
            self._save()

    def default_entry(self) -> dict | None:
        with self.lock:
            return next((e for e in self.entries.values() if e["iso"] == self.default_iso), None)

    def scan_now(self) -> None:
        threading.Thread(target=self.scan, daemon=True).start()

    def snapshot(self) -> list[dict]:
        with self.lock:
            return sorted(self.entries.values(), key=lambda e: e["label"].lower())

    def get(self, entry_id: str) -> dict | None:
        with self.lock:
            return self.entries.get(entry_id)

    def scan(self) -> None:
        with self.scan_lock:
            self._scan()

    def _scan(self) -> None:
        ISO_DIR.mkdir(exist_ok=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        isos = sorted(p for p in ISO_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".iso")
        wanted: dict[str, Path] = {}
        for iso in isos:
            base = slugify(iso.stem)
            eid, n = base, 2
            while eid in wanted:
                eid, n = f"{base}-{n}", n + 1
            wanted[eid] = iso

        for eid, iso in wanted.items():
            st = iso.stat()
            meta_file = CACHE_DIR / eid / "entry.json"
            entry = None
            if meta_file.exists():
                try:
                    entry = json.loads(meta_file.read_text(encoding="utf-8"))
                    if entry.get("iso") != iso.name or entry.get("size") != st.st_size \
                            or entry.get("mtime") != int(st.st_mtime) or entry.get("version") != CACHE_VERSION:
                        entry = None
                except (OSError, ValueError):
                    entry = None
            if entry is None:
                if time.time() - st.st_mtime < 10 and iso.name not in self.trusted:
                    continue   # probably still being copied into the folder; next scan
                entry = self._prepare(eid, iso)
            if entry:
                with self.lock:
                    self.entries[eid] = entry

        with self.lock:
            for eid in [e for e in self.entries if e not in wanted]:
                log("ISO", f"removed {self.entries.pop(eid)['iso']}")
        for d in list(CACHE_DIR.iterdir()) + (list(WIN_DIR.iterdir()) if WIN_DIR.exists() else []):
            if d.is_dir() and d.name not in wanted:
                shutil.rmtree(d, ignore_errors=True)

    def _prepare(self, eid: str, iso: Path) -> dict | None:
        log("ISO", f"inspecting {iso.name} ...")
        self.busy, self.progress = iso.name, None
        prog = lambda done, total: setattr(self, "progress", done / total)  # noqa: E731
        cache = CACHE_DIR / eid
        try:
            shutil.rmtree(cache, ignore_errors=True)
            shutil.rmtree(WIN_DIR / eid, ignore_errors=True)
            cache.mkdir(parents=True)
            with open_iso(iso) as root:
                info = detect(root)
                log("ISO", f"  {iso.name}: {info['kind']}")
                for p in info.pop("copy", []):
                    shutil.copyfile(p, cache / p.name)
                if (sub := info.pop("copy_tree", None)) is not None:
                    src = root if sub == "." else ci_path(root, sub)
                    copy_tree(src, cache / ("tree" if sub == "." else sub), iso.name, prog)
                if info["type"] == "windows":
                    copy_tree(root, WIN_DIR / eid, iso.name, prog)
            st = iso.stat()
            entry = {"id": eid, "iso": iso.name, "label": iso.stem, "size": st.st_size,
                     "mtime": int(st.st_mtime), "version": CACHE_VERSION, **info}
            (cache / "entry.json").write_text(json.dumps(entry, indent=2), encoding="utf-8")
            log("ISO", f"  ready: {iso.name}")
            return entry
        except Exception as e:  # noqa: BLE001
            log("ISO", f"  could not prepare {iso.name}: {e}; offering it as a generic ISO")
            st = iso.stat()
            return {"id": eid, "iso": iso.name, "label": iso.stem, "size": st.st_size,
                    "mtime": int(st.st_mtime), "version": "fallback",
                    "type": "sanboot", "kind": "generic ISO (could not inspect)"}
        finally:
            self.busy, self.progress = None, None

    def watch(self, interval: float = 15) -> None:
        while True:
            try:
                self.scan()
            except Exception as e:  # noqa: BLE001
                log("ISO", f"scan error: {e}")
            time.sleep(interval)


# --------------------------------------------------------------------------- config

def usable_ips() -> list[str]:
    """All IPv4 addresses of this PC that a network-booting PC could reach, main one first."""
    ips = [detect_ip()] + all_ips()
    out = []
    for ip in ips:
        if ip not in out and not ip.startswith(("127.", "169.254.", "0.")):
            out.append(ip)
    return out


class Config:
    def __init__(self, args: argparse.Namespace) -> None:
        # Without --ip, serve on every network adapter at once (LAN, VirtualBox, ...).
        self.ips: list[str] = [args.ip] if args.ip else usable_ips()
        self.ip: str = self.ips[0]
        if args.full_dhcp and not args.ip:
            raise SystemExit("--full-dhcp needs --ip (the adapter of the direct cable)")
        self.auto_timeout: int = 10      # seconds before the selected OS starts by itself
        self.win_creds = None            # callable -> (user, password) for the Windows share, set by the app
        self.http_port: int = args.http_port
        self.dhcp_mode: str = "off" if args.no_dhcp else ("full" if args.full_dhcp else "proxy")
        self.dhcp_port: int = args.dhcp_port
        self.proxy_port: int = args.proxy_port
        self.dhcp_reply_port: int = args.dhcp_reply_port
        self.tftp_port: int = args.tftp_port
        self.efi_loader: str = "ipxe.efi" if args.efi == "ipxe" else "snponly.efi"
        self.menu_timeout: int = args.timeout
        self.share: str = args.share
        self.hostname: str = socket.gethostname()
        net = ipaddress.ip_network(f"{self.ip}/{args.netmask}", strict=False)
        self.netmask = str(net.netmask)
        self.pool: list[str] = []
        if self.dhcp_mode == "full":
            start, end = (ipaddress.ip_address(x) for x in args.pool.split("-")) if args.pool else (
                net.network_address + 100, min(net.network_address + 199, net.broadcast_address - 1))
            self.pool = [str(ipaddress.ip_address(i)) for i in range(int(start), int(end) + 1)
                         if str(ipaddress.ip_address(i)) != self.ip]

    def url(self, ip: str | None = None) -> str:
        return f"http://{ip or self.ip}" + ("" if self.http_port == 80 else f":{self.http_port}")

    @property
    def server_url(self) -> str:
        return self.url()


# --------------------------------------------------------------------------- iPXE menu

def boot_stub(cfg: Config, ip: str | None = None) -> str:
    """First script a PC fetches: it asks for the real menu and says which PC it is."""
    s = cfg.url(ip)
    return "\n".join(["#!ipxe", f"chain --replace --autofree {s}/menu.ipxe?mac=${{netX/mac:hexhyp}} || "
                      f"chain --replace --autofree {s}/menu.ipxe", ""])


def render_menu(cfg: Config, lib: Library, ip: str | None = None, mac: str | None = None) -> str:
    s = cfg.url(ip)
    entries = lib.snapshot()
    chosen = lib.default_entry()
    done = chosen is not None and lib.already_started(mac)
    dual = bool(lib.options.get("arch_dualboot"))

    def name(e: dict) -> str:
        return pretty(e["iso"]) + (" (keep Windows)" if dual and e["type"] == "arch" else "")
    if chosen and not done:
        default, timeout = f"e_{chosen['id']}", cfg.auto_timeout
    else:
        default, timeout = "local", (cfg.auto_timeout if done else cfg.menu_timeout)
    L = ["#!ipxe", f"set server {s}", "", ":start", f"menu NTTW network installer  ({cfg.hostname})"]
    if chosen and not done:
        L.append(f"item --gap --  Starting {name(chosen)} in {timeout} seconds - or pick something else")
    elif done:
        L.append(f"item --gap --  Done once on this PC: starting its own disk in {timeout} s")
        L.append(f"item --gap --  (to start {name(chosen)} again, pick it below)")
    if entries:
        L.append("item --gap --  ---- Ready to install ----")
        for e in entries:
            L.append(f"item e_{e['id']} {name(e)}  [{e['kind'].split(' (')[0]}]")
    else:
        L.append("item --gap --  (nothing to install yet - choose an OS in the NTTW app)")
    if lib.busy:
        L.append(f"item --gap --  (still preparing {lib.busy} - choose Refresh in a minute)")
    L += ["item --gap --  ---- From the internet ----",
          "item netbootxyz netboot.xyz - hundreds of Linux/BSD installers and tools",
          "item --gap --  ---- Other ----",
          "item refresh Refresh this menu",
          "item local Boot from the local disk",
          "item shell iPXE command line",
          "item reboot Reboot",
          f"choose --timeout {timeout * 1000} --default {default} target || goto {default}",
          "goto ${target}", ""]

    for e in entries:
        eid = e["id"]
        L += [f":e_{eid}", "imgfree", f"echo Starting {name(e)} ..."]
        if e["type"] == "windows":
            w = f"{s}/windows/{eid}"
            # wimboot: UEFI uses the image name (--name); BIOS builds a CPIO archive whose
            # file names come from the image command line (the trailing word). Give both.
            files = [("winpeshl.ini", f"{s}/winpe/winpeshl.ini"),
                     ("install.cmd", f"{s}/winpe/install-{eid}.cmd"),
                     ("BCD", f"{w}/{url_path(e['bcd'])}"),
                     ("boot.sdi", f"{w}/{url_path(e['sdi'])}"),
                     ("boot.wim", f"{w}/{url_path(e['wim'])}")]
            L.append(f"kernel {s}/boot/wimboot || goto failed")
            L += [f"initrd --name {n} {u} {n} || goto failed" for n, u in files]
        elif e["type"] == "sanboot":
            L.append(f"sanboot --no-describe {s}/iso/{eid}.iso || goto failed")
        else:
            cache = f"{s}/cache/{eid}"
            args = e["args"].format(iso=f"{s}/iso/{eid}.iso", cache=cache)
            if dual and e["type"] == "arch":
                # archiso downloads and runs this on its first console: the safe dual-boot installer
                args += f" script={s}/scripts/arch-dualboot.sh"
            names = " ".join(f"initrd={Path(i).name}" for i in e["initrds"])
            L.append(f"kernel {cache}/{url_path(e['kernel'])} {names} {args} || goto failed")
            L += [f"initrd --name {Path(i).name} {cache}/{url_path(i)} || goto failed" for i in e["initrds"]]
        L += ["boot || goto failed", ""]

    L += [":netbootxyz",
          "iseq ${platform} efi && goto nbx_efi ||",
          f"chain {s}/boot/netboot.xyz.lkrn || chain --autofree http://boot.netboot.xyz || goto failed",
          "goto start",
          ":nbx_efi",
          "chain --autofree https://boot.netboot.xyz || chain --autofree http://boot.netboot.xyz || goto failed",
          "goto start", "",
          ":refresh", f"chain --replace --autofree {s}/menu.ipxe?mac=${{netX/mac:hexhyp}}", "",
          ":local", "echo Booting from local disk ...",
          "iseq ${platform} efi && exit 1 || sanboot --no-describe --drive 0x80 || goto failed", "",
          ":shell", "echo Type 'exit' to return to the menu.", "shell", "goto start", "",
          ":reboot", "reboot", "",
          ":failed", "echo", "echo Boot failed - see the message above. Press any key for the menu.",
          "prompt", "goto start", ""]
    return "\n".join(L)


def winpe_files(cfg: Config, entry_id: str, ip: str | None = None) -> tuple[str, str]:
    ini = '[LaunchApps]\r\n"install.cmd"\r\n'
    unc = f"\\\\{ip or cfg.ip}\\{cfg.share}"
    creds = cfg.win_creds() if cfg.win_creds else None
    head = [
        "@echo off",
        "title NTTW network install",
        "echo Starting the network ...",
        "wpeinit",
        "wpeutil WaitForNetwork >nul 2>&1",
        "ping -n 4 127.0.0.1 >nul",
        "set TRIES=0",
        ":connect",
        "echo.",
        f"echo Connecting to the Windows setup files on {unc}\\{entry_id} ...",
    ]
    if creds:
        # The app created a limited account that only exists while NTTW runs: no typing needed.
        user, password = creds
        login = [
            f"net use Z: {unc} /user:{cfg.hostname}\\{user} {password} >nul",
            "if errorlevel 1 (",
            "  set /a TRIES+=1",
            "  echo Could not connect yet - is NTTW still running? Trying again ...",
            "  ping -n 6 127.0.0.1 >nul",
            "  goto connect",
            ")",
        ]
    else:
        login = [
            f"echo Sign in with an account of the computer running NTTW ({cfg.hostname}):",
            f"echo    local account:      {cfg.hostname}\\YourName",
            "echo    Microsoft account:  MicrosoftAccount\\you@example.com  (its password, not a PIN)",
            "set NTTWUSER=",
            "set /p NTTWUSER=User name: ",
            "if not defined NTTWUSER goto connect",
            f"net use Z: {unc} /user:%NTTWUSER% *",
            "if errorlevel 1 (",
            "  echo Could not connect. Check the user name, password, the share and the firewall.",
            "  goto connect",
            ")",
        ]
    cmd = "\r\n".join(head + login + [
        "echo Starting Windows Setup ...",
        f"if exist Z:\\{entry_id}\\setup.exe (Z:\\{entry_id}\\setup.exe) else (Z:\\{entry_id}\\sources\\setup.exe)",
        "",
    ])
    return ini, cmd


# --------------------------------------------------------------------------- DHCP

MAGIC = b"\x63\x82\x53\x63"
DISCOVER, OFFER, REQUEST, DECLINE, ACK, NAK, RELEASE, INFORM = 1, 2, 3, 4, 5, 6, 7, 8
ARCH_NAMES = {0: "BIOS", 6: "UEFI x86", 7: "UEFI x64", 9: "UEFI x64", 10: "UEFI ARM32",
              11: "UEFI ARM64", 16: "UEFI x64 HTTP", 19: "UEFI ARM64 HTTP"}


def parse_dhcp(data: bytes) -> dict | None:
    if len(data) < 240 or data[236:240] != MAGIC:
        return None
    op, htype, hlen, _hops, xid, _secs, flags = struct.unpack("!BBBBIHH", data[:12])
    opts: dict[int, bytes] = {}
    i = 240
    while i < len(data):
        code = data[i]
        if code == 0:
            i += 1
            continue
        if code == 255 or i + 1 >= len(data):
            break
        ln = data[i + 1]
        opts[code] = opts.get(code, b"") + data[i + 2:i + 2 + ln]
        i += 2 + ln
    return {"op": op, "htype": htype, "hlen": hlen, "xid": xid, "flags": flags,
            "ciaddr": data[12:16], "giaddr": data[24:28], "chaddr": data[28:44],
            "mac": ":".join(f"{b:02x}" for b in data[28:28 + min(hlen, 16)]), "opts": opts}


def ipxe_has_http(opts: dict[int, bytes]) -> bool:
    """iPXE lists its compiled-in features in option 175; sub-option 0x13 means HTTP.
    Cut-down builds embedded in NIC/VM ROMs often lack it and must chain a full iPXE first."""
    data = opts.get(175)
    if data is None:
        return True   # user-class iPXE without feature list: assume a full build
    i = 0
    while i + 1 < len(data):
        if data[i] == 0x13:
            return True
        i += 2 + data[i + 1]
    return False


def build_dhcp(req: dict, msg_type: int, server_ip: str, yiaddr: str = "0.0.0.0",
               bootfile: str | None = None, options: list[tuple[int, bytes]] = ()) -> bytes:
    sip = socket.inet_aton(server_ip)
    pkt = struct.pack("!BBBBIHH", 2, req["htype"], req["hlen"], 0, req["xid"], 0, req["flags"])
    pkt += req["ciaddr"] + socket.inet_aton(yiaddr) + sip + req["giaddr"] + req["chaddr"]
    pkt += server_ip.encode().ljust(64, b"\0")
    fname = bootfile.encode() if bootfile and len(bootfile) < 128 else b""
    pkt += fname.ljust(128, b"\0") + MAGIC
    for code, val in [(53, bytes([msg_type])), (54, sip), *options]:
        for off in range(0, max(len(val), 1), 255):
            chunk = val[off:off + 255]
            pkt += bytes([code, len(chunk)]) + chunk
    pkt += b"\xff"
    return pkt.ljust(300, b"\0")


class DHCPServer:
    def __init__(self, cfg: Config, ip: str | None = None) -> None:
        self.cfg = cfg
        self.ip = ip or cfg.ip
        self.leases: dict[str, str] = {}
        self.lease_lock = threading.Lock()

    @staticmethod
    def _socket(ip: str, port: int) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if not IS_WINDOWS:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Windows delivers broadcasts to sockets bound to the interface address;
        # other systems need the wildcard address to receive them.
        s.bind((ip if IS_WINDOWS else "", port))
        return s

    def start(self) -> None:
        ports = [(self.cfg.dhcp_port, False)]
        if self.cfg.dhcp_mode == "proxy":
            ports.append((self.cfg.proxy_port, True))
        for port, is_proxy in ports:
            s = self._socket(self.ip, port)
            threading.Thread(target=self._loop, args=(s, is_proxy), daemon=True).start()

    def _loop(self, sock: socket.socket, is_proxy_port: bool) -> None:
        while True:
            try:
                data, addr = sock.recvfrom(4096)
                self.handle(sock, data, addr, is_proxy_port)
            except ConnectionResetError:
                continue   # Windows reports ICMP port-unreachable this way
            except Exception as e:  # noqa: BLE001
                log("DHCP", f"error: {e}")

    def choose_bootfile(self, req: dict) -> tuple[str | None, str]:
        opts = req["opts"]
        vendor = opts.get(60, b"")
        arch = struct.unpack("!H", opts[93][:2])[0] if len(opts.get(93, b"")) >= 2 else None
        if arch is None:
            m = re.search(rb"Arch:(\d{5})", vendor)
            arch = int(m.group(1)) if m else 0
        name = ARCH_NAMES.get(arch, f"arch {arch}")
        if b"iPXE" in opts.get(77, b"") or 175 in opts:
            if ipxe_has_http(opts):
                return f"{self.cfg.url(self.ip)}/boot.ipxe", f"{name}, iPXE running -> menu"
            name += ", built-in iPXE without HTTP"   # e.g. VirtualBox/vendor ROMs: chain full iPXE
        if vendor.startswith(b"HTTPClient"):
            loader = "snponly-arm64.efi" if arch in (18, 19) else self.cfg.efi_loader
            return f"{self.cfg.url(self.ip)}/boot/{loader}", f"{name} -> {loader} over HTTP"
        loader = {0: "undionly.kpxe", 7: self.cfg.efi_loader, 9: self.cfg.efi_loader,
                  11: "snponly-arm64.efi"}.get(arch)
        if loader is None:
            return None, name
        if not (BOOT_DIR / loader).exists():
            log("DHCP", f"warning: {loader} is missing - run `python netboot.py setup`")
        return loader, f"{name} -> {loader} over TFTP"

    def handle(self, sock: socket.socket, data: bytes, addr: tuple, is_proxy_port: bool) -> None:
        req = parse_dhcp(data)
        if not req or req["op"] != 1:
            return
        opts = req["opts"]
        mtype = opts.get(53, b"\0")[0]
        vendor = opts.get(60, b"")
        bootable = vendor.startswith((b"PXEClient", b"HTTPClient"))
        my_ip = socket.inet_aton(self.ip)
        yiaddr = "0.0.0.0"
        extra: list[tuple[int, bytes]] = []

        if self.cfg.dhcp_mode == "full" and not is_proxy_port:
            server_id = opts.get(54)
            if mtype == DISCOVER:
                yiaddr, reply = self._lease(req["mac"]), OFFER
            elif mtype == REQUEST and (server_id is None or server_id == my_ip):
                asked = opts.get(50) or req["ciaddr"]
                yiaddr = self._lease(req["mac"])
                if yiaddr is None or socket.inet_aton(yiaddr) != asked:
                    sock.sendto(build_dhcp(req, NAK, self.ip), self._dest(req, addr, False))
                    log("DHCP", f"{req['mac']} NAK")
                    return
                reply = ACK
            elif mtype == RELEASE:
                with self.lease_lock:
                    self.leases.pop(req["mac"], None)
                return
            else:
                return
            if yiaddr is None:
                log("DHCP", f"{req['mac']}: address pool is full")
                return
            extra += [(1, socket.inet_aton(self.cfg.netmask)), (51, struct.pack("!I", 3600)),
                      (58, struct.pack("!I", 1800)), (59, struct.pack("!I", 3150))]
        else:
            if not bootable:
                return
            if is_proxy_port:
                if mtype not in (REQUEST, INFORM):
                    return
                reply = ACK
            elif mtype == DISCOVER:
                reply = OFFER
            elif mtype == REQUEST and opts.get(54) == my_ip:
                reply = ACK
            else:
                return

        desc = ""
        if bootable:
            bootfile, desc = self.choose_bootfile(req)
            if bootfile is None:
                log("DHCP", f"{req['mac']}: unsupported client ({desc}), ignoring")
                if self.cfg.dhcp_mode != "full":
                    return
            else:
                extra.append((60, b"HTTPClient" if vendor.startswith(b"HTTPClient") else b"PXEClient"))
                if vendor.startswith(b"PXEClient"):
                    extra.append((43, b"\x06\x01\x08\xff"))   # PXE: skip discovery, use boot file
                if 97 in opts:
                    extra.append((97, opts[97]))             # echo client machine id
                extra += [(66, self.ip.encode()), (67, bootfile.encode())]
        else:
            bootfile = None

        pkt = build_dhcp(req, reply, self.ip, yiaddr, bootfile, extra)
        sock.sendto(pkt, self._dest(req, addr, is_proxy_port))
        what = {OFFER: "offer", ACK: "ack"}[reply]
        ipinfo = f" ip {yiaddr}" if yiaddr != "0.0.0.0" else ""
        log("DHCP", f"{req['mac']} {what}{ipinfo}" + (f" ({desc})" if desc else ""))
        if bootable and reply == OFFER and "menu" not in desc:
            event(req["mac"], f"started network boot ({desc.split(',')[0].split(' ->')[0]})")

    def _dest(self, req: dict, addr: tuple, is_proxy_port: bool) -> tuple:
        if is_proxy_port:
            return addr
        if req["giaddr"] != b"\0\0\0\0":
            return socket.inet_ntoa(req["giaddr"]), 67
        return "255.255.255.255", self.cfg.dhcp_reply_port

    def _lease(self, mac: str) -> str | None:
        with self.lease_lock:
            if mac in self.leases:
                return self.leases[mac]
            used = set(self.leases.values())
            free = next((ip for ip in self.cfg.pool if ip not in used), None)
            if free:
                self.leases[mac] = free
            return free


# --------------------------------------------------------------------------- TFTP

class TFTPAbort(Exception):
    pass


class TFTPServer:
    def __init__(self, cfg: Config, root: Path, ip: str | None = None) -> None:
        self.cfg, self.root, self.ip = cfg, root, ip or cfg.ip

    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind((self.ip, self.cfg.tftp_port))
        threading.Thread(target=self._loop, args=(s,), daemon=True).start()

    def _loop(self, sock: socket.socket) -> None:
        while True:
            try:
                data, addr = sock.recvfrom(2048)
            except ConnectionResetError:
                continue
            if data[:2] == b"\x00\x01":
                threading.Thread(target=self._transfer, args=(data, addr), daemon=True).start()

    @staticmethod
    def _error(sock: socket.socket, addr: tuple, code: int, msg: str) -> None:
        sock.sendto(struct.pack("!HH", 5, code) + msg.encode() + b"\0", addr)

    def _transfer(self, pkt: bytes, client: tuple) -> None:
        parts = pkt[2:].split(b"\0")
        if len(parts) < 2:
            return
        filename = parts[0].decode("ascii", "replace")
        opts = {parts[i].decode("ascii", "replace").lower(): parts[i + 1].decode("ascii", "replace")
                for i in range(2, len(parts) - 1, 2) if parts[i]}
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((self.ip, 0))
        try:
            path = safe_join(self.root, filename)
            if path is None or not path.is_file():
                # iPXE probes autoexec.ipxe, netboot.xyz probes local-vars.ipxe; both are optional
                if not filename.endswith(("autoexec.ipxe", "local-vars.ipxe")):
                    log("TFTP", f"{client[0]} {filename}: not found")
                self._error(sock, client, 1, "File not found")
                return
            size = path.stat().st_size
            blksize, timeout, oack = 512, 2.0, []
            if "blksize" in opts:
                try:
                    blksize = max(8, min(int(opts["blksize"]), 1468))
                    oack.append(("blksize", str(blksize)))
                except ValueError:
                    pass
            if "tsize" in opts:
                oack.append(("tsize", str(size)))
            if "timeout" in opts:
                try:
                    timeout = float(max(1, min(int(opts["timeout"]), 255)))
                    oack.append(("timeout", str(int(timeout))))
                except ValueError:
                    pass
            with open(path, "rb") as f:
                if oack:
                    body = b"".join(k.encode() + b"\0" + v.encode() + b"\0" for k, v in oack)
                    try:
                        self._send(sock, client, struct.pack("!H", 6) + body, 0, timeout)
                    except TFTPAbort:
                        return   # PXE ROMs often ask only for the size, then abort: normal
                block, sent = 1, 0
                while True:
                    chunk = f.read(blksize)
                    self._send(sock, client, struct.pack("!HH", 3, block & 0xFFFF) + chunk,
                               block & 0xFFFF, timeout)
                    sent += len(chunk)
                    if len(chunk) < blksize:
                        break
                    block += 1
            log("TFTP", f"{client[0]} {filename}: sent {human(sent)}")
            event(client[0], "received the NTTW boot loader")
        except TFTPAbort as e:
            log("TFTP", f"{client[0]} {filename}: client aborted ({e})")
        except TimeoutError:
            log("TFTP", f"{client[0]} {filename}: timed out")
        except OSError as e:
            log("TFTP", f"{client[0]} {filename}: {e}")
        finally:
            sock.close()

    def _send(self, sock: socket.socket, client: tuple, pkt: bytes, expect: int, timeout: float) -> None:
        for _ in range(6):
            sock.sendto(pkt, client)
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                sock.settimeout(remaining)
                try:
                    data, addr = sock.recvfrom(1024)
                except socket.timeout:
                    break
                except ConnectionResetError:
                    raise TFTPAbort("connection reset") from None
                if addr != client:
                    self._error(sock, addr, 5, "Unknown transfer ID")
                    continue
                op = struct.unpack("!H", data[:2])[0] if len(data) >= 2 else 0
                if op == 4 and len(data) >= 4 and struct.unpack("!H", data[2:4])[0] == expect:
                    return
                if op == 5:
                    raise TFTPAbort(data[4:].split(b"\0")[0].decode("ascii", "replace") or "error")
        raise TimeoutError


# --------------------------------------------------------------------------- HTTP

class QuietHTTPServer(ThreadingHTTPServer):
    """PCs that are booting drop connections all the time; that is normal, not worth a traceback."""
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class HTTPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"NTTW-netboot/{VERSION}"
    cfg: Config
    lib: Library
    app = None    # the OS-picker app (app.py) when running `netboot.py app`

    def do_GET(self) -> None:
        self._route(head=False)

    def do_HEAD(self) -> None:
        self._route(head=True)

    def do_POST(self) -> None:
        if self.app and self.path.startswith("/api/"):
            return self.app.handle(self, "POST")
        self.send_error(405)

    @property
    def local_ip(self) -> str:
        """The address of this PC on the adapter the request arrived on."""
        try:
            return self.connection.getsockname()[0]
        except OSError:
            return self.cfg.ip

    def log_request(self, code="-", size="-") -> None:
        # SAN boots make thousands of range requests, and iPXE probes autoexec.ipxe; keep the log readable
        # The app window polls /api/state every second; that is not worth logging either.
        if str(code) != "206" and not self.path.endswith("autoexec.ipxe") \
                and not (self.path.startswith(("/api/", "/app")) and str(code) == "200"):
            log("HTTP", f"{self.client_address[0]} {self.command} {self.path} {code}")

    def log_message(self, fmt: str, *args) -> None:
        pass

    def _route(self, head: bool) -> None:
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        who = self.client_address[0]
        if self.app and (path == "/app" or path.startswith("/api/")):
            return self.app.handle(self, "HEAD" if head else "GET")
        if path in ("/", "/index.html"):
            return self._send_bytes(self._status_page().encode(), "text/html; charset=utf-8", head)
        if path == "/boot.ipxe":
            return self._send_bytes(boot_stub(self.cfg, self.local_ip).encode(), "text/plain", head)
        if path == "/scripts/arch-dualboot.sh":
            try:
                text = (ROOT / "arch-dualboot.sh").read_text(encoding="utf-8")
            except OSError:
                return self.send_error(404)
            text = text.replace("\r\n", "\n").replace("@@SERVER@@", self.cfg.url(self.local_ip))
            if not head:
                event(who, "is running the Keep-Windows Arch installer")
            return self._send_bytes(text.encode(), "text/plain", head)
        if path == "/report":
            # progress messages from the dual-boot installer, shown in the app's activity list
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            msg = re.sub(r"[^\w .,:;()/+'-]", "", (q.get("msg") or [""])[0])[:140]
            if msg and not head:
                event(who, msg, 5)
            return self._send_bytes(b"ok", "text/plain", head)
        if path == "/menu.ipxe":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            mac = (q.get("mac") or [""])[0].lower().replace("-", ":")
            if not re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
                mac = ""
            if mac:
                self.lib.client_mac[who] = mac
            chosen = self.lib.default_entry()
            if not head:
                if chosen and self.lib.already_started(mac):
                    event(who, f"already started {pretty(chosen['iso'])} once - booting its own disk", 120)
                else:
                    event(who, f"is starting {pretty(chosen['iso'])} automatically" if chosen else "is showing the NTTW menu")
            menu = render_menu(self.cfg, self.lib, self.local_ip, mac or None)
            return self._send_bytes(menu.encode(), "text/plain", head)
        if path == "/winpe/winpeshl.ini":
            return self._send_bytes(winpe_files(self.cfg, "", self.local_ip)[0].encode(), "text/plain", head)
        if m := re.fullmatch(r"/winpe/install-([a-z0-9-]+)\.cmd", path):
            if self.lib.get(m.group(1)):
                body = winpe_files(self.cfg, m.group(1), self.local_ip)[1].encode()
                return self._send_bytes(body, "text/plain", head)
        if m := re.fullmatch(r"/iso/([a-z0-9-]+)\.iso", path):
            if e := self.lib.get(m.group(1)):
                if not head:
                    event(who, f"is loading {e['label']} into memory (takes a minute or two)"
                          if not self.headers.get("Range") else f"is booting {e['label']} from the network", 600)
                    if e["type"] == "sanboot":
                        self.lib.mark_started(who, e["iso"])
                return self._send_file(ISO_DIR / e["iso"], head)
        roots = {"boot": BOOT_DIR, "cache": CACHE_DIR, "windows": WIN_DIR}
        first, _, rest = path.lstrip("/").partition("/")
        if first in roots and rest and (p := safe_join(roots[first], rest)) and p.is_file() \
                and p.name != "entry.json":
            if first in ("cache", "windows") and not head and (e := self.lib.get(rest.split("/")[0])):
                if p.name.lower() in (Path(e.get("kernel", "")).name.lower(), "boot.wim"):
                    event(who, f"is loading {e['label']}" + (" (Windows Setup)" if first == "windows" else ""))
                    self.lib.mark_started(who, e["iso"])     # next network boot: its own disk
            return self._send_file(p, head)
        self.send_error(404)

    def _send_bytes(self, body: bytes, ctype: str, head: bool) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _send_file(self, path: Path, head: bool) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            return self.send_error(404)
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and (m := re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", rng)):
            a, b = m.groups()
            if a:
                start, end = int(a), min(int(b), size - 1) if b else size - 1
            elif b:
                start = max(0, size - int(b))
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = end - start + 1 if size else 0
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head or not length:
            return
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(remaining, 1 << 20))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def _status_page(self) -> str:
        rows = "".join(f"<tr><td>{html.escape(e['iso'])}</td><td>{html.escape(e['kind'])}</td>"
                       f"<td>{human(e['size'])}</td></tr>" for e in self.lib.snapshot())
        rows = rows or "<tr><td colspan=3>No ISOs yet. Put .iso files into the isos folder.</td></tr>"
        busy = f"<p>Preparing: {html.escape(self.lib.busy)}</p>" if self.lib.busy else ""
        return f"""<!doctype html><meta charset=utf-8><title>NTTW Netboot</title>
<style>body{{font:15px system-ui;max-width:760px;margin:2em auto;padding:0 16px}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ccc;padding:6px;text-align:left}}</style>
<h1>NTTW Netboot is running</h1>
<p>Server <b>{self.cfg.ip}</b>, DHCP mode <b>{self.cfg.dhcp_mode}</b>. Start another computer on this
network and choose <i>Network boot / PXE / IPv4</i> in its boot menu.</p>{busy}
<table><tr><th>ISO</th><th>Boot method</th><th>Size</th></tr>{rows}</table>
<p><a href="/menu.ipxe">View the iPXE menu</a></p>"""


# --------------------------------------------------------------------------- main

def add_server_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--ip", help="serve on this one address only (default: every network adapter)")
    p.add_argument("--http-port", type=int, default=8080, help="HTTP port (default 8080)")
    p.add_argument("--full-dhcp", action="store_true",
                   help="hand out IP addresses too - ONLY for a direct cable / network without a router")
    p.add_argument("--pool", help="address range for --full-dhcp, e.g. 192.168.50.100-192.168.50.150")
    p.add_argument("--netmask", default="255.255.255.0", help="netmask for --full-dhcp (default /24)")
    p.add_argument("--no-dhcp", action="store_true",
                   help="no DHCP at all (you set next-server/filename on your own DHCP server)")
    p.add_argument("--efi", choices=("snponly", "ipxe"), default="snponly",
                   help="UEFI loader: snponly (firmware NIC driver, default) or ipxe (iPXE drivers)")
    p.add_argument("--timeout", type=int, default=30, help="seconds before the menu boots the local disk")
    p.add_argument("--share", default="NTTW", help="SMB share name holding data\\windows (default NTTW)")
    # Test/advanced: non-standard ports.
    p.add_argument("--dhcp-port", type=int, default=67, help=argparse.SUPPRESS)
    p.add_argument("--proxy-port", type=int, default=4011, help=argparse.SUPPRESS)
    p.add_argument("--dhcp-reply-port", type=int, default=68, help=argparse.SUPPRESS)
    p.add_argument("--tftp-port", type=int, default=69, help=argparse.SUPPRESS)


STOP = threading.Event()


def start_servers(cfg: Config, lib: Library) -> ThreadingHTTPServer | None:
    """Start HTTP once and DHCP + TFTP on every adapter. Returns None if nothing could start."""
    HTTPHandler.cfg, HTTPHandler.lib = cfg, lib
    try:
        httpd = QuietHTTPServer(("", cfg.http_port), HTTPHandler)
    except OSError as e:
        log("ERROR", f"could not open HTTP port {cfg.http_port}: {e} (is NTTW already running?)")
        return None
    httpd.daemon_threads = True
    serving = []
    for ip in cfg.ips:
        try:
            TFTPServer(cfg, BOOT_DIR, ip).start()
            if cfg.dhcp_mode != "off":
                DHCPServer(cfg, ip).start()
            serving.append(ip)
        except OSError as e:
            log("WARN", f"cannot serve on {ip}: {e}")
    if not serving:
        log("ERROR", "could not open the DHCP/TFTP ports on any adapter - is another DHCP/TFTP "
                     "server running (mobile hotspot, Tftpd64, WDS, a second copy of NTTW)?")
        return None
    cfg.ips = serving
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=lib.watch, daemon=True).start()
    return httpd


def ensure_boot_files() -> bool:
    if all((BOOT_DIR / n).exists() for n in REQUIRED):
        return True
    log("SETUP", "boot loaders not found - downloading them once")
    if download_boot_files():
        return True
    log("SETUP", "could not download the required boot loaders; check the internet connection")
    return False


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = Config(args)
    if not ensure_boot_files():
        return 1
    lib = Library()
    if not start_servers(cfg, lib):
        return 1
    print()
    print(f"  NTTW Netboot {VERSION} running on {', '.join(cfg.ips)}")
    print(f"  DHCP: {cfg.dhcp_mode}" + (f", pool {cfg.pool[0]} - {cfg.pool[-1]}" if cfg.pool else "")
          + f" | TFTP: {cfg.tftp_port} | HTTP port: {cfg.http_port}")
    print(f"  ISO folder: {ISO_DIR}")
    print("  Boot the other computer from the network (PXE). Press Ctrl+C to stop.")
    print()
    try:
        while not STOP.wait(3600):
            pass
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def cmd_app(args: argparse.Namespace) -> int:
    """Run the server together with the OS-picker app (app.py + app.html)."""
    sys.path.insert(0, str(ROOT))     # the embedded Python does not add the script folder itself
    import app as nttw_app
    return nttw_app.run(args, sys.modules[__name__])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install operating systems over the network instead of USB.")
    sub = ap.add_subparsers(dest="cmd")
    p_serve = sub.add_parser("serve", help="run the network boot server")
    add_server_args(p_serve)
    p_setup = sub.add_parser("setup", help="download the boot loaders")
    p_setup.add_argument("--force", action="store_true", help="download again even if present")
    sub.add_parser("scan", help="inspect the ISOs in the isos folder and list them")
    p_menu = sub.add_parser("menu", help="print the generated iPXE menu")
    add_server_args(p_menu)
    p_app = sub.add_parser("app", help="run the server with the OS-picker app window")
    add_server_args(p_app)
    p_app.add_argument("--token", help="secret the app window uses (start.ps1 passes it)")
    p_app.add_argument("--no-window", action="store_true", help="do not open the app window")
    args = ap.parse_args(argv)
    if args.cmd == "app":
        return cmd_app(args)

    if args.cmd == "setup":
        return 0 if download_boot_files(args.force) else 1
    if args.cmd == "scan":
        lib = Library()
        lib.scan()
        for e in lib.snapshot():
            print(f"  {e['iso']:<50} {e['kind']}")
        if not lib.snapshot():
            print(f"  no ISOs in {ISO_DIR}")
        return 0
    if args.cmd == "menu":
        lib = Library()
        lib.scan()
        print(render_menu(Config(args), lib))
        return 0
    if args.cmd == "serve":
        return cmd_serve(args)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
