#!/usr/bin/env python3
"""NetBridge: file transfer between computers on a local network over SSH/SFTP.

Usage:  python app.py             (opens the application window)
        python app.py --browser   (opens in the default browser)
        python app.py --no-window (server only, prints the address)
"""
import base64
import concurrent.futures as cf
import errno
import getpass
import hashlib
import ipaddress
import json
import os
import platform
import posixpath
import re
import secrets
import select
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# The Linux packages carry the libraries that distributions do not ship.
sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

try:
    import paramiko
except ImportError:  # pragma: no cover
    print("The paramiko package is missing. Install it with: pip install paramiko")
    sys.exit(1)

import i18n
from i18n import tr
from version import VERSION

APP = "NetBridge"
BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
UI_FILE = os.path.join(BASE_DIR, "ui", "index.html")
HOME = os.path.expanduser("~")
DATA_DIR = os.path.join(HOME, ".netbridge")
HOSTS_FILE = os.path.join(DATA_DIR, "hosts.json")
KNOWN_HOSTS = os.path.join(DATA_DIR, "known_hosts")
KEY_PATH = os.path.join(DATA_DIR, "id_ed25519")
SETUP_LOG = os.path.join(DATA_DIR, "setup.log")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
IS_WIN = os.name == "nt"
BEACON_PORT = 47820
PAIR_PORT = 47821          # TCP: connection requests confirmed by the other user
DISCOVER_MSG = b"NETBRIDGE_DISCOVER_V1"
NO_WINDOW = 0x08000000 if IS_WIN else 0
VIRTUAL_IF = ("vethernet", "virtualbox", "vmware", "loopback", "wsl", "hyper-v", "docker", "tailscale", "zerotier")

os.makedirs(DATA_DIR, exist_ok=True)


class ConnectError(RuntimeError):
    """The other computer cannot be reached (as opposed to refusing us)."""


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(**kw):
    d = load_settings()
    d.update(kw)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


i18n.set_language(load_settings().get("lang", "auto"))


# ───────────────────────── helpers ─────────────────────────

def run(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          creationflags=NO_WINDOW, encoding="utf-8", errors="replace")


def run_ps(script, timeout=60):
    pre = "[Console]::OutputEncoding=[Text.Encoding]::UTF8;$ProgressPreference='SilentlyContinue';"
    return run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-Command", pre + script], timeout)


def os_kind(text):
    t = (text or "").lower()
    if "windows" in t:
        return "windows"
    if "darwin" in t or "mac" in t:
        return "mac"
    if any(x in t for x in ("ubuntu", "debian", "linux", "raspbian", "fedora", "arch")):
        return "linux"
    return "unknown"


# ───────────────────────── local system ─────────────────────────

def primary_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


_nets_cache = {"t": 0.0, "v": []}


def local_networks():
    """IPv4 networks of this computer: [{ip, prefix, iface, virtual}]."""
    if time.time() - _nets_cache["t"] < 30 and _nets_cache["v"]:
        return _nets_cache["v"]
    nets = []
    try:
        if IS_WIN:
            r = run_ps("Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '127.*' "
                       "-and $_.IPAddress -notlike '169.254.*' } | Select-Object IPAddress,PrefixLength,"
                       "InterfaceAlias | ConvertTo-Json -Compress", 20)
            data = json.loads(r.stdout or "[]")
            data = data if isinstance(data, list) else [data]
            for d in data:
                nets.append({"ip": d["IPAddress"], "prefix": int(d["PrefixLength"]), "iface": d["InterfaceAlias"]})
        else:
            r = run(["ip", "-j", "-4", "addr"], 10)
            for ifc in json.loads(r.stdout or "[]"):
                for a in ifc.get("addr_info", []):
                    if a.get("local", "").startswith(("127.", "169.254.")):
                        continue
                    nets.append({"ip": a["local"], "prefix": int(a["prefixlen"]), "iface": ifc.get("ifname", "")})
    except Exception:
        pass
    pip = primary_ip()
    if not nets and pip != "127.0.0.1":
        nets.append({"ip": pip, "prefix": 24, "iface": "default"})
    for n in nets:
        n["virtual"] = any(v in n["iface"].lower() for v in VIRTUAL_IF)
        n["primary"] = n["ip"] == pip
    nets.sort(key=lambda n: (not n["primary"], n["virtual"]))
    _nets_cache.update(t=time.time(), v=nets)
    return nets


_admin_cache = []


def is_admin_member():
    """Is the user in the Administrators group (even when the program is not elevated)?"""
    if not IS_WIN:
        return False
    if not _admin_cache:
        try:
            _admin_cache.append("S-1-5-32-544" in run(["whoami", "/groups"], 15).stdout)
        except Exception:
            _admin_cache.append(False)
    return _admin_cache[0]


def admin_keys_redirected():
    """True if sshd reads administrators' keys from administrators_authorized_keys (needs elevation)."""
    if not IS_WIN or not is_admin_member():
        return False
    try:
        cfg = os.environ.get("NETBRIDGE_SSHD_CONFIG") or os.path.join(
            os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "ssh", "sshd_config")
        with open(cfg, encoding="utf-8", errors="replace") as f:
            return any(re.match(r"^[ \t]*Match\s+Group\s+administrators", ln, re.I) for ln in f)
    except OSError:
        return False


def ssh_status():
    st = {"server_installed": False, "server_running": False, "autostart": False,
          "firewall": False, "key": os.path.exists(KEY_PATH), "approval": True}
    try:
        if IS_WIN:
            ps = ("$s=Get-Service sshd -ErrorAction SilentlyContinue;"
                  "$fw=@(Get-NetFirewallRule -Name 'NetBridge-SSH-In','OpenSSH-Server-In-TCP' -ErrorAction "
                  "SilentlyContinue | Where-Object { $_.Enabled -eq 'True' }).Count;"
                  "$pr=@(Get-NetFirewallRule -Name 'NetBridge-Pair-In' -ErrorAction SilentlyContinue).Count;"
                  "[pscustomobject]@{inst=[bool]$s; run=[bool]($s -and $s.Status -eq 'Running');"
                  "auto=[bool]($s -and $s.StartType -eq 'Automatic'); fw=($fw -gt 0); pr=($pr -gt 0)} | ConvertTo-Json -Compress")
            d = json.loads(run_ps(ps, 30).stdout or "{}")
            st.update(server_installed=d.get("inst", False), server_running=d.get("run", False),
                      autostart=d.get("auto", False), firewall=d.get("fw", False),
                      approval=bool(d.get("pr", False)) and not admin_keys_redirected())
        else:
            st["server_installed"] = bool(shutil.which("sshd") or os.path.exists("/usr/sbin/sshd"))
            for unit in ("ssh.service", "sshd.service", "ssh.socket", "sshd.socket"):  # "sshd" may be an alias of "ssh"
                if run(["systemctl", "is-active", unit], 5).stdout.strip() == "active":
                    st["server_running"] = True
                    if run(["systemctl", "is-enabled", unit], 5).stdout.strip() in ("enabled", "alias", "static"):
                        st["autostart"] = True
            ufw = run(["sh", "-c", "ufw status 2>/dev/null | head -1"], 5).stdout
            st["firewall"] = "inactive" in ufw or not ufw.strip() or "22" in run(["sh", "-c", "ufw status 2>/dev/null"], 5).stdout
    except Exception as e:  # noqa
        st["error"] = str(e)
    st["ready"] = all(st[k] for k in ("server_installed", "server_running", "autostart", "firewall", "key", "approval"))
    return st


_status_cache = {"t": 0.0, "v": None}


def cached_ssh_status(max_age=15):
    if _status_cache["v"] is None or time.time() - _status_cache["t"] > max_age:
        _status_cache.update(t=time.time(), v=ssh_status())
    return _status_cache["v"]


def places():
    out = [{"name": tr("Home folder"), "path": HOME}]
    for label, sub in ((tr("Desktop"), "Desktop"), (tr("Documents"), "Documents"), (tr("Downloads"), "Downloads")):
        p = os.path.join(HOME, sub)
        if os.path.isdir(p):
            out.append({"name": label, "path": p})
    if IS_WIN:
        out.append({"name": tr("Drives"), "path": "::drives"})
    else:
        out.append({"name": tr("File system root"), "path": "/"})
    return out


