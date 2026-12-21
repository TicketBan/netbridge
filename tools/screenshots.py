"""Takes the README screenshots from a demo with made-up computers and files.

pip install playwright pytest;  python tools/screenshots.py  (Windows, uses the installed Edge)
"""
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = dict(os.environ)
TMP = tempfile.mkdtemp(prefix="netbridge-demo-")
os.environ["USERPROFILE"] = os.environ["HOME"] = TMP
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]

import app  # noqa: E402
import i18n  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from sftp_server import TestServer  # noqa: E402

OUT = os.path.join(ROOT, "docs", "screenshots")
FAKE, REAL = "C:\\Users\\anna", os.path.join(TMP, "pc")
MB = 1 << 20
REMOTE = {"Projects/House/plan.pdf": 3 * MB, "Projects/House/render-01.png": 9 * MB, "Projects/House/render-02.png": 11 * MB,
          "Projects/House/notes.txt": 2100, "Projects/House/site/survey.dwg": 14 * MB, "Projects/House/site/locked.db": 4 * MB,
          "Projects/House/video/walkthrough.mp4": 60 * MB, "Music/demo.flac": 30 * MB, "Photos/lake.jpg": 4 * MB,
          "Photos/forest.jpg": 5 * MB, "budget-2026.xlsx": 84_000, "readme.md": 1900}
LOCAL = {"Documents/contract.docx": 52_000, "Documents/letter.odt": 21_000, "Pictures/cat.jpg": 3 * MB,
         "Downloads/installer.zip": 24 * MB, "todo.txt": 640, "backup.7z": 48 * MB}


def fill(root, files):
    now = time.time()
    for i, (rel, size) in enumerate(files.items()):
        p = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.truncate(size)
        os.utime(p, (now - i * 90_000, now - i * 90_000))


