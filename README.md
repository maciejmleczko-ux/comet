<p align="center">
  <img src="assets/logo.svg" width="160" alt="kret logo">
</p>

<h1 align="center">kret</h1>

<p align="center">
  <b>Kopie tunele do Twoich serwerów.</b><br>
  Terminalowy (TUI) menedżer SSH: lista serwerów, shell jednym klawiszem, dwupanelowe SFTP z prędkością na żywo i test przepustowości.
</p>

<p align="center">
  <img src="assets/screenshots/01-servers.png" width="860" alt="Lista serwerów">
</p>

## Co potrafi

- **Menedżer serwerów**: dodawanie, edycja, usuwanie, grupy, notatki, wyszukiwarka (`/`) i import z `~/.ssh/config`.
- **Status na żywo**: każdy serwer ma TCP ping w ms, odświeżany co 30 s. Offline widać od razu.
- **Shell jednym Enterem**: kret uruchamia Twój systemowy `ssh` (klucze, agent i `~/.ssh/config` działają jak zwykle). Bez `ssh` w systemie przełącza się na wbudowany shell Paramiko.
- **Przesyłanie plików (SFTP)**: dwa panele (lokalny i zdalny), zaznaczanie wielu plików, całe katalogi rekurencyjnie, tworzenie i usuwanie folderów.
- **Prędkość przesyłu**: pasek postępu, aktualna prędkość (MB/s), ETA, wykres prędkości i średnia po zakończeniu. Transfer można przerwać klawiszem `x`.
- **Test prędkości**: opóźnienie (round-trip SSH), upload i download w MB/s i Mbit/s; do wyboru 10, 50 lub 200 MB.
- **Bezpieczeństwo**: nieznany klucz hosta trzeba zatwierdzić (pokazuje się fingerprint). Hasła nie są nigdzie zapisywane, kret pyta o nie tylko wtedy, gdy klucz i agent zawiodą.

<p align="center">
  <img src="assets/screenshots/03-files-done.png" width="860" alt="Pliki SFTP">
  <img src="assets/screenshots/04-speedtest.png" width="860" alt="Test prędkości">
</p>

## Instalacja

Wymaga Pythona 3.10+ (macOS lub Linux; na Windowsie działa przez WSL).

```bash
pipx install git+https://github.com/maciejmleczko-ux/kret.git
# albo
pip install git+https://github.com/maciejmleczko-ux/kret.git
```

Uruchomienie:

```bash
kret
```

## Skróty klawiszowe

**Lista serwerów**

| Klawisz | Akcja |
|---|---|
| `Enter` | połącz (shell) |
| `f` | pliki (SFTP) |
| `s` | test prędkości |
| `a` / `e` / `d` | dodaj / edytuj / usuń serwer |
| `i` | importuj `~/.ssh/config` |
| `p` | odśwież ping |
| `/` | szukaj |
| `q` | wyjście |

**Pliki**

| Klawisz | Akcja |
|---|---|
| `Tab` | przełącz panel |
| `Enter` / `Backspace` | wejdź do katalogu / w górę |
| `Space` | zaznacz plik |
| `c` / `F5` | kopiuj do drugiego panelu (upload lub download) |
| `m` / `F7` | nowy katalog |
| `d` / `F8` | usuń |
| `x` | przerwij transfer |
| `r` | odśwież |
| `Esc` | wróć |

## Gdzie są dane

- lista serwerów: `~/.config/kret/servers.json` (uprawnienia `600`)
- zaufane klucze hostów: `~/.config/kret/known_hosts` (oprócz systemowego `~/.ssh/known_hosts`)

Katalog można zmienić zmienną `KRET_HOME`.

## Rozwój

```bash
git clone https://github.com/maciejmleczko-ux/kret.git && cd kret
pip install -e . asyncssh
python tests/test_e2e.py        # pełny test UI na lokalnym serwerze SFTP
python tests/fake_server.py     # serwer demo: kret@127.0.0.1:2222, hasło "kret"
```

Zbudowane w [Textual](https://github.com/Textualize/textual) + [Paramiko](https://www.paramiko.org/).

## Licencja

MIT
