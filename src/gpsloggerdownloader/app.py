#!/usr/bin/env python3
"""
gps_logger_app.py
==================
Toga-based GUI for the MTK GPS data logger.

Iteration 2: main window (download buttons, split-tracks switch) plus
a Settings window (load/apply logging-trigger settings, erase all data).

This file is UI wiring ONLY. All the actual device/download logic lives
in gps_logger_app_core.py (which in turn reuses gps_logger_download.py,
the already-tested CLI script's own module) -- keep both files in the
same folder as this one.

Run directly (dev mode, no packaging needed yet):
    pip install toga
    python3 gps_logger_app.py

Package as a real .app later with Briefcase once this is settled:
    pip install briefcase
    briefcase new      # first time only, sets up the project skeleton
    briefcase dev       # run in dev mode through briefcase
    briefcase build macOS
    briefcase package macOS
"""

import asyncio
import functools
import traceback

import toga
from toga.style import Pack
from toga.style.pack import COLUMN, ROW

from . import gps_logger_download as core
from .gps_logger_app_core import (
    OUTPUT_DIR, perform_download, load_settings, apply_settings, erase_all,
    MAP_ROOT_URL, EMPTY_MAP_HTML,
)

# Kept as a plain constant rather than relying on toga.App's own .version --
# that's only populated from package metadata when running a Briefcase-built
# app, and would silently read as None in plain dev-mode (python app.py).
# Keep this in sync with pyproject.toml's version = "..." by hand.
APP_VERSION = "1.0.0"


