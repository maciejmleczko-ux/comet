"""kret — terminalowy menedżer SSH/SFTP."""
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
    "[#d9b48f] ▄▀▀▀▀▄ [/]\n"
    "[#d9b48f]█ [#0e1116 on #7cffb2]●[/] [#0e1116 on #7cffb2]●[/] █[/]\n"
    "[#d9b48f] ▀▄[#ff8fab]▼[/]▄▀ [/]"
)


# =================================================================== modals
class ConfirmModal(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "no", "Nie"), Binding("y,t", "yes", "Tak")]

    def __init__(self, title: str, body: str = ""):
        super().__init__()
        self._title, self._body = title, body

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title")
            if self._body:
                yield Static(self._body, classes="dialog-body")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Tak", variant="success", id="yes")
                yield Button("Nie", variant="default", id="no")

    @on(Button.Pressed, "#yes")
    def action_yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def action_no(self) -> None:
        self.dismiss(False)


class PromptModal(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Anuluj")]

    def __init__(self, title: str, placeholder: str = "", password: bool = False, value: str = ""):
        super().__init__()
        self._title, self._ph, self._pw, self._val = title, placeholder, password, value

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._title, classes="dialog-title")
            yield Input(value=self._val, placeholder=self._ph, password=self._pw, id="prompt")
            with Horizontal(classes="dialog-buttons"):
                yield Button("OK", variant="success", id="ok")
                yield Button("Anuluj", id="cancel")

    @on(Input.Submitted)
    @on(Button.Pressed, "#ok")
    def _ok(self) -> None:
        self.dismiss(self.query_one("#prompt", Input).value)

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ServerForm(ModalScreen[Server | None]):
    BINDINGS = [Binding("escape", "cancel", "Anuluj"), Binding("ctrl+s", "save", "Zapisz")]

    def __init__(self, server: Server | None = None):
        super().__init__()
        self.server = server

    def compose(self) -> ComposeResult:
        s = self.server
        with Vertical(classes="dialog form"):
            yield Label("Edytuj serwer" if s else "Nowy serwer", classes="dialog-title")
            for fid, label, val, ph in (
                ("name", "Nazwa", s.name if s else "", "np. produkcja-web"),
                ("host", "Host", s.host if s else "", "adres IP lub domena"),
                ("port", "Port", str(s.port) if s else "22", "22"),
                ("user", "Użytkownik", s.user if s else "", "root"),
                ("key", "Klucz prywatny", s.key if s else "", "~/.ssh/id_ed25519 (opcjonalnie)"),
                ("group", "Grupa", s.group if s else "", "np. klienci, prywatne"),
                ("note", "Notatka", s.note if s else "", ""),
            ):
                with Horizontal(classes="form-row"):
                    yield Label(label, classes="form-label")
                    yield Input(value=val, placeholder=ph, id=f"f-{fid}")
            yield Label("", id="form-error", classes="error")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Zapisz", variant="success", id="save")
                yield Button("Anuluj", id="cancel")

    def _v(self, fid: str) -> str:
        return self.query_one(f"#f-{fid}", Input).value.strip()

    @on(Button.Pressed, "#save")
    def action_save(self) -> None:
        name, host = self._v("name"), self._v("host")
        try:
            port = int(self._v("port") or 22)
            assert 0 < port < 65536
        except (ValueError, AssertionError):
            self.query_one("#form-error", Label).update("Port musi być liczbą 1–65535")
            return
        if not host:
            self.query_one("#form-error", Label).update("Host jest wymagany")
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
    """Mixin: connect with host-key confirmation and password fallback (runs in worker thread)."""

    app: "KretApp"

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
                    ConfirmModal("Nowy klucz hosta", f"{e}\n\nZaufać i zapisać ten klucz?"),
                )
                if not ok:
                    return None
                trust_host_key(e)
            except AuthNeeded:
                password = self.ask(
                    PromptModal(f"Hasło dla {server.target}", password=True),
                )
                if password is None:
                    return None
            except Exception as e:  # noqa: BLE001
                self.app.call_from_thread(self.app.notify, f"Błąd połączenia: {e}", severity="error", timeout=6)
                return None
        return None


