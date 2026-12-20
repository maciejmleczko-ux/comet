"""SSH / SFTP layer: connections, transfers with live speed, speed test, latency."""
from __future__ import annotations

import os
import posixpath
import socket
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import paramiko

from .config import Server, config_dir

CHUNK = 256 * 1024


# --------------------------------------------------------------------- helpers
def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def human_rate(bps: float) -> str:
    return f"{human_bytes(bps)}/s"


def human_eta(sec: float | None) -> str:
    if sec is None or sec == float("inf"):
        return "--:--"
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def tcp_ping(host: str, port: int, timeout: float = 2.0) -> float | None:
    """TCP connect time in ms, or None if unreachable."""
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return (time.perf_counter() - t0) * 1000
    except OSError:
        return None


class Meter:
    """Tracks transferred bytes; gives smoothed speed and ETA."""

    def __init__(self, total: int):
        self.total = max(total, 0)
        self.done = 0
        self.start = time.perf_counter()
        self._last_t = self.start
        self._last_b = 0
        self.rate = 0.0
        self.history: list[float] = []

    def add(self, n: int) -> None:
        self.done += n
        now = time.perf_counter()
        dt = now - self._last_t
        if dt >= 0.1:
            inst = (self.done - self._last_b) / dt
            self.rate = inst if self.rate == 0 else 0.6 * self.rate + 0.4 * inst
            self.history.append(inst)
            self.history = self.history[-60:]
            self._last_t, self._last_b = now, self.done

    @property
    def elapsed(self) -> float:
        return time.perf_counter() - self.start

    @property
    def average(self) -> float:
        return self.done / self.elapsed if self.elapsed > 0 else 0.0

    @property
    def eta(self) -> float | None:
        r = self.rate or self.average
        return (self.total - self.done) / r if r > 0 else None

    @property
    def percent(self) -> float:
        return 100.0 * self.done / self.total if self.total else 100.0


@dataclass
class Entry:
    name: str
    is_dir: bool
    size: int
    mtime: float
    is_link: bool = False


# ------------------------------------------------------------------ host keys
class UnknownHostKey(Exception):
    def __init__(self, host: str, key: paramiko.PKey):
        self.host = host
        self.key = key
        fp = key.fingerprint if hasattr(key, "fingerprint") else key.get_base64()[:32]
        super().__init__(f"Nieznany klucz hosta {host}: {key.get_name()} {fp}")


