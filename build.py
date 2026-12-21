"""Builds the packages into dist/.

python build.py            on Windows: NetBridge.exe and NetBridge-Setup-<version>.exe
                           on Linux:   netbridge_<version>_all.deb and netbridge-<version>-linux.tar.gz
"""
import os
import shutil
import subprocess
import sys
import tarfile

from version import VERSION

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST, WORK = os.path.join(ROOT, "dist"), os.path.join(ROOT, "build")
PROGRAM = ["app.py", "i18n.py", "version.py", "ui", "locales", "LICENSE", "THIRD_PARTY_LICENSES.txt"]


def path(*p):
    return os.path.join(ROOT, *p)


def pip(*args):
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", *args], check=True)


# ── Windows ──

VERSION_INFO = """VSVersionInfo(
  ffi=FixedFileInfo(filevers={t}, prodvers={t}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'NetBridge'), StringStruct('FileDescription', '{desc}'), StringStruct('FileVersion', '{v}'),
      StringStruct('OriginalFilename', '{name}.exe'), StringStruct('ProductName', 'NetBridge'), StringStruct('ProductVersion', '{v}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])
"""


def exe(name, desc, script, data):
    os.makedirs(WORK, exist_ok=True)
    info = os.path.join(WORK, name + ".version")
    with open(info, "w", encoding="utf-8") as f:
        f.write(VERSION_INFO.format(t=tuple(int(x) for x in VERSION.split(".")) + (0,), v=VERSION, desc=desc, name=name))
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed", "--name", name,
           "--icon", path("assets", "netbridge.ico"), "--version-file", info, "--paths", ROOT,
           "--distpath", DIST, "--workpath", os.path.join(WORK, name), "--specpath", WORK, "--log-level", "WARN"]
    for src, dst in data:
        cmd += ["--add-data", src + os.pathsep + dst]
    for pkg in ("webview", "pythonnet", "clr_loader"):
        cmd += ["--collect-all", pkg]
    subprocess.run(cmd + [script], check=True)


def windows():
    pip("-r", path("requirements.txt"), "pyinstaller")
    locales = (path("locales"), "locales")
    exe("NetBridge", "NetBridge", path("app.py"), [(path("ui"), "ui"), locales])
    exe("NetBridge-Setup-" + VERSION, "NetBridge Setup", path("installer", "setup.py"),
        [(os.path.join(DIST, "NetBridge.exe"), "payload"), (path("installer", "setup.html"), "."), locales])


# ── Linux ──

def copy_program(dst):
    os.makedirs(dst, exist_ok=True)
    for name in PROGRAM:
        if os.path.isdir(path(name)):
            shutil.copytree(path(name), os.path.join(dst, name))
        else:
            shutil.copy(path(name), dst)
    # pure Python, the same files work on every distribution; paramiko and GTK come from the system
    pip("--target", os.path.join(dst, "vendor"), "--no-deps", "pywebview>=5,<7", "bottle", "proxy_tools", "typing_extensions")
    shutil.rmtree(os.path.join(dst, "vendor", "bin"), ignore_errors=True)
    for folder, dirs, _ in os.walk(dst):
        if "__pycache__" in dirs:
            shutil.rmtree(os.path.join(folder, "__pycache__"))
            dirs.remove("__pycache__")


def put(src, dst, mode=0o644):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy(src, dst)
    os.chmod(dst, mode)


def root_owned(info):
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def linux():
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(DIST, exist_ok=True)

    name = "netbridge-%s-linux" % VERSION
    tree = os.path.join(WORK, name)
    copy_program(os.path.join(tree, "netbridge"))
    put(path("packaging", "linux", "install.sh"), os.path.join(tree, "install.sh"), 0o755)
    put(path("packaging", "linux", "netbridge.desktop"), os.path.join(tree, "netbridge.desktop"))
    put(path("assets", "netbridge.png"), os.path.join(tree, "netbridge.png"))
    with tarfile.open(os.path.join(DIST, name + ".tar.gz"), "w:gz") as t:
        t.add(tree, name, filter=root_owned)

    deb = os.path.join(WORK, "deb")
    shutil.copytree(os.path.join(tree, "netbridge"), os.path.join(deb, "usr/lib/netbridge"))
    put(path("packaging", "linux", "netbridge"), os.path.join(deb, "usr/bin/netbridge"), 0o755)
    put(path("packaging", "linux", "netbridge.desktop"), os.path.join(deb, "usr/share/applications/netbridge.desktop"))
    put(path("assets", "netbridge.png"), os.path.join(deb, "usr/share/icons/hicolor/256x256/apps/netbridge.png"))
    put(path("LICENSE"), os.path.join(deb, "usr/share/doc/netbridge/copyright"))
    size = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(deb) for f in fs) // 1024
    os.makedirs(os.path.join(deb, "DEBIAN"))
    with open(path("packaging", "linux", "control"), encoding="utf-8") as f:
        control = f.read().replace("@VERSION@", VERSION).replace("@SIZE@", str(size))
    with open(os.path.join(deb, "DEBIAN", "control"), "w", encoding="utf-8") as f:
        f.write(control)
    for folder, dirs, files in os.walk(deb):
        os.chmod(folder, 0o755)
        for f in files:
            p = os.path.join(folder, f)
            os.chmod(p, 0o755 if p.endswith("usr/bin/netbridge") else 0o644)
    subprocess.run(["dpkg-deb", "--root-owner-group", "--build", deb,
                    os.path.join(DIST, "netbridge_%s_all.deb" % VERSION)], check=True)


if __name__ == "__main__":
    windows() if os.name == "nt" else linux()
    print("Ready:", ", ".join(sorted(os.listdir(DIST))))
