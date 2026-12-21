"""NetBridge installer and uninstaller for Windows (current user, no administrator rights).

NetBridge-Setup.exe                      setup wizard
NetBridge-Setup.exe --silent [options]   silent installation
  --dir=FOLDER  --no-desktop  --no-startmenu  --no-register  --shortcut-dir=FOLDER (for tests)
uninstall.exe --uninstall [--silent] [--purge]  removal (--purge also deletes ~/.netbridge)
"""
import base64
import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import winreg

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import i18n  # noqa: E402
from i18n import tr  # noqa: E402
from version import VERSION  # noqa: E402

APP = "NetBridge"
PUBLISHER = "NetBridge"
RES = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
PAYLOAD = os.path.join(RES, "payload", "NetBridge.exe")
HTML = os.path.join(RES, "setup.html")
DEFAULT_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "Programs", APP)
UNINST_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\NetBridge"
DATA_DIR = os.path.join(os.path.expanduser("~"), ".netbridge")
EXE_NAME = "NetBridge.exe"
UNINSTALLER = "uninstall.exe"
MANIFEST = "install.json"
NO_WINDOW = 0x08000000
DETACHED = 0x00000008

ARGS = sys.argv[1:]


def arg(name, default=None):
    for a in ARGS:
        if a.startswith("--%s=" % name):
            return a.split("=", 1)[1]
    return default


def flag(name):
    return ("--" + name) in ARGS


# ───────────────────────── system ─────────────────────────

def folder(csidl):
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf)
    return buf.value


def desktop_dir():
    return arg("shortcut-dir") or folder(0x10)  # CSIDL_DESKTOPDIRECTORY


def programs_dir():
    return arg("shortcut-dir") or folder(0x02)  # CSIDL_PROGRAMS (Start menu)


def run_ps(script, timeout=60):
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-EncodedCommand", enc], capture_output=True, timeout=timeout, creationflags=NO_WINDOW)


def make_shortcut(lnk, target, desc):
    q = lambda s: s.replace("'", "''")  # noqa: E731
    r = run_ps("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');$s.TargetPath='%s';"
               "$s.WorkingDirectory='%s';$s.IconLocation='%s,0';$s.Description='%s';$s.Save()"
               % (q(lnk), q(target), q(os.path.dirname(target)), q(target), q(desc)))
    if r.returncode != 0 or not os.path.exists(lnk):
        raise RuntimeError(tr("Could not create the shortcut {0}", lnk))


def kill_running(install_dir):
    """Closes NetBridge.exe started from the installation folder."""
    exe = os.path.join(install_dir, EXE_NAME).replace("'", "''")
    run_ps("Get-CimInstance Win32_Process -Filter \"Name='%s'\" | Where-Object { $_.ExecutablePath -eq '%s' } | "
           "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" % (EXE_NAME, exe), 30)


def read_installed():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINST_KEY) as k:
            loc = winreg.QueryValueEx(k, "InstallLocation")[0]
            ver = winreg.QueryValueEx(k, "DisplayVersion")[0]
            if os.path.exists(os.path.join(loc, EXE_NAME)):
                return loc, ver
    except OSError:
        pass
    return None, None


def register(install_dir, size_kb):
    exe = os.path.join(install_dir, EXE_NAME)
    un = os.path.join(install_dir, UNINSTALLER)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINST_KEY) as k:
        for name, val in (("DisplayName", APP), ("DisplayVersion", VERSION), ("Publisher", PUBLISHER),
                          ("DisplayIcon", exe + ",0"), ("InstallLocation", install_dir),
                          ("UninstallString", '"%s" --uninstall' % un),
                          ("QuietUninstallString", '"%s" --uninstall --silent' % un),
                          ("InstallDate", time.strftime("%Y%m%d")),
                          ("Comments", tr("File transfer on the local network over SSH"))):
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, val)
        for name, val in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", int(size_kb))):
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, val)


def unregister():
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINST_KEY)
    except OSError:
        pass


# ───────────────────────── install / uninstall ─────────────────────────

STATE = {"steps": [], "current": -1, "pct": 0, "done": False, "error": None, "dir": None}


def _steps(names):
    STATE.update(steps=[{"name": n, "status": "wait"} for n in names], current=-1, pct=0, done=False, error=None)


