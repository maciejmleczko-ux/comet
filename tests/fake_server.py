"""Tiny local SSH/SFTP server (asyncssh) for tests and demos. Password: kometa / kometa."""
from __future__ import annotations

import asyncio
import os
import tempfile
import threading

import asyncssh


class _Server(asyncssh.SSHServer):
    def begin_auth(self, username):
        return True

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        return username == "kometa" and password == "kometa"


async def _process(proc: asyncssh.SSHServerProcess):
    proc.exit(0)


def start(port: int = 2222, root: str | None = None) -> tuple[str, threading.Thread]:
    root = root or tempfile.mkdtemp(prefix="kometa-root-")
    os.makedirs(os.path.join(root, "tmp"), exist_ok=True)
    key = asyncssh.generate_private_key("ssh-ed25519")
    ready = threading.Event()

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def sftp_factory(chan):
            return asyncssh.SFTPServer(chan, chroot=root)

        loop.run_until_complete(asyncssh.create_server(
            _Server, "127.0.0.1", port, server_host_keys=[key],
            sftp_factory=sftp_factory, process_factory=_process,
        ))
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    ready.wait(5)
    return root, t


if __name__ == "__main__":
    r, t = start()
    print("SFTP root:", r, "→ ssh kometa@127.0.0.1 -p 2222 (hasło: kometa)")
    t.join()