# ============================================================== main screen
class ServersScreen(Screen, Connector):
    BINDINGS = [
        Binding("enter", "shell", "Połącz"),
        Binding("f", "files", "Pliki"),
        Binding("s", "speed", "Prędkość"),
        Binding("a", "add", "Dodaj"),
        Binding("e", "edit", "Edytuj"),
        Binding("d", "delete", "Usuń"),
        Binding("i", "import", "Import ~/.ssh/config"),
        Binding("p", "ping", "Ping"),
        Binding("slash", "search", "Szukaj"),
        Binding("q", "app.quit", "Wyjdź"),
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
                yield Static(f"[b #7cffb2]kret[/] [dim]v{__version__}[/]")
                yield Static("[dim]kopie tunele do Twoich serwerów · ssh · sftp · speed[/]")
            yield Input(placeholder="/ szukaj serwera…", id="search")
        with Horizontal(id="main"):
            yield DataTable(id="servers", cursor_type="row", zebra_stripes=True)
            yield Static(id="details")
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#servers", DataTable)
        t.add_columns(" ", "Nazwa", "Host", "Użytkownik", "Grupa", "Ping")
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
            return Text("●", style="#ff5d73"), Text("offline", style="#ff5d73")
        color = "#7cffb2" if ms < 80 else "#ffd166" if ms < 200 else "#ff9f43"
        return Text("●", style=color), Text(f"{ms:.0f} ms", style=color)

    def refresh_table(self) -> None:
        t = self.query_one("#servers", DataTable)
        cur = self.current()
        t.clear()
        for s in self.visible():
            dot, ping = self.ping_cell(s.id)
            t.add_row(dot, Text(s.name, style="bold"), f"{s.host}:{s.port}", s.user or "—",
                      Text(s.group or "—", style="#d9b48f"), ping, key=s.id)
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
            d.update("[dim]Brak serwerów.\n\nNaciśnij [b]a[/b], żeby dodać serwer,\nalbo [b]i[/b], żeby zaimportować ~/.ssh/config.[/]")
            return
        dot, ping = self.ping_cell(s.id)
        d.update(
            f"[b #7cffb2]{s.name}[/]\n\n"
            f"[dim]host[/]    {s.host}\n[dim]port[/]    {s.port}\n[dim]user[/]    {s.user or '—'}\n"
            f"[dim]klucz[/]   {s.key or 'agent / domyślne'}\n[dim]grupa[/]   {s.group or '—'}\n"
            f"[dim]ping[/]    {ping.markup}\n\n"
            + (f"[italic]{s.note}[/]\n\n" if s.note else "")
            + f"[dim]$ {' '.join(s.ssh_args())}[/]\n\n"
            "[#7cffb2]⏎[/] shell   [#7cffb2]f[/] pliki   [#7cffb2]s[/] test prędkości"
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
        self.app.push_screen(ConfirmModal(f"Usunąć serwer „{s.name}”?", f"{s.target}:{s.port}"), done)

    def action_import(self) -> None:
        n = self.store.import_ssh_config()
        self.notify(f"Zaimportowano {n} serwerów z ~/.ssh/config" if n else "Nic nowego w ~/.ssh/config")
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
                print(f"\033[38;2;124;255;178m⛏  kret → {s.target}:{s.port}\033[0m\n")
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
        self.app.call_from_thread(self.notify, f"Łączę z {s.target}…", timeout=2)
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
        t.add_column("Nazwa", width=30, key="name")
        t.add_column("Rozmiar", width=9, key="size")
        t.add_column("Zmieniono", width=14, key="mtime")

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
        t.add_row(" ", Text("..", style="bold #7cffb2"), "", "", key="..")
        for e in entries:
            mark = Text("✚", style="bold #ffd166") if e.name in self.marked else " "
            name = Text(e.name + ("/" if e.is_dir else ""), style="bold #7cffb2" if e.is_dir else "")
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
        Binding("escape", "back", "Wróć"),
        Binding("tab", "switch", "Panel", priority=True),
        Binding("enter", "open", "Otwórz", show=False),
        Binding("backspace", "up", "W górę"),
        Binding("space", "mark", "Zaznacz"),
        Binding("c,f5", "copy", "Kopiuj →"),
        Binding("m,f7", "mkdir", "Nowy katalog"),
        Binding("d,f8", "delete", "Usuń"),
        Binding("r", "refresh", "Odśwież"),
        Binding("x", "cancel", "Przerwij"),
    ]

    def __init__(self, session: Session):
        super().__init__()
        self.sess = session
        self.cancel_flag = threading.Event()
        self.busy = False

    def compose(self) -> ComposeResult:
        s = self.sess.server
        yield Static(f"[b #7cffb2]⛏ kret[/]  [dim]pliki ·[/] {s.target}:{s.port}", id="files-head")
        with Horizontal(id="panes"):
            yield Pane("local", "◧ Lokalnie")
            yield Pane("remote", f"◨ {s.name}")
        with Vertical(id="transfer"):
            with Horizontal(id="transfer-row"):
                yield Label("Gotowy. Zaznacz pliki spacją, kopiuj klawiszem [b]c[/b].", id="transfer-label")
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
            self.notify("Trwa transfer — przerwij go klawiszem x", severity="warning")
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
        self.app.push_screen(PromptModal("Nazwa nowego katalogu"), done)

    def action_delete(self) -> None:
        p = self.active()
        items = p.targets()
        if not items or self.busy:
            return
        names = ", ".join(e.name for e in items[:5]) + (" …" if len(items) > 5 else "")
        where = "lokalnie" if p is self.local else f"na {self.sess.server.name}"
        def done(ok: bool | None) -> None:
            if ok:
                self._delete(p, items)
        self.app.push_screen(ConfirmModal(f"Usunąć {len(items)} el. {where}?", names), done)

    @work(thread=True)
    def _delete(self, p: Pane, items: list[Entry]) -> None:
        for e in items:
            path = self.join(p, e.name)
            try:
                if p is self.local:
                    shutil.rmtree(path) if e.is_dir else Path(path).unlink()
                else:
                    self.sess.remove(path)
                self.app.call_from_thread(self.log_line, f"[#ff5d73]✖[/] usunięto {e.name}")
            except OSError as ex:
                self.app.call_from_thread(self.log_line, f"[#ff5d73]błąd[/] {e.name}: {ex}")
        p.marked.clear()
        self.app.call_from_thread(self.reload, p)

    def action_cancel(self) -> None:
        if self.busy:
            self.cancel_flag.set()

    def action_copy(self) -> None:
        if self.busy:
            self.notify("Transfer już trwa", severity="warning")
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
            f"[b #7cffb2]{human_rate(m.rate or m.average)}[/]  "
            f"[dim]{human_bytes(m.done)} / {human_bytes(m.total)} · {m.percent:.0f}% · ETA {human_eta(m.eta)}[/]"
        )

    @work(thread=True, exclusive=True, group="transfer")
    def _transfer(self, src: Pane, dst: Pane, items: list[Entry]) -> None:
        self.busy = True
        upload = src is self.local
        direction = "⬆ wysyłanie" if upload else "⬇ pobieranie"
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
                msg = f"[#ffd166]przerwano[/] po {human_bytes(meter.done)}"
            else:
                msg = (f"[#7cffb2]✔[/] {direction.split()[1]} {len(items)} el., {human_bytes(meter.done)} "
                       f"w {meter.elapsed:.1f}s · średnio [b]{human_rate(meter.average)}[/]")
            self.app.call_from_thread(self.log_line, msg)
        except Exception as ex:  # noqa: BLE001
            self.app.call_from_thread(self.log_line, f"[#ff5d73]błąd transferu:[/] {ex}")
        finally:
            self.busy = False
            src.marked.clear()
            self.app.call_from_thread(self.reload, src)
            self.app.call_from_thread(self.reload, dst)