# ───────────────────────── SSH key ─────────────────────────

def ensure_key():
    if os.path.exists(KEY_PATH) and os.path.exists(KEY_PATH + ".pub"):
        return
    comment = "netbridge@" + socket.gethostname()
    kg = shutil.which("ssh-keygen") or (r"C:\Windows\System32\OpenSSH\ssh-keygen.exe" if IS_WIN else "")
    if kg and os.path.exists(kg) and not os.path.exists(KEY_PATH):
        r = run([kg, "-t", "ed25519", "-N", "", "-q", "-C", comment, "-f", KEY_PATH], 30)
        if r.returncode == 0 and os.path.exists(KEY_PATH + ".pub"):
            return
    if not os.path.exists(KEY_PATH):
        k = paramiko.RSAKey.generate(3072)
        k.write_private_key_file(KEY_PATH)
    k = load_key()
    with open(KEY_PATH + ".pub", "w") as f:
        f.write("%s %s %s\n" % (k.get_name(), k.get_base64(), comment))


def load_key():
    if hasattr(paramiko.PKey, "from_path"):
        return paramiko.PKey.from_path(KEY_PATH)
    for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return cls.from_private_key_file(KEY_PATH)
        except Exception:
            continue
    raise RuntimeError(tr("Could not load the key {0}", KEY_PATH))


def public_key_line():
    ensure_key()
    with open(KEY_PATH + ".pub") as f:
        return f.read().strip()


# ───────────────────────── automatic setup ─────────────────────────

WIN_SETUP_PS1 = r"""
param([string]$LogFile)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
function Log($m) { Add-Content -Path $LogFile -Value ("[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $m) -Encoding UTF8 }
try {
    Log 'Checking OpenSSH Server...'
    $svc = Get-Service sshd -ErrorAction SilentlyContinue
    if (-not $svc) {
        $cap = Get-WindowsCapability -Online | Where-Object Name -like 'OpenSSH.Server*' | Select-Object -First 1
        if ($cap -and $cap.State -ne 'Installed') {
            Log 'Installing OpenSSH Server from Windows features (this can take several minutes)...'
            try { Add-WindowsCapability -Online -Name $cap.Name | Out-Null }
            catch { Log ("Windows features are unavailable: {0}|" + $_.Exception.Message) }
        }
        $svc = Get-Service sshd -ErrorAction SilentlyContinue
        if (-not $svc -and (Get-Command winget -ErrorAction SilentlyContinue)) {
            Log 'Trying winget (Microsoft.OpenSSH.Preview)...'
            winget install --id Microsoft.OpenSSH.Preview -e --silent --accept-package-agreements --accept-source-agreements | Out-Null
            $svc = Get-Service sshd -ErrorAction SilentlyContinue
        }
        if (-not $svc) { throw 'Could not install OpenSSH Server. Install it manually: Settings > System > Optional features > OpenSSH Server.' }
        Log 'OpenSSH Server is installed.'
    } else { Log 'OpenSSH Server is already installed.' }

    Log 'Turning on automatic start of the sshd service...'
    Set-Service -Name sshd -StartupType Automatic
    if ((Get-Service sshd).Status -ne 'Running') { Start-Service sshd }
    Log 'The sshd service is running.'

    $ak = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
    $cfg = Join-Path $env:ProgramData 'ssh\sshd_config'
    if (Test-Path $cfg) {
        $c = Get-Content $cfg -Raw
        $changed = $false
        if ($c -match '(?m)^\s*PubkeyAuthentication\s+no') {
            $c = $c -replace '(?m)^\s*PubkeyAuthentication\s+no', 'PubkeyAuthentication yes'
            $changed = $true
            Log 'Key-based sign-in is turned on.'
        }
        if ($c -match '(?m)^[ \t]*Match\s+Group\s+administrators') {
            # Read administrators' keys from their profile (~\.ssh\authorized_keys), as for other users.
            # NetBridge can then add a key after confirmation without administrator rights.
            $c = $c -replace '(?m)^([ \t]*Match\s+Group\s+administrators.*)$', '#$1'
            $c = $c -replace '(?m)^([ \t]*AuthorizedKeysFile\s+__PROGRAMDATA__/ssh/administrators_authorized_keys.*)$', '#$1'
            $changed = $true
            $d = Join-Path $env:USERPROFILE '.ssh'
            New-Item -ItemType Directory -Force -Path $d | Out-Null
            $uk = Join-Path $d 'authorized_keys'
            if (Test-Path $ak) {
                $have = @(); if (Test-Path $uk) { $have = Get-Content $uk }
                foreach ($k in (Get-Content $ak | Where-Object { $_.Trim() -and $have -notcontains $_ })) { Add-Content -Path $uk -Value $k -Encoding ascii }
            }
            Log 'Administrator keys are now read from the user profile (needed for connecting without a password).'
        }
        if ($changed) {
            Set-Content -Path $cfg -Value $c -Encoding ascii -NoNewline
            Restart-Service sshd
        }
    }

    if (Test-Path $ak) { icacls $ak /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null }

    Log 'Configuring the firewall (local network only)...'
    if (-not (Get-NetFirewallRule -Name 'NetBridge-SSH-In' -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name 'NetBridge-SSH-In' -DisplayName 'NetBridge - SSH (local network)' -Direction Inbound `
            -Protocol TCP -LocalPort 22 -Action Allow -RemoteAddress LocalSubnet -Profile Any | Out-Null
    } else { Enable-NetFirewallRule -Name 'NetBridge-SSH-In' }
    if (-not (Get-NetFirewallRule -Name 'NetBridge-Discovery-In' -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name 'NetBridge-Discovery-In' -DisplayName 'NetBridge - discovery (local network)' -Direction Inbound `
            -Protocol UDP -LocalPort __BEACON__ -Action Allow -RemoteAddress LocalSubnet -Profile Any | Out-Null
    }
    if (-not (Get-NetFirewallRule -Name 'NetBridge-Pair-In' -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name 'NetBridge-Pair-In' -DisplayName 'NetBridge - connection requests (local network)' -Direction Inbound `
            -Protocol TCP -LocalPort __PAIR__ -Action Allow -RemoteAddress LocalSubnet -Profile Any | Out-Null
    }
    Log 'Firewall rules are ready: TCP 22, TCP {0} and UDP {1}, local subnet only.|__PAIR__|__BEACON__'
    Log 'DONE'
    exit 0
} catch {
    Log ('ERROR: ' + $_.Exception.Message)
    exit 1
}
""".replace("__BEACON__", str(BEACON_PORT)).replace("__PAIR__", str(PAIR_PORT))

LINUX_SETUP_SH = r"""#!/bin/sh
LOG="$1"
log() { echo "[$(date +%H:%M:%S)] $1" >> "$LOG"; }
set -e
if ! command -v sshd >/dev/null 2>&1 && [ ! -x /usr/sbin/sshd ]; then
  log "Installing openssh-server..."
  if command -v apt-get >/dev/null; then apt-get update >/dev/null 2>&1 || true; DEBIAN_FRONTEND=noninteractive apt-get install -y openssh-server >/dev/null
  elif command -v dnf >/dev/null; then dnf install -y openssh-server >/dev/null
  elif command -v pacman >/dev/null; then pacman -S --noconfirm openssh >/dev/null
  elif command -v zypper >/dev/null; then zypper -n install openssh >/dev/null
  else log "ERROR: Unknown package manager. Install openssh-server manually."; exit 1; fi
fi
log "OpenSSH Server is installed."
if systemctl list-unit-files | grep -q '^ssh\.service'; then S=ssh; else S=sshd; fi
systemctl enable --now "$S" >/dev/null 2>&1
log "The {0} service is enabled and running.|$S"
# Private address ranges only. ("allow" rules do not remove access that was already configured.)
NETS="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16"
PORTS="22/tcp __PAIR__/tcp __BEACON__/udp"
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  for n in $NETS; do for p in $PORTS; do
    ufw allow from "$n" to any port "${p%/*}" proto "${p#*/}" >/dev/null
  done; done
  log "Firewall rules added ({0}).|ufw"
elif command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
  for n in $NETS; do for p in $PORTS; do
    firewall-cmd --permanent --add-rich-rule="rule family=ipv4 source address=$n port port=${p%/*} protocol=${p#*/} accept" >/dev/null
  done; done
  firewall-cmd --reload >/dev/null; log "Firewall rules added ({0}).|firewalld"
fi
log "DONE"
""".replace("__BEACON__", str(BEACON_PORT)).replace("__PAIR__", str(PAIR_PORT))

