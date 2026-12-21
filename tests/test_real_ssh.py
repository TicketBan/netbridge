"""End to end against the system's own OpenSSH server.

Changes the system (installs and configures sshd), so it runs only on throwaway CI machines.
"""
import getpass
import os
import time

import pytest

import app
from test_transfer import check_tree, make_tree, wait

pytestmark = pytest.mark.skipif(os.environ.get("NETBRIDGE_E2E") != "1", reason="set NETBRIDGE_E2E=1 on a CI machine")


def test_setup_pair_and_transfer(tmp_path):
    app.start_setup()
    while app.SETUP["running"]:
        time.sleep(0.5)
    print("\n".join(app.SETUP["log"]))
    assert app.SETUP["ok"], app.SETUP["error"]
    status = app.ssh_status()
    assert status["ready"], status

    # passwordless pairing over the real protocol, confirmed by "the other user"
    app.cached_ssh_status(0)
    app.threading.Thread(target=app.pair_server, daemon=True).start()
    time.sleep(0.5)
    ask = app.start_outgoing("127.0.0.1")
    end = time.time() + 30
    while app.outgoing_state(ask)["status"] not in ("waiting", "error") and time.time() < end:
        time.sleep(0.1)
    assert app.outgoing_state(ask)["status"] == "waiting", app.outgoing_state(ask)
    req = app.incoming_list()[0]
    assert req["code"] == app.outgoing_state(ask)["code"]
    app.answer_incoming(req["id"], True)
    while app.outgoing_state(ask)["status"] in ("waiting", "verifying") and time.time() < end:
        time.sleep(0.1)
    state = app.outgoing_state(ask)
    assert state["status"] == "done", state
    host = state["host"]
    assert host["user"] == getpass.getuser()

    local, remote, back = tmp_path / "local", tmp_path / "remote", tmp_path / "back"
    for d in (local, remote, back):
        d.mkdir()
    files = make_tree(local / "docs")
    dest = remote.as_posix()
    dest = "/" + dest if os.name == "nt" else dest
    for _ in range(2):  # the second run overwrites
        job = wait(app.start_transfer(host["id"], "upload", [str(local / "docs")], dest))
        assert (job.status, job.failed) == ("done", [])
        check_tree(remote / "docs", files)
    job = wait(app.start_transfer(host["id"], "download", [dest + "/docs"], str(back)))
    assert (job.status, job.failed) == ("done", [])
    check_tree(back / "docs", files)