# ============================================================== speed screen
class SpeedScreen(Screen):
    BINDINGS = [
        Binding("escape", "back", "Wróć"),
        Binding("r", "run", "Uruchom ponownie"),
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
        yield Static(f"[b #7cffb2]⛏ kret[/]  [dim]test prędkości ·[/] {s.target}:{s.port}", id="files-head")
        with VerticalScroll(id="speed"):
            yield Static("", id="speed-info")
            yield Static("[b]Opóźnienie[/]", classes="speed-h")
            yield Static("—", id="lat", classes="speed-val")
            yield Static("[b]⬆ Wysyłanie[/]", classes="speed-h")
            yield Static("—", id="up", classes="speed-val")
            yield ProgressBar(total=100, show_eta=False, id="up-bar")
            yield Sparkline([0], id="up-spark")
            yield Static("[b]⬇ Pobieranie[/]", classes="speed-h")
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
            f"[dim]Przesyłam {self.size_mb} MB losowych danych przez SFTP (tam i z powrotem). "
            f"Rozmiar: 1 / 2 / 3 = 10 / 50 / 200 MB[/]")
        self.query_one("#speed-summary", Static).update("")
        self._run()

    def _progress(self, phase: str, m: Meter) -> None:
        bar = self.query_one(f"#{'up' if phase == 'upload' else 'down'}-bar", ProgressBar)
        bar.update(total=m.total, progress=m.done)
        self.query_one(f"#{'up' if phase == 'upload' else 'down'}-spark", Sparkline).data = [0, *m.history]
        self.query_one(f"#{'up' if phase == 'upload' else 'down'}", Static).update(
            f"[b #7cffb2]{human_rate(m.rate or m.average)}[/]  [dim]{m.percent:.0f}% · "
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
            self.app.call_from_thread(self.query_one("#lat", Static).update, "[dim]mierzę…[/]")
            res = self.sess.speedtest(self.size_mb, progress)
            mbit = lambda bps: bps * 8 / 1_000_000  # noqa: E731
            self.app.call_from_thread(self.query_one("#lat", Static).update,
                                      f"[b #7cffb2]{res['latency_ms']:.1f} ms[/] [dim](round-trip komendy SSH)[/]")
            self.app.call_from_thread(self.query_one("#up", Static).update,
                                      f"[b #7cffb2]{human_rate(res['upload_bps'])}[/]  [dim]{mbit(res['upload_bps']):.1f} Mbit/s[/]")
            self.app.call_from_thread(self.query_one("#down", Static).update,
                                      f"[b #7cffb2]{human_rate(res['download_bps'])}[/]  [dim]{mbit(res['download_bps']):.1f} Mbit/s[/]")
            self.app.call_from_thread(self.query_one("#speed-summary", Static).update,
                                      "[dim]Gotowe. [b]r[/b] — powtórz, [b]esc[/b] — wróć.[/]")
        except Exception as ex:  # noqa: BLE001
            self.app.call_from_thread(self.notify, f"Test nie powiódł się: {ex}", severity="error")
        finally:
            self.running = False


# ===================================================================== app
class KretApp(App):
    CSS_PATH = "kret.tcss"
    TITLE = "kret"

    def __init__(self, store: Store | None = None):
        super().__init__()
        self.store = store or Store()

    def on_mount(self) -> None:
        self.push_screen(ServersScreen())


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="kret", description="Terminalowy menedżer SSH/SFTP z pomiarem prędkości.")
    ap.add_argument("--version", action="version", version=f"kret {__version__}")
    ap.parse_args()
    KretApp().run()


if __name__ == "__main__":
    main()
