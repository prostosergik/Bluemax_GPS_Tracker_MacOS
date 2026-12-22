"""
gps_logger_app_core.py
=======================
Pure device/download logic for the GUI app -- deliberately has NO
dependency on Toga (or any UI framework). This is what actually talks
to the logger; gps_logger_app.py just wires buttons to it.

Kept separate on purpose: it means this logic can be unit-tested
without a UI framework installed, and the GUI layer stays a thin,
easily-replaceable shell if we ever swap frameworks.
"""

import json
from pathlib import Path

from . import gps_logger_download as core

OUTPUT_DIR = Path.home() / "gps_tracks"

WRITERS = {
    "gpx": core.write_gpx,
    "kml": core.write_kml,
    "kmz": core.write_kmz,
    "csv": core.write_csv,
}


# --------------------------------------------------------------------------
# Map page (rendered by the GUI inside a WebView -- Toga's native MapView
# can only show pins, not lines, so tracks are drawn with Leaflet instead)
# --------------------------------------------------------------------------

# Base URL handed to the WebView along with the HTML string. Tile servers
# see it as the page origin (Referer).
MAP_ROOT_URL = "https://localhost/"
MAP_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

# Long tracks are thinned for display only (files always get every point):
# tens of thousands of vertices per polyline make the map sluggish and the
# extra detail is invisible at map scale.
MAP_MAX_POINTS_PER_TRACK = 3000

_MAP_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
      integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
        integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>
  html, body { height: 100%; margin: 0; font-family: -apple-system, Helvetica, Arial, sans-serif; }
  #map { height: 100%; }
  #hint { display: none; position: absolute; z-index: 1000; top: 50%; left: 50%;
          transform: translate(-50%, -50%); padding: 10px 16px; border-radius: 6px;
          background: rgba(255, 255, 255, 0.9); color: #333; font-size: 14px;
          box-shadow: 0 1px 5px rgba(0, 0, 0, 0.4); text-align: center; }
  .legend { background: rgba(255, 255, 255, 0.9); padding: 6px 10px; border-radius: 5px;
            box-shadow: 0 1px 5px rgba(0, 0, 0, 0.4); font-size: 12px; line-height: 1.5;
            max-height: 160px; overflow-y: auto; }
  .swatch { display: inline-block; width: 22px; height: 4px; margin-right: 6px;
            vertical-align: middle; }
</style>
</head>
<body>
<div id="map"></div>
<div id="hint"></div>
<script>
var data = __DATA__;
var hint = document.getElementById('hint');
function showHint(text) { hint.textContent = text; hint.style.display = 'block'; }

