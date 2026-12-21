import os
import time

import pytest

import app
from sftp_server import TestServer


@pytest.fixture
def env(tmp_path, monkeypatch):
    remote, local = tmp_path / "remote", tmp_path / "local"
    remote.mkdir()
    local.mkdir()
    app.ensure_key()
    srv = TestServer(remote)
    if os.path.exists(app.KNOWN_HOSTS):
        os.remove(app.KNOWN_HOSTS)
    app.save_hosts([{"id": "h", "host": "127.0.0.1", "port": srv.port, "user": "u", "name": "box"}])
    monkeypatch.setattr(app, "RETRY_DELAYS", (0.05, 0.05))
    yield srv, remote, local
    srv.close()


def transfer(direction, items, dest, timeout=60):
    return wait(app.start_transfer("h", direction, [str(i) for i in items], str(dest)), timeout)


def wait(d, timeout=60):
    job = app.JOBS[d["id"]]
    end = time.time() + timeout
    while not job.finished:
        assert time.time() < end, "transfer did not finish"
        time.sleep(0.02)
    return job


def make_tree(root):
    files = {"a.txt": b"hello", "empty.bin": b"", "sub/b.bin": os.urandom(300_000),
             "sub/deep/c.txt": "дані 数据".encode(), "sub/deep/spaces in name.txt": b"x" * 40_000}
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (root / "empty folder").mkdir()
    return files


def check_tree(root, files):
    for rel, data in files.items():
        assert (root / rel).read_bytes() == data, rel
    assert (root / "empty folder").is_dir()
    assert not list(root.rglob("*.nbpart"))


def test_download_folder(env):
    _, remote, local = env
    files = make_tree(remote / "docs")
    job = transfer("download", ["/docs"], local)
    assert (job.status, len(job.ok), job.failed) == ("done", 5, [])
    assert job.done == job.total
    check_tree(local / "docs", files)


def test_upload_folder(env):
    _, remote, local = env
    files = make_tree(local / "docs")
    job = transfer("upload", [local / "docs"], "/")
    assert (job.status, job.failed) == ("done", [])
    check_tree(remote / "docs", files)


@pytest.mark.parametrize("direction", ["download", "upload"])
def test_failing_file_is_retried_then_works(env, direction):
    srv, remote, local = env
    src, dst = (remote, local) if direction == "download" else (local, remote)
    files = make_tree(src / "docs")
    srv.faults.fail["b.bin"] = 2
    job = transfer(direction, ["/docs" if direction == "download" else local / "docs"],
                   local if direction == "download" else "/")
    assert job.status == "done"
    assert srv.faults.opens["b.bin"] == 3
    check_tree(dst / "docs", files)


@pytest.mark.parametrize("direction", ["download", "upload"])
def test_broken_file_is_skipped_and_reported(env, direction):
    srv, remote, local = env
    src, dst = (remote, local) if direction == "download" else (local, remote)
    make_tree(src / "docs")
    srv.faults.fail["b.bin"] = -1
    job = transfer(direction, ["/docs" if direction == "download" else local / "docs"],
                   local if direction == "download" else "/")
    assert job.status == "partial"
    assert srv.faults.opens["b.bin"] == app.MAX_ATTEMPTS
    rep = job.report()
    assert [f["src"].replace("\\", "/").endswith("docs/sub/b.bin") for f in rep["failed"]] == [True]
    assert rep["failed"][0]["attempts"] == 3 and rep["failed"][0]["error"]
    assert rep["files_done"] == 4 and rep["files"] == 5 and rep["can_retry"]
    assert job.done + job.skipped == job.total
    assert (dst / "docs/sub/deep/c.txt").exists() and not (dst / "docs/sub/b.bin").exists()

    srv.faults.fail.clear()  # the cause is gone: "Retry failed files" transfers just that one
    again = wait(app.retry_failed(job.id))
    assert (again.status, len(again.ok)) == ("done", 1)
    assert (dst / "docs/sub/b.bin").read_bytes() == (src / "docs/sub/b.bin").read_bytes()


def test_connection_drop_is_survived(env):
    srv, remote, local = env
    files = make_tree(remote / "docs")
    srv.faults.drop_on["b.bin"] = 1
    job = transfer("download", ["/docs"], local)
    assert job.status == "done"
    check_tree(local / "docs", files)


def test_lost_connection_reports_the_rest(env):
    srv, remote, local = env
    make_tree(remote / "docs")
    srv.faults.drop_on["b.bin"] = 1

    orig = app.ssh_connect
    calls = []

    def connect(*a, **kw):
        calls.append(1)
        if len(calls) > 1:
            raise app.ConnectError("No connection")
        return orig(*a, **kw)
    app.ssh_connect = connect
    try:
        job = transfer("download", ["/docs"], local)
    finally:
        app.ssh_connect = orig
    assert job.status == "partial"
    assert len(job.ok) + len(job.failed) == job.files == 5
    assert [f["attempts"] for f in job.failed] == [3, 0, 0]


def test_failed_download_keeps_existing_file(env):
    srv, remote, local = env
    (remote / "a.txt").write_bytes(b"new")
    (local / "a.txt").write_bytes(b"old")
    srv.faults.fail["a.txt"] = -1
    job = transfer("download", ["/a.txt"], local)
    assert job.status == "error" and job.error
    assert (local / "a.txt").read_bytes() == b"old"
    srv.faults.fail.clear()
    assert transfer("download", ["/a.txt"], local).status == "done"
    assert (local / "a.txt").read_bytes() == b"new"


def test_upload_overwrites(env):
    _, remote, local = env
    (remote / "a.txt").write_bytes(b"old and longer")
    (local / "a.txt").write_bytes(b"new")
    assert transfer("upload", [local / "a.txt"], "/").status == "done"
    assert (remote / "a.txt").read_bytes() == b"new"


def test_missing_source_is_reported(env):
    _, _, local = env
    job = transfer("download", ["/nope.txt"], local)
    assert job.status == "error" and "not found" in job.error


def test_cancel(env, monkeypatch):
    srv, remote, local = env
    make_tree(remote / "docs")
    srv.faults.fail["b.bin"] = -1
    monkeypatch.setattr(app, "RETRY_DELAYS", (30, 30))
    d = app.start_transfer("h", "download", ["/docs"], str(local))
    job = app.JOBS[d["id"]]
    while not job.last_error:
        time.sleep(0.02)
    job.cancel.set()
    assert wait(d, 5).status == "cancelled"
    assert not list(local.rglob("*.nbpart"))


def test_names_cannot_leave_the_folder(monkeypatch):
    monkeypatch.setattr(app, "IS_WIN", True)
    assert app.safe_local_name("..\\..\\evil.exe") == ".._.._evil.exe"
    assert app.safe_local_name("a:b?.txt") == "a_b_.txt"
    assert app.safe_local_name("NUL.txt") == "_NUL.txt"
    assert app.safe_local_name("..") == "_"
    monkeypatch.setattr(app, "IS_WIN", False)
    assert app.safe_local_name("..") == "_"
    assert app.safe_local_name("a:b") == "a:b"


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks and FIFOs")
def test_links_and_special_files(env):
    _, remote, local = env
    make_tree(remote / "docs")
    os.symlink("a.txt", remote / "docs/link.txt")
    os.symlink("..", remote / "docs/loop")
    os.mkfifo(remote / "docs/pipe")
    job = transfer("download", ["/docs"], local)
    assert job.status == "partial"
    assert sorted(os.path.basename(f["src"]) for f in job.failed) == ["loop", "pipe"]
    assert (local / "docs/link.txt").read_bytes() == b"hello"
    assert not job.report()["can_retry"]
