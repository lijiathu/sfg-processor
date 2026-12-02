"""SFG Processor — Flask backend with a refined web frontend.

Serves a single self-contained HTML page and exposes JSON endpoints:
  POST /api/browse   → native folder picker (tkinter on the backend), returns path
  POST /api/scan     → scan a folder, return detected samples + preview
                       (single-experiment or multi-folder mode)
  POST /api/process  → start background processing (cancel via /api/cancel)
  POST /api/cancel   → request cancellation of the running job
  GET  /api/status   → polling endpoint for progress / result
  POST /api/refit    → re-fit cached normalised data with new peak centres
  GET  /file?...     → serve a generated file (image / excel) for preview & download
  GET  /img?...      → serve a figure from the output folder(s) by filename
  POST /api/open     → open a folder in the system file explorer
  GET  /api/update/check      → compare APP_VERSION with the latest GitHub release
  POST /api/update/download   → fetch the new program (progress: /api/update/status)
  POST /api/update/apply     → swap the verified download in and restart
"""

import glob
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import warnings
import webbrowser

from flask import Flask, jsonify, request, send_file, abort

from sfg_processor import (scan_folder, get_sample_names, process_experiment,
                           scan_experiment_folders, parse_filename, JobCancelled,
                           DATA_EXTENSIONS)


# --------------------------------------------------------------------------- #
#  locate the frontend file (bundled or source layout)
# --------------------------------------------------------------------------- #
def _frontend_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "frontend"),
        os.path.join(sys._MEIPASS, "frontend") if hasattr(sys, "_MEIPASS") else "",
    ]
    for c in candidates:
        if c and os.path.isdir(c):
            return c
    raise FileNotFoundError("frontend/ directory not found")


def _frontend_path():
    return os.path.join(_frontend_dir(), "index.html")


# --------------------------------------------------------------------------- #
#  version (shown in the window title and the footer; also used by the update check)
# --------------------------------------------------------------------------- #
APP_VERSION = "1.6.0"


# --------------------------------------------------------------------------- #
#  tiny in-memory job state (single-user local tool)
# --------------------------------------------------------------------------- #
STATE = {
    "version": APP_VERSION,
    "current": 0, "total": 5, "message": "Ready",
    "done": True, "busy": False, "error": None, "result": None,
    "cancel_requested": False, "cancelled": False,
    "mode": "single", "folder": "", "ref": "",
    "folders": {}, "refs": {}, "norm_cache": {},
}


def _progress(current, total, message):
    STATE.update(current=current, total=total, message=message)


app = Flask(__name__)


@app.route("/")
def index():
    return send_file(_frontend_path())


@app.route("/<path:fname>")
def frontend_asset(fname):
    """Serve a co-located frontend asset (e.g. sfg_schematic.png)."""
    fp = os.path.join(_frontend_dir(), fname)
    if os.path.isfile(fp):
        return send_file(fp)
    abort(404)


def _within(folder, path):
    """True if path is a file inside folder (realpath-safe)."""
    try:
        rp = os.path.realpath(path)
        rf = os.path.realpath(folder)
        return rp.startswith(rf + os.sep) and os.path.isfile(rp)
    except Exception:
        return False


@app.route("/api/browse", methods=["POST"])
def api_browse():
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askdirectory(parent=root, title="Select experiment data folder")
        root.destroy()
    except Exception as e:  # pragma: no cover
        return jsonify({"path": "", "error": str(e)}), 500
    return jsonify({"path": path})


def _sample_preview(meta, default):
    """Per-sample preview rows (name, file count, wavenumbers, is-reference)."""
    preview = []
    for name in get_sample_names(meta):
        ms = [m for m in meta if m["sample"] == name and not m["is_background"]]
        waves = sorted({m["wave"] for m in ms})
        preview.append({
            "name": name,
            "count": len(ms),
            "waves": ", ".join(str(w) for w in waves),
            "ref": name == default,
        })
    return preview


@app.route("/api/scan", methods=["POST"])
def api_scan():
    folder = (request.get_json(silent=True) or {}).get("folder", "")
    if not folder or not os.path.isdir(folder):
        return jsonify({"error": "Folder not found; check the path."}), 400

    # mode detection: parseable data files (.sif/.asc/.txt) directly in the
    # picked folder → one experiment; data only in immediate subfolders → one
    # experiment per subfolder.  A stray notes/readme .txt must NOT flip the
    # mode (it parses to no sample and would silently merge independent
    # experiments).
    def _is_data_txt(fname):
        if not fname.lower().endswith(DATA_EXTENSIONS):
            return False
        try:
            parse_filename(os.path.splitext(os.path.basename(fname))[0])
            return True
        except ValueError:
            return False

    has_direct_txt = any(
        _is_data_txt(f)
        for f in os.listdir(folder)
        if os.path.isfile(os.path.join(folder, f))
    )
    if not has_direct_txt:
        entries = scan_experiment_folders(folder)
        # multi mode needs at least one subfolder holding reference + test
        # sample; otherwise fall back to a single recursive experiment (e.g.
        # layouts with one sample per subfolder sharing one parent folder)
        if any(len(e["samples"]) >= 2 for e in entries):
            folders = []
            for e in entries:
                names = e["samples"]
                default = "quartz" if "quartz" in names else (names[0] if names else "")
                folders.append({
                    "name": e["name"], "path": e["path"], "samples": names,
                    "default": default, "ok": len(names) >= 2,
                })
            return jsonify({"mode": "multi", "folder": folder, "folders": folders})

    try:
        meta = scan_folder(folder)
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    names = get_sample_names(meta)
    default = "quartz" if "quartz" in names else (names[0] if names else "")
    return jsonify({"mode": "single", "samples": names, "default": default,
                    "folder": folder, "preview": _sample_preview(meta, default)})