def _step(i):
    if STATE["current"] >= 0:
        STATE["steps"][STATE["current"]]["status"] = "ok"
    STATE["current"] = i
    STATE["steps"][i]["status"] = "run"


def _finish():
    if STATE["current"] >= 0:
        STATE["steps"][STATE["current"]]["status"] = "ok"
    STATE.update(pct=100, done=True)


def _fail(e):
    if STATE["current"] >= 0:
        STATE["steps"][STATE["current"]]["status"] = "err"
    msg = str(e) or e.__class__.__name__
    if isinstance(e, PermissionError):
        msg = tr("No access to the folder. Choose a folder in your profile, such as the default one, or close NetBridge.") + "\n" + msg
    STATE.update(error=msg, done=True)


def do_install(opts):
    target = os.path.abspath(os.path.expandvars(opts.get("dir") or DEFAULT_DIR))
    STATE["dir"] = target
    _steps([tr("Closing NetBridge if it is running"), tr("Copying program files"), tr("Creating shortcuts"),
            tr("Registering in Installed apps")])
    try:
        _step(0)
        os.makedirs(target, exist_ok=True)
        kill_running(target)
        time.sleep(0.3)

        _step(1)
        exe = os.path.join(target, EXE_NAME)
        total = os.path.getsize(PAYLOAD)
        done = 0
        tmp = exe + ".new"
        with open(PAYLOAD, "rb") as src, open(tmp, "wb") as dst:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                dst.write(chunk)
                done += len(chunk)
                STATE["pct"] = 5 + int(70 * done / total)
        for _ in range(20):
            try:
                os.replace(tmp, exe)
                break
            except PermissionError:
                time.sleep(0.25)
        else:
            raise PermissionError(tr("{0} is in use. Close NetBridge and try again.", exe))
        me = sys.executable if getattr(sys, "frozen", False) else None
        un = os.path.join(target, UNINSTALLER)
        if me and os.path.abspath(me).lower() != un.lower():
            shutil.copyfile(me, un)
        STATE["pct"] = 80

        _step(2)
        created = []
        if opts.get("desktop", True):
            lnk = os.path.join(desktop_dir(), APP + ".lnk")
            make_shortcut(lnk, exe, tr("File transfer on the local network over SSH"))
            created.append(lnk)
        if opts.get("startmenu", True):
            lnk = os.path.join(programs_dir(), APP + ".lnk")
            make_shortcut(lnk, exe, tr("File transfer on the local network over SSH"))
            created.append(lnk)
        STATE["pct"] = 90

        _step(3)
        registered = bool(opts.get("register", True))
        if registered:
            size = sum(os.path.getsize(os.path.join(target, f)) for f in os.listdir(target)
                       if os.path.isfile(os.path.join(target, f))) // 1024
            register(target, size)
        with open(os.path.join(target, MANIFEST), "w", encoding="utf-8") as f:
            json.dump({"version": VERSION, "dir": target, "shortcuts": created, "registered": registered,
                       "installed": time.strftime("%Y-%m-%d %H:%M")}, f, ensure_ascii=False, indent=2)
        _finish()
    except Exception as e:
        _fail(e)


def do_uninstall(opts):
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    target = opts.get("dir") or here
    STATE["dir"] = target
    _steps([tr("Closing NetBridge if it is running"), tr("Removing shortcuts"), tr("Removing program files"),
            tr("Removing from Installed apps")] + ([tr("Removing settings and keys")] if opts.get("purge") else []))
    try:
        manifest = {}
        try:
            with open(os.path.join(target, MANIFEST), encoding="utf-8") as f:
                manifest = json.load(f)
        except (OSError, ValueError):
            pass
        _step(0)
        kill_running(target)
        time.sleep(0.3)
        STATE["pct"] = 15

        _step(1)
        lnks = manifest.get("shortcuts") or [os.path.join(desktop_dir(), APP + ".lnk"),
                                              os.path.join(programs_dir(), APP + ".lnk")]
        for lnk in lnks:
            try:
                os.remove(lnk)
            except OSError:
                pass
        STATE["pct"] = 35

        _step(2)
        for name in (EXE_NAME, EXE_NAME + ".new", MANIFEST):
            p = os.path.join(target, name)
            for _ in range(20):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                    break
                except PermissionError:
                    time.sleep(0.25)
        STATE["pct"] = 70

        _step(3)
        if manifest.get("registered", True):
            installed, _ = read_installed()
            if installed is None or os.path.normcase(installed) == os.path.normcase(target):
                unregister()
        STATE["pct"] = 85

        if opts.get("purge"):
            _step(4)
            shutil.rmtree(DATA_DIR, ignore_errors=True)
        _finish()
    except Exception as e:
        _fail(e)


