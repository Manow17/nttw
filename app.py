"""
NTTW Netboot app: pick an operating system, NTTW downloads or finds the ISO, prepares it and
serves it, and the other PC boots straight into its installer.

Started by `netboot.py app` (normally through start.ps1, which runs it with admin rights and
opens the window). The window is a local web page (app.html) that talks to /api/* on
127.0.0.1 only, protected by a random token.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

nb = None   # the running netboot module (set by run(); it is __main__, so it is passed in)

UA = {"User-Agent": "nttw-netboot"}
SHARE_USER = "NTTW-Installer"
MICROSOFT_WIN11 = "https://www.microsoft.com/software-download/windows11"

CATALOG = [
    {"id": "ubuntu", "name": "Ubuntu", "ram": 10,
     "blurb": "The most popular Linux desktop. Friendly and well supported.",
     "match": r"^ubuntu-[\d.]+-desktop-amd64\.iso$"},
    {"id": "mint", "name": "Linux Mint", "ram": 6,
     "blurb": "Feels familiar if you come from Windows. A great first Linux.",
     "match": r"^linuxmint-[\d.]+-cinnamon-64bit\.iso$"},
    {"id": "debian", "name": "Debian", "ram": 6,
     "blurb": "Rock-solid and simple, with the GNOME desktop.",
     "match": r"^debian-live-[\d.]+-amd64-gnome\.iso$"},
    {"id": "arch", "name": "Arch Linux", "ram": 4,
     "blurb": "Minimal and do-it-yourself. Installs from a text screen and needs internet.",
     "match": r"^archlinux-[\d.]+-x86_64\.iso$"},
    {"id": "windows", "name": "Windows 11", "ram": 4,
     "blurb": "Microsoft only allows downloading it from their website - NTTW picks it up from there.",
     "match": None},
]


# --------------------------------------------------------------------------- helpers

def vkey(text: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", text))


def fetch_text(url: str) -> str:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def remote_size(url: str) -> int:
    try:
        req = urllib.request.Request(url, headers=UA, method="HEAD")
        with urllib.request.urlopen(req, timeout=20) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:  # noqa: BLE001
        return 0


def resolve_ubuntu() -> dict:
    for series in ("26.04", "24.04"):
        try:
            sums = fetch_text(f"https://releases.ubuntu.com/{series}/SHA256SUMS")
        except Exception:  # noqa: BLE001
            continue
        files = re.findall(r"^([0-9a-f]{64})\s+\*?(ubuntu-[\d.]+-desktop-amd64\.iso)$", sums, re.M)
        if files:
            sha, name = max(files, key=lambda x: vkey(re.search(r"ubuntu-([\d.]+)-", x[1]).group(1)))
            return {"file": name, "url": f"https://releases.ubuntu.com/{series}/{name}", "sha256": sha,
                    "version": re.search(r"ubuntu-([\d.]+)-", name).group(1) + " LTS"}
    raise RuntimeError("could not find the latest Ubuntu release")


def resolve_mint() -> dict:
    base = "https://mirrors.edge.kernel.org/linuxmint/stable/"
    versions = sorted(set(re.findall(r'href="(\d+(?:\.\d+)?)/"', fetch_text(base))), key=vkey, reverse=True)
    for v in versions[:3]:
        try:
            sums = fetch_text(f"{base}{v}/sha256sum.txt")
        except Exception:  # noqa: BLE001
            continue
        m = re.search(rf"^([0-9a-f]{{64}})\s+\*?(linuxmint-{re.escape(v)}-cinnamon-64bit\.iso)$", sums, re.M)
        if m:
            return {"file": m.group(2), "url": f"{base}{v}/{m.group(2)}", "sha256": m.group(1), "version": v}
    raise RuntimeError("could not find the latest Linux Mint release")


def resolve_debian() -> dict:
    base = "https://cdimage.debian.org/debian-cd/current-live/amd64/iso-hybrid/"
    m = re.search(r"^([0-9a-f]{64})\s+\*?(debian-live-([\d.]+)-amd64-gnome\.iso)$", fetch_text(base + "SHA256SUMS"), re.M)
    if not m:
        raise RuntimeError("could not find the latest Debian live release")
    return {"file": m.group(2), "url": base + m.group(2), "sha256": m.group(1), "version": m.group(3)}


def resolve_arch() -> dict:
    base = "https://geo.mirror.pkgbuild.com/iso/latest/"
    m = re.search(r"^([0-9a-f]{64})\s+\*?(archlinux-(\d{4}\.\d{2}\.\d{2})-x86_64\.iso)$",
                  fetch_text(base + "sha256sums.txt"), re.M)
    if not m:
        raise RuntimeError("could not find the latest Arch Linux release")
    return {"file": m.group(2), "url": base + m.group(2), "sha256": m.group(1), "version": m.group(3)}


RESOLVERS = {"ubuntu": resolve_ubuntu, "mint": resolve_mint, "debian": resolve_debian, "arch": resolve_arch}

# Shown on the "ready" side for OSes that need more than following the installer on screen.
HINTS = {
    "arch": "Arch starts on a text screen. Type archinstall and press Enter, then answer its questions. "
            "The other PC needs internet while installing: plug its cable into your router.",
    "arch_dualboot": "Keep Windows is on. The installer asks for a user name and password, shows exactly "
                     "what it will do and waits for you to type YES. It only uses free space and stops "
                     "without changing anything if there is not enough. The other PC needs internet while "
                     "installing: plug its cable into your router.",
}
OPTIONS = {"arch_dualboot"}      # settings the window may change


def guess_os(name: str) -> str:
    return nb.guess_os(name)


def pretty(iso_name: str) -> str:
    return nb.pretty(iso_name)


def same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def adapter_names() -> dict[str, str]:
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object { $_.IPAddress + '|' + $_.InterfaceAlias }"],
                             capture_output=True, text=True, timeout=20).stdout
        return dict(line.strip().split("|", 1) for line in out.splitlines() if "|" in line)
    except Exception:  # noqa: BLE001
        return {}


def open_window(url: str) -> None:
    for edge in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                 r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
        if os.path.exists(edge):
            subprocess.Popen([edge, f"--app={url}", "--window-size=1180,860"])
            return
    webbrowser.open(url)


# --------------------------------------------------------------------------- Windows share

class WindowsShare:
    """A read-only share of data\\windows for Windows Setup, with a limited account whose
    password changes every run and which is disabled again when NTTW stops."""

    def __init__(self, share_name: str) -> None:
        self.share = share_name
        self.state = "off"          # off | working | ok | needs-admin | error
        self.error = ""
        self.password: str | None = None
        self.failed_at = 0.0
        self.lock = threading.Lock()

    def creds(self):
        return (SHARE_USER, self.password) if self.state == "ok" and self.password else None

    def ensure(self) -> None:
        with self.lock:
            if self.state in ("ok", "working"):
                return
            if self.state == "error" and time.time() - self.failed_at < 120:
                return          # do not hammer PowerShell after a failure; retry every 2 minutes
            self.failed_at = time.time()
            if not is_admin():
                self.state = "needs-admin"
                return
            self.state = "working"
        password = secrets.token_urlsafe(15) + "Aa1-"
        nb.WIN_DIR.mkdir(parents=True, exist_ok=True)
        script = r"""
