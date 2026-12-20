"""Server list storage (~/.config/kometa/servers.json)."""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


def config_dir() -> Path:
    base = os.environ.get("KOMETA_HOME")
    if base:
        return Path(base).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "kometa"


@dataclass
class Server:
    name: str
    host: str
    port: int = 22
    user: str = ""
    key: str = ""          # path to private key (optional, agent / default keys used otherwise)
    group: str = ""
    note: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    def ssh_args(self) -> list[str]:
        args = ["ssh", "-p", str(self.port)]
        if self.key:
            args += ["-i", str(Path(self.key).expanduser())]
        args.append(self.target)
        return args

    @classmethod
    def from_dict(cls, d: dict) -> "Server":
        known = {f.name for f in fields(cls)}
        d = {k: v for k, v in d.items() if k in known}
        d["port"] = int(d.get("port") or 22)
        return cls(**d)


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or config_dir() / "servers.json"
        self.servers: list[Server] = []
        self.load()

    def load(self) -> None:
        if self.path.exists():
            data = json.loads(self.path.read_text("utf-8") or "[]")
            self.servers = [Server.from_dict(d) for d in data]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(s) for s in self.servers], indent=2, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def get(self, sid: str) -> Server | None:
        return next((s for s in self.servers if s.id == sid), None)

    def upsert(self, server: Server) -> None:
        for i, s in enumerate(self.servers):
            if s.id == server.id:
                self.servers[i] = server
                break
        else:
            self.servers.append(server)
        self.save()

    def remove(self, sid: str) -> None:
        self.servers = [s for s in self.servers if s.id != sid]
        self.save()

    def import_ssh_config(self, path: Path | None = None) -> int:
        """Import Host entries from ~/.ssh/config. Returns number of added servers."""
        import paramiko

        path = path or Path.home() / ".ssh" / "config"
        if not path.exists():
            return 0
        cfg = paramiko.SSHConfig.from_path(str(path))
        existing = {(s.host, s.port, s.user) for s in self.servers}
        added = 0
        for alias in sorted(cfg.get_hostnames()):
            if any(ch in alias for ch in "*?!"):
                continue
            h = cfg.lookup(alias)
            key = (h.get("identityfile") or [""])[0]
            srv = Server(
                name=alias,
                host=h.get("hostname", alias),
                port=int(h.get("port", 22)),
                user=h.get("user", ""),
                key=key,
                group="ssh_config",
            )
            if (srv.host, srv.port, srv.user) in existing:
                continue
            self.servers.append(srv)
            added += 1
        if added:
            self.save()
        return added