def self_destruct(target):
    """Deletes uninstall.exe and the empty installation folder after this process exits."""
    un = os.path.join(target, UNINSTALLER)
    lines = [
        "@echo off",
        "set n=0",
        ":loop",
        'del /f /q "' + un + '" >nul 2>&1',
        'if not exist "' + un + '" goto ok',
        "set /a n+=1",
        "if %n% geq 30 goto ok",
        "ping -n 2 127.0.0.1 >nul",
        "goto loop",
        ":ok",
        'rmdir "' + target + '" >nul 2>&1',  # only if it is empty: never touch other files
        'del /f /q "%~f0" >nul 2>&1',
    ]
    bat = os.path.join(os.environ.get("TEMP", target), "netbridge_uninstall_%d.cmd" % os.getpid())
    with open(bat, "w", encoding="mbcs", errors="replace", newline="") as f:
        f.write("\r\n".join(lines) + "\r\n")
    subprocess.Popen(["cmd", "/c", bat], creationflags=NO_WINDOW | DETACHED, close_fds=True)


def launch(path):
    subprocess.Popen([path], cwd=os.path.dirname(path), creationflags=DETACHED, close_fds=True)


# ───────────────────────── wizard window ─────────────────────────

WINDOW = []


class Api:
    def info(self):
        loc, ver = read_installed()
        return {"mode": "uninstall" if flag("uninstall") else "install", "version": VERSION,
                "default_dir": loc or DEFAULT_DIR, "installed_dir": loc, "installed_version": ver,
                "data_dir": DATA_DIR, "lang": i18n.current(), "strings": i18n.strings()}

    def browse(self, current):
        import webview
        res = WINDOW[0].create_file_dialog(webview.FileDialog.FOLDER, directory=current or DEFAULT_DIR)
        if res:
            p = res[0] if isinstance(res, (list, tuple)) else res
            return p if os.path.basename(p).lower() == "netbridge" else os.path.join(p, APP)
        return None

    def install(self, opts):
        threading.Thread(target=do_install, args=(opts,), daemon=True).start()
        return True

    def uninstall(self, opts):
        threading.Thread(target=do_uninstall, args=(opts,), daemon=True).start()
        return True

    def progress(self):
        return STATE

    def finish(self, run_app):
        if run_app and STATE.get("dir") and not STATE.get("error"):
            launch(os.path.join(STATE["dir"], EXE_NAME))
        if flag("uninstall") and STATE.get("done") and not STATE.get("error"):
            self_destruct(STATE["dir"])
        WINDOW[0].destroy()

    def minimize(self):
        WINDOW[0].minimize()


def gui():
    import webview
    w = webview.create_window(tr("NetBridge Setup") if not flag("uninstall") else tr("Uninstall NetBridge"),
                              url=HTML, js_api=Api(), width=780, height=520, resizable=False, frameless=True,
                              easy_drag=False, background_color="#222324")
    WINDOW.append(w)
    webview.start(gui="edgechromium", private_mode=True)


def message(text, title="NetBridge", error=False):
    ctypes.windll.user32.MessageBoxW(None, text, title, 0x10 if error else 0x40)


def main():
    i18n.set_language("auto")
    if flag("silent"):
        if flag("uninstall"):
            do_uninstall({"purge": flag("purge"), "dir": arg("dir")})
            if not STATE["error"] and not arg("dir"):
                self_destruct(STATE["dir"])
        else:
            do_install({"dir": arg("dir"), "desktop": not flag("no-desktop"),
                        "startmenu": not flag("no-startmenu"), "register": not flag("no-register")})
        if STATE["error"]:
            sys.stderr and sys.stderr.write(STATE["error"] + "\n")
        sys.exit(1 if STATE["error"] else 0)
    try:
        gui()
    except Exception:
        message(tr("Could not open the setup window (Microsoft Edge WebView2 is required).") + "\n\n"
                + tr("You can install without a window: {0}", "NetBridge-Setup.exe --silent") + "\n\n"
                + traceback.format_exc(limit=2), error=True)


if __name__ == "__main__":
    main()