SETUP = {"running": False, "ok": None, "log": [], "error": None}
_setup_lock = threading.Lock()


def _translate_log(line):
    """The setup scripts log English text; values for its placeholders follow after "|"."""
    m = re.match(r"^(\[[\d:]+\] (?:ERROR: )?)(.*)$", line)
    if not m:
        return line
    text, *args = m.group(2).split("|")
    return m.group(1) + tr(text, *args)


def _read_setup_log():
    try:
        with open(SETUP_LOG, encoding="utf-8-sig", errors="replace") as f:
            return [_translate_log(ln.rstrip()) for ln in f if ln.strip()]
    except OSError:
        return []


def _setup_worker():
    pre = []
    try:
        pre.append("[{}] {}".format(time.strftime("%H:%M:%S"), tr("Creating this computer's SSH key...")))
        SETUP["log"] = list(pre)
        ensure_key()
        pre.append("[{}] {}".format(time.strftime("%H:%M:%S"), tr("The key is ready: {0}", KEY_PATH)))
        open(SETUP_LOG, "w").close()
        pre.append("[{}] {}".format(time.strftime("%H:%M:%S"), tr("Asking for administrator rights...")))
        SETUP["log"] = list(pre)

        done = threading.Event()

        def tail():
            while not done.is_set():
                SETUP["log"] = pre + _read_setup_log()
                time.sleep(0.5)

        threading.Thread(target=tail, daemon=True).start()
        if IS_WIN:
            script = os.path.join(DATA_DIR, "setup_windows.ps1")
            with open(script, "w", encoding="utf-8-sig") as f:
                f.write(WIN_SETUP_PS1)
            q = lambda p: p.replace("'", "''")  # noqa: E731
            cmd = ("try { $p = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden "
                   "-ArgumentList '-NoProfile -ExecutionPolicy Bypass -File \"%s\" -LogFile \"%s\"'; exit $p.ExitCode } "
                   "catch { exit 1223 }") % (q(script), q(SETUP_LOG))
            rc = run_ps(cmd, timeout=3600).returncode
        else:
            script = os.path.join(DATA_DIR, "setup_linux.sh")
            with open(script, "w") as f:
                f.write(LINUX_SETUP_SH)
            os.chmod(script, 0o755)
            if os.geteuid() == 0:
                elev = []
            elif shutil.which("pkexec") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                elev = ["pkexec"]
            else:
                elev = ["sudo", "-n"]
            rc = run(elev + ["sh", script, SETUP_LOG], timeout=3600).returncode
        done.set()
        lines = _read_setup_log()
        SETUP["log"] = pre + lines
        if rc == 1223 or (rc != 0 and not lines):
            SETUP.update(ok=False, error=tr("Administrator rights were not granted."))
        elif any("DONE" in ln for ln in lines):
            SETUP.update(ok=True, error=None)
        else:
            err = next((ln.split("ERROR:", 1)[1].strip() for ln in lines if "ERROR:" in ln), tr("Exit code {0}", rc))
            SETUP.update(ok=False, error=err)
    except Exception as e:
        SETUP.update(ok=False, error=str(e))
    finally:
        SETUP["running"] = False
        _status_cache["t"] = 0


def start_setup():
    with _setup_lock:
        if SETUP["running"]:
            return
        SETUP.update(running=True, ok=None, log=[], error=None)
        threading.Thread(target=_setup_worker, daemon=True).start()


# ───────────────────────── discovery ─────────────────────────

def me_info():
    return {"app": APP, "version": VERSION, "name": socket.gethostname(), "user": getpass.getuser(),
            "os": os_kind(platform.system()), "os_full": platform.platform(terse=True)}


def beacon_server():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", BEACON_PORT))
    except OSError:
        return
    while True:
        try:
            data, addr = s.recvfrom(1024)
            if data == DISCOVER_MSG:
                info = me_info()
                info["sshd"] = bool(_status_cache["v"] and _status_cache["v"].get("server_running"))
                s.sendto(json.dumps(info).encode(), addr)
        except Exception:
            time.sleep(0.2)


def _probe_ssh(ip, port=22):
    try:
        with socket.create_connection((ip, port), timeout=0.6) as s:
            s.settimeout(1.2)
            try:
                return s.recv(256).decode("ascii", "replace").strip() or "SSH"
            except socket.timeout:
                return "SSH"
    except OSError:
        return None


def _rdns(ip):
    try:
        return socket.gethostbyaddr(ip)[0].split(".")[0]
    except Exception:
        return None


def scan_network():
    nets = [n for n in local_networks() if not n["virtual"]] or local_networks()
    own = {n["ip"] for n in local_networks()}
    targets = []
    bcasts = {"255.255.255.255"}
    for n in nets:
        try:
            net = ipaddress.ip_network("%s/%d" % (n["ip"], max(n["prefix"], 24)), strict=False)
        except ValueError:
            continue
        if not net.is_private:
            continue
        bcasts.add(str(ipaddress.ip_network("%s/%d" % (n["ip"], n["prefix"]), strict=False).broadcast_address))
        targets += [str(h) for h in net.hosts() if str(h) not in own]
    targets = list(dict.fromkeys(targets))

    found = {}

    def beacon():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.3)
        try:
            s.bind(("", 0))
            for b in bcasts:
                try:
                    s.sendto(DISCOVER_MSG, (b, BEACON_PORT))
                except OSError:
                    pass
            end = time.time() + 1.8
            while time.time() < end:
                try:
                    data, (ip, _) = s.recvfrom(2048)
                except socket.timeout:
                    continue
                if ip in own:
                    continue
                try:
                    info = json.loads(data.decode())
                except ValueError:
                    continue
                found.setdefault(ip, {}).update(app=True, name=info.get("name"), user=info.get("user"),
                                                os=info.get("os", "unknown"))
        finally:
            s.close()

    bt = threading.Thread(target=beacon)
    bt.start()
    with cf.ThreadPoolExecutor(max_workers=128) as ex:
        for ip, banner in zip(targets, ex.map(_probe_ssh, targets)):
            if banner:
                d = found.setdefault(ip, {})
                d.update(ssh=True, banner=banner)
                if d.get("os", "unknown") == "unknown":
                    d["os"] = os_kind(banner)
    bt.join()

    need = [ip for ip, d in found.items() if not d.get("name")]
    if need:
        ex = cf.ThreadPoolExecutor(max_workers=32)
        futs = {ex.submit(_rdns, ip): ip for ip in need}
        done, _ = cf.wait(futs, timeout=3)
        for f in done:
            if f.result():
                found[futs[f]]["name"] = f.result()
        ex.shutdown(wait=False)

    hosts = load_hosts()
    out = []
    for ip, d in found.items():
        paired = next((h for h in hosts if h["host"] == ip), None)
        out.append({"ip": ip, "name": d.get("name") or ip, "user": d.get("user") or "",
                    "os": d.get("os", "unknown"), "ssh": bool(d.get("ssh")), "app": bool(d.get("app")),
                    "banner": d.get("banner", ""), "paired_id": paired["id"] if paired else None})
    out.sort(key=lambda x: (not x["app"], not x["ssh"], tuple(int(p) for p in x["ip"].split("."))))
    return {"hosts": out, "networks": nets, "scanned": len(targets)}


# ───────────────────────── saved computers ─────────────────────────

_hosts_lock = threading.Lock()


