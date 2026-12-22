# GPS Logger Downloader

Download, view, and manage GPS tracks from an **MTK-chipset USB GPS logger** — a small macOS desktop app built with **BeeWare Toga** and packaged with **Briefcase**.

## The app

- Talks to the USB GPS logger over `libusb` via the `pyusb` Python package.
- Downloads and parses tracks, then lets you view them and export to CSV/KML.
- Native macOS app bundled into a single installer `.dmg` (no install steps, no extra runtime).

## Download the installer

Grab the ready-to-use `.dmg` from the [`dist/`](dist/) folder (committed to this repo):

```
dist/GPS Logger Downloader-1.0.0.dmg
```

Double-click to install, then launch it. The `.dmg` is ad-hoc self-signed (see below), so the first time you open it macOS may show an "unidentified developer" warning — right-click the app → **Open** once to clear it.

## Source layout

```
/
├── src/
│   ├── __init__.py
│   ├── __main__.py
│   ├── app.py                 # Toga window / GUI
│   ├── gps_logger_app_core.py # app logic
│   ├── gps_logger_download.py # USB comms + track parsing
│   └── resources/             # icon + installer background
├── dist/                      # built installer(s) (.dmg) — committed
├── assets/                    # icon masters used for packaging
├── pyproject.toml             # Briefcase config
└── LICENSE
```

## Building from source

Requires a **Mac** (macOS build target).

```bash
# One-time system dependency: pyusb needs native libusb
brew install libusb

# Install Briefcase
pip install briefcase

# Build & package
briefcase create macOS     # scaffold Xcode project, install deps
briefcase build macOS      # compile to GPS Logger Downloader.app
briefcase run macOS        # optional: launch to sanity-check
briefcase package macOS --adhoc-sign
```

The finished installer lands at `dist/GPS Logger Downloader-1.0.0.dmg`.

If you have a Developer ID certificate and want a warning-free DMG, run `briefcase package macOS` **without** `--adhoc-sign`.

### Rebuild after editing code

```bash
briefcase build macOS        # recompile
briefcase package macOS --adhoc-sign
```

`briefcase create` only needs re-running if you change `pyproject.toml` (dependencies, icon, etc.).

## About the icon

`src/gpsloggerdownloader/resources/gpsloggerdownloader.png` is a single 1024×1024 master image; Briefcase generates every platform size (and the macOS `.icns`) from it during `create`/`build`.

## Before distributing publicly

Placeholders in `pyproject.toml` are fine for personal builds but should be changed for public distribution:

- `bundle = "com.example"` → a domain you control
- `author` / `author_email` / `url` → your real details
