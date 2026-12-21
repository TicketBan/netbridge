<div align="center">

<img src="assets/netbridge.png" width="88" alt="NetBridge logo">

# NetBridge

**Transfer files between Windows and Linux computers on your local network, over SSH.**

No cloud, no accounts, no command line. NetBridge sets up SSH for you.

[![Build](https://github.com/TicketBan/netbridge/actions/workflows/build.yml/badge.svg)](https://github.com/TicketBan/netbridge/actions/workflows/build.yml)
[![Release](https://img.shields.io/github/v/release/TicketBan/netbridge)](https://github.com/TicketBan/netbridge/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[**Download**](https://github.com/TicketBan/netbridge/releases/latest) · [Getting started](#getting-started) · [Security](#security) · [Changelog](CHANGELOG.md)

<img src="docs/screenshots/main.png" alt="NetBridge main window: computers on the left, two file panes, and running transfers below">

</div>

## Features

- **Finds computers for you.** Scans the local network and lists the computers it can connect to.
- **Connects without a password.** Send a request, compare a 6-digit code on both screens, click *Allow*.
- **Sets up SSH in one click.** Installs OpenSSH Server, starts the service and opens the firewall for the local network.
- **Copies whole folders, file by file.** If a file fails, NetBridge tries it up to three times, skips it and carries on.
- **Tells you what was not copied.** The report lists every skipped file with the reason, and can retry just those.
- **Survives a dropped connection.** It reconnects and continues with the file it was on.
- **Two panes with drag and drop.** This computer on the left, the other one on the right.
- **Speaks your language.** English, Ukrainian, Russian, German, Spanish, French, Polish and Chinese, chosen from the system language.

## Download

Get the latest version from the [**Releases page**](https://github.com/TicketBan/netbridge/releases/latest).

| System | File | How to install |
| --- | --- | --- |
| Windows 10 / 11 | `NetBridge-Setup-1.2.0.exe` | Run it. No administrator rights needed. |
| Windows, no installation | `NetBridge-1.2.0-portable.exe` | Just run it. |
| Ubuntu 22.04+, Debian 12+, Mint 21+ | `netbridge_1.2.0_all.deb` | `sudo apt install ./netbridge_1.2.0_all.deb` |
| Fedora, Arch, openSUSE and others | `netbridge-1.2.0-linux.tar.gz` | See below |

```sh
tar xzf netbridge-1.2.0-linux.tar.gz
./netbridge-1.2.0-linux/install.sh
```

`install.sh` installs NetBridge for the current user. It asks for `sudo` only if system libraries are missing.
To remove it, run `./install.sh --uninstall`.

> **Windows SmartScreen** may say "Windows protected your PC", because the installer is not code-signed.
> Click **More info → Run anyway**. You can check the download against `SHA256SUMS.txt` on the Releases page.

## Getting started

1. **Install NetBridge on both computers.**
2. On each one, click **Set up this PC** and confirm the administrator prompt. This is needed only once.
3. On one computer, click **Find computers**, choose the other one and click **Send request**.
4. On the other computer, check that the code is the same and click **Allow**.
5. Select files or folders and click **Send** or **Download**, or drag them to the other pane.

Files with the same name in the destination folder are overwritten.

If NetBridge is not running on the other computer, use the **With password** tab. You need that user's account password, not a Windows Hello PIN.

## Screenshots

| Transfer report | Connection request |
| --- | --- |
| ![Transfer report listing a skipped file and the reason](docs/screenshots/report.png) | ![Connection request with a 6-digit confirmation code](docs/screenshots/confirm.png) |
| **Automatic setup** | **Windows installer** |
| ![Setup checklist for OpenSSH, firewall and keys](docs/screenshots/setup.png) | ![Installer window](docs/screenshots/installer.png) |
| **Ukrainian interface** | |
| ![NetBridge in Ukrainian](docs/screenshots/lang-uk.png) | |

*The computers and files in the screenshots are made up.*

## Security

- Files travel over SFTP, encrypted by SSH. Nothing is sent to the internet.
- Computers sign in to each other with Ed25519 keys. A password, if you use one, is needed once and is never saved.
- The confirmation code protects against another computer on the network answering in place of the real one.
- NetBridge remembers each computer's host key and refuses to connect if it changes.
- **Allowing a request gives that computer the same access as your user account**, through SSH, until you remove its key from `~/.ssh/authorized_keys`.

### What "Set up this PC" changes

**Windows**
- Installs OpenSSH Server, starts the `sshd` service and makes it start with Windows.
- Adds firewall rules for the local subnet only: TCP 22 (SSH), TCP 47821 (connection requests), UDP 47820 (discovery).
- Comments out the `Match Group administrators` block in `C:\ProgramData\ssh\sshd_config`, so that administrators' keys are read from their own profile like everyone else's. Keys already in `administrators_authorized_keys` are copied there.

**Linux**
- Installs `openssh-server` with the system package manager and enables the service.
- If `ufw` or `firewalld` is active, allows the same ports from private address ranges.

### Undoing it

Uninstalling NetBridge leaves SSH in place, because other programs may use it. To remove it on Windows, run this in PowerShell as administrator:

```powershell
Remove-NetFirewallRule -Name 'NetBridge-*'
Stop-Service sshd
Set-Service sshd -StartupType Disabled
```

To keep SSH but restore the default for administrators' keys, uncomment the `Match Group administrators` block in `sshd_config` and restart `sshd`.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| The other computer is not found | Both must be on the same network and have been set up. Guest Wi-Fi often isolates devices. You can also add a computer by its IP address. |
| "NetBridge is not running on…" | Start NetBridge on the other computer. It shows the request there. |
| The password is not accepted | Use the short Windows user name (run `whoami`) and the account password. A PIN does not work. |
| The window does not open on Windows | Install [Microsoft Edge WebView2](https://developer.microsoft.com/microsoft-edge/webview2/). |

Settings, the key and the computer list are stored in `~/.netbridge`.

## Run from source

Needs Python 3.10 or newer. On Windows, use Python from [python.org](https://www.python.org/downloads/).

```sh
git clone https://github.com/TicketBan/netbridge.git
cd netbridge
./run.sh        # Linux
run.bat         # Windows
```

Options: `--browser` opens the interface in your browser, `--no-window` only starts the local server, `--port=N` sets its port.

## Build and test

```sh
pip install -r requirements.txt pytest
python -m pytest tests
python build.py     # packages for the current system, in dist/
```

GitHub Actions runs the tests on Windows and Linux, transfers files through a real OpenSSH server, and checks that the packages install and start.

| Path | Contents |
| --- | --- |
| `app.py` | Local HTTP API, setup scripts, network discovery, pairing, transfers |
| `ui/index.html` | Interface |
| `locales/` | Translations |
| `installer/` | Windows installer |
| `packaging/linux/` | Linux packages |

The installer also works without a window: `NetBridge-Setup-1.2.0.exe --silent [--dir=FOLDER] [--no-desktop] [--no-startmenu]`.

## Contributing

Bug reports, ideas and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Adding or improving a translation is a good first contribution.

## License

[MIT](LICENSE)

Licenses of the libraries included in the packages: [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt)