def load_hosts():
    try:
        with open(HOSTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def save_hosts(hosts):
    with _hosts_lock:
        tmp = HOSTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(hosts, f, ensure_ascii=False, indent=2)
        os.replace(tmp, HOSTS_FILE)


def get_host(hid):
    h = next((h for h in load_hosts() if h["id"] == hid), None)
    if not h:
        raise ValueError(tr("The computer is not in the list"))
    return h


# ───────────────────────── SSH / SFTP ─────────────────────────

def ssh_connect(h, password=None, timeout=10):
    c = paramiko.SSHClient()
    if not os.path.exists(KNOWN_HOSTS):
        open(KNOWN_HOSTS, "w").close()
    c.load_host_keys(KNOWN_HOSTS)
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kw = dict(hostname=h["host"], port=int(h.get("port") or 22), username=h["user"], timeout=timeout,
              banner_timeout=timeout, auth_timeout=timeout, allow_agent=False, look_for_keys=False)
    if password is not None:
        kw["password"] = password
    else:
        kw["pkey"] = load_key()
    try:
        c.connect(**kw)
    except paramiko.BadHostKeyException:
        raise RuntimeError(tr("The host key of {0} has changed! Someone may be impersonating that computer. If this is "
                              "expected (the system was reinstalled), delete its line from {1}", h["host"], KNOWN_HOSTS))
    except paramiko.AuthenticationException:
        if password is not None:
            raise RuntimeError(tr("Wrong user name or password"))
        raise RuntimeError(tr("The key was not accepted. Connect that computer again."))
    except (socket.timeout, OSError) as e:
        raise ConnectError(tr("No connection to {0}: {1}", "%s:%s" % (h["host"], kw["port"]), e))
    c.get_transport().set_keepalive(20)
    return c


def ssh_exec(c, cmd, timeout=60):
    _, stdout, stderr = c.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    return out, err, stdout.channel.recv_exit_status()


WIN_ADD_KEY = r"""
$k = '__KEY__'
$adm = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$d = Join-Path $env:USERPROFILE '.ssh'; New-Item -ItemType Directory -Force -Path $d | Out-Null
$files = @(Join-Path $d 'authorized_keys')
if ($adm) { $files += Join-Path $env:ProgramData 'ssh\administrators_authorized_keys' }
foreach ($f in $files) {
    if (-not (Test-Path $f) -or -not (Select-String -Path $f -SimpleMatch $k -Quiet)) { Add-Content -Path $f -Value $k -Encoding ascii }
}
if ($adm) { icacls $files[1] /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null }
Write-Output ('NB_OK|' + $adm)
"""


def pair_host(host, port, user, password, name=None):
    if not host or not user:
        raise ValueError(tr("Enter an address and a user name"))
    pub = public_key_line()
    tmp = {"host": host, "port": port or 22, "user": user}
    c = ssh_connect(tmp, password=password or "")
    try:
        banner = c.get_transport().remote_version or ""
        is_win = "windows" in banner.lower()
        if not is_win:
            out, _, _ = ssh_exec(c, "echo %OS%", 15)
            is_win = "Windows_NT" in out
        if is_win:
            script = WIN_ADD_KEY.replace("__KEY__", pub.replace("'", "''"))
            enc = base64.b64encode(script.encode("utf-16-le")).decode()
            out, err, _ = ssh_exec(c, "powershell -NoProfile -NonInteractive -EncodedCommand " + enc)
            remote_os = "windows"
        else:
            safe = pub.replace("'", "")
            cmd = ("umask 077; mkdir -p ~/.ssh && touch ~/.ssh/authorized_keys && chmod 700 ~/.ssh && "
                   "chmod 600 ~/.ssh/authorized_keys && (grep -qxF '{k}' ~/.ssh/authorized_keys || "
                   "echo '{k}' >> ~/.ssh/authorized_keys) && echo NB_OK; uname -s").format(k=safe)
            out, err, _ = ssh_exec(c, cmd)
            remote_os = "mac" if "Darwin" in out else "linux"
        if "NB_OK" not in out:
            raise RuntimeError(tr("Could not install the key on that computer: {0}", (err or out).strip()[:300]))
        hostname = host
        try:
            o, _, _ = ssh_exec(c, "hostname", 10)
            hostname = o.strip().splitlines()[0] or host
        except Exception:
            pass
    finally:
        c.close()

    return save_verified_host(host, port, user, remote_os, name or hostname)


def save_verified_host(host, port, user, remote_os, name):
    """Checks key sign-in and saves the computer to the list."""
    hosts = load_hosts()
    existing = next((h for h in hosts if h["host"] == host and h["user"] == user and int(h.get("port", 22)) == int(port or 22)), None)
    h = existing or {"id": uuid.uuid4().hex[:10]}
    h.update(host=host, port=int(port or 22), user=user, os=remote_os, name=name or host,
             added=time.strftime("%Y-%m-%d %H:%M"))
    c2 = ssh_connect(h)
    c2.close()
    if not existing:
        hosts.append(h)
    save_hosts(hosts)
    POOL.drop(h["id"])
    return h


# ───────────────────────── passwordless pairing ─────────────────────────
# Protocol (TCP PAIR_PORT, JSON lines):
#   A → B  hello  {pub, name, user, os, commit = sha256(nA)}
#   B → A  nonce  {nB, name, user, os}          (B already holds the commitment, so A cannot pick nA to fit)
#   A → B  reveal {nA}                          (B checks the commitment)
#   both sides show code = sha256(pub|nA|nB) → 6 digits; the person at B compares them and clicks Allow
#   B → A  result {ok, user, port, os}          (if ok, A's key is now in ~/.ssh/authorized_keys on B)
# Error messages are sent in English and translated by the side that shows them.

KEY_RE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) [A-Za-z0-9+/=]{40,1200}( [^\r\n]{0,120})?$")
SSH_PORT = 22
NEEDS_SETUP = "Click \"Set up this PC\" once more on that computer to allow connections by confirmation."
INCOMING = {}           # id -> dict (requests to this computer waiting for an answer)
_incoming_lock = threading.Lock()
_recent_denied = {}     # ip -> time of refusal (stops request spam)
OUTGOING = {}           # id -> dict (our requests to other computers)
ON_INCOMING = []        # callbacks that bring the window to the front


def _sas(pub, na, nb):
    h = hashlib.sha256(("%s|%s|%s" % (pub, na, nb)).encode()).hexdigest()
    n = int(h, 16) % 1000000
    return "%03d %03d" % (n // 1000, n % 1000)


def _send(sock, obj):
    sock.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))


def _recv(f):
    line = f.readline(16384)
    if not line or not line.endswith(b"\n"):
        raise ConnectionError(tr("Connection lost"))
    return json.loads(line.decode("utf-8"))


def add_authorized_key(pub):
    """Adds a key to this user's ~/.ssh/authorized_keys."""
    if admin_keys_redirected():
        raise RuntimeError(NEEDS_SETUP)
    d = os.path.join(HOME, ".ssh")
    os.makedirs(d, exist_ok=True)
    f = os.path.join(d, "authorized_keys")
    have = ""
    if os.path.exists(f):
        with open(f, encoding="utf-8", errors="replace") as fh:
            have = fh.read()
    key_core = " ".join(pub.split()[:2])
    if key_core in have:
        return
    with open(f, "a", encoding="ascii", errors="replace", newline="\n") as fh:
        if have and not have.endswith("\n"):
            fh.write("\n")
        fh.write(pub + "\n")
    if not IS_WIN:
        os.chmod(d, 0o700)
        os.chmod(f, 0o600)