if (typeof L === 'undefined') {
  showHint('Map library could not be loaded (an internet connection is needed).');
} else {
  var map = L.map('map');
  L.tileLayer(data.tileUrl, {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
  }).addTo(map);

  var bounds = [];
  data.tracks.forEach(function (t) {
    L.polyline(t.points, {color: t.color, weight: 4, opacity: 0.9})
      .bindTooltip(t.label, {sticky: true}).addTo(map);
    t.points.forEach(function (p) { bounds.push(p); });
  });
  data.waypoints.forEach(function (w) {
    L.circleMarker([w.lat, w.lon], {radius: 7, color: '#000000', weight: 2,
                                    fillColor: '#ffaa00', fillOpacity: 1})
      .bindPopup(w.label).addTo(map);
    bounds.push([w.lat, w.lon]);
  });

  if (data.tracks.length) {
    var legend = L.control({position: 'bottomleft'});
    legend.onAdd = function () {
      var div = L.DomUtil.create('div', 'legend');
      data.tracks.forEach(function (t) {
        var row = document.createElement('div');
        var sw = document.createElement('span');
        sw.className = 'swatch';
        sw.style.background = t.color;
        row.appendChild(sw);
        row.appendChild(document.createTextNode(t.label));
        div.appendChild(row);
      });
      return div;
    };
    legend.addTo(map);
  }

  if (bounds.length) {
    map.fitBounds(bounds, {padding: [30, 30]});
  } else {
    map.setView([20, 0], 2);
    showHint('No tracks loaded yet - click a Download button.');
  }
}
</script>
</body>
</html>
"""


def _thin(points, max_points):
    """Evenly thin a point list to at most ~max_points, always keeping the
    first and last point."""
    n = len(points)
    if n <= max_points:
        return list(points)
    step = -(-n // max_points)  # ceiling division
    thinned = points[::step]
    if thinned[-1] is not points[-1]:
        thinned.append(points[-1])
    return thinned


def build_map_html(tracks, waypoints=()) -> str:
    """Build a self-contained Leaflet page showing every track as a colored
    line (same colors as the GPX/KML output) plus waypoint markers.
    Pure function -- no UI framework involved, so it's unit-testable."""
    track_data = []
    for idx, track in enumerate(tracks, start=1):
        pts = [p for p in track if p.get("lat") is not None and p.get("lon") is not None]
        if not pts:
            continue
        times = [p["time"] for p in pts if p.get("time") is not None]
        if times:
            label = (f"Track {idx}: {min(times):%Y-%m-%d %H:%M:%S} to "
                     f"{max(times):%Y-%m-%d %H:%M:%S} UTC ({len(pts)} points)")
        else:
            label = f"Track {idx} ({len(pts)} points)"
        track_data.append({
            "label": label,
            "color": "#" + core.track_color_rgb(idx),
            "points": [[round(p["lat"], 6), round(p["lon"], 6)]
                       for p in _thin(pts, MAP_MAX_POINTS_PER_TRACK)],
        })

    waypoint_data = []
    for n, w in enumerate(waypoints, start=1):
        if w.get("lat") is None or w.get("lon") is None:
            continue
        label = f"Waypoint {n}"
        if w.get("time") is not None:
            label += f": {w['time']:%Y-%m-%d %H:%M:%S} UTC"
        waypoint_data.append({"label": label, "lat": round(w["lat"], 6), "lon": round(w["lon"], 6)})

    payload = json.dumps({"tileUrl": MAP_TILE_URL, "tracks": track_data, "waypoints": waypoint_data})
    # "</" inside a <script> block could end it early; keep the JSON inert.
    payload = payload.replace("</", "<\\/")
    return _MAP_TEMPLATE.replace("__DATA__", payload)


EMPTY_MAP_HTML = build_map_html([], [])


def connect_logger(verbose: bool = False) -> "core.MTKLogger":
    """Open a USB connection and run the handshake. Caller must call
    .close() on the returned logger when done (a `with` block via
    contextlib.closing works fine, since MTKLogger already has close())."""
    transport = core.USBTransport(vendor_id=core.DEFAULT_USB_VENDOR_ID,
                                   product_id=core.DEFAULT_USB_PRODUCT_ID, verbose=verbose)
    logger = core.MTKLogger(transport, verbose=verbose)
    logger.init_device()
    return logger


