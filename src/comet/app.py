"""comet — terminal SSH/SFTP manager."""
from __future__ import annotations

import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    ProgressBar,
    RichLog,
    Select,
    Sparkline,
    Static,
)

from . import __version__
from .config import Server, Store
from .conn import (
    AuthNeeded,
    Entry,
    Meter,
    Session,
    UnknownHostKey,
    human_bytes,
    human_eta,
    human_rate,
    local_listdir,
    local_size,
    tcp_ping,
    trust_host_key,
)

LOGO = (
    "[#ff6b6b]  ━━━[/][#ffd166] ▄▄ [/]\n"
    "[#ff8a7a] ━━━━[/][#ffd166]████[/]\n"
    "[#ff6b6b]  ━━━[/][#ffd166] ▀▀ [/]"
)


# =================================================================== modals
class ConfirmModal(ModalScreen[bool]):
    BINDINGS = [Binding("escape,n", "no", "No"), Binding("y", "yes", "Yes")]

    def __init__(self, title: str, body: str = ""):
        super().__init__()
        self._title, self._body = title, body

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title")
            if self._body:
                yield Static(self._body, classes="dialog-body")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Yes", variant="success", id="yes")
                yield Button("No", variant="default", id="no")

    @on(Button.Pressed, "#yes")
    def action_yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def action_no(self) -> None:
        self.dismiss(False)