def main():
    remote = os.path.join(TMP, "remote")
    fill(remote, REMOTE)
    fill(REAL, LOCAL)
    srv = TestServer(remote)
    to_real = lambda p: REAL + p[len(FAKE):] if p.startswith(FAKE) else p  # noqa: E731
    long0, list0 = app.local_long, app.list_local
    app.local_long = lambda p: long0(to_real(p))

    def list_local(path):
        d = list0(to_real(path or FAKE))
        for e in d["entries"]:
            e["path"] = e["path"].replace(REAL, FAKE)
        return {**d, "path": d["path"].replace(REAL, FAKE), "parent": "C:\\Users"}
    app.list_local = list_local
    app.HOME = FAKE
    app.me_info = lambda: {"app": "NetBridge", "version": app.VERSION, "name": "ANNA-PC", "user": "anna", "os": "windows", "os_full": "Windows 11"}
    nets = [{"ip": "192.168.1.20", "prefix": 24, "iface": "Wi-Fi", "virtual": False, "primary": True}]
    app.local_networks = lambda: nets
    ready = {k: True for k in ("server_installed", "server_running", "autostart", "firewall", "key", "approval", "ready")}
    app.ssh_status = lambda: dict(ready)
    host = {"id": "h", "host": "192.168.1.35", "port": 22, "user": "max", "name": "STUDIO-PC", "os": "windows"}
    app.save_hosts([host, {**host, "id": "n", "host": "192.168.1.50", "user": "pi", "name": "home-server", "os": "linux"}])
    found = [("192.168.1.35", "STUDIO-PC", "max", "windows"), ("192.168.1.50", "home-server", "pi", "linux"),
             ("192.168.1.41", "LAPTOP-KATE", "kate", "windows"), ("192.168.1.62", "fedora", "leo", "linux")]
    app.scan_network = lambda: {"networks": nets, "scanned": 253, "hosts": [
        {"ip": i, "name": n, "user": u, "os": o, "ssh": True, "app": True, "banner": "", "paired_id": None} for i, n, u, o in found]}
    connect0 = app.ssh_connect
    app.ssh_connect = lambda h, **kw: connect0({**h, "host": "127.0.0.1", "port": srv.port}, **kw)
    app.ensure_key()

    http = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    addr = "127.0.0.1:%d" % http.server_address[1]
    app.ALLOWED_HOSTS.add(addr)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    url = "http://%s/?t=%s" % (addr, app.TOKEN)

    slow = {"on": False}
    progress0 = app.Job.progress

    def progress(job, base, x):
        if slow["on"] and "walkthrough" in job.current:
            time.sleep(0.001)
        progress0(job, base, x)
    app.Job.progress = progress

    with sync_playwright() as pw:
        page = pw.chromium.launch(channel="msedge", env=ENV).new_page(viewport={"width": 1360, "height": 860})
        page.set_default_timeout(15000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def opened(lang="en"):
            i18n.set_language(lang)
            app.save_settings(lang=lang)
            page.goto(url)
            page.wait_for_selector("#tree .node")
            page.click("#tree .node >> nth=0")
            page.wait_for_selector("#listR tr[data-i]")

        def shot(name):
            page.wait_for_timeout(250)
            page.screenshot(path=os.path.join(OUT, name + ".png"))

        opened()
        page.click("#listR tr:has-text('Music')")
        page.click("#btnGet")
        page.wait_for_selector(".job.done")
        slow["on"] = True
        page.click("#listR tr:has-text('Projects')")
        page.click("#btnGet")
        page.wait_for_function("document.querySelector('.job.running [data-f=cur]')?.textContent.includes('walkthrough')", timeout=60000)
        page.wait_for_timeout(1600)
        page.evaluate("document.querySelectorAll('.toast div').forEach(e => e.remove())")
        shot("main")
        slow["on"] = False
        page.wait_for_selector(".job.running", state="detached", timeout=60000)

        srv.faults.fail["locked.db"] = -1
        app.RETRY_DELAYS = (2, 2)
        page.click("#btnGet")
        page.wait_for_selector(".cur.retry")
        if "--check" in sys.argv:
            shot("retrying")
        page.wait_for_selector("#mReport.on", timeout=60000)
        page.evaluate("document.querySelectorAll('.toast div').forEach(e => e.remove())")
        shot("report")
        page.keyboard.press("Escape")

        app.INCOMING["x"] = {"id": "x", "ip": "192.168.1.41", "name": "LAPTOP-KATE", "user": "kate", "os": "windows", "code": "482 153",
                             "created": time.time(), "timeout": 90, "status": "pending", "event": threading.Event()}
        page.wait_for_selector("#mIncoming.on")
        shot("confirm")
        app.INCOMING.clear()
        page.wait_for_selector("#mIncoming.on", state="detached")

        page.evaluate("openSetup()")
        shot("setup")
        page.keyboard.press("Escape")
        setup = page.context.browser.new_page(viewport={"width": 780, "height": 520})
        setup.goto("file:///" + os.path.join(ROOT, "installer", "setup.html").replace("\\", "/"))
        setup.evaluate("""v => { window.pywebview = {api: {info: async () => ({mode: 'install', version: v, lang: 'en', strings: {},
            default_dir: 'C:\\\\Users\\\\anna\\\\AppData\\\\Local\\\\Programs\\\\NetBridge', data_dir: ''})}};
            window.dispatchEvent(new Event('pywebviewready')); }""", app.VERSION)
        setup.wait_for_selector("#p-opts.on")
        setup.screenshot(path=os.path.join(OUT, "installer.png"))
        langs = [c for c in i18n.LANGS if c != "en"] if "--check" in sys.argv else ["uk"]
        for lang in langs:
            opened(lang)
            page.wait_for_selector(".job.partial")
            shot("lang-" + lang)
            if "--check" in sys.argv:
                over = page.evaluate("""[...document.querySelectorAll('.rbig,.rs,.btn,.tab,.phead .t')].filter(e => e.offsetParent && e.scrollWidth > e.clientWidth + 1).map(e => e.textContent.trim())""")
                print(lang, "cut off:", over, flush=True)
        print("page errors:", errors, flush=True)
    os._exit(1 if errors else 0)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    main()