def _handle_pair(conn, addr):
    ip = addr[0]
    req = None
    try:
        conn.settimeout(15)
        f = conn.makefile("rb")
        hello = _recv(f)
        pub = str(hello.get("pub", "")).strip()
        commit = str(hello.get("commit", ""))
        if hello.get("t") != "hello" or not KEY_RE.match(pub) or not re.match(r"^[0-9a-f]{64}$", commit):
            return _send(conn, {"t": "error", "msg": "Invalid request"})
        if time.time() - _recent_denied.get(ip, 0) < 20:
            return _send(conn, {"t": "error", "msg": "The request was declined recently. Try again later."})
        st = cached_ssh_status(max_age=300)  # answer at once, do not wait for the slow check
        if not st.get("server_running"):
            return _send(conn, {"t": "error", "msg": "The SSH server is not running on that computer. "
                                                     "Click \"Set up this PC\" there."})
        if admin_keys_redirected():
            return _send(conn, {"t": "error", "msg": NEEDS_SETUP})
        with _incoming_lock:
            if any(r["status"] == "pending" for r in INCOMING.values()):
                return _send(conn, {"t": "error", "msg": "That computer is already handling another request. "
                                                         "Try again in a minute."})
            me = me_info()
            nb = secrets.token_hex(16)
            _send(conn, {"t": "nonce", "nB": nb, "name": me["name"], "user": me["user"], "os": me["os"]})
            reveal = _recv(f)
            na = str(reveal.get("nA", ""))
            if hashlib.sha256(na.encode()).hexdigest() != commit:
                return _send(conn, {"t": "error", "msg": "The request failed verification"})
            req = {"id": uuid.uuid4().hex[:8], "ip": ip, "name": str(hello.get("name", ip))[:64],
                   "user": str(hello.get("user", ""))[:64], "os": str(hello.get("os", "unknown"))[:16],
                   "code": _sas(pub, na, nb), "created": time.time(), "timeout": 90,
                   "status": "pending", "event": threading.Event(), "pub": pub}
            INCOMING[req["id"]] = req
        for cb in ON_INCOMING:
            try:
                cb()
            except Exception:
                pass
        end = time.time() + req["timeout"]
        while not req["event"].wait(1) and time.time() < end:
            # the requester cancelled or closed the program: withdraw the confirmation dialog
            if select.select([conn], [], [], 0)[0]:
                try:
                    gone = not conn.recv(1, socket.MSG_PEEK)
                except OSError:
                    gone = True
                if gone:
                    req["status"] = "cancelled"
                    return
        if req["status"] == "allowed":
            try:
                add_authorized_key(pub)
            except Exception as e:
                req["status"] = "error"
                return _send(conn, {"t": "result", "ok": False, "reason": "error", "msg": str(e)})
            me = me_info()
            _send(conn, {"t": "result", "ok": True, "user": me["user"], "port": SSH_PORT, "os": me["os"],
                         "name": me["name"]})
        else:
            if req["status"] == "pending":
                req["status"] = "timeout"
            else:
                _recent_denied[ip] = time.time()
            _send(conn, {"t": "result", "ok": False, "reason": req["status"]})
    except Exception:
        pass
    finally:
        if req:
            req["event"].set()
            threading.Timer(30, lambda: INCOMING.pop(req["id"], None)).start()
        try:
            conn.close()
        except Exception:
            pass


def pair_server():
    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("0.0.0.0", PAIR_PORT))
        srv.listen(8)
    except OSError:
        return
    while True:
        try:
            conn, addr = srv.accept()
            threading.Thread(target=_handle_pair, args=(conn, addr), daemon=True).start()
        except Exception:
            time.sleep(0.2)


def answer_incoming(rid, allow):
    r = INCOMING.get(rid)
    if not r or r["status"] != "pending":
        raise ValueError(tr("This request is no longer active"))
    r["status"] = "allowed" if allow else "denied"
    r["event"].set()


def incoming_list():
    out = []
    for r in list(INCOMING.values()):
        if r["status"] == "pending":
            left = max(0, int(r["timeout"] - (time.time() - r["created"])))
            out.append({k: r[k] for k in ("id", "ip", "name", "user", "os", "code")} | {"left": left})
    return out


def _outgoing_worker(job, ip, port):
    sock = None
    try:
        pub = public_key_line()
        na = secrets.token_hex(16)
        me = me_info()
        try:
            sock = socket.create_connection((ip, port), timeout=5)
        except OSError:
            raise RuntimeError(tr("NetBridge is not running on {0}, or its firewall blocks port {1}. Start NetBridge on "
                                  "that computer and click \"Set up this PC\" there.", ip, port))
        job["sock"] = sock
        if job["status"] == "cancelled":
            return
        sock.settimeout(15)
        f = sock.makefile("rb")
        _send(sock, {"t": "hello", "pub": pub, "name": me["name"], "user": me["user"], "os": me["os"],
                     "commit": hashlib.sha256(na.encode()).hexdigest()})
        msg = _recv(f)
        if msg.get("t") == "error":
            raise RuntimeError(tr(msg.get("msg") or "Request refused"))
        if job["status"] == "cancelled":
            return
        nb = str(msg.get("nB", ""))
        job.update(remote_name=msg.get("name") or ip, remote_user=msg.get("user", ""))
        _send(sock, {"t": "reveal", "nA": na})
        if job["status"] == "cancelled":
            return
        job.update(status="waiting", code=_sas(pub, na, nb))
        sock.settimeout(120)
        res = _recv(f)
        if res.get("t") == "error":
            raise RuntimeError(tr(res.get("msg") or "Request refused"))
        if not res.get("ok"):
            reason = res.get("reason")
            job["status"] = {"denied": "denied", "timeout": "timeout"}.get(reason, "error")
            if job["status"] == "error":
                job["error"] = tr(res.get("msg") or "Error on that computer")
            return
        job["status"] = "verifying"
        h = save_verified_host(ip, int(res.get("port") or 22), res.get("user") or job["remote_user"],
                               res.get("os", "unknown"), res.get("name") or job["remote_name"])
        job.update(status="done", host=h)
    except Exception as e:
        if job["status"] != "cancelled":
            job.update(status="error", error=str(e) or e.__class__.__name__)
    finally:
        if sock:
            try:
                sock.close()
            except Exception:
                pass


def start_outgoing(ip, port=None):
    if not ip:
        raise ValueError(tr("Enter an address"))
    job = {"id": uuid.uuid4().hex[:8], "ip": ip, "status": "connecting", "code": None, "error": None,
           "host": None, "remote_name": ip, "remote_user": "", "sock": None}
    OUTGOING[job["id"]] = job
    threading.Thread(target=_outgoing_worker, args=(job, ip, int(port or PAIR_PORT)), daemon=True).start()
    return job["id"]


def outgoing_state(jid):
    j = OUTGOING.get(jid)
    if not j:
        raise ValueError(tr("Request not found"))
    return {k: v for k, v in j.items() if k != "sock"}


def cancel_outgoing(jid):
    j = OUTGOING.get(jid)
    if j and j["status"] in ("connecting", "waiting"):
        # the socket may appear a moment later; the worker checks the status itself
        j["status"] = "cancelled"
        if j.get("sock"):
            try:
                j["sock"].shutdown(socket.SHUT_RDWR)  # close() alone keeps the connection while makefile() is alive
                j["sock"].close()
            except Exception:
                pass


class SftpPool:
    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}  # id -> [client, sftp, lock]

    def get(self, hid):
        with self.lock:
            e = self.items.get(hid)
            if e and e[0].get_transport() and e[0].get_transport().is_active():
                return e
            if e:
                try:
                    e[0].close()
                except Exception:
                    pass
            c = ssh_connect(get_host(hid))
            e = [c, c.open_sftp(), threading.Lock()]
            self.items[hid] = e
            return e

    def drop(self, hid):
        with self.lock:
            e = self.items.pop(hid, None)
        if e:
            try:
                e[0].close()
            except Exception:
                pass


POOL = SftpPool()
WIN_DRIVE = re.compile(r"^/[A-Za-z]:/?$")


def remote_parent(path):
    if path in ("", "/"):
        return None
    if WIN_DRIVE.match(path):
        return "/"
    p = posixpath.dirname(path.rstrip("/")) or "/"
    if re.match(r"^/[A-Za-z]:$", p):
        p += "/"
    return p


def rjoin(base, name):
    if base.endswith("/"):
        return base + name
    return base + "/" + name