@app.route("/api/process", methods=["POST"])
def api_process():
    if STATE["busy"]:
        return jsonify({"error": "A job is already running; please wait"}), 409
    d = request.get_json(silent=True) or {}
    folder = d.get("folder", "")
    vis = float(d.get("vis", 1030))
    ranges = [(int(a), int(b)) for a, b in (d.get("ranges") or []) if a < b]
    cosmic = bool(d.get("cosmic", False))
    do_fit = bool(d.get("fit", False))
    try:
        peaks_hint = [float(p) for p in d.get("peaks", []) if p] or None
    except (TypeError, ValueError):
        peaks_hint = None

    multi = d.get("mode") == "multi"
    skipped_pre = []
    if multi:
        # one job per immediate subfolder; re-scan so skipped/renamed
        # folders are caught even if the UI preview is stale
        try:
            entries = {e["name"]: e for e in scan_experiment_folders(folder)}
        except Exception:
            entries = {}
        jobs = []
        for f in d.get("folders") or []:
            e = entries.get(f.get("name"))
            if not e or len(e["samples"]) < 2:
                skipped_pre.append(f.get("name", "?"))
                continue
            ref = f.get("ref")
            if ref not in e["samples"]:
                ref = ("quartz" if "quartz" in e["samples"] else e["samples"][0])
            jobs.append((e["name"], e["path"], ref))
        if not jobs:
            return jsonify({"error": "No subfolder holds a reference + test sample"}), 400
    else:
        if not folder:
            return jsonify({"error": "No data folder given"}), 400
        jobs = [("", folder, d.get("ref", ""))]

    def _cancelled():
        return bool(STATE.get("cancel_requested"))

    def run():
        n = len(jobs)
        STATE.update(busy=True, done=False, error=None, result=None,
                     cancelled=False, cancel_requested=False,
                     current=0, total=5 * n, message="Starting…")
        import pandas as pd
        images, skipped, notes, folders_map, refs_map, excels, norm_cache = \
            [], [], [], {}, {}, [], {}
        try:
            for i, (name, fpath, ref) in enumerate(jobs):
                if _cancelled():
                    raise JobCancelled("Cancelled by user")
                base = i * 5

                def prog(cur, tot, msg, base=base, i=i, name=name, n=n):
                    msg = f"[{i + 1}/{n}] {name} · {msg}" if name else msg
                    STATE.update(current=base + cur, total=5 * n, message=msg)

                try:
                    # surface pipeline warnings (e.g. dropped wavenumbers) in the UI
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        out = process_experiment(
                            fpath, ref, lambda_vis=vis, x_ranges=ranges,
                            cosmic=cosmic, peaks_hint=peaks_hint, do_fit=do_fit,
                            progress_callback=prog, cancel_check=_cancelled)
                    notes.extend((f"{name}: " if name else "") + str(w.message)
                                 for w in caught)
                except JobCancelled:
                    raise
                except Exception as e:
                    if not multi:  # single mode: surface the failure, don't
                        raise    # dress it up as "Done · 1 skipped"
                    # multi mode: one bad folder must not stop the rest
                    skipped.append(f"{name or os.path.basename(fpath)}: {e}")
                    continue

                # gallery: per-range fit figures, or scatter when fitting is off
                out_dir = os.path.join(fpath, "processed")
                pattern = ("*_[0-9]*_[0-9]*_fit.png" if do_fit
                           else "*_[0-9]*_[0-9]*_scatter.png")
                for p in sorted(glob.glob(os.path.join(out_dir, pattern))):
                    images.append({"folder": name, "file": os.path.basename(p)})
                folders_map[name] = fpath
                refs_map[name] = ref
                excels.append({"folder": name, "path": out})

                # cache normalised spectra so peak positions can be refined fast
                cache = {}
                try:
                    # context manager: an unclosed handle keeps the file (and
                    # its processed/ folder) locked on Windows until GC
                    with pd.ExcelFile(out) as xl:
                        for s in xl.sheet_names:
                            if s.endswith("_normalized"):
                                df = xl.parse(s)
                                cache[s[:-len("_normalized")]] = {
                                    "x": df["IR_wavenumber_cm-1"].tolist(),
                                    "y": [None if v != v else float(v)
                                          for v in df["normalized_sum"].tolist()],
                                }
                except Exception:
                    pass
                norm_cache[name] = cache
                # register incrementally so a cancelled run still exposes the
                # folders that already finished (gallery, /img, re-fit)
                STATE.update(folders=folders_map, refs=refs_map,
                             norm_cache=norm_cache)

            result = {
                "mode": "multi" if multi else "single",
                "folder": folder, "images": images, "excels": excels,
                "skipped": skipped_pre + skipped, "notes": notes,
                "excel": (excels[0]["path"] if len(excels) == 1 else None),
            }
            STATE.update(folders=folders_map, refs=refs_map, norm_cache=norm_cache,
                         folder=folder, ref=(jobs[0][2] if jobs else ""),
                         mode=("multi" if multi else "single"))
            msg = "Done" + (f" · {len(result['skipped'])} skipped"
                            if result["skipped"] else "")
            STATE.update(done=True, busy=False, result=result, message=msg)
        except JobCancelled:
            # keep whatever already finished: its outputs are on disk and stay
            # visible/usable (gallery, /img, re-fit) instead of vanishing
            result = {
                "mode": "multi" if multi else "single",
                "folder": folder, "images": images, "excels": excels,
                "skipped": skipped_pre + skipped, "notes": notes,
                "excel": (excels[0]["path"] if len(excels) == 1 else None),
            }
            STATE.update(folders=folders_map, refs=refs_map, norm_cache=norm_cache,
                         folder=folder, ref=(jobs[0][2] if jobs else ""),
                         mode=("multi" if multi else "single"), result=result,
                         done=True, busy=False, cancelled=True,
                         message=f"Cancelled · {len(excels)}/{len(jobs)} done")
        except Exception as e:  # pragma: no cover
            STATE.update(done=True, busy=False, error=str(e), message="Failed")

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"started": True})


