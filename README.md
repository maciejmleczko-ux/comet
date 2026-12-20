<p align="center">
  <img src="assets/logo.svg" width="160" alt="comet logo">
</p>

<h1 align="center">comet</h1>

<p align="center">
  <b>Jump between your servers at comet speed.</b><br>
  A terminal (TUI) SSH manager: server list, one-key shell, dual-pane SFTP with live transfer speed, and a bandwidth test.
</p>

<p align="center">
  <img src="assets/screenshots/01-servers.png" width="860" alt="Server list">
</p>

## Features

- **Server manager**: add, edit and delete servers, with groups, notes, search (`/`) and import from `~/.ssh/config`.
- **Live status**: each server shows a TCP ping in ms, refreshed every 30 s, so offline hosts stand out immediately.
- **One-key shell**: `Enter` launches your system `ssh`, so your keys, agent and `~/.ssh/config` work as usual. If `ssh` isn't installed, comet falls back to a built-in Paramiko shell.
- **File transfer (SFTP)**: local and remote panes, multi-select, recursive directories, create and delete folders.
- **Transfer speed**: progress bar, current speed (MB/s), ETA, a speed sparkline and the average when done. Press `x` to abort.
- **Speed test**: latency (SSH round-trip), plus upload and download in MB/s and Mbit/s, with a 10, 50 or 200 MB payload.
- **Safe by default**: unknown host keys must be approved (the fingerprint is shown). Passwords are never stored; comet only asks for one when key and agent authentication fail.

<p align="center">
  <img src="assets/screenshots/03-files-done.png" width="860" alt="SFTP file manager">
  <img src="assets/screenshots/04-speedtest.png" width="860" alt="Speed test">
</p>

## Install

Requires Python 3.10+ on macOS or Linux (on Windows, use WSL).

```bash
pipx install git+https://github.com/maciejmleczko-ux/comet.git
# or
pip install git+https://github.com/maciejmleczko-ux/comet.git
```

Run it:

```bash
comet
```

## Keys

**Server list**

| Key | Action |
|---|---|
| `Enter` | connect (shell) |
| `f` | files (SFTP) |
| `s` | speed test |
| `a` / `e` / `d` | add / edit / delete server |
| `i` | import `~/.ssh/config` |
| `p` | refresh ping |
| `/` | search |
| `q` | quit |

**Files**

| Key | Action |
|---|---|
| `Tab` | switch pane |
| `Enter` / `Backspace` | open directory / go up |
| `Space` | select file |
| `c` / `F5` | copy to the other pane (upload or download) |
| `m` / `F7` | new directory |
| `d` / `F8` | delete |
| `x` | abort transfer |
| `r` | refresh |
| `Esc` | back |

## Where data lives

- server list: `~/.config/comet/servers.json` (mode `600`)
- trusted host keys: `~/.config/comet/known_hosts` (on top of the system `~/.ssh/known_hosts`)

Set `COMET_HOME` to use a different directory.

## Development

```bash
git clone https://github.com/maciejmleczko-ux/comet.git && cd comet
pip install -e . asyncssh
python tests/test_e2e.py        # full headless UI test against a local SFTP server
python tests/fake_server.py     # demo server: comet@127.0.0.1:2222, password "comet"
```

Built with [Textual](https://github.com/Textualize/textual) and [Paramiko](https://www.paramiko.org/).

## License

MIT