def perform_download(fmt, split_tracks: bool, log, progress, output_dir: Path = OUTPUT_DIR,
                     on_map=None, write_files: bool = True):
    """Connect, download, and parse -- then write output file(s) in `fmt`
    unless write_files is False (preview mode: connect/download/parse/
    render the map, write nothing; `fmt` is unused and may be None).

    `log(str)` and `progress(done, total)` are plain callables; the
    caller is responsible for marshaling them back to a UI thread
    safely if needed -- this function itself is UI-agnostic and safe
    to run in a background thread. If given, `on_map(html)` is called
    with a ready-to-display map page once the tracks are parsed. Returns
    the list of Path objects written (always [] when write_files=False).
    """
    writer = WRITERS[fmt] if write_files else None
    if write_files:
        output_dir.mkdir(parents=True, exist_ok=True)

    log(f"Connecting to USB device {core.DEFAULT_USB_VENDOR_ID:04x}:{core.DEFAULT_USB_PRODUCT_ID:04x} ...")
    logger = connect_logger()
    try:
        model = logger.get_model()
        if model:
            log(f"Device: {model}")

        log_format = logger.get_log_format()
        used_bytes = logger.get_flash_used_bytes()
        log(f"Flash data used: {used_bytes} bytes")
        log(core.format_memory_bar(used_bytes))

        if used_bytes == 0:
            log("Logger reports no recorded data.")
            return []

        raw = logger.download_flash(used_bytes, progress_cb=progress)
        tracks, waypoints = core.parse_binary_log(raw, log_format=log_format, gap_minutes=60)
        tracks = [t for t in tracks if t]
        log(f"Parsed {len(tracks)} track(s), {sum(len(t) for t in tracks)} points, "
            f"{len(waypoints)} waypoint(s).")
        if on_map is not None:
            on_map(build_map_html(tracks, waypoints))

        if not write_files:
            return []

        written = []
        if split_tracks:
            for idx, track in enumerate(tracks, start=1):
                span = core.track_time_span(track) or "unknown_time"
                path = output_dir / f"gps_track_{idx}_{span}.{fmt}"
                writer([track], path, start_index=idx)
                written.append(path)
            if waypoints:
                path = output_dir / f"gps_waypoints.{fmt}"
                writer([], path, waypoints=waypoints)
                written.append(path)
        else:
            span = core.track_time_span([p for t in tracks for p in t]) or "unknown_time"
            path = output_dir / f"gps_tracks_{span}.{fmt}"
            writer(tracks, path, waypoints=waypoints)
            written.append(path)

        for p in written:
            log(f"Wrote: {p}")
        return written
    finally:
        logger.close()


def load_settings(log) -> dict:
    """Connect, read back LOG_TIME/LOG_DISTANCE/LOG_SPEED/overflow-mode
    plus current flash usage, disconnect. Returns the dict from
    MTKLogger.get_log_settings() with 'used_bytes' and 'used_pct' added."""
    log("Connecting to load current settings ...")
    logger = connect_logger()
    try:
        settings = logger.get_log_settings()
        log(f"Loaded: time={settings['time_seconds']:g}s "
            f"distance={settings['distance_meters']:g}m "
            f"speed={settings['speed_kph']:g}kph "
            f"on_full={settings['overflow_mode']}")

        used_bytes = logger.get_flash_used_bytes()
        used_pct = min(100.0, 100.0 * used_bytes / core.FLASH_TOTAL_BYTES_ESTIMATE)
        log(f"Flash data used: {used_bytes} bytes ({used_pct:.0f}% of estimated capacity)")
        settings["used_bytes"] = used_bytes
        settings["used_pct"] = used_pct
        return settings
    finally:
        logger.close()


def apply_settings(time_seconds, distance_meters, speed_kph, overflow_mode, log) -> dict:
    """Connect, write the given settings, read them back to confirm,
    disconnect. Any of the first three may be None to leave that
    interval unchanged; same for overflow_mode."""
    log("Connecting to apply settings ...")
    logger = connect_logger()
    try:
        logger.write_log_settings(time_seconds=time_seconds, distance_meters=distance_meters,
                                   speed_kph=speed_kph, overflow_mode=overflow_mode)
        log("Settings write acknowledged by device.")
        settings = logger.get_log_settings()
        log(f"Now reads: time={settings['time_seconds']:g}s "
            f"distance={settings['distance_meters']:g}m "
            f"speed={settings['speed_kph']:g}kph "
            f"on_full={settings['overflow_mode']}")
        return settings
    finally:
        logger.close()


def erase_all(log):
    """Connect and run the full read-settings / reset / restore-settings
    erase sequence (see core.do_erase), disconnect."""
    log("Connecting to erase device memory ...")
    logger = connect_logger()
    try:
        core.do_erase(logger, log=log)
    finally:
        logger.close()