@app.route("/api/cancel", methods=["POST"])
def api_cancel():
    """Cooperatively cancel the running job (checked between stages/samples)."""
    if not STATE.get("busy"):
        return jsonify({"ok": False, "error": "No job is running"}), 409
    STATE.update(cancel_requested=True, message="Cancelling…")
    return jsonify({"ok": True})


@app.route("/api/refit", methods=["POST"])
def api_refit():
    """Re-generate only the per-range figures (line/scatter/fit) with new peaks.

    No re-scan; all other outputs (denoised, sum curves, full-range, Excel) stay
    untouched. In multi-folder mode every subfolder's range figures are
    refreshed (norm_cache is keyed by subfolder name).
    """
    cache_all = STATE.get("norm_cache") or {}
    if not any(cache_all.values()):
        return jsonify({"error": "Run Process first"}), 400
    d = request.get_json(silent=True) or {}
    try:
        peaks_hint = [float(p) for p in d.get("peaks", []) if p] or None
    except (TypeError, ValueError):
        peaks_hint = None
    ranges = [(int(a), int(b)) for a, b in (d.get("ranges") or []) if a < b]
    folders_map = STATE.get("folders", {})
    refs_map = STATE.get("refs", {})
    images = []
    from sfg_processor import _set_nature_style, _plot_nature
    import pandas as pd
    try:
        _set_nature_style()
        for fname, cache in cache_all.items():
            fpath = folders_map.get(fname) or STATE.get("folder", "")
            ref = refs_map.get(fname) or d.get("ref") or STATE.get("ref", "ref")
            out_dir = os.path.join(fpath, "processed")
            for sample, xy in cache.items():
                norm_df = pd.DataFrame({"IR_wavenumber_cm-1": xy["x"],
                                        "normalized_sum": xy["y"]})
                for x_min, x_max in ranges:
                    for mode in ("line", "scatter", "fit"):
                        _plot_nature(norm_df, sample, ref,
                                     os.path.join(out_dir,
                                                  f"{sample}_{x_min}_{x_max}_{mode}.png"),
                                     mode=mode, xlim=(x_min, x_max),
                                     peaks_hint=peaks_hint)
            pattern = "*_[0-9]*_[0-9]*_fit.png"
            for p in sorted(glob.glob(os.path.join(out_dir, pattern))):
                images.append({"folder": fname, "file": os.path.basename(p)})
        return jsonify({"images": images, "folder": STATE.get("folder", "")})
    except Exception as e:  # pragma: no cover
        return jsonify({"error": str(e)}), 500


@app.route("/api/status")
def api_status():
    # norm_cache is bulky and only used server-side — keep it out of the poll
    return jsonify({k: v for k, v in STATE.items() if k != "norm_cache"})


