"""A small SFTP server for tests, with switchable faults. Serves a local folder as "/"."""
import os
import socket
import stat
import threading

import paramiko
from paramiko import SFTP_FAILURE, SFTP_OK, SFTPAttributes, SFTPHandle, SFTPServer, SFTPServerInterface


class Faults:
    def __init__(self):
        self.fail = {}        # file name -> how many more times opening it fails (-1: always)
        self.drop_on = {}     # file name -> how many more times opening it cuts the connection
        self.opens = {}       # file name -> how many times it was opened
        self.transports = []
        self.refuse = False   # stop accepting connections


class TestServer:
    __test__ = False

    def __init__(self, root):
        self.root, self.faults = str(root), Faults()
        self.key = paramiko.RSAKey.generate(2048)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(10)
        self.port = self.sock.getsockname()[1]
        self.handler = make_sftp(self.root, self.faults)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            if self.faults.refuse:
                conn.close()
                continue
            t = paramiko.Transport(conn)
            t.add_server_key(self.key)
            t.set_subsystem_handler("sftp", SFTPServer, self.handler)
            self.faults.transports.append(t)
            try:
                t.start_server(server=_Auth())
            except (paramiko.SSHException, EOFError):
                pass

    def close(self):
        self.sock.close()
        for t in self.faults.transports:
            t.close()


class _Auth(paramiko.ServerInterface):
    def get_allowed_auths(self, username):
        return "publickey"

    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED


def make_sftp(root, faults):
    def guard(fn):
        def wrapped(*a):
            try:
                r = fn(*a)
                return SFTP_OK if r is None else r
            except OSError as e:
                return SFTPServer.convert_errno(e.errno)
        return wrapped

    class Handle(SFTPHandle):
        def stat(self):
            return SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))

    class Sftp(SFTPServerInterface):
        def _p(self, p):
            return os.path.join(root, os.path.normpath("/" + p).lstrip("/\\"))

        @guard
        def list_folder(self, p):
            out = []
            for n in os.listdir(self._p(p)):
                a = SFTPAttributes.from_stat(os.lstat(os.path.join(self._p(p), n)))
                a.filename = n
                out.append(a)
            return out

        @guard
        def stat(self, p):
            return SFTPAttributes.from_stat(os.stat(self._p(p)))

        @guard
        def lstat(self, p):
            return SFTPAttributes.from_stat(os.lstat(self._p(p)))

        @guard
        def open(self, p, flags, attr):
            name = os.path.basename(p)
            if name.endswith(".nbpart"):
                name = name[:-7]
            faults.opens[name] = faults.opens.get(name, 0) + 1
            if faults.drop_on.get(name):
                faults.drop_on[name] -= 1
                for t in faults.transports:
                    t.close()
                return SFTP_FAILURE
            if faults.fail.get(name):
                faults.fail[name] -= 1
                return SFTP_FAILURE
            f = open(self._p(p), "w+b" if flags & (os.O_WRONLY | os.O_RDWR) else "rb")
            h = Handle(flags)
            h.readfile = h.writefile = f
            return h

        @guard
        def remove(self, p):
            os.remove(self._p(p))

        @guard
        def rename(self, a, b):
            os.rename(self._p(a), self._p(b))

        @guard
        def posix_rename(self, a, b):
            os.replace(self._p(a), self._p(b))

        @guard
        def mkdir(self, p, attr):
            os.mkdir(self._p(p))

        @guard
        def chattr(self, p, attr):
            if attr.st_mode is not None:
                os.chmod(self._p(p), stat.S_IMODE(attr.st_mode))

    return Sftp