class PromptModal(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, placeholder: str = "", password: bool = False, value: str = ""):
        super().__init__()
        self._title, self._ph, self._pw, self._val = title, placeholder, password, value

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title")
            yield Input(value=self._val, placeholder=self._ph, password=self._pw, id="prompt")
            with Horizontal(classes="dialog-buttons"):
                yield Button("OK", variant="success", id="ok")
                yield Button("Cancel", id="cancel")

    @on(Input.Submitted)
    @on(Button.Pressed, "#ok")
    def _ok(self) -> None:
        self.dismiss(self.query_one("#prompt", Input).value)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ServerForm(ModalScreen[Server | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel"), Binding("ctrl+s", "save", "Save")]

    def __init__(self, server: Server | None = None):
        super().__init__()
        self.server = server

    def compose(self) -> ComposeResult:
        s = self.server
        with Vertical(classes="dialog form"):
            yield Label("Edit server" if s else "New server", classes="dialog-title")
            for fid, label, val, ph in (
                ("name", "Name", s.name if s else "", "e.g. prod-web"),
                ("host", "Host", s.host if s else "", "IP address or domain"),
                ("port", "Port", str(s.port) if s else "22", "22"),
                ("user", "User", s.user if s else "", "root"),
                ("key", "Private key", s.key if s else "", "~/.ssh/id_ed25519 (optional)"),
                ("group", "Group", s.group if s else "", "e.g. clients, personal"),
                ("note", "Note", s.note if s else "", ""),
            ):
                with Horizontal(classes="form-row"):
                    yield Label(label, classes="form-label")
                    yield Input(value=val, placeholder=ph, id=f"f-{fid}")
            yield Label("", id="form-error", classes="error")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Save", variant="success", id="save")
                yield Button("Cancel", id="cancel")

    def _v(self, fid: str) -> str:
        return self.query_one(f"#f-{fid}", Input).value.strip()

    @on(Button.Pressed, "#save")
    def action_save(self) -> None:
        name, host = self._v("name"), self._v("host")
        try:
            port = int(self._v("port") or 22)
            assert 0 < port < 65536
        except (ValueError, AssertionError):
            self.query_one("#form-error", Label).update("Port must be a number 1–65535")
            return
        if not host:
            self.query_one("#form-error", Label).update("Host is required")
            return
        srv = Server(name=name or host, host=host, port=port, user=self._v("user"), key=self._v("key"),
                     group=self._v("group"), note=self._v("note"))
        if self.server:
            srv.id = self.server.id
        self.dismiss(srv)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


# ============================================================ connect helper
class Connector:
    """Mixin: connect with host-key confirmation and password fallback (runs in a worker thread)."""

    app: "CometApp"

    def ask(self, screen):
        """Show a modal from a worker thread and block until it's dismissed."""
        done = threading.Event()
        box: dict = {}

        def cb(result) -> None:
            box["r"] = result
            done.set()

        self.app.call_from_thread(self.app.push_screen, screen, cb)
        done.wait()
        return box.get("r")

    def connect_blocking(self, server: Server) -> Session | None:
        password: str | None = None
        for _ in range(4):
            try:
                return Session(server, password).connect()
            except UnknownHostKey as e:
                ok = self.ask(
                    ConfirmModal("New host key", f"{e}\n\nTrust and save this key?"),
                )
                if not ok:
                    return None
                trust_host_key(e)
            except AuthNeeded:
                password = self.ask(
                    PromptModal(f"Password for {server.target}", password=True),
                )
                if password is None:
                    return None
            except Exception as e:  # noqa: BLE001
                self.app.call_from_thread(self.app.notify, f"Connection error: {e}", severity="error", timeout=6)
                return None
        return None


# ============================================================== main screen
class ServersScreen(Screen, Connector):
    BINDINGS = [
        Binding("enter", "shell", "Connect"),
        Binding("f", "files", "Files"),
        Binding("s", "speed", "Speed"),
        Binding("a", "add", "Add"),
        Binding("e", "edit", "Edit"),
        Binding("d", "delete", "Delete"),
        Binding("i", "import", "Import ssh config"),
        Binding("p", "ping", "Ping"),
        Binding("slash", "search", "Search"),
        Binding("q", "app.quit", "Quit"),
    ]

    def __init__(self):
        super().__init__()
        self.pings: dict[str, float | None] = {}
        self.filter = ""

    @property
    def store(self) -> Store:
        return self.app.store  # type: ignore[attr-defined]

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static(LOGO, id="logo")
            with Vertical(id="brand"):
                yield Static(f"[b #ffd166]comet[/] [dim]v{__version__}[/]")
                yield Static("[dim]jump between your servers · ssh · sftp · speed[/]")
            yield Input(placeholder="/ search servers…", id="search")
        with Horizontal(id="main"):
            yield DataTable(id="servers", cursor_type="row", zebra_stripes=True)
            yield Static(id="details")
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#servers", DataTable)
        t.add_columns(" ", "Name", "Host", "User", "Group", "Ping")
        self.refresh_table()
        t.focus()
        self.action_ping()
        self.set_interval(30, self.action_ping)

    # -------------------------------------------------------------- table
    def visible(self) -> list[Server]:
        f = self.filter.lower()
        items = [s for s in self.store.servers
                 if not f or f in f"{s.name} {s.host} {s.user} {s.group} {s.note}".lower()]
        return sorted(items, key=lambda s: (s.group.lower(), s.name.lower()))

    def ping_cell(self, sid: str) -> tuple[Text, Text]:
        if sid not in self.pings:
            return Text("◌", style="dim"), Text("…", style="dim")
        ms = self.pings[sid]
        if ms is None:
            return Text("●", style="#ff6b6b"), Text("offline", style="#ff6b6b")
        color = "#5ee6a0" if ms < 80 else "#ffb86b" if ms < 200 else "#ff6b6b"
        return Text("●", style=color), Text(f"{ms:.0f} ms", style=color)

    def refresh_table(self) -> None:
        t = self.query_one("#servers", DataTable)
        cur = self.current()
        t.clear()
        for s in self.visible():
            dot, ping = self.ping_cell(s.id)
            t.add_row(dot, Text(s.name, style="bold"), f"{s.host}:{s.port}", s.user or "—",
                      Text(s.group or "—", style="#ff8a7a"), ping, key=s.id)
        if cur:
            try:
                t.move_cursor(row=t.get_row_index(cur.id))
            except Exception:
                pass
        self.update_details()

    def current(self) -> Server | None:
        t = self.query_one("#servers", DataTable)
        if not t.row_count:
            return None
        try:
            key = t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
        except Exception:
            return None
        return self.store.get(key) if key else None

    def update_details(self) -> None:
        d = self.query_one("#details", Static)
        s = self.current()
        if not s:
            d.update("[dim]No servers yet.\n\nPress [b]a[/b] to add one,\nor [b]i[/b] to import ~/.ssh/config.[/]")
            return
        dot, ping = self.ping_cell(s.id)
        d.update(
            f"[b #ffd166]{s.name}[/]\n\n"
            f"[dim]host[/]    {s.host}\n[dim]port[/]    {s.port}\n[dim]user[/]    {s.user or '—'}\n"
            f"[dim]key[/]     {s.key or 'agent / default'}\n[dim]group[/]   {s.group or '—'}\n"
            f"[dim]ping[/]    {ping.markup}\n\n"
            + (f"[italic]{s.note}[/]\n\n" if s.note else "")
            + f"[dim]$ {' '.join(s.ssh_args())}[/]\n\n"
            "[#ffd166]⏎[/] shell   [#ffd166]f[/] files   [#ffd166]s[/] speed test"
        )

    @on(DataTable.RowHighlighted)
    def _hl(self) -> None:
        self.update_details()

    @on(DataTable.RowSelected)
    def _sel(self) -> None:
        self.action_shell()

    # ------------------------------------------------------------- search
    def action_search(self) -> None:
        self.query_one("#search", Input).focus()

    @on(Input.Changed, "#search")
    def _search(self, ev: Input.Changed) -> None:
        self.filter = ev.value
        self.refresh_table()

    @on(Input.Submitted, "#search")
    def _search_done(self) -> None:
        self.query_one("#servers", DataTable).focus()

    # --------------------------------------------------------------- CRUD
    def action_add(self) -> None:
        def done(srv: Server | None) -> None:
            if srv:
                self.store.upsert(srv)
                self.refresh_table()
                self.ping_one(srv)
        self.app.push_screen(ServerForm(), done)

    def action_edit(self) -> None:
        s = self.current()
        if not s:
            return
        def done(srv: Server | None) -> None:
            if srv:
                self.store.upsert(srv)
                self.refresh_table()
                self.ping_one(srv)
        self.app.push_screen(ServerForm(s), done)

    def action_delete(self) -> None:
        s = self.current()
        if not s:
            return
        def done(ok: bool | None) -> None:
            if ok:
                self.store.remove(s.id)
                self.refresh_table()
        self.app.push_screen(ConfirmModal(f"Delete server “{s.name}”?", f"{s.target}:{s.port}"), done)

    def action_import(self) -> None:
        n = self.store.import_ssh_config()
        self.notify(f"Imported {n} servers from ~/.ssh/config" if n else "Nothing new in ~/.ssh/config")
        self.refresh_table()
        self.action_ping()

    # --------------------------------------------------------------- ping
    def action_ping(self) -> None:
        for s in self.store.servers:
            self.ping_one(s)

    @work(thread=True, group="ping")
    def ping_one(self, s: Server) -> None:
        ms = tcp_ping(s.host, s.port)
        self.pings[s.id] = ms
        self.app.call_from_thread(self.refresh_table)

    # ------------------------------------------------------------ actions
    def action_shell(self) -> None:
        s = self.current()
        if not s:
            return
        if shutil.which("ssh"):
            with self.app.suspend():
                print(f"\033[38;2;255;209;102m✦  comet → {s.target}:{s.port}\033[0m\n")
                subprocess.call(s.ssh_args())
            return
        self._fallback_shell(s)

    @work(thread=True)
    def _fallback_shell(self, s: Server) -> None:
        sess = self.connect_blocking(s)
        if not sess:
            return
        def run() -> None:
            with self.app.suspend():
                sess.interactive_shell()
            sess.close()
        self.app.call_from_thread(run)

    def action_files(self) -> None:
        s = self.current()
        if s:
            self._open(s, "files")

    def action_speed(self) -> None:
        s = self.current()
        if s:
            self._open(s, "speed")

    @work(thread=True, exclusive=True, group="connect")
    def _open(self, s: Server, what: str) -> None:
        self.app.call_from_thread(self.notify, f"Connecting to {s.target}…", timeout=2)
        sess = self.connect_blocking(s)
        if not sess:
            return
        screen = FilesScreen(sess) if what == "files" else SpeedScreen(sess)
        self.app.call_from_thread(self.app.push_screen, screen)


# ============================================================== files screen
class Pane(Vertical):
    """One side of the dual-pane file browser."""

    def __init__(self, side: str, title: str):
        super().__init__(classes="pane", id=f"pane-{side}")
        self.side = side
        self.title_text = title
        self.path = ""
        self.entries: list[Entry] = []
        self.marked: set[str] = set()

    def compose(self) -> ComposeResult:
        yield Label("", classes="pane-title")
        yield DataTable(cursor_type="row", classes="pane-table")

    def on_mount(self) -> None:
        t = self.table
        t.add_column(" ", width=1, key="mark")
        t.add_column("Name", width=30, key="name")
        t.add_column("Size", width=9, key="size")
        t.add_column("Modified", width=14, key="mtime")

    def on_resize(self) -> None:
        t = self.table
        col = t.columns.get("name")  # type: ignore[call-overload]
        if col is None:
            return
        col.width = max(12, self.size.width - 2 - (1 + 9 + 14) - 8 - 2)
        col.auto_width = False
        t._require_update_dimensions = True
        t.refresh()

    @property
    def table(self) -> DataTable:
        return self.query_one(DataTable)

    def show(self, path: str, entries: list[Entry]) -> None:
        self.path, self.entries = path, entries
        self.marked &= {e.name for e in entries}
        self.query_one(".pane-title", Label).update(f"[b]{self.title_text}[/]  [dim]{path}[/]")
        t = self.table
        t.clear()
        t.add_row(" ", Text("..", style="bold #ffd166"), "", "", key="..")
        for e in entries:
            mark = Text("✚", style="bold #ffd166") if e.name in self.marked else " "
            name = Text(e.name + ("/" if e.is_dir else ""), style="bold #ffd166" if e.is_dir else "")
            if e.is_link:
                name.append(" ↪", style="dim")
            size = "" if e.is_dir else human_bytes(e.size)
            when = datetime.fromtimestamp(e.mtime).strftime("%y-%m-%d %H:%M") if e.mtime else ""
            t.add_row(mark, name, size, when, key=e.name)

    def selected_name(self) -> str | None:
        t = self.table
        if not t.row_count:
            return None
        return t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value

    def targets(self) -> list[Entry]:
        if self.marked:
            return [e for e in self.entries if e.name in self.marked]
        name = self.selected_name()
        return [e for e in self.entries if e.name == name]


class FilesScreen(Screen, Connector):
    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("tab", "switch", "Pane", priority=True),
        Binding("enter", "open", "Open", show=False),
        Binding("backspace", "up", "Up"),
        Binding("space", "mark", "Select"),
        Binding("c,f5", "copy", "Copy →"),
        Binding("m,f7", "mkdir", "New dir"),
        Binding("d,f8", "delete", "Delete"),
        Binding("r", "refresh", "Refresh"),
        Binding("x", "cancel", "Abort"),
    ]

    def __init__(self, session: Session):
        super().__init__()
        self.sess = session
        self.cancel_flag = threading.Event()
        self.busy = False

    def compose(self) -> ComposeResult:
        s = self.sess.server
        yield Static(f"[b #ffd166]✦ comet[/]  [dim]files ·[/] {s.target}:{s.port}", id="files-head")
        with Horizontal(id="panes"):
            yield Pane("local", "◧ Local")
            yield Pane("remote", f"◨ {s.name}")
        with Vertical(id="transfer"):
            with Horizontal(id="transfer-row"):
                yield Label("Ready. Select files with space, copy with [b]c[/b].", id="transfer-label")
                yield Sparkline([0], id="transfer-spark")
            yield ProgressBar(total=100, show_eta=False, id="transfer-bar")
            yield RichLog(id="transfer-log", markup=True, max_lines=200)
        yield Footer()

    @property
    def local(self) -> Pane:
        return self.query_one("#pane-local", Pane)

    @property
    def remote(self) -> Pane:
        return self.query_one("#pane-remote", Pane)

    def active(self) -> Pane:
        return self.remote if self.remote.table.has_focus else self.local

    def other(self, p: Pane) -> Pane:
        return self.local if p is self.remote else self.remote

    def on_mount(self) -> None:
        self.load_local(str(Path.cwd()))
        self.load_remote(self.sess.home())
        self.local.table.focus()

    def on_unmount(self) -> None:
        self.cancel_flag.set()
        self.sess.close()

    # ---------------------------------------------------------- loading
    def load_local(self, path: str) -> None:
        p = Path(path).resolve()
        try:
            self.local.show(str(p), local_listdir(p))
        except OSError as e:
            self.notify(str(e), severity="error")

    @work(thread=True, group="remote-ls")
    def load_remote(self, path: str) -> None:
        try:
            path = self.sess.sftp.normalize(path)  # type: ignore[union-attr]
            entries = self.sess.listdir(path)
        except OSError as e:
            self.app.call_from_thread(self.notify, f"{path}: {e}", severity="error")
            return
        self.app.call_from_thread(self.remote.show, path, entries)

    def reload(self, pane: Pane) -> None:
        if pane is self.local:
            self.load_local(pane.path)
        else:
            self.load_remote(pane.path)

    def join(self, pane: Pane, name: str) -> str:
        if pane is self.local:
            return str(Path(pane.path) / name)
        return pane.path.rstrip("/") + "/" + name if pane.path != "/" else "/" + name

    def go(self, pane: Pane, target: str) -> None:
        if pane is self.local:
            self.load_local(target)
        else:
            self.load_remote(target)

    # ---------------------------------------------------------- actions
    def action_back(self) -> None:
        if self.busy:
            self.notify("Transfer in progress — press x to abort", severity="warning")
            return
        self.app.pop_screen()

    def action_switch(self) -> None:
        self.other(self.active()).table.focus()

    @on(DataTable.RowSelected)
    def action_open(self, _ev=None) -> None:
        p = self.active()
        name = p.selected_name()
        if name == "..":
            self.action_up()
            return
        e = next((e for e in p.entries if e.name == name), None)
        if e and e.is_dir:
            self.go(p, self.join(p, e.name))

    def action_up(self) -> None:
        p = self.active()
        if p is self.local:
            self.load_local(str(Path(p.path).parent))
        else:
            self.load_remote(p.path.rstrip("/").rsplit("/", 1)[0] or "/")

    def action_mark(self) -> None:
        p = self.active()
        name = p.selected_name()
        if not name or name == "..":
            return
        p.marked ^= {name}
        row = p.table.cursor_row
        p.show(p.path, p.entries)
        p.table.move_cursor(row=min(row + 1, p.table.row_count - 1))

    def action_refresh(self) -> None:
        self.reload(self.local)
        self.reload(self.remote)

    def action_mkdir(self) -> None:
        p = self.active()
        def done(name: str | None) -> None:
            if not name:
                return
            try:
                if p is self.local:
                    Path(self.join(p, name)).mkdir()
                else:
                    self.sess.mkdir(self.join(p, name))
            except OSError as e:
                self.notify(str(e), severity="error")
            self.reload(p)
        self.app.push_screen(PromptModal("New directory name"), done)

    def action_delete(self) -> None:
        p = self.active()
        items = p.targets()
        if not items or self.busy:
            return
        names = ", ".join(e.name for e in items[:5]) + (" …" if len(items) > 5 else "")
        where = "locally" if p is self.local else f"on {self.sess.server.name}"
        def done(ok: bool | None) -> None:
            if ok:
                self._delete(p, items)
        self.app.push_screen(ConfirmModal(f"Delete {len(items)} item(s) {where}?", names), done)

    @work(thread=True)
    def _delete(self, p: Pane, items: list[Entry]) -> None:
        for e in items:
            path = self.join(p, e.name)
            try:
                if p is self.local:
                    shutil.rmtree(path) if e.is_dir else Path(path).unlink()
                else:
                    self.sess.remove(path)
                self.app.call_from_thread(self.log_line, f"[#ff6b6b]✖[/] deleted {e.name}")
            except OSError as ex:
                self.app.call_from_thread(self.log_line, f"[#ff6b6b]error[/] {e.name}: {ex}")
        p.marked.clear()
        self.app.call_from_thread(self.reload, p)

    def action_cancel(self) -> None:
        if self.busy:
            self.cancel_flag.set()

    def action_copy(self) -> None:
        if self.busy:
            self.notify("A transfer is already running", severity="warning")
            return
        src = self.active()
        items = [e for e in src.targets() if e.name != ".."]
        if not items:
            return
        self.cancel_flag.clear()
        self._transfer(src, self.other(src), items)

    # --------------------------------------------------------- transfer
    def log_line(self, msg: str) -> None:
        self.query_one("#transfer-log", RichLog).write(f"[dim]{datetime.now():%H:%M:%S}[/] {msg}")

    def show_progress(self, m: Meter, current: str, direction: str) -> None:
        self.query_one("#transfer-bar", ProgressBar).update(total=max(m.total, 1), progress=m.done)
        self.query_one("#transfer-spark", Sparkline).data = [0, *m.history]
        self.query_one("#transfer-label", Label).update(
            f"{direction} [b]{current}[/]   "
            f"[b #ffd166]{human_rate(m.rate or m.average)}[/]  "
            f"[dim]{human_bytes(m.done)} / {human_bytes(m.total)} · {m.percent:.0f}% · ETA {human_eta(m.eta)}[/]"
        )

    @work(thread=True, exclusive=True, group="transfer")
    def _transfer(self, src: Pane, dst: Pane, items: list[Entry]) -> None:
        self.busy = True
        upload = src is self.local
        direction = "⬆ upload" if upload else "⬇ download"
        try:
            total = sum(local_size(Path(self.join(src, e.name))) if upload
                        else self.sess.remote_size(self.join(src, e.name)) for e in items)
            meter = Meter(total)
            current = {"name": ""}
            stop = threading.Event()

            def ticker() -> None:
                while not stop.wait(0.2):
                    self.app.call_from_thread(self.show_progress, meter, current["name"], direction)

            threading.Thread(target=ticker, daemon=True).start()
            on_file = lambda n: current.__setitem__("name", n)  # noqa: E731
            cancel = self.cancel_flag.is_set
            try:
                for e in items:
                    s_path, d_path = self.join(src, e.name), self.join(dst, e.name)
                    if upload:
                        self.sess.upload(Path(s_path), d_path, meter, cancel, on_file)
                    else:
                        self.sess.download(s_path, Path(d_path), meter, cancel, on_file)
                    if cancel():
                        break
            finally:
                stop.set()
            self.app.call_from_thread(self.show_progress, meter, current["name"], direction)
            if self.cancel_flag.is_set():
                msg = f"[#ffd166]aborted[/] after {human_bytes(meter.done)}"
            else:
                msg = (f"[#ffd166]✔[/] {direction.split()[1]} {len(items)} item(s), {human_bytes(meter.done)} "
                       f"in {meter.elapsed:.1f}s · avg [b]{human_rate(meter.average)}[/]")
            self.app.call_from_thread(self.log_line, msg)
        except Exception as ex:  # noqa: BLE001
            self.app.call_from_thread(self.log_line, f"[#ff6b6b]transfer error:[/] {ex}")
        finally:
            self.busy = False
            src.marked.clear()
            self.app.call_from_thread(self.reload, src)
            self.app.call_from_thread(self.reload, dst)


# ============================================================== speed screen
class SpeedScreen(Screen):
    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("r", "run", "Run again"),
        Binding("1", "size(10)", "10 MB"),
        Binding("2", "size(50)", "50 MB"),
        Binding("3", "size(200)", "200 MB"),
    ]

    def __init__(self, session: Session):
        super().__init__()
        self.sess = session
        self.size_mb = 20
        self.running = False

    def compose(self) -> ComposeResult:
        s = self.sess.server
        yield Static(f"[b #ffd166]✦ comet[/]  [dim]speed test ·[/] {s.target}:{s.port}", id="files-head")
        with VerticalScroll(id="speed"):
            yield Static("", id="speed-info")
            yield Static("[b]Latency[/]", classes="speed-h")
            yield Static("—", id="lat", classes="speed-val")
            yield Static("[b]⬆ Upload[/]", classes="speed-h")
            yield Static("—", id="up", classes="speed-val")
            yield ProgressBar(total=100, show_eta=False, id="up-bar")
            yield Sparkline([0], id="up-spark")
            yield Static("[b]⬇ Download[/]", classes="speed-h")
            yield Static("—", id="down", classes="speed-val")
            yield ProgressBar(total=100, show_eta=False, id="down-bar")
            yield Sparkline([0], id="down-spark")
            yield Static("", id="speed-summary")
        yield Footer()

    def on_mount(self) -> None:
        self.action_run()

    def on_unmount(self) -> None:
        self.sess.close()

    def action_back(self) -> None:
        if not self.running:
            self.app.pop_screen()

    def action_size(self, mb: int) -> None:
        self.size_mb = mb
        self.action_run()

    def action_run(self) -> None:
        if self.running:
            return
        self.query_one("#speed-info", Static).update(
            f"[dim]Sending {self.size_mb} MB of random data over SFTP (up and back down). "
            f"Size: 1 / 2 / 3 = 10 / 50 / 200 MB[/]")
        self.query_one("#speed-summary", Static).update("")
        self._run()

    def _progress(self, phase: str, m: Meter) -> None:
        bar = self.query_one(f"#{'up' if phase == 'upload' else 'down'}-bar", ProgressBar)
        bar.update(total=m.total, progress=m.done)
        self.query_one(f"#{'up' if phase == 'upload' else 'down'}-spark", Sparkline).data = [0, *m.history]
        self.query_one(f"#{'up' if phase == 'upload' else 'down'}", Static).update(
            f"[b #ffd166]{human_rate(m.rate or m.average)}[/]  [dim]{m.percent:.0f}% · "
            f"{human_bytes(m.done)} / {human_bytes(m.total)}[/]")

    @work(thread=True, exclusive=True)
    def _run(self) -> None:
        self.running = True
        last = {"t": 0.0}

        def progress(phase: str, m: Meter) -> None:
            now = time.perf_counter()
            if now - last["t"] > 0.15 or m.done >= m.total:
                last["t"] = now
                self.app.call_from_thread(self._progress, phase, m)

        try:
            self.app.call_from_thread(self.query_one("#lat", Static).update, "[dim]measuring…[/]")
            res = self.sess.speedtest(self.size_mb, progress)
            mbit = lambda bps: bps * 8 / 1_000_000  # noqa: E731
            self.app.call_from_thread(self.query_one("#lat", Static).update,
                                      f"[b #ffd166]{res['latency_ms']:.1f} ms[/] [dim](SSH command round-trip)[/]")
            self.app.call_from_thread(self.query_one("#up", Static).update,
                                      f"[b #ffd166]{human_rate(res['upload_bps'])}[/]  [dim]{mbit(res['upload_bps']):.1f} Mbit/s[/]")
            self.app.call_from_thread(self.query_one("#down", Static).update,
                                      f"[b #ffd166]{human_rate(res['download_bps'])}[/]  [dim]{mbit(res['download_bps']):.1f} Mbit/s[/]")
            self.app.call_from_thread(self.query_one("#speed-summary", Static).update,
                                      "[dim]Done. [b]r[/b] — run again, [b]esc[/b] — back.[/]")
        except Exception as ex:  # noqa: BLE001
            self.app.call_from_thread(self.notify, f"Speed test failed: {ex}", severity="error")
        finally:
            self.running = False


# ===================================================================== app
class CometApp(App):
    CSS_PATH = "comet.tcss"
    TITLE = "comet"

    def __init__(self, store: Store | None = None):
        super().__init__()
        self.store = store or Store()

    def on_mount(self) -> None:
        self.push_screen(ServersScreen())


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="comet", description="Terminal SSH/SFTP manager with live transfer speed.")
    ap.add_argument("--version", action="version", version=f"comet {__version__}")
    ap.parse_args()
    CometApp().run()


if __name__ == "__main__":
    main()