@app.route("/api/openurl", methods=["POST"])
def api_openurl():
    """Open an external URL in the system browser (footer GitHub links)."""
    d = request.get_json(silent=True) or {}
    url = d.get("url", "")
    # whitelist the project's own GitHub pages
    if not url.startswith("https://github.com/lijiathu/sfg-processor"):
        return jsonify({"error": "URL not allowed"}), 400
    try:
        webbrowser.open(url)
    except Exception as e:  # pragma: no cover
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
#  in-app update: latest release on GitHub
#
#  check  → compare APP_VERSION with the newest published release
#  download → stream the program's asset, verify it against a published SHA-256
#  apply  → swap it in for the running program and restart
#  Nothing touches the running program until a verified download is complete,
#  and any failure leaves the current version exactly as it was.
# --------------------------------------------------------------------------- #
GITHUB_REPO = "lijiathu/sfg-processor"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"
ASSET_NAME = "SFG_Processor.exe"      # the asset the updater installs
CHECKSUM_SUFFIX = ".sha256"           # optional sidecar asset carrying the hash

UPDATE = {  # state of the last check; served by /api/update/status
    "status": "idle",   # idle | checking | available | downloading | ready | failed | cancelled
    "current": APP_VERSION, "latest": "", "notes": "", "url": "", "published": "",
    "size": 0, "received": 0, "error": None,
    "retrying": 0,       # > 0 while waiting before retry number n (the link dropped)
    "detail": "",        # technical cause of the last failure (for problem reports)
    "verified": False,   # the download matched a published SHA-256
    "demo": False,       # simulated release (web-version preview)
    "manual": False,     # program folder not writable -> saved to Downloads instead
    "folder": "",        # where a "manual" download was saved
    "pending_name": "",  # file name of the downloaded program ("" = nothing on disk)
}
_UPD_RELEASE = {}        # release being installed (asset URL, path) — not exposed
_UPD_CANCEL = threading.Event()
_UPD_RESP = {"sock": None}   # socket of the running download, so Cancel can unblock it
_MAIN_WINDOW = [None]   # set by main(); used to close the window after an update

_DEMO_NOTES = (
    "# SFG Processor (preview)\n\n"
    "This text stands in for real release notes, so the dialog can be reviewed "
    "before anything is published.\n\n"
    "## Added\n- Item shown as a bullet point\n- Another item\n\n"
    "## Fixed\n- Something small")


class UpdateError(Exception):
    """code: network | rate | http | parse | noasset | stale | verify | download
    | install | cancelled — the frontend maps these to messages."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _parse_version(tag):
    """'v1.6.1' / '1.6.1' -> (1, 6, 1); None for anything that is not x.y[.z]."""
    m = re.match(r"^\s*[vV]?(\d+)\.(\d+)(?:\.(\d+))?\s*$", tag or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else None


def _frozen():
    """True when running from the packaged single-file executable."""
    return hasattr(sys, "_MEIPASS")


def _self_exe():
    """Path of the running program (None when running from source)."""
    return os.path.abspath(sys.executable) if _frozen() else None


def _remove(path):
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _github_get(url, timeout=10):
    """GET a GitHub resource (system proxy settings are honoured)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": f"SFG-Processor/{APP_VERSION}",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _latest_release():
    """Newest published release (pre-releases and drafts are not considered)."""
    try:
        rel = json.loads(_github_get(GITHUB_API))
    except urllib.error.HTTPError as e:
        raise UpdateError("rate" if e.code in (403, 429) else "http") from None
    except Exception:
        raise UpdateError("network") from None
    ver = _parse_version(rel.get("tag_name"))
    if not ver:
        raise UpdateError("parse")
    assets = rel.get("assets") or []
    exes = [a for a in assets if (a.get("name") or "").lower().endswith(".exe")]
    # canonical name first; older releases used a versioned file name
    asset = next((a for a in exes if a.get("name") == ASSET_NAME), exes[0] if exes else {})
    side = next((a for a in assets if a.get("name") == asset.get("name", "") + CHECKSUM_SUFFIX), None)
    return {
        "latest": ".".join(map(str, ver)),
        "notes": rel.get("body") or "",
        "url": rel.get("html_url") or RELEASES_URL,
        "published": (rel.get("published_at") or "")[:10],
        "size": int(asset.get("size") or 0),
        "asset_url": asset.get("browser_download_url"),
        "digest": asset.get("digest"),
        "sha_url": side.get("browser_download_url") if side else None,
        "demo": False,
    }


def _demo_release():
    """Stand-in for a newer release — web-version preview only."""
    parts = (list(_parse_version(APP_VERSION)) + [0, 0])[:3]
    parts[-1] += 1
    return {"latest": ".".join(map(str, parts)), "notes": _DEMO_NOTES, "url": RELEASES_URL,
            "published": "", "size": 124556015, "asset_url": "", "digest": None,
            "sha_url": None, "demo": True}


def _expected_sha256(rel):
    """Published SHA-256 of the asset: a .sha256 sidecar asset, else the API digest."""
    try:
        if rel.get("sha_url"):
            text = _github_get(rel["sha_url"], timeout=15).decode("utf-8", "replace")
            m = re.search(r"\b([0-9a-fA-F]{64})\b", text)
            if m:
                return m.group(1).lower()
    except Exception:
        pass
    d = rel.get("digest") or ""
    return d.split(":", 1)[1].strip().lower() if d.lower().startswith("sha256:") else None