class _AskPolicy(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        raise UnknownHostKey(hostname, key)


def kometa_known_hosts() -> Path:
    return config_dir() / "known_hosts"


def trust_host_key(exc: UnknownHostKey) -> None:
    path = kometa_known_hosts()
    path.parent.mkdir(parents=True, exist_ok=True)
    hk = paramiko.HostKeys()
    if path.exists():
        hk.load(str(path))
    hk.add(exc.host, exc.key.get_name(), exc.key)
    hk.save(str(path))


class AuthNeeded(Exception):
    """Raised when key/agent auth failed and a password is required."""


# ------------------------------------------------------------------- session
class Session:
    def __init__(self, server: Server, password: str | None = None):
        self.server = server
        self.password = password
        self.client: paramiko.SSHClient | None = None
        self.sftp: paramiko.SFTPClient | None = None

    def connect(self, timeout: float = 10) -> "Session":
        c = paramiko.SSHClient()
        try:
            c.load_system_host_keys()
        except OSError:
            pass
        kh = kometa_known_hosts()
        if kh.exists():
            c.load_host_keys(str(kh))
        c.set_missing_host_key_policy(_AskPolicy())
        kw: dict = dict(
            hostname=self.server.host,
            port=self.server.port,
            username=self.server.user or None,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
        )
        if self.server.key:
            kw["key_filename"] = str(Path(self.server.key).expanduser())
        if self.password:
            kw["password"] = self.password
            kw["look_for_keys"] = bool(self.server.key)
            kw["allow_agent"] = False
        try:
            c.connect(**kw)
        except paramiko.AuthenticationException as e:
            c.close()
            raise AuthNeeded(str(e)) from e
        except paramiko.SSHException as e:
            c.close()
            if "No authentication methods" in str(e):
                raise AuthNeeded(str(e)) from e
            raise
        self.client = c
        t = c.get_transport()
        if t:
            t.set_keepalive(30)
            t.default_window_size = 8 * 1024 * 1024
        self.sftp = c.open_sftp()
        return self

    def close(self) -> None:
        for obj in (self.sftp, self.client):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass
        self.sftp = self.client = None

    # ---------------------------------------------------------------- info
    def run(self, cmd: str, timeout: float = 10) -> str:
        assert self.client
        _, out, err = self.client.exec_command(cmd, timeout=timeout)
        return (out.read() + err.read()).decode("utf-8", "replace").strip()

    def latency_ms(self, samples: int = 3) -> float:
        best = float("inf")
        for _ in range(samples):
            t0 = time.perf_counter()
            self.run("true")
            best = min(best, (time.perf_counter() - t0) * 1000)
        return best

    def home(self) -> str:
        assert self.sftp
        return self.sftp.normalize(".")

    # ---------------------------------------------------------- remote fs
    def listdir(self, path: str) -> list[Entry]:
        assert self.sftp
        out: list[Entry] = []
        for a in self.sftp.listdir_attr(path):
            mode = a.st_mode or 0
            is_link = stat.S_ISLNK(mode)
            is_dir = stat.S_ISDIR(mode)
            if is_link:
                try:
                    is_dir = stat.S_ISDIR(self.sftp.stat(posixpath.join(path, a.filename)).st_mode or 0)
                except OSError:
                    pass
            out.append(Entry(a.filename, is_dir, a.st_size or 0, a.st_mtime or 0, is_link))
        return sort_entries(out)

    def mkdir(self, path: str) -> None:
        assert self.sftp
        self.sftp.mkdir(path)

    def remove(self, path: str) -> None:
        assert self.sftp
        st = self.sftp.lstat(path)
        if stat.S_ISDIR(st.st_mode or 0):
            for a in self.sftp.listdir_attr(path):
                self.remove(posixpath.join(path, a.filename))
            self.sftp.rmdir(path)
        else:
            self.sftp.remove(path)

    def remote_size(self, path: str) -> int:
        assert self.sftp
        st = self.sftp.stat(path)
        if not stat.S_ISDIR(st.st_mode or 0):
            return st.st_size or 0
        return sum(self.remote_size(posixpath.join(path, a.filename)) for a in self.sftp.listdir_attr(path))

    # ----------------------------------------------------------- transfers
    def upload(self, local: Path, remote: str, meter: Meter, cancel: Callable[[], bool] = lambda: False,
               on_file: Callable[[str], None] = lambda _n: None) -> None:
        assert self.sftp
        if local.is_dir():
            try:
                self.sftp.mkdir(remote)
            except OSError:
                pass
            for child in sorted(local.iterdir()):
                if cancel():
                    return
                self.upload(child, posixpath.join(remote, child.name), meter, cancel, on_file)
            return
        on_file(local.name)
        with open(local, "rb") as src, self.sftp.open(remote, "wb") as dst:
            dst.set_pipelined(True)
            while not cancel():
                buf = src.read(CHUNK)
                if not buf:
                    break
                dst.write(buf)
                meter.add(len(buf))

    def download(self, remote: str, local: Path, meter: Meter, cancel: Callable[[], bool] = lambda: False,
                 on_file: Callable[[str], None] = lambda _n: None) -> None:
        assert self.sftp
        st = self.sftp.stat(remote)
        if stat.S_ISDIR(st.st_mode or 0):
            local.mkdir(parents=True, exist_ok=True)
            for a in sorted(self.sftp.listdir_attr(remote), key=lambda a: a.filename):
                if cancel():
                    return
                self.download(posixpath.join(remote, a.filename), local / a.filename, meter, cancel, on_file)
            return
        on_file(posixpath.basename(remote))
        with self.sftp.open(remote, "rb") as src, open(local, "wb") as dst:
            src.prefetch(st.st_size)
            while not cancel():
                buf = src.read(CHUNK)
                if not buf:
                    break
                dst.write(buf)
                meter.add(len(buf))

    # ----------------------------------------------------------- speedtest
    def speedtest(self, size_mb: int, progress: Callable[[str, Meter], None]) -> dict:
        """Upload then download `size_mb` MB of random data via SFTP."""
        assert self.sftp
        total = size_mb * 1024 * 1024
        payload = os.urandom(CHUNK)
        remote = f"/tmp/.kometa-speedtest-{os.getpid()}"
        result: dict = {"latency_ms": self.latency_ms()}
        up = Meter(total)
        with self.sftp.open(remote, "wb") as f:
            f.set_pipelined(True)
            while up.done < total:
                n = min(CHUNK, total - up.done)
                f.write(payload[:n])
                up.add(n)
                progress("upload", up)
        result["upload_bps"] = up.average
        result["upload_hist"] = up.history
        down = Meter(total)
        with self.sftp.open(remote, "rb") as f:
            f.prefetch(total)
            while True:
                buf = f.read(CHUNK)
                if not buf:
                    break
                down.add(len(buf))
                progress("download", down)
        result["download_bps"] = down.average
        result["download_hist"] = down.history
        try:
            self.sftp.remove(remote)
        except OSError:
            pass
        return result

    # ------------------------------------------------------ fallback shell
    def interactive_shell(self) -> None:
        """Raw-TTY shell over paramiko (used when no `ssh` binary is available)."""
        import select
        import shutil
        import sys
        import termios
        import tty

        assert self.client
        cols, rows = shutil.get_terminal_size()
        chan = self.client.invoke_shell(term=os.environ.get("TERM", "xterm-256color"), width=cols, height=rows)
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            chan.settimeout(0.0)
            while True:
                r, _, _ = select.select([chan, sys.stdin], [], [])
                if chan in r:
                    data = chan.recv(32768)
                    if not data:
                        break
                    os.write(sys.stdout.fileno(), data)
                if sys.stdin in r:
                    data = os.read(fd, 1024)
                    if not data:
                        break
                    chan.send(data)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
            chan.close()


# ---------------------------------------------------------------- local fs
def sort_entries(entries: list[Entry]) -> list[Entry]:
    return sorted(entries, key=lambda e: (not e.is_dir, e.name.lower()))


def local_listdir(path: Path) -> list[Entry]:
    out = []
    for p in path.iterdir():
        try:
            st = p.stat()
            out.append(Entry(p.name, p.is_dir(), st.st_size, st.st_mtime, p.is_symlink()))
        except OSError:
            continue
    return sort_entries(out)


def local_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