class SettingsWindow(toga.Window):
    """Secondary window: read/write the logger's logging-trigger
    settings, and erase all recorded data. Opened from the main
    window's Settings button; reused (not recreated) on repeat opens,
    so loaded values stick around between visits."""

    OVERFLOW_CHOICES = ("stop", "overwrite")
    LABEL_WIDTH = 240

    INPUT_WIDTH = 90

    def _field_row(self, label_text: str, widget, width=None) -> toga.Box:
        """Label on the left (fixed width, for alignment across rows),
        a narrow fixed-width input on the right -- not stretched to
        fill the row, just sized to fit the value."""
        row = toga.Box(style=Pack(direction=ROW, padding_top=8))
        row.add(toga.Label(label_text, style=Pack(width=self.LABEL_WIDTH)))
        widget.style.width = width or self.INPUT_WIDTH
        row.add(widget)
        return row

    def __init__(self):
        super().__init__(title="Tracker Settings", on_close=self._on_close_hide)
        self.size = (560, 440)

        # Whole units only (seconds/meters/km-h) -- the device's real
        # resolution is 0.1 of a unit, but fractional intervals aren't a
        # case anyone's asked for, and whole numbers display a lot
        # cleaner than "5.0"/"0.0" everywhere.
        self.time_input = toga.NumberInput(min=0, step=1, value=0)
        self.distance_input = toga.NumberInput(min=0, step=1, value=0)
        self.speed_input = toga.NumberInput(min=0, step=1, value=0)
        self.overflow_select = toga.Selection(items=list(self.OVERFLOW_CHOICES))

        self.memory_label = toga.Label("Memory used: --")
        self.memory_bar = toga.ProgressBar(max=100, value=0, style=Pack(padding_bottom=15))

        self.load_button = toga.Button("Load Current Settings", on_press=self.on_load,
                                        style=Pack(padding=5, flex=1))
        self.apply_button = toga.Button("Apply Settings", on_press=self.on_apply,
                                         style=Pack(padding=5, flex=1))
        self.erase_button = toga.Button("Erase All Data...", on_press=self.on_erase,
                                         style=Pack(padding=5))
        self.action_buttons = [self.load_button, self.apply_button, self.erase_button]

        self.log_view = toga.MultilineTextInput(readonly=True, style=Pack(height=70, padding=5))

        box = toga.Box(style=Pack(direction=COLUMN, padding=10))
        box.add(self.memory_label)
        box.add(self.memory_bar)
        box.add(self._field_row("Log Time Interval (seconds, 0 = off)", self.time_input))
        box.add(self._field_row("Log Distance Interval (meters, 0 = off)", self.distance_input))
        box.add(self._field_row("Log Speed Interval (km/h, 0 = off)", self.speed_input))
        box.add(self._field_row("When memory is full", self.overflow_select, width=150))

        load_apply_row = toga.Box(style=Pack(direction=ROW, padding_top=15))
        load_apply_row.add(self.load_button)
        load_apply_row.add(self.apply_button)
        box.add(load_apply_row)

        box.add(toga.Label("Danger zone", style=Pack(padding_top=20, color="#cc3333")))
        box.add(self.erase_button)

        box.add(self.log_view)

        self.content = box

    def _on_close_hide(self, window, **kwargs):
        """Hide instead of letting Toga actually close the window.

        Closing a toga.Window removes it from app.windows for good, and
        showing/closing that same (now-deregistered) instance a second
        time raises "is not part of this app". Since this window is
        reused across every "Settings..." click, closing it via the
        native close button just hides it instead; returning False tells
        Toga not to proceed with its default close-and-deregister flow.
        """
        window.hide()
        return False

    def _append_log(self, text: str):
        self.log_view.value += text + "\n"

    def _set_buttons_enabled(self, enabled: bool):
        for b in self.action_buttons:
            b.enabled = enabled

    async def _run_blocking(self, fn, *args):
        """Shared runner: disable buttons, clear the log, run `fn(*args, log)`
        in a background thread (log messages marshaled back to the UI
        thread safely), re-enable buttons, and return fn's result -- or
        None if it raised, after showing the error in the log pane."""
        self._set_buttons_enabled(False)
        self.log_view.value = ""
        loop = asyncio.get_event_loop()

        def log(text):
            loop.call_soon_threadsafe(self._append_log, text)

        try:
            return await loop.run_in_executor(None, fn, *args, log)
        except core.GPSLoggerError as exc:
            self._append_log(f"Error: {exc}")
            return None
        except Exception:
            self._append_log("Unexpected error:\n" + traceback.format_exc())
            return None
        finally:
            self._set_buttons_enabled(True)

    async def on_load(self, widget, **kwargs):
        settings = await self._run_blocking(load_settings)
        if settings is None:
            return
        self.time_input.value = round(settings["time_seconds"])
        self.distance_input.value = round(settings["distance_meters"])
        self.speed_input.value = round(settings["speed_kph"])
        if settings["overflow_mode"] in self.OVERFLOW_CHOICES:
            self.overflow_select.value = settings["overflow_mode"]
        self._set_memory_display(settings["used_bytes"], settings["used_pct"])

    def _set_memory_display(self, used_bytes: int, used_pct: float):
        self.memory_bar.value = used_pct
        self.memory_label.text = (f"Memory used: {used_bytes:,} bytes "
                                   f"({used_pct:.0f}% of estimated capacity)")

    async def on_apply(self, widget, **kwargs):
        time_val = int(self.time_input.value or 0)
        distance_val = int(self.distance_input.value or 0)
        speed_val = int(self.speed_input.value or 0)
        overflow_val = self.overflow_select.value
        await self._run_blocking(apply_settings, time_val, distance_val, speed_val, overflow_val)

    async def on_erase(self, widget, **kwargs):
        confirmed = await self.confirm_dialog(
            "Erase All Data",
            "This will permanently erase all recorded tracks on the logger. "
            "This cannot be undone. Continue?",
        )
        if not confirmed:
            return
        await self._run_blocking(erase_all)
        await self.on_load(widget)  # refresh the memory bar (and settings) post-erase