DOWNLOADS_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
DOWNLOADS_VALUE = "{374DE290-123F-4565-9164-39C4925E467B}"     # the "Downloads" shell folder


def _downloads_dir():
    """The user's Downloads folder — it may be redirected away from the default
    location, so ask the system; the temp folder only as a last resort."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, DOWNLOADS_KEY_PATH) as key:
            d = os.path.expandvars(winreg.QueryValueEx(key, DOWNLOADS_VALUE)[0])
        if os.path.isdir(d):
            return d
    except Exception:
        pass
    d = os.path.join(os.path.expanduser("~"), "Downloads")
    return d if os.path.isdir(d) else tempfile.gettempdir()


def _install_dir():
    """(folder for the downloaded program, manual?) — next to the running
    program when that folder is writable; otherwise the Downloads folder, where
    the user has to replace the program by hand."""
    exe = _self_exe()
    if exe:
        folder = os.path.dirname(exe)
        if os.access(folder, os.W_OK):
            return folder, False
    return _downloads_dir(), True


DOWNLOAD_ATTEMPTS = 40       # an interrupted transfer is resumed up to this many times
DOWNLOAD_GIVE_UP = 4         # ... unless this many tries in a row make no progress
DOWNLOAD_TIMEOUT = 30        # seconds without any data before a link counts as stalled
RETRY_PAUSE = 2.0            # seconds between attempts


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _sha256_file(path, chunk_size=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def _pending_name(exe):
    """Name of the half-downloaded program placed next to the running one."""
    return os.path.splitext(os.path.basename(exe))[0] + ".download"


def _abort_download():
    """Close the connection of a running download. Whether that wakes a read
    that is waiting for data depends on the platform (on Windows it does not —
    there the short read timeout in _download is what makes Cancel prompt)."""
    sock = _UPD_RESP.get("sock")
    _UPD_RESP["sock"] = None
    try:
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


DOWNLOAD_POLL = 1.5          # seconds between Cancel checks while waiting for data


def _download(url, dest, attempts=DOWNLOAD_ATTEMPTS, timeout=DOWNLOAD_TIMEOUT,
              poll=DOWNLOAD_POLL):
    """Fetch url into dest. An interrupted transfer is resumed from the bytes
    already on disk (HTTP Range) and retried with short pauses, so a flaky link
    never sends the user back to zero. Returns the number of bytes received.

    Raises UpdateError('cancelled' | 'download'); a PermissionError propagates
    so the caller can fall back to another folder."""
    received = _file_size(dest)                  # partial file of an earlier try
    stalled = 0
    last_error = None
    for attempt in range(1, attempts + 1):
        if _UPD_CANCEL.is_set():
            raise UpdateError("cancelled")
        before = received
        try:
            headers = {"User-Agent": f"SFG-Processor/{APP_VERSION}"}
            if received:
                headers["Range"] = f"bytes={received}-"
            # the short timeout makes every read return regularly, so Cancel is
            # noticed even while the link is delivering nothing
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=poll) as r:
                resumed = received > 0 and r.status == 206
                if not resumed:                 # server did not resume: start over
                    received = 0
                rest = int(r.headers.get("Content-Length") or 0)
                if rest:
                    UPDATE["size"] = received + rest
                want = received + rest if rest else 0      # 0 = the server did not say
                UPDATE["received"] = received
                UPDATE["retrying"] = 0
                _UPD_RESP["sock"] = getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None)
                last_data = time.time()
                with open(dest, "ab" if resumed else "wb") as f:
                    while True:
                        try:
                            chunk = r.read(1 << 16)
                        except (TimeoutError, socket.timeout):   # a quiet moment on the link
                            if _UPD_CANCEL.is_set():
                                raise UpdateError("cancelled") from None
                            if time.time() - last_data > timeout:
                                raise ConnectionResetError("stalled") from None
                            continue
                        if not chunk:
                            break
                        if _UPD_CANCEL.is_set():      # every chunk: a slow but steady
                            raise UpdateError("cancelled")   # link never times out
                        f.write(chunk)
                        received += len(chunk)
                        last_data = time.time()
                        UPDATE["received"] = received
            _UPD_RESP["sock"] = None
            if want and received < want:
                raise ConnectionResetError("truncated")     # closed early, without an error
            return received
        except PermissionError:
            _UPD_RESP["sock"] = None
            raise
        except Exception as e:                     # dropped, stalled, reset ...
            _UPD_RESP["sock"] = None
            last_error = e
            if _UPD_CANCEL.is_set():
                raise UpdateError("cancelled") from None
            received = _file_size(dest)
            UPDATE["received"] = received
            stalled = stalled + 1 if received == before else 0
            if attempt == attempts or stalled >= DOWNLOAD_GIVE_UP:
                break
            UPDATE["retrying"] = attempt + 1
            if _UPD_CANCEL.wait(RETRY_PAUSE):
                raise UpdateError("cancelled")
    _remove(dest)
    raise UpdateError("download") from last_error


def _update_job(rel):
    """Background: fetch the new program and verify it (never installs by itself)."""
    try:
        if rel.get("demo"):                      # simulated transfer for the preview
            total = int(rel["size"])
            seconds = float(os.environ.get("SFG_UPDATE_DEMO_SECONDS", "5") or 5)
            steps, last = 50, 0
            for i in range(1, steps + 1):
                if _UPD_CANCEL.wait(seconds / steps):
                    raise UpdateError("cancelled")
                frac = i / steps
                wobble = 1.0 if i == steps else 0.9 + 0.1 * ((i * 7) % 5) / 4
                last = max(last, int(total * min(1.0, frac * wobble)))
                UPDATE["received"] = last
            UPDATE.update(status="ready", received=total, size=total, retrying=0, verified=True,
                          manual=False, pending_name="", error=None)
            return

        expected = _expected_sha256(rel)
        dest_dir, manual = _install_dir()
        exe = _self_exe()
        name = (_pending_name(exe) if exe else
                f"SFG_Processor_v{rel['latest']}.exe.download")   # half a program must not
        dest = os.path.join(dest_dir, name)                        # look like a whole one
        _UPD_RELEASE["pending_path"] = dest
        try:
            received = _download(rel["asset_url"], dest)
        except PermissionError:                  # program folder turned out read-only
            manual = True
            dest_dir = _downloads_dir()
            dest = os.path.join(dest_dir, name)
            _UPD_RELEASE["pending_path"] = dest
            received = _download(rel["asset_url"], dest)
        digest = _sha256_file(dest)
        size_ok = (not rel["size"]) or received == int(rel["size"])
        hash_ok = (not expected) or digest == expected
        if not (size_ok and hash_ok):
            _remove(dest)                        # a bad partial: the next try starts clean
            raise UpdateError("verify")
        if manual:                               # verified: it may carry its real name now
            dest = os.path.join(dest_dir, f"SFG_Processor_v{rel['latest']}.exe")
            os.replace(_UPD_RELEASE["pending_path"], dest)
            name = os.path.basename(dest)
            _UPD_RELEASE["pending_path"] = dest
        UPDATE.update(status="ready", received=received, size=received, retrying=0,
                      verified=bool(expected), manual=manual,
                      folder=dest_dir if manual else "",
                      pending_name=name, error=None)
    except UpdateError as e:
        partial = _UPD_RELEASE.get("pending_path")
        if e.code == "cancelled" and partial and not _file_size(partial):
            _remove(partial)                     # nothing received: leave no empty file behind
        cause = e.__cause__                      # the exception behind a 'download' failure
        UPDATE.update(status="cancelled" if e.code == "cancelled" else "failed",
                      retrying=0,
                      error=None if e.code == "cancelled" else e.code,
                      detail=f"{type(cause).__name__}: {cause}" if cause is not None else "")
    except Exception as e:                        # disk full, ...
        UPDATE.update(status="failed", error="download", retrying=0,
                      detail=f"{type(e).__name__}: {e}")


def _swap_update(exe, pending):
    """Replace the program file with the verified download. A running executable
    may be renamed on Windows but not overwritten, so: program -> program.old,
    download -> program. Returns the backup path; rolls back on failure."""
    exe, pending = os.path.abspath(exe), os.path.abspath(pending)
    backup = os.path.splitext(exe)[0] + ".old" + os.path.splitext(exe)[1]
    _remove(backup)
    os.replace(exe, backup)
    try:
        os.replace(pending, exe)
    except Exception:
        os.replace(backup, exe)                  # put the working program back
        raise
    return backup


def _remove_update_leftovers(exe=None):
    """Delete the backup / partial download left behind by an earlier update.
    Returns the paths that still exist afterwards (empty = clean)."""
    exe = exe or _self_exe()
    if not exe:
        return []
    stem, ext = os.path.splitext(exe)
    targets = [stem + ".old" + ext, stem + ".download"]
    for path in targets:
        _remove(path)
    return [p for p in targets if os.path.isfile(p)]


def _cleanup_update_leftovers():
    """Start-up housekeeping. The instance that has just installed this one may
    still be shutting down — and Windows keeps its (renamed) program file locked
    until it is gone — so try again for about half a minute before giving up."""
    for delay in (0, 2, 3, 5, 8, 12):
        if delay:
            time.sleep(delay)
        if not _remove_update_leftovers():
            return


PREVIOUS_PID_VAR = "SFG_UPDATE_PREVIOUS_PID"     # set only when started by an update


def _wait_for_process(pid, timeout=30.0):
    """Block until the process `pid` has exited, or the timeout passes.
    Returns True when it is gone (or was not running in the first place)."""
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x00100000, False, pid)      # SYNCHRONIZE
        if not handle:
            return True                                            # already gone
        try:
            return kernel32.WaitForSingleObject(handle, int(timeout * 1000)) == 0  # WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _start_new_instance(exe):
    """Start the new program so that it can outlive this one. Returns the
    Popen object, or None if it could not be started.

    A single-file program runs with PyInstaller's internal variables in its
    environment (_MEIPASS2 …) telling a freshly started copy "your files are
    already unpacked in that folder". Inherited, they make the new program run
    from the OLD program's temp folder instead of unpacking its own — and it
    dies as soon as the old folder is cleaned up. They are dropped here."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_MEIPASS", "_PYI_"))}
    env[PREVIOUS_PID_VAR] = str(os.getppid() or os.getpid())
    common = dict(cwd=os.path.dirname(exe), env=env, close_fds=True)
    for flags in (0x00000008 | 0x01000000, 0x00000008):    # DETACHED_PROCESS [+ CREATE_BREAKAWAY_FROM_JOB]
        try:
            return subprocess.Popen([exe], creationflags=flags, **common)
        except OSError:
            continue                # leaving the old program's job is not permitted: start it plainly
    return None