def list_remote(hid, path):
    _, sftp, lock = POOL.get(hid)
    with lock:
        try:
            if not path:
                path = sftp.normalize(".")
            if re.match(r"^/[A-Za-z]:$", path):
                path += "/"
            attrs = sftp.listdir_attr(path)
        except (OSError, EOFError, paramiko.SSHException) as e:
            if isinstance(e, (EOFError, paramiko.SSHException)):
                POOL.drop(hid)
            raise RuntimeError(tr("Could not open {0}: {1}", path, describe_error(e)))
    entries = []
    for a in attrs:
        mode = a.st_mode or 0
        isdir = stat.S_ISDIR(mode)
        entries.append({"name": a.filename, "path": rjoin(path, a.filename), "dir": isdir,
                        "size": 0 if isdir else (a.st_size or 0), "mtime": a.st_mtime or 0,
                        "hidden": a.filename.startswith(".")})
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    return {"path": path, "parent": remote_parent(path), "entries": entries}


def list_local(path):
    if not path:
        path = HOME
    if path == "::drives":
        drives = []
        if IS_WIN:
            for L in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                p = L + ":\\"
                if os.path.exists(p):
                    drives.append({"name": L + ":", "path": p, "dir": True, "size": 0, "mtime": 0, "hidden": False})
        return {"path": "::drives", "parent": None, "entries": drives}
    path = os.path.abspath(path)
    entries = []
    try:
        it = list(os.scandir(path))
    except OSError as e:
        raise RuntimeError(tr("Could not open {0}: {1}", path, describe_error(e)))
    for d in it:
        try:
            isdir = d.is_dir()
            st = d.stat()
            hidden = d.name.startswith(".")
            if IS_WIN and getattr(st, "st_file_attributes", 0) & 2:
                hidden = True
            entries.append({"name": d.name, "path": d.path, "dir": isdir, "size": 0 if isdir else st.st_size,
                            "mtime": st.st_mtime, "hidden": hidden})
        except OSError:
            continue
    entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
    parent = os.path.dirname(path)
    if parent == path:
        parent = "::drives" if IS_WIN else None
    return {"path": path, "parent": parent, "entries": entries}


def make_dir(side, hid, path, name):
    if not name or "/" in name or "\\" in name:
        raise ValueError(tr("Invalid folder name"))
    if side == "local":
        os.makedirs(os.path.join(path, name), exist_ok=False)
    else:
        _, sftp, lock = POOL.get(hid)
        with lock:
            sftp.mkdir(rjoin(path, name))


# ───────────────────────── transfers ─────────────────────────
# Every file is copied on its own: into "<name>.nbpart" first, then renamed over the target, so a broken
# transfer never damages an existing file. A file that fails is retried; if it keeps failing it is skipped
# and listed in the report, and the job moves on to the next one.

MAX_ATTEMPTS = 3
RETRY_DELAYS = (1.5, 4)      # seconds before the 2nd and the 3rd attempt
STALL_TIMEOUT = 30           # no data for this long means the connection is dead
PART = ".nbpart"
WIN_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.I)


class Cancelled(Exception):
    pass


def is_connection_error(e):
    return isinstance(e, (ConnectError, EOFError, paramiko.SSHException, socket.timeout, ConnectionError)) \
        or "Socket is closed" in str(e)


def describe_error(e):
    """A short reason a person can act on."""
    if isinstance(e, ConnectError):
        return str(e)
    if is_connection_error(e):
        return tr("Connection lost")
    code = getattr(e, "errno", None)
    if code == errno.ENOENT:
        return tr("File or folder not found")
    if code in (errno.EACCES, errno.EPERM):
        return tr("Access denied or the file is in use")
    if code == errno.ENOSPC:
        return tr("Not enough disk space")
    if str(e) == "Failure":  # the only detail SFTP servers give for most errors
        return tr("The other computer refused (no disk space, file in use or invalid name)")
    return getattr(e, "strerror", None) or str(e) or e.__class__.__name__


def local_long(path):
    """Lets Windows open paths longer than 260 characters."""
    if not IS_WIN:
        return path
    path = os.path.abspath(path)
    if len(path) < 240 or path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path


def safe_local_name(name):
    """A remote file name made valid here; also stops names such as "..\\x" from leaving the folder."""
    if IS_WIN:
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .") or "_"
        if WIN_RESERVED.match(name):
            name = "_" + name
    return "_" if name in ("", ".", "..") or "/" in name else name


class Job:
    def __init__(self, host, direction, pairs, dest):
        self.id = uuid.uuid4().hex[:8]
        self.host_id = host["id"]
        self.host_name = host.get("name") or host["host"]
        self.direction = direction
        self.pairs = pairs        # [(source, destination)], files or folders
        self.dest = dest
        self.total = 0            # bytes
        self.done = 0             # bytes of transferred files plus the current one
        self.skipped = 0          # bytes of files given up on
        self.files = 0
        self.ok = []              # [(source, size)]
        self.failed = []          # [{src, dst, size, error, attempts, retry}]
        self.current = ""
        self.cur_done = 0
        self.cur_total = 0
        self.attempt = 1
        self.last_error = ""      # why the current file is being retried
        self.status = "preparing"
        self.error = None
        self.cancel = threading.Event()
        self.started = time.time()
        self.finished = None
        self.samples = deque()

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def progress(self, base, x):
        self.cur_done, self.done = x, base + x
        now = time.time()
        if not self.samples or now - self.samples[-1][0] >= 0.25:
            self.samples.append((now, self.done))
            while now - self.samples[0][0] > 6:
                self.samples.popleft()

    def fail(self, src, dst, size, error, attempts=1, retry=True):
        self.failed.append({"src": src, "dst": dst, "size": size, "error": error, "attempts": attempts,
                            "retry": retry})

    def names(self):
        return [re.split(r"[/\\]", s.rstrip("/\\"))[-1] or s for s, _ in self.pairs]

    def speed(self):
        if self.finished:
            dur = self.finished - self.started
            return self.done / dur if dur > 0 else 0
        s = list(self.samples)
        if len(s) < 2 or self.attempt > 1 and not self.cur_done:
            return 0
        dt = time.time() - s[0][0]
        return max(0, (s[-1][1] - s[0][1]) / dt) if dt > 0 else 0

    def to_dict(self):
        names = self.names()
        return {"id": self.id, "host": self.host_name, "host_id": self.host_id, "direction": self.direction,
                "title": names[0], "more": len(names) - 1, "dest": self.dest,
                "total": self.total, "done": self.done, "skipped": self.skipped,
                "files": self.files, "files_done": len(self.ok), "files_failed": len(self.failed),
                "current": self.current, "cur_done": self.cur_done, "cur_total": self.cur_total,
                "attempt": self.attempt, "attempts": MAX_ATTEMPTS, "last_error": self.last_error,
                "status": self.status, "error": self.error, "speed": self.speed(), "started": self.started,
                "seconds": (self.finished or time.time()) - self.started}

    def report(self):
        d = self.to_dict()
        d["failed"] = list(self.failed)
        d["ok"] = [{"src": s, "size": n} for s, n in self.ok[-500:]]
        d["can_retry"] = bool(self.finished) and any(f["retry"] for f in self.failed)
        return d


JOBS = {}
_jobs_lock = threading.Lock()


class JobConnection:
    """The job's own SFTP session, reopened after a connection failure."""

    def __init__(self, host):
        self.host = host
        self.client = self._sftp = None

    def sftp(self):
        if self._sftp is None:
            self.client = ssh_connect(self.host)
            self._sftp = paramiko.SFTPClient.from_transport(self.client.get_transport(), window_size=2 ** 27,
                                                            max_packet_size=2 ** 15)
            self._sftp.get_channel().settimeout(STALL_TIMEOUT)
        return self._sftp

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = self._sftp = None


def _rstat_isdir(sftp, p):
    try:
        return stat.S_ISDIR(sftp.stat(p).st_mode or 0)
    except FileNotFoundError:
        return None


def _rmkdirs(sftp, p, cache):
    if not p or p in cache or p == "/":
        return
    if _rstat_isdir(sftp, p) is None:
        _rmkdirs(sftp, remote_parent(p), cache)
        sftp.mkdir(p)
    cache.add(p)


def is_folder_link(path):
    st = os.lstat(path)
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == 0xA0000003  # Windows junction