class GPSLoggerApp(toga.App):
    def startup(self):
        self.split_switch = toga.Switch("Split tracks into separate files", value=False)

        self.preview_button = toga.Button("Preview", on_press=self.on_preview,
                                           style=Pack(padding=5))
        preview_row = toga.Box(style=Pack(direction=ROW, padding=(5, 5, 0, 5)))
        preview_row.add(self.preview_button)

        self.buttons = [self.preview_button]
        button_box = toga.Box(style=Pack(direction=ROW, padding=5))
        for label, fmt in [("Download GPX", "gpx"), ("Download KML", "kml"),
                            ("Download KMZ", "kmz"), ("Download CSV", "csv")]:
            btn = toga.Button(label, on_press=self._make_handler(fmt), style=Pack(padding=5, flex=1))
            self.buttons.append(btn)
            button_box.add(btn)

        # Unicode glyphs instead of image assets -- no extra icon files to
        # bundle/package, and they render fine as plain button text on
        # every backend.
        self.settings_button = toga.Button("\u2699", on_press=self.on_open_settings,
                                            style=Pack(padding=5, width=40))
        self.about_button = toga.Button("?", on_press=self.on_about,
                                         style=Pack(padding=5, width=40))

        self.progress_bar = toga.ProgressBar(max=100, style=Pack(padding=(0, 5, 10, 5)))

        self.map_view = toga.WebView(style=Pack(flex=1, padding=5))
        self.map_view.set_content(MAP_ROOT_URL, EMPTY_MAP_HTML)

        # Kept small on purpose -- the map is the main event now; this is
        # just enough room to see recent status lines without scrolling.
        self.log_view = toga.MultilineTextInput(readonly=True, style=Pack(height=100, padding=5))

        top_row = toga.Box(style=Pack(direction=ROW, padding=5))
        top_row.add(self.split_switch)
        top_row.add(toga.Box(style=Pack(flex=1)))  # spacer pushes these to the right
        top_row.add(self.about_button)
        top_row.add(self.settings_button)

        main_box = toga.Box(style=Pack(direction=COLUMN, padding=10))
        main_box.add(toga.Label("GPS Logger Downloader", style=Pack(font_size=16, padding_bottom=10)))
        main_box.add(top_row)
        main_box.add(preview_row)
        main_box.add(button_box)
        main_box.add(self.progress_bar)
        main_box.add(self.map_view)
        main_box.add(self.log_view)

        self.main_window = toga.MainWindow(title=self.formal_name)
        self.main_window.content = main_box
        self.main_window.size = (720, 760)
        self.main_window.show()

        # Created up front, not lazily on first click -- settings are
        # loaded once here at app startup instead of every time the
        # window opens, see _load_settings_on_startup below. Not added
        # to self.windows manually: modern Toga auto-registers a window
        # with the currently-running app at construction time, and
        # doing it again by hand here was corrupting that tracking,
        # causing "is not part of this app" crashes when later closing
        # this window via its native close button.
        self.settings_window = SettingsWindow()
        self.add_background_task(self._load_settings_on_startup)

    async def _load_settings_on_startup(self, app, **kwargs):
        await self.settings_window.on_load(None)

    def on_open_settings(self, widget, **kwargs):
        self.settings_window.show()

    async def on_about(self, widget, **kwargs):
        message = (
            f"Version {APP_VERSION}\n\n"
            "This app downloads, maps, and manages tracks from a Blumax "
            "GPS-4043 GPS tracker unit."
        )
        dialog = toga.InfoDialog(self.formal_name, message)
        await self.main_window.dialog(dialog)

    def _make_handler(self, fmt: str):
        async def handler(widget, **kwargs):
            await self.run_download(fmt)
        return handler

    def _append_log(self, text: str):
        self.log_view.value += text + "\n"

    def _set_progress(self, pct: float):
        self.progress_bar.value = pct

    async def _run_blocking(self, *args, **extra_kwargs):
        """Shared runner for perform_download, in either download or
        preview mode: disables all buttons, clears the log, runs it in
        a background thread with log/progress/on_map wired back to the
        UI thread safely, re-enables buttons, and returns the result
        (or None if it raised, after showing the error in the log)."""
        for b in self.buttons:
            b.enabled = False
        self.log_view.value = ""
        self.progress_bar.value = 0

        loop = asyncio.get_event_loop()

        def log(text):
            loop.call_soon_threadsafe(self._append_log, text)

        def progress(done, total):
            pct = 100 * done / total if total else 0
            loop.call_soon_threadsafe(self._set_progress, pct)

        def on_map(html):
            loop.call_soon_threadsafe(self.map_view.set_content, MAP_ROOT_URL, html)

        try:
            task = functools.partial(perform_download, *args, log=log, progress=progress,
                                      on_map=on_map, **extra_kwargs)
            return await loop.run_in_executor(None, task)
        except core.GPSLoggerError as exc:
            self._append_log(f"Error: {exc}")
            return None
        except Exception:
            self._append_log("Unexpected error:\n" + traceback.format_exc())
            return None
        finally:
            for b in self.buttons:
                b.enabled = True
            self.progress_bar.value = 0

    async def on_preview(self, widget, **kwargs):
        # No folder dialog, nothing written to disk -- just connect,
        # download, parse, and show the result on the map.
        await self._run_blocking(None, self.split_switch.value, write_files=False)

    async def run_download(self, fmt: str):
        folder_dialog = toga.SelectFolderDialog(title="Choose folder to save tracks",
                                                  initial_directory=OUTPUT_DIR)
        output_dir = await self.main_window.dialog(folder_dialog)
        if output_dir is None:
            return  # user cancelled -- don't touch buttons/log/device at all

        written = await self._run_blocking(fmt, self.split_switch.value, output_dir=output_dir)
        if written:
            self._append_log(f"Done -- {len(written)} file(s) written to {output_dir}")


def main():
    return GPSLoggerApp("GPS Logger Downloader", "com.example.gpsloggerdownloader")


if __name__ == "__main__":
    main().main_loop()