def _relaunch_and_exit(exe):
    """Start the new program, then close this one. The new instance waits until
    this one is gone (see PREVIOUS_PID_VAR), so there is no shell command, no
    fixed delay and never two windows at once."""
    _start_new_instance(exe)         # the new program is on disk either way

    def _quit():
        time.sleep(1.0)                       # let the HTTP response go out first
        win = _MAIN_WINDOW[0]
        try:
            if win is not None:
                win.destroy()
        except Exception:
            pass
        time.sleep(2.5)                       # watchdog: never leave a zombie behind
        os._exit(0)

    threading.Thread(target=_quit, daemon=True).start()


@app.route("/api/update/check")
def api_update_check():
    """Compare the running version with the latest published release.

    `?demo=update|error` simulates the two outcomes so the dialog can be tried
    in the web version; the packaged program ignores it."""
    demo = request.args.get("demo", "") if not _frozen() else ""
    if UPDATE["status"] == "downloading":
        return jsonify({"ok": False, "error": "busy"}), 409
    UPDATE.update(status="checking", error=None)
    try:
        if demo == "update":
            rel = _demo_release()
        elif demo == "error":
            raise UpdateError("network")
        else:
            rel = _latest_release()
    except UpdateError as e:
        UPDATE.update(status="idle", error=e.code)
        return jsonify({"ok": False, "error": e.code})
    newer = _parse_version(rel["latest"]) > _parse_version(APP_VERSION)
    if newer and not rel.get("demo") and not rel.get("asset_url"):
        UPDATE.update(status="idle", error="noasset")   # a new version with nothing to install
        return jsonify({"ok": False, "error": "noasset"})
    common = dict(latest=rel["latest"], url=rel["url"], published=rel["published"],
                  received=0, verified=False, manual=False, folder="",
                  pending_name="", error=None, demo=bool(rel["demo"]), detail="")
    if newer:
        _UPD_RELEASE.clear()
        _UPD_RELEASE.update(rel)
        UPDATE.update(status="available", notes=rel["notes"], size=rel["size"], **common)
    else:
        UPDATE.update(status="idle", notes="", size=0, **common)
    return jsonify({"ok": True, "current": APP_VERSION, "latest": rel["latest"],
                    "has_update": newer, "notes": rel["notes"] if newer else "",
                    "url": rel["url"], "published": rel["published"],
                    "size": rel["size"] if newer else 0, "demo": bool(rel["demo"])})


