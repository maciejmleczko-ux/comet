"""End-to-end: drive the TUI headlessly against a local SFTP server."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
SHOTS = os.environ.get("COMET_SHOTS")  # dir for SVG screenshots (optional)


def test_full_flow():
    home = tempfile.mkdtemp(prefix="comet-home-")
    os.environ["COMET_HOME"] = home
    import fake_server
    from comet.app import FilesScreen, CometApp, ServersScreen, SpeedScreen
    from comet.config import Server, Store

    root, _ = fake_server.start(2299)
    (Path(root) / "logs").mkdir()
    (Path(root) / "logs" / "app.log").write_text("hello from server\n" * 1000)
    (Path(root) / "README.txt").write_text("remote file")

    work = Path(tempfile.mkdtemp(prefix="comet-local-"))
    (work / "project").mkdir()
    (work / "backup.tar").write_bytes(os.urandom(12 * 1024 * 1024))
    (work / "notes.md").write_text("# notes\n")
    os.chdir(work)

    store = Store()
    store.upsert(Server(name="demo-local", host="127.0.0.1", port=2299, user="comet", group="test",
                        note="local test server"))
    store.upsert(Server(name="prod-web", host="10.255.255.1", port=22, user="deploy", group="clients"))
    store.upsert(Server(name="home-nas", host="127.0.0.1", port=1, user="admin", group="personal"))

    async def run():
        app = CometApp(store)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(2.5)
            assert isinstance(app.screen, ServersScreen)

            t = app.screen.query_one("#servers")
            t.move_cursor(row=t.get_row_index(store.servers[0].id))
            await pilot.pause(0.2)
            if SHOTS:
                app.save_screenshot("01-servers.svg", SHOTS)
            # open file manager → host key prompt → password prompt
            await pilot.press("f")
            for _ in range(40):
                await pilot.pause(0.1)
                if app.screen.__class__.__name__ == "ConfirmModal":
                    break
            assert app.screen.__class__.__name__ == "ConfirmModal", app.screen
            await pilot.press("y")
            for _ in range(40):
                await pilot.pause(0.1)
                if app.screen.__class__.__name__ == "PromptModal":
                    break
            assert app.screen.__class__.__name__ == "PromptModal"
            await pilot.press(*"comet", "enter")
            for _ in range(50):
                await pilot.pause(0.1)
                if isinstance(app.screen, FilesScreen):
                    break
            assert isinstance(app.screen, FilesScreen)
            fs: FilesScreen = app.screen
            await pilot.pause(0.5)
            assert any(e.name == "logs" for e in fs.remote.entries)

            # upload backup.tar (12 MB)
            names = [fs.local.table.coordinate_to_cell_key((i, 0)).row_key.value
                     for i in range(fs.local.table.row_count)]
            fs.local.table.move_cursor(row=names.index("backup.tar"))
            await pilot.press("space")
            fs.local.table.move_cursor(row=names.index("notes.md"))
            await pilot.press("space", "c")
            await pilot.pause(0.6)
            if SHOTS:
                app.save_screenshot("02-files-transfer.svg", SHOTS)
            for _ in range(100):
                await pilot.pause(0.1)
                if not fs.busy:
                    break
            await pilot.pause(0.5)
            assert (Path(root) / "backup.tar").stat().st_size == 12 * 1024 * 1024
            assert (Path(root) / "notes.md").exists()

            # download logs/ dir
            await pilot.press("tab")
            rnames = [fs.remote.table.coordinate_to_cell_key((i, 0)).row_key.value
                      for i in range(fs.remote.table.row_count)]
            fs.remote.table.move_cursor(row=rnames.index("logs"))
            await pilot.press("c")
            for _ in range(100):
                await pilot.pause(0.1)
                if not fs.busy:
                    break
            await pilot.pause(0.5)
            assert (work / "logs" / "app.log").read_text().startswith("hello from server")
            if SHOTS:
                app.save_screenshot("03-files-done.svg", SHOTS)

            # mkdir on remote
            await pilot.press("m")
            await pilot.pause(0.2)
            await pilot.press(*"newdir", "enter")
            await pilot.pause(0.5)
            assert (Path(root) / "newdir").is_dir()

            await pilot.press("escape")
            await pilot.pause(0.3)
            assert isinstance(app.screen, ServersScreen)

            # speed test (host key now trusted → only password)
            await pilot.press("s")
            for _ in range(40):
                await pilot.pause(0.1)
                if app.screen.__class__.__name__ == "PromptModal":
                    break
            await pilot.press(*"comet", "enter")
            for _ in range(50):
                await pilot.pause(0.1)
                if isinstance(app.screen, SpeedScreen):
                    break
            sp: SpeedScreen = app.screen
            await pilot.pause(0.5)
            for _ in range(200):
                await pilot.pause(0.1)
                if not sp.running:
                    break
            await pilot.pause(0.3)
            if SHOTS:
                app.save_screenshot("04-speedtest.svg", SHOTS)
            assert "MB/s" in str(sp.query_one("#up").render()) or "KB/s" in str(sp.query_one("#up").render())
            await pilot.press("escape")
            await pilot.pause(0.2)

            # add server via form
            await pilot.press("a")
            await pilot.pause(0.3)
            if SHOTS:
                app.save_screenshot("05-add-server.svg", SHOTS)
            await pilot.press(*"vps-test")
            await pilot.press("tab", *"1.2.3.4", "enter")
            await pilot.press("ctrl+s")
            await pilot.pause(0.3)
            assert any(s.name == "vps-test" for s in Store().servers)

    asyncio.run(run())


if __name__ == "__main__":
    test_full_flow()
    print("OK")