$ErrorActionPreference = 'Stop'
$u = $env:NTTW_USER; $p = ConvertTo-SecureString $env:NTTW_PWD -AsPlainText -Force
if (Get-LocalUser -Name $u -ErrorAction SilentlyContinue) {
    Set-LocalUser -Name $u -Password $p -PasswordNeverExpires $true; Enable-LocalUser -Name $u
} else {
    New-LocalUser -Name $u -Password $p -PasswordNeverExpires -UserMayNotChangePassword -AccountNeverExpires `
        -Description 'NTTW Netboot: Windows installer access' | Out-Null    # max 48 characters
}
$k = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList'
New-Item -Force $k | Out-Null
New-ItemProperty -Force -Path $k -Name $u -Value 0 -PropertyType DWord | Out-Null
icacls $env:NTTW_DIR /grant "${u}:(OI)(CI)RX" /Q | Out-Null
$s = Get-SmbShare -Name $env:NTTW_SHARE -ErrorAction SilentlyContinue
if ($s -and $s.Path.TrimEnd('\') -ne $env:NTTW_DIR.TrimEnd('\')) { Remove-SmbShare -Name $env:NTTW_SHARE -Force; $s = $null }
if (-not $s) {
    New-SmbShare -Name $env:NTTW_SHARE -Path $env:NTTW_DIR -ReadAccess $u -Description 'NTTW Netboot - Windows installers (read-only)' | Out-Null
} else {
    Grant-SmbShareAccess -Name $env:NTTW_SHARE -AccountName $u -AccessRight Read -Force | Out-Null
}
if (-not (Get-NetFirewallRule -DisplayName 'NTTW Netboot SMB' -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName 'NTTW Netboot SMB' -Group 'NTTW Netboot' -Direction Inbound -Action Allow `
        -Protocol TCP -LocalPort 445 -RemoteAddress LocalSubnet -Profile Any | Out-Null
}
"""
        env = dict(os.environ, NTTW_USER=SHARE_USER, NTTW_PWD=password, NTTW_SHARE=self.share,
                   NTTW_DIR=str(nb.WIN_DIR))
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, text=True, env=env, timeout=180)
        with self.lock:
            if r.returncode == 0:
                self.password, self.state, self.error = password, "ok", ""
                nb.log("APP", f"Windows installer share ready (account {SHARE_USER})")
            else:
                lines = [ln.strip() for ln in (r.stderr or r.stdout or "unknown error").splitlines() if ln.strip()]
                self.state, self.error = "error", lines[0][:300]
                nb.log("APP", f"could not set up the Windows share: {self.error}")

    def disable(self) -> None:
        if self.state == "ok":
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                            f"Disable-LocalUser -Name '{SHARE_USER}' -ErrorAction SilentlyContinue"],
                           capture_output=True, timeout=60)
            self.state, self.password = "off", None


# --------------------------------------------------------------------------- the app

class Job:
    def __init__(self, key: str, label: str, state: str) -> None:
        self.key, self.label, self.state = key, label, state
        self.done, self.total, self.speed, self.error = 0, 0, 0.0, ""


class App:
    def __init__(self, cfg, lib, token: str) -> None:
        self.cfg, self.lib, self.token = cfg, lib, token
        self.share = WindowsShare(cfg.share)
        self.catalog = {c["id"]: dict(c, info=None, size=0, resolve_error="") for c in CATALOG}
        self.found: list[dict] = []
        self.jobs: dict[str, Job] = {}
        self.adapters: dict[str, str] = {}
        self.lock = threading.Lock()
        self.page = (nb.ROOT / "app.html").read_text(encoding="utf-8")

    # ---- background work
    def start(self) -> None:
        threading.Thread(target=self._resolve_catalog, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()
        threading.Thread(target=lambda: setattr(self, "adapters", adapter_names()), daemon=True).start()

    def _resolve_catalog(self) -> None:
        for cid, fn in RESOLVERS.items():
            try:
                info = fn()
                self.catalog[cid].update(info=info, size=remote_size(info["url"]))
            except Exception as e:  # noqa: BLE001
                self.catalog[cid]["resolve_error"] = str(e)
                nb.log("APP", f"{cid}: {e}")

    def _watch(self) -> None:
        while True:
            try:
                self.found = self._find_isos()
                if any(e["type"] == "windows" for e in self.lib.snapshot()):
                    self.share.ensure()
            except Exception as e:  # noqa: BLE001
                nb.log("APP", f"watch error: {e}")
            time.sleep(5)

    def _find_isos(self) -> list[dict]:
        home = Path.home()
        roots = [home / "Downloads", home / "Desktop", home / "Documents", home / "OneDrive" / "Desktop"]
        existing = [p for p in nb.ISO_DIR.glob("*") if p.suffix.lower() == ".iso"]
        out, seen = [], set()
        files_seen: set[tuple] = set()      # (size, file id): hard links of one file count once
        for root in roots:
            if not root.exists():
                continue
            for dirpath, dirs, files in os.walk(root):
                depth = len(Path(dirpath).relative_to(root).parts)
                dirs[:] = [] if depth >= 3 else [d for d in dirs if not d.startswith(".")
                                                  and Path(dirpath, d).resolve() != nb.ROOT.resolve()]
                for f in files:
                    if not f.lower().endswith(".iso"):
                        continue
                    p = Path(dirpath, f)
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    size, ident = st.st_size, (st.st_size, st.st_ino)
                    if size < 300 << 20 or str(p).lower() in seen or ident in files_seen:
                        continue
                    seen.add(str(p).lower())
                    files_seen.add(ident)
                    if any(same_file(p, e) or (e.name == p.name and e.stat().st_size == size) for e in existing):
                        continue
                    out.append({"path": str(p), "name": p.name, "size": size, "label": pretty(p.name),
                                "windows": guess_os(p.name) == "Windows"})
        return out

    # ---- actions
    def download(self, cid: str) -> None:
        card = self.catalog.get(cid)
        if not card or not card["info"]:
            raise ValueError("that download is not available right now")
        info = card["info"]
        with self.lock:
            if cid in self.jobs and self.jobs[cid].state in ("downloading", "verifying"):
                return
            job = self.jobs[cid] = Job(cid, card["name"], "downloading")
        threading.Thread(target=self._download, args=(job, info), daemon=True).start()

    def _download(self, job: Job, info: dict) -> None:
        nb.ISO_DIR.mkdir(exist_ok=True)
        dest = nb.ISO_DIR / info["file"]
        part = dest.with_name(dest.name + ".part")
        try:
            need = remote_size(info["url"]) or 0
            free = shutil.disk_usage(nb.ISO_DIR).free
            if need and free < need * 1.1 - (part.stat().st_size if part.exists() else 0):
                raise RuntimeError(f"not enough free disk space (needs {nb.human(need)}, {nb.human(free)} free)")
            for attempt in range(6):
                pos = part.stat().st_size if part.exists() else 0
                headers = dict(UA, **({"Range": f"bytes={pos}-"} if pos else {}))
                try:
                    with urllib.request.urlopen(urllib.request.Request(info["url"], headers=headers), timeout=30) as r:
                        if pos and r.status != 206:
                            pos = 0
                        job.total = pos + int(r.headers.get("Content-Length") or 0)
                        job.done = pos
                        t0, d0 = time.time(), pos
                        with open(part, "ab" if pos else "wb") as f:
                            while chunk := r.read(1 << 20):
                                f.write(chunk)
                                job.done += len(chunk)
                                if time.time() - t0 > 1:
                                    job.speed = (job.done - d0) / (time.time() - t0)
                                    t0, d0 = time.time(), job.done
                    if job.total and job.done >= job.total:
                        break
                except OSError as e:
                    nb.log("APP", f"download interrupted ({e}), resuming ...")
                    time.sleep(3)
            else:
                raise RuntimeError("the download kept failing - check the internet connection")
            job.state, job.done, job.total = "verifying", 0, part.stat().st_size
            h = hashlib.sha256()
            with open(part, "rb") as f:
                while chunk := f.read(8 << 20):
                    h.update(chunk)
                    job.done += len(chunk)
            if h.hexdigest() != info["sha256"]:
                part.unlink(missing_ok=True)
                raise RuntimeError("the download was damaged (checksum mismatch) - click Download to try again")
            part.replace(dest)
            job.state = "done"
            self._use(dest.name)
        except Exception as e:  # noqa: BLE001
            job.state, job.error = "error", str(e)
            nb.log("APP", f"download failed: {e}")

    def use_found(self, path: str) -> None:
        src = Path(path)
        if not any(f["path"] == path for f in self.found) or not src.is_file():
            raise ValueError("that file is no longer there")
        dest = nb.ISO_DIR / src.name
        nb.ISO_DIR.mkdir(exist_ok=True)
        if dest.exists() and same_file(src, dest):
            return self._use(dest.name)
        if dest.exists():
            dest = nb.ISO_DIR / f"{src.stem}-{secrets.token_hex(2)}{src.suffix}"
        try:
            os.link(src, dest)          # same drive: no copy, no extra space
            self.found = [f for f in self.found if f["path"] != path]
            return self._use(dest.name)
        except OSError:
            pass
        job = self.jobs[path] = Job(path, pretty(src.name), "copying")
        threading.Thread(target=self._copy, args=(job, src, dest), daemon=True).start()

    def _copy(self, job: Job, src: Path, dest: Path) -> None:
        part = dest.with_name(dest.name + ".part")
        try:
            job.total = src.stat().st_size
            with open(src, "rb") as fi, open(part, "wb") as fo:
                while chunk := fi.read(8 << 20):
                    fo.write(chunk)
                    job.done += len(chunk)
            part.replace(dest)
            job.state = "done"
            self._use(dest.name)
        except Exception as e:  # noqa: BLE001
            part.unlink(missing_ok=True)
            job.state, job.error = "error", str(e)

    def _use(self, iso_name: str) -> None:
        self.lib.trusted.add(iso_name)
        self.lib.set_default(iso_name)
        self.lib.scan_now()
        nb.log("APP", f"selected {iso_name}")

    def select(self, iso_name: str) -> None:
        if not (nb.ISO_DIR / iso_name).is_file():
            raise ValueError("that ISO is gone")
        self.lib.set_default(iso_name)

    def remove(self, iso_name: str) -> None:
        p = nb.ISO_DIR / iso_name
        if p.parent != nb.ISO_DIR or p.suffix.lower() != ".iso":
            raise ValueError("bad name")
        p.unlink(missing_ok=True)
        if self.lib.default_iso == iso_name:
            self.lib.set_default(None)
        self.lib.scan_now()

    def cleanup(self) -> None:
        self.share.disable()

    # ---- state for the window
    def state(self) -> dict:
        entries = self.lib.snapshot()
        default = self.lib.default_iso
        in_folder = sorted(p.name for p in nb.ISO_DIR.glob("*") if p.suffix.lower() == ".iso") \
            if nb.ISO_DIR.exists() else []
        ready = {e["iso"]: e for e in entries}

        def iso_card(name: str) -> dict:
            e = ready.get(name)
            st = "ready" if e else "preparing"
            prog = self.lib.progress if (not e and self.lib.busy == name) else None
            return {"iso": name, "label": pretty(name), "state": st, "progress": prog,
                    "kind": e["kind"].split(" (")[0] if e else "", "selected": name == default,
                    "windows": bool(e and e["type"] == "windows"),
                    "size": e["size"] if e else (nb.ISO_DIR / name).stat().st_size}

        catalog = []
        used = set()
        found_on_cards: set[str] = set()
        for cid, c in self.catalog.items():
            card = {"id": cid, "name": c["name"], "blurb": c["blurb"], "ram": c["ram"], "size": c["size"],
                    "version": (c["info"] or {}).get("version", ""), "available": bool(c["info"]),
                    "error": c["resolve_error"], "iso": None}
            if cid == "windows":
                isos = [n for n in in_folder if (ready.get(n, {}).get("type") == "windows") or guess_os(n) == "Windows"]
            else:
                isos = [n for n in in_folder if re.match(c["match"], n, re.I)]
            if isos:
                card["iso"] = iso_card(isos[-1])
                used.add(isos[-1])
            # An ISO already on this PC that fits this card: offer it instead of a download.
            card["found"] = None if card["iso"] else next(
                (f for f in self.found if (f["windows"] if cid == "windows" else re.match(c["match"], f["name"], re.I))), None)
            if card["found"]:
                found_on_cards.add(card["found"]["path"])
                if card["found"]["path"] in self.jobs:
                    j = self.jobs[card["found"]["path"]]
                    card["job"] = {"state": j.state, "done": j.done, "total": j.total, "speed": j.speed, "error": j.error}
            if cid in self.jobs:
                j = self.jobs[cid]
                card["job"] = {"state": j.state, "done": j.done, "total": j.total, "speed": j.speed, "error": j.error}
            catalog.append(card)
        others = [iso_card(n) for n in in_folder if n not in used]
        found = []
        for f in self.found:
            if f["path"] in found_on_cards or f["windows"]:
                continue            # shown on its OS card instead
            d = dict(f)
            if f["path"] in self.jobs:
                j = self.jobs[f["path"]]
                d["job"] = {"state": j.state, "done": j.done, "total": j.total, "speed": j.speed, "error": j.error}
            found.append(d)
        chosen = self.lib.default_entry()
        sel_id = next((c["id"] for c in CATALOG if c["match"] and default and re.match(c["match"], default, re.I)), "")
        dual = sel_id == "arch" and bool(self.lib.options.get("arch_dualboot"))
        hint = HINTS["arch_dualboot"] if dual else HINTS.get(sel_id, "")
        return {
            "version": nb.VERSION, "admin": is_admin(), "host": self.cfg.hostname,
            "catalog": catalog, "others": others, "found": found,
            "selected": {"iso": default, "label": pretty(default) if default else None,
                         "ready": bool(chosen), "windows": bool(chosen and chosen["type"] == "windows"),
                         "hint": hint, "dualboot": dual},
            "options": dict(self.lib.options),
            "share": {"state": self.share.state, "error": self.share.error},
            "adapters": [{"ip": ip, "name": self.adapters.get(ip, "")} for ip in self.cfg.ips],
            "events": [dict(e, ago=int(time.time() - e["t"]), text=self._nice(e["text"], entries))
                       for e in nb.EVENTS[-12:]][::-1],
            "timeout": self.cfg.auto_timeout,
        }

    @staticmethod
    def _nice(text: str, entries: list[dict]) -> str:
        for e in entries:
            text = text.replace(e["label"], pretty(e["iso"]))
        return text

    # ---- HTTP
    def handle(self, h, method: str) -> None:
        host = h.headers.get("Host", "")
        if h.client_address[0] not in ("127.0.0.1", "::1") or not re.fullmatch(r"(127\.0\.0\.1|localhost)(:\d+)?", host):
            return h.send_error(403)
        path = urllib.parse.urlsplit(h.path).path
        if path == "/app":
            return h._send_bytes(self.page.encode(), "text/html; charset=utf-8", method == "HEAD")
        if path == "/api/ping":
            return self._json(h, {"ok": True, "app": "nttw"})
        if h.headers.get("X-NTTW-Token") != self.token:
            return h.send_error(403)
        if method in ("GET", "HEAD") and path == "/api/state":
            return self._json(h, self.state())
        if method != "POST":
            return h.send_error(405)
        try:
            body = json.loads(h.rfile.read(int(h.headers.get("Content-Length") or 0)) or b"{}")
            action = path.removeprefix("/api/")
            if action == "download":
                self.download(body["id"])
            elif action == "use":
                self.use_found(body["path"])
            elif action == "option":
                if body.get("name") not in OPTIONS or not isinstance(body.get("value"), bool):
                    raise ValueError("unknown option")
                self.lib.set_option(body["name"], body["value"])
            elif action == "select":
                self.select(body["iso"])
            elif action == "remove":
                self.remove(body["iso"])
            elif action == "open":
                target = {"microsoft": MICROSOFT_WIN11}.get(body.get("what"))
                if body.get("what") == "isos":
                    os.startfile(nb.ISO_DIR)
                elif target:
                    webbrowser.open(target)
            elif action == "quit":
                threading.Timer(0.5, nb.STOP.set).start()
            else:
                return h.send_error(404)
            return self._json(h, {"ok": True})
        except Exception as e:  # noqa: BLE001
            return self._json(h, {"ok": False, "error": str(e)}, 400)

    @staticmethod
    def _json(h, data: dict, code: int = 200) -> None:
        body = json.dumps(data).encode()
        h.send_response(code)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Cache-Control", "no-store")
        h.end_headers()
        h.wfile.write(body)


# --------------------------------------------------------------------------- entry point

def run(args, nb_module) -> int:
    global nb
    nb = nb_module
    cfg = nb.Config(args)
    if not nb.ensure_boot_files():
        return 1
    lib = nb.Library()
    app = App(cfg, lib, args.token or secrets.token_urlsafe(24))
    nb.HTTPHandler.app = app
    cfg.win_creds = app.share.creds
    if not nb.start_servers(cfg, lib):
        return 1
    app.start()
    url = f"http://127.0.0.1:{cfg.http_port}/app#t={app.token}"
    print()
    print(f"  NTTW Netboot {nb.VERSION} is running on {', '.join(cfg.ips)}")
    print("  Keep this window open while installing. Close it (or click Stop in the app) to stop NTTW.")
    print()
    if not args.no_window:
        open_window(url)

    if os.name == "nt":   # disable the Windows-share account even when this console is closed
        handler_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)
        app._ctrl = handler_type(lambda _sig: (app.cleanup(), False)[1])
        ctypes.windll.kernel32.SetConsoleCtrlHandler(app._ctrl, True)
    try:
        while not nb.STOP.wait(1):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        app.cleanup()
        print("Stopped.")
    return 0