def _plan_upload(job, src, dst, files, dirs):
    if not os.path.isdir(local_long(src)):
        try:
            files.append((src, dst, os.path.getsize(local_long(src))))
        except OSError as e:
            job.fail(src, dst, 0, describe_error(e))
        return
    dirs.append((src, dst))
    try:
        entries = sorted(os.scandir(local_long(src)), key=lambda e: e.name.lower())
    except OSError as e:
        return job.fail(src, dst, 0, describe_error(e))
    for e in entries:
        job.check()
        s, d = os.path.join(src, e.name), rjoin(dst, e.name)
        try:
            is_dir = e.is_dir()
            loop = is_dir and is_folder_link(e.path)
            special = not is_dir and not e.is_file() and os.path.exists(e.path)
        except OSError as x:
            job.fail(s, d, 0, describe_error(x))
            continue
        if loop:
            job.fail(s, d, 0, tr("Links to folders are not copied"), retry=False)
        elif special:
            job.fail(s, d, 0, tr("Not a regular file"), retry=False)
        else:
            _plan_upload(job, s, d, files, dirs)


def _plan_download(job, sftp, src, dst, files, dirs, attr=None):
    """attr comes from a folder listing, where links are reported as links."""
    try:
        linked = attr is not None and stat.S_ISLNK(attr.st_mode or 0)
        if attr is None or linked:
            attr = sftp.stat(src)
        mode = attr.st_mode or 0
        if stat.S_ISDIR(mode):
            if linked:
                return job.fail(src, dst, 0, tr("Links to folders are not copied"), retry=False)
            dirs.append((src, dst))
            children = sorted(sftp.listdir_attr(src), key=lambda a: a.filename.lower())
        elif stat.S_IFMT(mode) and not stat.S_ISREG(mode):
            return job.fail(src, dst, 0, tr("Not a regular file"), retry=False)
        else:
            return files.append((src, dst, attr.st_size or 0))
    except OSError as e:
        if is_connection_error(e):
            raise
        return job.fail(src, dst, 0, describe_error(e))
    used = set()
    for a in children:
        job.check()
        name = base = safe_local_name(a.filename)
        n = 1
        while (name.lower() if IS_WIN else name) in used:  # "a:b" and "a?b", or "A" and "a"
            n += 1
            stem, ext = os.path.splitext(base)
            name = "%s (%d)%s" % (stem, n, ext)
        used.add(name.lower() if IS_WIN else name)
        _plan_download(job, sftp, rjoin(src, a.filename), os.path.join(dst, name), files, dirs, a)


def _put(sftp, src, dst, cb, cache):
    _rmkdirs(sftp, remote_parent(dst), cache)
    tmp = dst + PART
    try:
        sftp.put(local_long(src), tmp, callback=cb, confirm=True)
        try:
            old = sftp.stat(dst)
        except FileNotFoundError:
            old = None
        if old is not None:
            if stat.S_ISDIR(old.st_mode or 0):
                raise OSError(tr("A folder with this name already exists"))
            try:
                sftp.chmod(tmp, stat.S_IMODE(old.st_mode))
            except OSError:
                pass
        try:
            sftp.posix_rename(tmp, dst)
        except OSError:
            if old is not None:
                sftp.remove(dst)
            sftp.rename(tmp, dst)
    except BaseException as e:
        if not is_connection_error(e):
            try:
                sftp.remove(tmp)
            except Exception:
                pass
        raise