@app.route("/api/update/download", methods=["POST"])
def api_update_download():
    """Start fetching the program of the release found by the last check."""
    if UPDATE["status"] in ("downloading", "ready"):
        return jsonify({"ok": True})
    # "available", or retrying after a cancelled / failed download of the same release
    if UPDATE["status"] not in ("available", "cancelled", "failed") or not _UPD_RELEASE:
        return jsonify({"ok": False, "error": "stale"}), 409
    rel = dict(_UPD_RELEASE)
    if not rel.get("pending_path"):
        # first try for this release: never resume the partial file of an earlier one
        exe = _self_exe()
        if exe:
            _remove(os.path.join(os.path.dirname(exe), _pending_name(exe)))
        for stale in (f"SFG_Processor_v{rel['latest']}.exe", "SFG_Processor.download"):
            _remove(os.path.join(_downloads_dir(), stale))
    _UPD_CANCEL.clear()
    UPDATE.update(status="downloading", received=0, error=None, retrying=0, detail="",
                  verified=False, manual=False, folder="", pending_name="")
    threading.Thread(target=_update_job, args=(rel,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/update/cancel", methods=["POST"])
def api_update_cancel():
    if UPDATE["status"] != "downloading":
        return jsonify({"ok": False, "error": "No download is running"}), 409
    _UPD_CANCEL.set()
    _abort_download()               # a stalled read must not keep the user waiting
    return jsonify({"ok": True})


@app.route("/api/update/status")
def api_update_status():
    return jsonify(dict(UPDATE))


@app.route("/api/update/apply", methods=["POST"])
def api_update_apply():
    """Install the verified download in place of the running program, then restart."""
    if UPDATE["status"] != "ready":
        return jsonify({"ok": False, "error": "stale"}), 409
    exe = _self_exe()
    if not exe:
        return jsonify({"ok": False, "error": "demo" if _UPD_RELEASE.get("demo") else "frozen_only"})
    pending = _UPD_RELEASE.get("pending_path")
    if UPDATE["manual"] or not pending or not os.path.isfile(pending):
        return jsonify({"ok": False, "error": "manual",
                        "folder": os.path.dirname(pending) if pending else _downloads_dir()})
    try:
        _swap_update(exe, pending)
    except Exception as e:
        UPDATE.update(status="failed", error="install")
        return jsonify({"ok": False, "error": "install", "detail": str(e)}), 500
    _relaunch_and_exit(exe)
    return jsonify({"ok": True})


@app.route("/file")
def api_file():
    folder = request.args.get("folder", "")
    path = request.args.get("path", "")
    dl = request.args.get("download", "")
    if not path or not _within(folder, path):
        abort(404)
    return send_file(path, as_attachment=bool(dl))


@app.route("/img")
def api_img():
    """Serve a figure from the cached output folder(s) by ASCII filename.

    Avoids putting the (possibly Chinese) folder path in the URL query string,
    which mangles non-ASCII characters. The folder is resolved server-side:
    ``folder`` names a processed subfolder (multi-folder mode); without it the
    single-experiment folder is used.
    """
    name = request.args.get("name", "")
    fname = request.args.get("folder", "")
    if not name or "/" in name or "\\" in name or "/" in fname or "\\" in fname:
        abort(404)
    if fname:
        base = STATE.get("folders", {}).get(fname)
    else:
        base = STATE.get("folder", "")
    if not base:
        abort(404)
    fp = os.path.join(base, "processed", name)
    if not os.path.isfile(fp):
        abort(404)
    return send_file(fp)


@app.route("/api/open", methods=["POST"])
def api_open():
    d = request.get_json(silent=True) or {}
    folder = d.get("folder", "")
    # single-experiment runs put every output in <folder>/processed — jump
    # straight to it; multi-folder runs open the parent folder (each
    # subfolder carries its own processed/). Mode comes from the request,
    # falling back to STATE so post-refit calls (which omit it) still work.
    if folder and (d.get("mode") or STATE.get("mode")) == "single":
        processed = os.path.join(folder, "processed")
        if os.path.isdir(processed):
            folder = processed
    try:
        if os.path.isdir(folder):
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]  # noqa: S606
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", folder])  # noqa: S603
            else:
                import subprocess
                subprocess.Popen(["xdg-open", folder])  # noqa: S603
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


def _free_port(preferred=5127):
    for port in (preferred, 5128, 5129, 5130, 5131):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_server(url, attempts=80):
    import time
    import urllib.request
    for _ in range(attempts):
        try:
            urllib.request.urlopen(url, timeout=0.5)
            return True
        except Exception:
            time.sleep(0.1)
    return False


def main():
    # started by the in-app update: let the previous instance finish exiting
    # first, so its window is gone, its port is free and its backup is unlocked
    previous = os.environ.pop(PREVIOUS_PID_VAR, "")
    if previous.isdigit():
        _wait_for_process(int(previous))

    # backup / partial download of an earlier update (retried: the previous
    # instance may still be exiting and holding the file)
    threading.Thread(target=_cleanup_update_leftovers, daemon=True).start()
    port = _free_port()
    url = f"http://127.0.0.1:{port}"

    # run Flask in a background daemon thread (stopped when the app exits)
    server = threading.Thread(
        target=lambda: app.run(host="127.0.0.1", port=port,
                               debug=False, use_reloader=False),
        daemon=True,
    )
    server.start()
    if not _wait_for_server(url):
        print("Server failed to start.")
        return

    # open a native desktop window (no browser/address bar); fall back to browser
    # window size adapts to the screen so it fits on small laptops too
    try:
        import tkinter as tk
        _r = tk.Tk(); _r.withdraw()
        sw, sh = _r.winfo_screenwidth(), _r.winfo_screenheight()
        _r.destroy()
    except Exception:
        sw, sh = 1440, 900
    win_w = min(1440, max(1100, sw - 80))
    win_h = min(900, max(680, sh - 80))
    try:
        import webview
        webview.create_window(f"SFG Processor v{APP_VERSION}", url,
                              width=win_w, height=win_h, min_size=(1000, 600))
        _MAIN_WINDOW[0] = webview.windows[0]   # closed by the in-app update
        webview.start()
    except Exception:
        webbrowser.open(url)
        server.join()


if __name__ == "__main__":
    main()