def _get(sftp, src, dst, cb):
    dst = local_long(dst)
    tmp = local_long(dst + PART)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.isdir(dst):
        raise OSError(tr("A folder with this name already exists"))
    try:
        sftp.get(src, tmp, callback=cb)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _with_retries(job, conn, action):
    """Runs action(sftp), up to MAX_ATTEMPTS times. Returns None, or the last exception."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        job.attempt = attempt
        job.check()
        try:
            action(conn.sftp())
            return None
        except Cancelled:
            raise
        except Exception as e:
            error = e
            # sftp errors leave the session usable, anything else does not
            if is_connection_error(e) or not isinstance(e, OSError):
                conn.close()
        job.cur_done = 0
        job.last_error = describe_error(error)
        if attempt < MAX_ATTEMPTS and job.cancel.wait(RETRY_DELAYS[attempt - 1]):
            raise Cancelled()
    return error


def run_job(job):
    conn = None
    try:
        conn = JobConnection(get_host(job.host_id))
        files, dirs = [], []

        def plan(sftp):
            files.clear(), dirs.clear(), job.failed.clear()
            for src, dst in job.pairs:
                if job.direction == "upload":
                    _plan_upload(job, src, dst, files, dirs)
                else:
                    _plan_download(job, sftp, src, dst, files, dirs)

        error = _with_retries(job, conn, plan)
        if error:
            raise error
        job.total = sum(f[2] for f in files)
        job.files = len(files) + len(job.failed)
        job.attempt, job.last_error, job.status = 1, "", "running"

        cache = set()
        for src, dst in dirs:  # folders first, so that empty ones are created too
            job.check()
            try:
                if job.direction == "upload":
                    _rmkdirs(conn.sftp(), dst, cache)
                else:
                    os.makedirs(local_long(dst), exist_ok=True)
            except Exception as e:  # its files will report the reason; an empty folder has to do it here
                if is_connection_error(e):
                    conn.close()
                elif not any(f[0].startswith(src) for f in files):
                    job.files += 1
                    job.fail(src, dst, 0, describe_error(e))

        for i, (src, dst, size) in enumerate(files):
            job.check()
            base = job.done
            job.current = re.split(r"[/\\]", src)[-1]
            job.cur_done, job.cur_total, job.last_error = 0, size, ""

            def cb(x, _total, base=base):
                job.progress(base, x)
                job.check()

            def copy(sftp, src=src, dst=dst, cb=cb):
                if job.direction == "upload":
                    _put(sftp, src, dst, cb, cache)
                else:
                    _get(sftp, src, dst, cb)

            error = _with_retries(job, conn, copy)
            if error is None:
                job.done = base + size
                job.ok.append((src, size))
                continue
            job.done = base
            job.skipped += size
            job.fail(src, dst, size, describe_error(error), MAX_ATTEMPTS)
            if is_connection_error(error):  # the computer is gone: do not wait for every remaining file
                for s, d, n in files[i + 1:]:
                    job.skipped += n
                    job.fail(s, d, n, tr("Not attempted: the connection was lost"), 0)
                break
        if not job.failed:
            job.status = "done"
        elif job.ok:
            job.status = "partial"
        else:
            job.status = "error"
            job.error = job.failed[0]["error"]
    except Cancelled:
        job.status = "cancelled"
    except Exception as e:
        job.status = "error"
        job.error = describe_error(e)
    finally:
        job.current = ""
        job.finished = time.time()
        if conn:
            conn.close()


def _start(job):
    with _jobs_lock:
        JOBS[job.id] = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return job.to_dict()


def start_transfer(hid, direction, items, dest):
    if direction not in ("upload", "download"):
        raise ValueError("direction")
    if not items:
        raise ValueError(tr("No files selected"))
    if not dest or dest == "::drives":
        raise ValueError(tr("Open a destination folder first"))
    pairs = []
    for item in items:
        if direction == "upload":
            name = os.path.basename(item.rstrip("/\\")) or item
            pairs.append((os.path.abspath(item), rjoin(dest, re.sub(r"[:/\\\\]", "", name) or "root")))
        else:
            name = posixpath.basename(item.rstrip("/"))
            pairs.append((item, os.path.join(dest, safe_local_name(name))))
    return _start(Job(get_host(hid), direction, pairs, dest))


def retry_failed(jid):
    """A new job with only the files that the given job could not transfer."""
    old = JOBS[jid]
    pairs = [(f["src"], f["dst"]) for f in old.failed if f["retry"]]
    if not old.finished or not pairs:
        raise ValueError(tr("No files selected"))
    return _start(Job(get_host(old.host_id), old.direction, pairs, old.dest))


# ───────────────────────── HTTP API ─────────────────────────

TOKEN = secrets.token_urlsafe(24)
ALLOWED_HOSTS = set()


def render_ui():
    """index.html with the current language's strings embedded."""
    data = {"lang": i18n.current(), "pref": load_settings().get("lang", "auto"), "langs": i18n.LANGS,
            "strings": i18n.strings()}
    with open(UI_FILE, encoding="utf-8") as f:
        html = f.read()
    return html.replace("/*I18N*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"), 1).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "NetBridge/" + VERSION

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _guard(self):
        if self.headers.get("Host") not in ALLOWED_HOSTS:
            self._json({"error": "forbidden"}, 403)
            return False
        if self.path.startswith("/api/") and not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            self._json({"error": "forbidden"}, 403)
            return False
        return True

    def do_GET(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, render_ui(), "text/html; charset=utf-8")
            if u.path == "/api/status":
                fresh = q.get("fresh") == "1"
                return self._json({"me": me_info(), "ssh": cached_ssh_status(0 if fresh else 15),
                                   "networks": local_networks(), "places": places(), "home": HOME,
                                   "setup": SETUP, "is_win": IS_WIN, "version": VERSION})
            if u.path == "/api/setup":
                return self._json(SETUP)
            if u.path == "/api/scan":
                return self._json(scan_network())
            if u.path == "/api/hosts":
                return self._json({"hosts": load_hosts()})
            if u.path == "/api/lls":
                return self._json(list_local(q.get("path", "")))
            if u.path == "/api/rls":
                return self._json(list_remote(q["host"], q.get("path", "")))
            if u.path == "/api/jobs":
                with _jobs_lock:
                    jobs = [j.to_dict() for j in JOBS.values()]
                jobs.sort(key=lambda j: -j["started"])
                return self._json({"jobs": jobs})
            if u.path == "/api/jobs/report":
                return self._json(JOBS[q["id"]].report())
            if u.path == "/api/pubkey":
                return self._json({"key": public_key_line()})
            if u.path == "/api/incoming":
                return self._json({"requests": incoming_list()})
            if u.path == "/api/pairask":
                return self._json(outgoing_state(q["id"]))
            return self._json({"error": "not found"}, 404)
        except Exception as e:
            return self._json({"error": str(e) or e.__class__.__name__}, 400)

    def do_POST(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if u.path == "/api/setup":
                start_setup()
                return self._json(SETUP)
            if u.path == "/api/pair":
                h = pair_host(body.get("host", "").strip(), int(body.get("port") or 22),
                              body.get("user", "").strip(), body.get("password", ""), body.get("name") or None)
                return self._json({"host": h})
            if u.path == "/api/pairask":
                return self._json({"id": start_outgoing(body.get("host", "").strip(), body.get("port"))})
            if u.path == "/api/pairask/cancel":
                cancel_outgoing(body.get("id"))
                return self._json({"ok": True})
            if u.path == "/api/incoming/answer":
                answer_incoming(body.get("id"), bool(body.get("allow")))
                return self._json({"ok": True})
            if u.path == "/api/hosts/remove":
                hosts = [h for h in load_hosts() if h["id"] != body.get("id")]
                save_hosts(hosts)
                POOL.drop(body.get("id"))
                return self._json({"hosts": hosts})
            if u.path == "/api/mkdir":
                make_dir(body["side"], body.get("host"), body["path"], body["name"].strip())
                return self._json({"ok": True})
            if u.path == "/api/transfer":
                return self._json({"job": start_transfer(body["host"], body["direction"], body["items"], body["dest"])})
            if u.path == "/api/jobs/retry":
                return self._json({"job": retry_failed(body["id"])})
            if u.path == "/api/lang":
                pref = body.get("lang")
                save_settings(lang=pref if pref in i18n.LANGS else "auto")
                return self._json({"lang": i18n.set_language(pref)})
            if u.path == "/api/jobs/cancel":
                j = JOBS.get(body.get("id"))
                if j:
                    j.cancel.set()
                return self._json({"ok": True})
            if u.path == "/api/jobs/clear":
                with _jobs_lock:
                    for k in [k for k, j in JOBS.items() if j.finished]:
                        del JOBS[k]
                return self._json({"ok": True})
            return self._json({"error": "not found"}, 404)
        except Exception as e:
            return self._json({"error": str(e) or e.__class__.__name__}, 400)


# ───────────────────────── window ─────────────────────────

def find_app_browser():
    cands = []
    if IS_WIN:
        for env in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            root = os.environ.get(env)
            if root:
                cands += [os.path.join(root, r"Microsoft\Edge\Application\msedge.exe"),
                          os.path.join(root, r"Google\Chrome\Application\chrome.exe")]
    else:
        cands += [shutil.which(x) or "" for x in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge")]
        cands.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    return next((c for c in cands if c and os.path.exists(c)), None)


def dark_titlebar(title):
    """Dark title bar on Windows 10/11 (DWMWA_USE_IMMERSIVE_DARK_MODE) and its colour."""
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if not hwnd:
            return
        dwm = ctypes.windll.dwmapi
        on = ctypes.c_int(1)
        for attr in (20, 19):  # 20: Win10 20H1+/Win11, 19: earlier builds
            if dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), attr, ctypes.byref(on), ctypes.sizeof(on)) == 0:
                break
        caption = ctypes.c_int(0x001B1B1B)  # COLORREF 0x00BBGGRR — title bar colour (Win11)
        dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), 35, ctypes.byref(caption), ctypes.sizeof(caption))
    except Exception:
        pass


def native_window(url):
    """Native application window (pywebview). Returns False if it is not available."""
    try:
        import webview
        if IS_WIN:
            from webview.platforms import winforms  # noqa: F401  (surfaces the real reason if something is wrong)
        title = "NetBridge — SSH Transfer"
        win = webview.create_window(title, url, width=1360, height=860, min_size=(980, 620),
                                    background_color="#222324", text_select=False)
        if IS_WIN:
            win.events.shown += lambda: dark_titlebar(title)

        def bring_to_front():
            # incoming request: keep the window on top for a couple of seconds
            try:
                win.restore()
                win.on_top = True
                threading.Timer(2.5, lambda: setattr(win, "on_top", False)).start()
            except Exception:
                pass

        ON_INCOMING.append(bring_to_front)
        webview.start(gui="edgechromium" if IS_WIN else None, private_mode=False,
                      storage_path=os.path.join(DATA_DIR, "webview"))
        return True
    except BaseException:
        import traceback
        with open(os.path.join(DATA_DIR, "window.log"), "w", encoding="utf-8") as f:
            traceback.print_exc(file=f)
        return False


def open_window(url):
    exe = find_app_browser()
    if not exe:
        return None
    profile = os.path.join(DATA_DIR, "window-profile")
    return subprocess.Popen([exe, "--app=" + url, "--user-data-dir=" + profile, "--window-size=1360,860",
                             "--no-first-run", "--no-default-browser-check", "--disable-features=Translate",
                             "--lang=" + i18n.current()])


def main():
    global PAIR_PORT, SSH_PORT
    mode = "window"
    if "--browser" in sys.argv:
        mode = "browser"
    if "--no-window" in sys.argv:
        mode = "none"
    port = 0
    for a in sys.argv:
        if a.startswith("--port="):
            port = int(a.split("=", 1)[1])
        if a.startswith("--pair-port="):   # for tests on one computer
            PAIR_PORT = int(a.split("=", 1)[1])
        if a.startswith("--ssh-port="):
            SSH_PORT = int(a.split("=", 1)[1])
    threading.Thread(target=beacon_server, daemon=True).start()
    threading.Thread(target=pair_server, daemon=True).start()
    threading.Thread(target=cached_ssh_status, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    port = srv.server_address[1]
    ALLOWED_HOSTS.update({"127.0.0.1:%d" % port, "localhost:%d" % port})
    url = "http://127.0.0.1:%d/?t=%s" % (port, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if sys.stdout:
        print("%s %s is running: %s" % (APP, VERSION, url), flush=True)
    if mode == "window" and native_window(url):
        srv.shutdown()
        os._exit(0)
    proc = open_window(url) if mode == "window" else None
    if mode == "browser" or (mode == "window" and not proc):
        webbrowser.open(url)
    try:
        if proc:
            proc.wait()
        else:
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    srv.shutdown()


if __name__ == "__main__":
    main()
