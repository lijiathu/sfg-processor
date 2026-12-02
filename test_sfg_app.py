"""API-layer tests (Flask test client): scan mode detection, multi-folder
processing, cancel endpoint, /img folder resolution, version + in-app update."""

import contextlib
import hashlib
import io
import json
import os
import threading
import time

import pytest

import sfg_app
from sfg_app import (app, STATE, APP_VERSION, _parse_version, _swap_update,
                     _remove_update_leftovers)
from test_sfg_processor import _make_experiment, _write_spectrum


def _reset_update():
    sfg_app.UPDATE.update(status="idle", latest="", notes="", url="", published="",
                          size=0, received=0, error=None, verified=False,
                          manual=False, folder="", pending_name="", demo=False,
                          retrying=0, detail="")
    sfg_app._UPD_RELEASE.clear()
    sfg_app._UPD_CANCEL.clear()
    sfg_app._UPD_RESP["sock"] = None


@pytest.fixture()
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_state():
    STATE.update(current=0, total=5, message="Ready", done=True, busy=False,
                 error=None, result=None, cancelled=False,
                 cancel_requested=False, mode="single", folders={},
                 norm_cache={})
    _reset_update()
    yield
    _reset_update()


def _wait_done(client, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get("/api/status").get_json()
        if s["done"]:
            return s
        time.sleep(0.2)
    raise TimeoutError("processing did not finish")


class TestScanModes:
    def test_single_mode_when_folder_has_direct_txt(self, client, tmp_path):
        _make_experiment(tmp_path)
        r = client.post("/api/scan", json={"folder": str(tmp_path)}).get_json()
        assert r["mode"] == "single"
        assert set(r["samples"]) == {"quartz", "water"}
        assert r["default"] == "quartz"

    def test_multi_mode_when_only_subfolders_have_txt(self, client, tmp_path):
        for name, samples in (("3200", ("quartz", "water")),
                              ("3400", ("quartz", "Au"))):
            sub = tmp_path / name
            sub.mkdir()
            _make_experiment(sub, samples=samples)
        (tmp_path / "onlyone").mkdir()
        _make_experiment(tmp_path / "onlyone", samples=("water",))
        r = client.post("/api/scan", json={"folder": str(tmp_path)}).get_json()
        assert r["mode"] == "multi"
        folders = {f["name"]: f for f in r["folders"]}
        assert set(folders) == {"3200", "3400", "onlyone"}
        assert folders["3200"]["default"] == "quartz"
        assert folders["3200"]["ok"] is True
        assert folders["onlyone"]["ok"] is False  # single sample → no reference

    def test_stray_txt_in_parent_keeps_multi_mode(self, client, tmp_path):
        """A notes/readme .txt in the parent must not flip detection to single
        (merged-experiment) mode — only parseable data files count."""
        sub = tmp_path / "3200"
        sub.mkdir()
        _make_experiment(sub, samples=("quartz", "water"))
        (tmp_path / "readme.txt").write_text("notes only, no data columns")
        r = client.post("/api/scan", json={"folder": str(tmp_path)}).get_json()
        assert r["mode"] == "multi"
        assert r["folders"][0]["name"] == "3200"

    def test_asc_files_detected_single_mode(self, client, tmp_path):
        """Andor .asc exports in the picked folder are treated as data."""
        (tmp_path / "quartz_3400_NoPurge.asc").write_text("618.2\t2433 \n618.3\t2387 \n")
        (tmp_path / "quartz_3400_NoPurge_NoVis.asc").write_text("618.2\t100 \n618.3\t101 \n")
        (tmp_path / "water_3400_NoPurge.asc").write_text("618.2\t500 \n618.3\t510 \n")
        (tmp_path / "water_3400_NoPurge_NoVis.asc").write_text("618.2\t90 \n618.3\t91 \n")
        r = client.post("/api/scan", json={"folder": str(tmp_path)}).get_json()
        assert r["mode"] == "single"
        assert set(r["samples"]) == {"quartz", "water"}

    def test_sif_files_detected_single_mode(self, client, tmp_path):
        """Andor .sif camera originals in the picked folder are treated as data."""
        import shutil
        from pathlib import Path
        sif = Path(__file__).parent / "tests" / "test_spectrum.sif"
        for s in ("quartz", "water"):
            shutil.copy(sif, tmp_path / f"{s}_3400_NoPurge.sif")
        r = client.post("/api/scan", json={"folder": str(tmp_path)}).get_json()
        assert r["mode"] == "single"
        assert set(r["samples"]) == {"quartz", "water"}

    def test_scan_error_on_missing_folder(self, client, tmp_path):
        r = client.post("/api/scan",
                        json={"folder": str(tmp_path / "nope")}).get_json()
        assert "error" in r


class TestMultiFolderProcess:
    def test_outputs_written_into_each_subfolder(self, client, tmp_path):
        for name, samples in (("3200", ("quartz", "water")),
                              ("3400", ("quartz", "Au"))):
            sub = tmp_path / name
            sub.mkdir()
            _make_experiment(sub, samples=samples)
        body = {
            "mode": "multi", "folder": str(tmp_path),
            "vis": 1030, "ranges": [[3100, 3700]],
            "cosmic": False, "peaks": [], "fit": False,
            "folders": [
                {"name": "3200", "ref": "quartz"},
                {"name": "3400", "ref": "quartz"},
            ],
        }
        assert client.post("/api/process", json=body).status_code == 200
        s = _wait_done(client)
        assert s["error"] is None
        for name in ("3200", "3400"):
            out = tmp_path / name / "processed"
            assert (out / "processed_SFG.xlsx").is_file()
            assert (out / "water_3100_3700_scatter.png").is_file() or \
                   (out / "Au_3100_3700_scatter.png").is_file()
        # gallery items carry their subfolder so the UI can group them
        result = s["result"]
        assert all("folder" in it and "file" in it for it in result["images"])
        assert {it["folder"] for it in result["images"]} == {"3200", "3400"}
        # /img resolves a figure by subfolder name
        it = result["images"][0]
        resp = client.get("/img", query_string={"name": it["file"],
                                                "folder": it["folder"]})
        assert resp.status_code == 200
        # no parent-level combined output
        assert not (tmp_path / "processed").exists()

    def test_folder_without_reference_is_skipped(self, client, tmp_path):
        good = tmp_path / "3200"; good.mkdir()
        _make_experiment(good, samples=("quartz", "water"))
        bad = tmp_path / "onlysample"; bad.mkdir()
        _make_experiment(bad, samples=("water",))
        body = {
            "mode": "multi", "folder": str(tmp_path),
            "vis": 1030, "ranges": [[3100, 3700]],
            "cosmic": False, "peaks": [], "fit": False,
            "folders": [{"name": "3200", "ref": "quartz"},
                        {"name": "onlysample", "ref": "water"}],
        }
        assert client.post("/api/process", json=body).status_code == 200
        s = _wait_done(client)
        assert s["error"] is None
        assert (tmp_path / "3200" / "processed" / "processed_SFG.xlsx").is_file()
        assert not (tmp_path / "onlysample" / "processed").exists()
        assert any("onlysample" in sk for sk in s["result"].get("skipped", []))

    def test_cancelled_multi_run_keeps_finished_folders(self, client, tmp_path):
        """Cancelling mid-run must keep the folders that already finished:
        partial gallery, /img resolution and re-fit state stay usable."""
        for name in ("A", "B"):
            sub = tmp_path / name
            sub.mkdir()
            _make_experiment(sub, samples=("quartz", "water"))
        body = {
            "mode": "multi", "folder": str(tmp_path),
            "vis": 1030, "ranges": [[3100, 3700]],
            "cosmic": False, "peaks": [], "fit": False,
            "folders": [{"name": "A", "ref": "quartz"},
                        {"name": "B", "ref": "quartz"}],
        }
        assert client.post("/api/process", json=body).status_code == 200
        # cancel as soon as the second folder starts
        deadline = time.time() + 30
        while time.time() < deadline:
            msg = client.get("/api/status").get_json()["message"]
            if msg.startswith("[2/2]"):
                client.post("/api/cancel")
                break
            time.sleep(0.05)
        s = _wait_done(client)
        assert s["cancelled"] is True
        assert s["result"] is not None
        assert {it["folder"] for it in s["result"]["images"]} == {"A"}
        assert (tmp_path / "A" / "processed" / "processed_SFG.xlsx").is_file()
        assert "A" in s["folders"]
        it = s["result"]["images"][0]
        assert client.get("/img", query_string={"name": it["file"],
                                                "folder": it["folder"]}).status_code == 200


class TestCancelEndpoint:
    def test_cancel_when_idle_returns_conflict(self, client):
        assert client.post("/api/cancel").status_code == 409

    def test_cancel_sets_flag_while_busy(self, client):
        STATE.update(busy=True, done=False)
        assert client.post("/api/cancel").status_code == 200
        assert STATE["cancel_requested"] is True


class TestOpenFolder:
    """The 'Open Output Folder' button: single mode jumps straight into
    <folder>/processed (all outputs live there); multi mode opens the
    parent folder (each subfolder has its own processed/)."""

    @staticmethod
    def _capture_opens(monkeypatch):
        opened = []
        monkeypatch.setattr(os, "startfile",
                            lambda p: opened.append(p), raising=False)
        return opened

    def test_single_mode_opens_processed_subfolder(self, client, tmp_path,
                                                   monkeypatch):
        opened = self._capture_opens(monkeypatch)
        (tmp_path / "processed").mkdir()
        r = client.post("/api/open",
                        json={"folder": str(tmp_path), "mode": "single"})
        assert r.get_json() == {"ok": True}
        assert opened == [os.path.join(str(tmp_path), "processed")]

    def test_single_mode_without_processed_falls_back_to_folder(
            self, client, tmp_path, monkeypatch):
        opened = self._capture_opens(monkeypatch)
        r = client.post("/api/open",
                        json={"folder": str(tmp_path), "mode": "single"})
        assert r.get_json() == {"ok": True}
        assert opened == [str(tmp_path)]

    def test_multi_mode_opens_parent_even_with_stray_processed(
            self, client, tmp_path, monkeypatch):
        """Mode-aware, not a blind heuristic: a leftover processed/ child at
        the parent must not hijack a multi-folder run's click."""
        opened = self._capture_opens(monkeypatch)
        (tmp_path / "processed").mkdir()
        r = client.post("/api/open",
                        json={"folder": str(tmp_path), "mode": "multi"})
        assert r.get_json() == {"ok": True}
        assert opened == [str(tmp_path)]

    @pytest.mark.parametrize("mode", ["single", "multi"])
    def test_mode_falls_back_to_state_for_refit_calls(
            self, client, tmp_path, monkeypatch, mode):
        """The re-fit response carries no mode — the endpoint must read it
        from STATE so the button still targets the right folder afterwards."""
        opened = self._capture_opens(monkeypatch)
        STATE.update(mode=mode)
        (tmp_path / "processed").mkdir()
        r = client.post("/api/open", json={"folder": str(tmp_path)})
        assert r.get_json() == {"ok": True}
        expected = (os.path.join(str(tmp_path), "processed")
                    if mode == "single" else str(tmp_path))
        assert opened == [expected]

    def test_missing_folder_returns_ok_without_opening(
            self, client, tmp_path, monkeypatch):
        opened = self._capture_opens(monkeypatch)
        r = client.post("/api/open",
                        json={"folder": str(tmp_path / "nope"),
                              "mode": "single"})
        assert r.get_json() == {"ok": True}
        assert opened == []

    def test_end_to_end_single_run_payload_opens_processed(
            self, client, tmp_path, monkeypatch):
        """Feed the endpoint the exact payload the frontend builds from a
        real run's result — it must land on <folder>/processed."""
        opened = self._capture_opens(monkeypatch)
        _make_experiment(tmp_path)
        body = {"folder": str(tmp_path), "ref": "quartz", "vis": 1030,
                "ranges": [[3100, 3700]], "cosmic": False, "peaks": [],
                "fit": False}
        assert client.post("/api/process", json=body).status_code == 200
        result = _wait_done(client)["result"]
        assert result["mode"] == "single"
        r = client.post("/api/open", json={"folder": result["folder"],
                                           "mode": result["mode"]})
        assert r.get_json() == {"ok": True}
        assert opened == [os.path.join(str(tmp_path), "processed")]

    def test_end_to_end_multi_run_payload_opens_parent(
            self, client, tmp_path, monkeypatch):
        opened = self._capture_opens(monkeypatch)
        for name in ("A", "B"):
            sub = tmp_path / name
            sub.mkdir()
            _make_experiment(sub)
        body = {"mode": "multi", "folder": str(tmp_path), "vis": 1030,
                "ranges": [[3100, 3700]], "cosmic": False, "peaks": [],
                "fit": False,
                "folders": [{"name": "A", "ref": "quartz"},
                            {"name": "B", "ref": "quartz"}]}
        assert client.post("/api/process", json=body).status_code == 200
        result = _wait_done(client)["result"]
        assert result["mode"] == "multi"
        r = client.post("/api/open", json={"folder": result["folder"],
                                           "mode": result["mode"]})
        assert r.get_json() == {"ok": True}
        assert opened == [str(tmp_path)]


class TestSingleProcessGallery:
    def test_fit_off_gallery_uses_scatter_figures(self, client, tmp_path):
        _make_experiment(tmp_path)
        body = {"folder": str(tmp_path), "ref": "quartz", "vis": 1030,
                "ranges": [[3100, 3700]], "cosmic": False, "peaks": [],
                "fit": False}
        assert client.post("/api/process", json=body).status_code == 200
        s = _wait_done(client)
        assert s["error"] is None
        files = [it["file"] for it in s["result"]["images"]]
        assert any("scatter" in f for f in files)
        assert not any("fit" in f for f in files)

    def test_dropped_wavenumber_surfaced_in_notes(self, client, tmp_path):
        _make_experiment(tmp_path, samples=("quartz", "water"), waves=(3200, 3400))
        _write_spectrum(tmp_path / "water_3600_Purge.txt")
        _write_spectrum(tmp_path / "water_3600_Purge_NoVis.txt", scale=0.1)
        body = {"folder": str(tmp_path), "ref": "quartz", "vis": 1030,
                "ranges": [[3100, 3700]], "cosmic": False, "peaks": [],
                "fit": False}
        assert client.post("/api/process", json=body).status_code == 200
        s = _wait_done(client)
        assert s["error"] is None
        notes = s["result"].get("notes", [])
        assert any("3600" in n and "excluded" in n for n in notes)

    def test_single_mode_failure_surfaces_as_error(self, client, tmp_path):
        """Single-mode failures must set error/message=Failed, not masquerade
        as 'Done · 1 skipped'."""
        body = {"folder": str(tmp_path / "nope"), "ref": "quartz", "vis": 1030,
                "ranges": [[3100, 3700]], "cosmic": False, "peaks": [],
                "fit": False}
        assert client.post("/api/process", json=body).status_code == 200
        s = _wait_done(client)
        assert s["error"] is not None
        assert s["message"] == "Failed"
        assert s["result"] is None


def _wait_update(client, status, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get("/api/update/status").get_json()
        if s["status"] == status:
            return s
        time.sleep(0.05)
    raise TimeoutError(f"update never reached '{status}' (last: {s})")


class _FakeDownload:
    """Stands in for urllib's response object."""

    def __init__(self, payload, status=200, content_length=None, break_after=False):
        self._buf = io.BytesIO(payload)
        self.status = status
        self.headers = {"Content-Length": str(len(payload) if content_length is None else content_length)}
        self._break = break_after          # drop the connection instead of ending cleanly

    def read(self, n=-1):
        data = self._buf.read(n)
        if not data and self._break:
            raise ConnectionResetError("connection reset")
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _StalledDownload:
    """A link that delivers nothing until the download is cancelled."""

    status = 200
    headers = {"Content-Length": "124556015"}

    def __init__(self):
        self.entered = threading.Event()   # set once the download is waiting for data

    def read(self, n=-1):
        self.entered.set()
        deadline = time.time() + 10
        while time.time() < deadline:
            if sfg_app._UPD_CANCEL.is_set():
                raise ConnectionResetError("closed by cancel")
            time.sleep(0.01)
        raise TimeoutError("test: download was never cancelled")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FlakyServer:
    """Callable standing in for urlopen: the first response breaks off after
    `cut` bytes; later Range requests get the remainder (206)."""

    def __init__(self, payload, cut, honour_range=True, always_break=False,
                 raise_on_break=True):
        self.payload, self.cut = payload, cut
        self.honour_range, self.always_break = honour_range, always_break
        self.raise_on_break = raise_on_break    # False = the link just closes (no error)
        self.requests = []

    def __call__(self, req, timeout=30):
        rng = req.get_header("Range")
        self.requests.append(rng)
        start = int(rng.split("=")[1].split("-")[0]) if (rng and self.honour_range) else 0
        if rng and self.honour_range:
            return _FakeDownload(self.payload[start:], status=206)
        brk = self.always_break or len(self.requests) == 1
        data = self.payload[start:start + self.cut] if brk else self.payload[start:]
        short = len(data) < len(self.payload) - start          # cut off, but the headers
        return _FakeDownload(data,                               # still promise the rest
                             content_length=len(self.payload) - start if short else len(data),
                             break_after=brk and self.raise_on_break)


class _StallServer:
    """A real local HTTP server: sends the headers, then delivers nothing."""

    def __init__(self, total):
        import http.server
        import threading
        quiet = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.end_headers()
                quiet.reached.set()
                time.sleep(30)                    # never sends the body
                self.close_connection = True

        self.reached = threading.Event()
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/SFG_Processor.exe"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestVersionAndUpdate:
    """Version label, update check against GitHub, and the download → verify →
    install state machine. No network: GitHub and the download are faked."""

    RELEASE = {"latest": "1.6.1", "notes": "## Added\n- something", "url":
               "https://github.com/lijiathu/sfg-processor/releases/tag/v1.6.1",
               "published": "2026-12-02", "size": 124556015,
               "asset_url": "https://example.invalid/SFG_Processor.exe",
               "digest": None, "sha_url": None, "demo": False}

    def test_version_is_consistent_across_the_release_files(self, client):
        assert client.get("/api/status").get_json()["version"] == APP_VERSION
        root = os.path.dirname(os.path.abspath(__file__))
        texts = {f: open(os.path.join(root, f), encoding="utf-8").read()
                 for f in ("CHANGELOG.md", "CITATION.cff", "README.md", "README.zh-CN.md")}
        assert f"## [{APP_VERSION}]" in texts["CHANGELOG.md"]
        assert f"version: {APP_VERSION}" in texts["CITATION.cff"]
        for f in ("README.md", "README.zh-CN.md"):
            assert f"status-v{APP_VERSION}-success" in texts[f]

    def test_page_carries_the_version_label_and_update_dialog(self, client):
        page = client.get("/").get_data(as_text=True)
        for marker in ('id="appver"', 'id="upd-link"', 'id="updmodal"', 'id="updcontent"',
                       "t_check_update", "t_upd_now", "t_upd_restart"):
            assert marker in page

    def test_version_parsing(self):
        assert _parse_version("v1.6.1") == (1, 6, 1)
        assert _parse_version("1.6") == (1, 6, 0)
        assert _parse_version(" v2.0.10 ") == (2, 0, 10)
        assert _parse_version("v1.7.0-beta") is None
        assert _parse_version("") is None and _parse_version(None) is None

    def test_check_finds_a_newer_release(self, client, monkeypatch):
        monkeypatch.setattr(sfg_app, "_latest_release", lambda: dict(self.RELEASE))
        r = client.get("/api/update/check").get_json()
        assert r["ok"] and r["has_update"] is True
        assert (r["current"], r["latest"], r["size"]) == (APP_VERSION, "1.6.1", self.RELEASE["size"])
        s = client.get("/api/update/status").get_json()
        assert s["status"] == "available" and s["url"] == self.RELEASE["url"]

    def test_check_when_already_up_to_date(self, client, monkeypatch):
        monkeypatch.setattr(sfg_app, "_latest_release", lambda: dict(self.RELEASE, latest=APP_VERSION))
        r = client.get("/api/update/check").get_json()
        assert r["ok"] and r["has_update"] is False and r["notes"] == ""
        assert client.get("/api/update/status").get_json()["status"] == "idle"

    def test_github_failures_are_reported_by_code(self, client, monkeypatch):
        for code in ("network", "rate", "parse", "noasset"):
            def boom(code=code):
                raise sfg_app.UpdateError(code)
            monkeypatch.setattr(sfg_app, "_latest_release", boom)
            assert client.get("/api/update/check").get_json() == {"ok": False, "error": code}
            assert client.get("/api/update/status").get_json()["status"] == "idle"

    def test_download_apply_and_cancel_need_the_earlier_steps(self, client):
        assert client.post("/api/update/download").status_code == 409
        assert client.post("/api/update/apply").status_code == 409
        assert client.post("/api/update/cancel").status_code == 409

    def test_release_parsing_accepts_a_versioned_asset_name(self, monkeypatch):
        """Older releases attached the program as SFG_Processor_v1.x.y.exe."""
        body = {"tag_name": "v1.6.1", "body": "notes", "published_at": "2026-12-02T03:04:05Z",
                "html_url": "https://github.com/lijiathu/sfg-processor/releases/tag/v1.6.1",
                "assets": [
                    {"name": "SFG数据命名示例.zip", "size": 1, "browser_download_url": "x"},
                    {"name": "SFG_Processor_v1.6.1.exe", "size": 555,
                     "browser_download_url": "https://x/SFG_Processor_v1.6.1.exe"},
                    {"name": "SFG_Processor_v1.6.1.exe.sha256", "size": 65,
                     "browser_download_url": "https://x/sha"}]}
        monkeypatch.setattr(sfg_app, "_github_get", lambda url, timeout=10: json.dumps(body).encode("utf-8"))
        rel = sfg_app._latest_release()
        assert rel["latest"] == "1.6.1" and rel["size"] == 555 and rel["published"] == "2026-12-02"
        assert rel["asset_url"].endswith("/SFG_Processor_v1.6.1.exe") and rel["sha_url"].endswith("/sha")

    def test_api_rate_limit_and_outage_are_told_apart(self, monkeypatch):
        def limited(url, timeout=10):
            raise sfg_app.urllib.error.HTTPError(url, 403, "rate limit", {}, None)

        def down(url, timeout=10):
            raise OSError("no route")

        monkeypatch.setattr(sfg_app, "_github_get", limited)
        with pytest.raises(sfg_app.UpdateError) as e:
            sfg_app._latest_release()
        assert e.value.code == "rate"
        monkeypatch.setattr(sfg_app, "_github_get", down)
        with pytest.raises(sfg_app.UpdateError) as e:
            sfg_app._latest_release()
        assert e.value.code == "network"

    def test_older_release_with_no_matching_asset_is_not_an_error(self, client, monkeypatch):
        monkeypatch.setattr(sfg_app, "_latest_release",
                            lambda: dict(self.RELEASE, latest="1.5.0", asset_url=None, size=0))
        r = client.get("/api/update/check").get_json()
        assert r["ok"] and r["has_update"] is False and r["latest"] == "1.5.0"

    def test_newer_release_with_nothing_to_install_is_reported(self, client, monkeypatch):
        monkeypatch.setattr(sfg_app, "_latest_release", lambda: dict(self.RELEASE, asset_url=None))
        assert client.get("/api/update/check").get_json() == {"ok": False, "error": "noasset"}
        assert client.get("/api/update/status").get_json()["status"] == "idle"

    def test_a_running_download_survives_a_page_reload(self, client, monkeypatch):
        """The status endpoint carries what the page needs to resume; a second
        check while the download runs answers 'busy' instead of restarting it."""
        monkeypatch.setenv("SFG_UPDATE_DEMO_SECONDS", "3")
        assert client.get("/api/update/check?demo=update").get_json()["has_update"]
        client.post("/api/update/download")
        time.sleep(0.35)
        s = client.get("/api/update/status").get_json()
        assert s["status"] == "downloading" and s["demo"] is True
        assert (s["current"], s["latest"], s["size"]) == (APP_VERSION, "1.6.1", 124556015)
        assert 0 < s["received"] < s["size"]
        assert client.get("/api/update/check?demo=update").get_json() == {"ok": False, "error": "busy"}
        client.post("/api/update/cancel")
        _wait_update(client, "cancelled")

    def _serve(self, monkeypatch, payload, digest, downloads):
        monkeypatch.setattr(sfg_app.urllib.request, "urlopen",
                            lambda req, timeout=60: _FakeDownload(payload))
        monkeypatch.setattr(sfg_app, "_self_exe", lambda: None)      # running from source
        monkeypatch.setattr(sfg_app, "_downloads_dir", lambda: str(downloads))
        monkeypatch.setattr(sfg_app, "_expected_sha256", lambda rel: digest)
        monkeypatch.setattr(sfg_app, "_latest_release",
                            lambda: dict(self.RELEASE, size=len(payload)))

    def test_download_is_verified_and_saved(self, client, monkeypatch, tmp_path):
        payload = os.urandom(300_000)
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        self._serve(monkeypatch, payload, hashlib.sha256(payload).hexdigest(), downloads)
        assert client.get("/api/update/check").get_json()["has_update"]
        assert client.post("/api/update/download").get_json() == {"ok": True}
        s = _wait_update(client, "ready")
        assert s["verified"] is True and s["manual"] is True
        assert s["received"] == s["size"] == len(payload)
        assert (downloads / "SFG_Processor_v1.6.1.exe").read_bytes() == payload
        assert [p.name for p in downloads.iterdir()] == ["SFG_Processor_v1.6.1.exe"]   # no half-file left
        # nothing is replaced while running from source; a second apply is refused
        # only after the state moves on — here the download is simply reusable
        assert client.post("/api/update/apply").get_json() == {"ok": False, "error": "frozen_only"}

    def test_download_with_a_wrong_hash_is_discarded(self, client, monkeypatch, tmp_path):
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        self._serve(monkeypatch, b"x" * 5000, "00" * 32, downloads)
        client.get("/api/update/check")
        client.post("/api/update/download")
        s = _wait_update(client, "failed")
        assert s["error"] == "verify"
        assert list(downloads.iterdir()) == []            # nothing left behind

    def _point_at(self, monkeypatch, downloads, payload, server, release_size=None):
        """Drive the download path against a fake server, with the hash published."""
        monkeypatch.setattr(sfg_app.urllib.request, "urlopen", server)
        monkeypatch.setattr(sfg_app, "_self_exe", lambda: None)
        monkeypatch.setattr(sfg_app, "_downloads_dir", lambda: str(downloads))
        monkeypatch.setattr(sfg_app, "_expected_sha256", lambda rel: hashlib.sha256(payload).hexdigest())
        monkeypatch.setattr(sfg_app, "_latest_release",
                            lambda: dict(self.RELEASE, size=release_size or len(payload)))
        monkeypatch.setattr(sfg_app, "RETRY_PAUSE", 0.05)

    def test_a_cancelled_download_can_be_retried(self, client, monkeypatch, tmp_path):
        payload = os.urandom(40_000)
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        stalled = _StalledDownload()
        calls = []

        def server(req, timeout=30):
            calls.append(req.get_header("Range"))
            return stalled if len(calls) == 1 else _FakeDownload(payload)

        self._point_at(monkeypatch, downloads, payload, server)
        client.get("/api/update/check")
        client.post("/api/update/download")
        assert stalled.entered.wait(5)                 # the download is really waiting for data
        assert client.post("/api/update/cancel").get_json() == {"ok": True}
        s = _wait_update(client, "cancelled")
        assert s["error"] is None and list(downloads.iterdir()) == []     # nothing half-written left
        assert client.post("/api/update/download").get_json() == {"ok": True}
        assert _wait_update(client, "ready")["verified"] is True
        assert (downloads / "SFG_Processor_v1.6.1.exe").read_bytes() == payload
        assert calls == [None, None]                   # nothing had been received, so no resume

    def test_cancel_stops_a_download_that_is_still_receiving_data(self, client, monkeypatch, tmp_path):
        """A slow but steady link never hits the read timeout — Cancel must be
        noticed on every chunk, not only when the link goes quiet."""
        class Trickle:
            status = 200

            def __init__(self):
                self.left = 2_000_000
                self.headers = {"Content-Length": "2000000"}

            def read(self, n=-1):
                if self.left <= 0:
                    return b""
                time.sleep(0.004)                      # data keeps trickling in
                piece = b"x" * min(2000, self.left)
                self.left -= len(piece)
                return piece

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        trickle = Trickle()
        self._point_at(monkeypatch, downloads, b"", lambda req, timeout=30: trickle)
        monkeypatch.setattr(sfg_app, "_expected_sha256", lambda rel: "00" * 32)
        monkeypatch.setattr(sfg_app, "_latest_release", lambda: dict(self.RELEASE, size=2_000_000))
        client.get("/api/update/check")
        client.post("/api/update/download")
        deadline = time.time() + 10
        while sfg_app.UPDATE["received"] < 200_000 and time.time() < deadline:
            time.sleep(0.01)
        assert sfg_app.UPDATE["status"] == "downloading", sfg_app.UPDATE
        t0 = time.time()
        assert client.post("/api/update/cancel").get_json() == {"ok": True}
        s = _wait_update(client, "cancelled", timeout=5)
        assert time.time() - t0 < 2 and s["received"] < 2_000_000
        assert trickle.left > 0                                            # stopped mid-transfer
        assert [p.name for p in downloads.iterdir()] == ["SFG_Processor_v1.6.1.exe.download"]   # kept to resume

    def test_download_resumes_after_the_link_drops(self, client, monkeypatch, tmp_path):
        """A connection that breaks off is resumed from the bytes on disk."""
        payload = os.urandom(200_000)
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        flaky = _FlakyServer(payload, cut=80_000)
        self._point_at(monkeypatch, downloads, payload, flaky)
        client.get("/api/update/check")
        client.post("/api/update/download")
        s = _wait_update(client, "ready")
        assert s["verified"] is True and s["received"] == len(payload)
        assert (downloads / "SFG_Processor_v1.6.1.exe").read_bytes() == payload
        assert flaky.requests == [None, "bytes=80000-"]                  # resumed, not restarted

    def test_download_starts_over_when_the_server_ignores_range(self, client, monkeypatch, tmp_path):
        payload = os.urandom(120_000)
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        flaky = _FlakyServer(payload, cut=50_000, honour_range=False)    # always sends the whole file
        self._point_at(monkeypatch, downloads, payload, flaky)
        client.get("/api/update/check")
        client.post("/api/update/download")
        s = _wait_update(client, "ready")
        assert s["verified"] is True
        assert (downloads / "SFG_Processor_v1.6.1.exe").read_bytes() == payload
        assert flaky.requests == [None, "bytes=50000-"]

    def test_download_resumes_when_the_link_closes_without_an_error(self, client, monkeypatch, tmp_path):
        """Proxies often just close the connection mid-transfer: no exception,
        fewer bytes than announced. That must count as an interruption."""
        payload = os.urandom(150_000)
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        quiet = _FlakyServer(payload, cut=70_000, raise_on_break=False)
        self._point_at(monkeypatch, downloads, payload, quiet)
        client.get("/api/update/check")
        client.post("/api/update/download")
        s = _wait_update(client, "ready")
        assert s["verified"] is True and s["received"] == len(payload)
        assert (downloads / "SFG_Processor_v1.6.1.exe").read_bytes() == payload
        assert quiet.requests == [None, "bytes=70000-"]

    def test_download_gives_up_when_nothing_arrives(self, client, monkeypatch, tmp_path):
        payload = os.urandom(10_000)
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        dead = _FlakyServer(payload, cut=0, always_break=True)
        self._point_at(monkeypatch, downloads, payload, dead)
        client.get("/api/update/check")
        client.post("/api/update/download")
        s = _wait_update(client, "failed")
        assert s["error"] == "download" and s["retrying"] == 0
        assert len(dead.requests) == sfg_app.DOWNLOAD_GIVE_UP             # no endless retrying
        assert s["detail"].startswith("ConnectionResetError")             # cause kept for problem reports
        assert list(downloads.iterdir()) == []

    def test_cancel_ends_a_stalled_download_promptly(self, tmp_path):
        """A link that delivers nothing: Cancel must not wait for the 30 s stall
        timeout. (On Windows, closing the socket does not wake a blocked read,
        so the download polls for Cancel with a short read timeout instead.)"""
        import threading
        server = _StallServer(10_000_000)
        dest = tmp_path / "part.download"
        outcome = {}

        def run():
            try:
                outcome["size"] = sfg_app._download(server.url, str(dest))
            except Exception as e:              # noqa: BLE001 - recorded on purpose
                outcome["error"] = e

        worker = threading.Thread(target=run, daemon=True)
        try:
            worker.start()
            assert server.reached.wait(5), "the request never reached the server"
            time.sleep(0.3)                     # the download is now waiting for data
            sfg_app._UPD_CANCEL.set()
            worker.join(6)
            assert not worker.is_alive(), "Cancel did not end the download"
            err = outcome.get("error")
            assert isinstance(err, sfg_app.UpdateError) and err.code == "cancelled"
        finally:
            server.close()

    def test_a_read_only_program_folder_falls_back_to_downloads(self, client, monkeypatch, tmp_path):
        payload = os.urandom(30_000)
        program, downloads = tmp_path / "Program", tmp_path / "Downloads"
        program.mkdir()
        downloads.mkdir()
        exe = program / "SFG_Processor.exe"
        exe.write_bytes(b"running")
        monkeypatch.setattr(sfg_app, "_self_exe", lambda: str(exe))
        monkeypatch.setattr(sfg_app, "_install_dir", lambda: (str(program), False))
        monkeypatch.setattr(sfg_app, "_downloads_dir", lambda: str(downloads))
        monkeypatch.setattr(sfg_app.urllib.request, "urlopen", lambda req, timeout=30: _FakeDownload(payload))
        monkeypatch.setattr(sfg_app, "_expected_sha256", lambda rel: hashlib.sha256(payload).hexdigest())
        monkeypatch.setattr(sfg_app, "_latest_release", lambda: dict(self.RELEASE, size=len(payload)))
        real_download = sfg_app._download

        def guarded(url, dest, *args, **kwargs):
            if dest.startswith(str(program)):
                raise PermissionError("read-only folder")
            return real_download(url, dest, *args, **kwargs)

        monkeypatch.setattr(sfg_app, "_download", guarded)
        client.get("/api/update/check")
        client.post("/api/update/download")
        s = _wait_update(client, "ready")
        assert s["manual"] is True and s["folder"] == str(downloads)
        assert (downloads / "SFG_Processor_v1.6.1.exe").read_bytes() == payload
        assert list(program.iterdir()) == [exe]        # nothing written next to the program
        r = client.post("/api/update/apply").get_json()
        assert r == {"ok": False, "error": "manual", "folder": str(downloads)}

    def test_downloads_folder_follows_the_system_setting(self, monkeypatch, tmp_path):
        """Shell folders are often redirected (here: off the default location)."""
        winreg = pytest.importorskip("winreg")
        redirected = tmp_path / "Elsewhere" / "Downloads"
        redirected.mkdir(parents=True)
        monkeypatch.setattr(winreg, "OpenKey", lambda root, path: contextlib.nullcontext())
        monkeypatch.setattr(winreg, "QueryValueEx",
                            lambda key, name: ("%TEMP%\\Elsewhere\\Downloads", 2))
        monkeypatch.setenv("TEMP", str(tmp_path))
        assert sfg_app._downloads_dir() == str(redirected)
        # nothing recorded / not usable: the default location, else the temp folder
        monkeypatch.setattr(winreg, "OpenKey",
                            lambda root, path: (_ for _ in ()).throw(OSError("no such key")))
        monkeypatch.setattr(sfg_app.os.path, "isdir", lambda p: p == sfg_app.tempfile.gettempdir())
        assert sfg_app._downloads_dir() == sfg_app.tempfile.gettempdir()

    def test_a_partial_file_of_an_earlier_release_is_never_resumed(self, client, monkeypatch, tmp_path):
        payload = os.urandom(60_000)
        program = tmp_path / "Program"
        program.mkdir()
        exe = program / "SFG_Processor.exe"
        exe.write_bytes(b"running")
        (program / "SFG_Processor.download").write_bytes(b"stale bytes of another release")
        monkeypatch.setattr(sfg_app, "_self_exe", lambda: str(exe))
        monkeypatch.setattr(sfg_app, "_install_dir", lambda: (str(program), False))
        server = _FlakyServer(payload, cut=1 << 30, raise_on_break=False)   # all in one go
        monkeypatch.setattr(sfg_app.urllib.request, "urlopen", server)
        monkeypatch.setattr(sfg_app, "_expected_sha256", lambda rel: hashlib.sha256(payload).hexdigest())
        monkeypatch.setattr(sfg_app, "_latest_release", lambda: dict(self.RELEASE, size=len(payload)))
        client.get("/api/update/check")
        client.post("/api/update/download")
        s = _wait_update(client, "ready")
        assert s["verified"] is True and s["manual"] is False
        assert (program / "SFG_Processor.download").read_bytes() == payload
        assert server.requests == [None]                            # the stale partial was dropped
        # (apply is not called here: with a program path present it would really
        #  swap the files and restart — that is exercised by _swap_update tests)

    def test_preview_flow_without_any_network(self, client, monkeypatch):
        """?demo=update simulates a newer release for trying the dialog."""
        monkeypatch.setenv("SFG_UPDATE_DEMO_SECONDS", "0.3")
        r = client.get("/api/update/check?demo=update").get_json()
        assert r["has_update"] and r["demo"] and r["latest"] == "1.6.1"
        client.post("/api/update/download")
        s = _wait_update(client, "ready")
        assert s["verified"] and s["pending_name"] == ""     # nothing is written to disk
        assert client.post("/api/update/apply").get_json() == {"ok": False, "error": "demo"}
        assert client.get("/api/update/check?demo=error").get_json() == {"ok": False, "error": "network"}

    def test_install_swaps_the_program_and_keeps_a_backup(self, tmp_path):
        exe, pending = tmp_path / "SFG_Processor.exe", tmp_path / "SFG_Processor.download"
        exe.write_bytes(b"OLD")
        pending.write_bytes(b"NEW")
        backup = _swap_update(str(exe), str(pending))
        assert exe.read_bytes() == b"NEW" and not pending.exists()
        assert os.path.basename(backup) == "SFG_Processor.old.exe"
        assert open(backup, "rb").read() == b"OLD"

    def test_install_puts_the_working_program_back_if_it_fails(self, tmp_path, monkeypatch):
        exe, pending = tmp_path / "SFG_Processor.exe", tmp_path / "SFG_Processor.download"
        exe.write_bytes(b"OLD")
        pending.write_bytes(b"NEW")
        real_replace = os.replace

        def flaky(src, dst):
            if os.path.abspath(src) == str(pending):
                raise OSError("locked")
            return real_replace(src, dst)

        monkeypatch.setattr(sfg_app.os, "replace", flaky)
        with pytest.raises(OSError):
            _swap_update(str(exe), str(pending))
        assert exe.read_bytes() == b"OLD"

    def test_leftovers_of_a_finished_update_are_removed_at_startup(self, tmp_path, monkeypatch):
        exe = tmp_path / "SFG_Processor.exe"
        exe.write_bytes(b"NEW")
        (tmp_path / "SFG_Processor.old.exe").write_bytes(b"OLD")
        (tmp_path / "SFG_Processor.download").write_bytes(b"partial")
        monkeypatch.setattr(sfg_app, "_self_exe", lambda: str(exe))
        _remove_update_leftovers()
        assert exe.read_bytes() == b"NEW"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["SFG_Processor.exe"]

    def test_leftover_backup_is_retried_while_the_old_program_is_still_exiting(self, tmp_path, monkeypatch):
        """Seen for real in the packaged app: the previous instance was still
        cleaning up its temp files, so its renamed program stayed locked."""
        exe, backup = tmp_path / "SFG_Processor.exe", tmp_path / "SFG_Processor.old.exe"
        exe.write_bytes(b"NEW")
        backup.write_bytes(b"OLD")
        monkeypatch.setattr(sfg_app, "_self_exe", lambda: str(exe))
        monkeypatch.setattr(sfg_app.time, "sleep", lambda seconds: None)
        real_remove = sfg_app._remove
        locked = {"tries": 2}

        def stubborn(path):                            # "file in use" for the first tries
            if path and path.endswith(".old.exe") and locked["tries"] > 0:
                locked["tries"] -= 1
                return
            real_remove(path)

        monkeypatch.setattr(sfg_app, "_remove", stubborn)
        sfg_app._cleanup_update_leftovers()
        assert not backup.exists() and exe.read_bytes() == b"NEW"
        assert locked["tries"] == 0                    # only the retries got it removed

    def test_relaunch_starts_the_program_directly(self, monkeypatch):
        """No shell is involved. (A quoted path passed through `cmd /c` once came
        out as `start \\"\\" …`, which the interpreter cannot parse — so after an
        update the program closed and never came back.) The exit thread is
        captured here, not run."""
        import subprocess
        import sys
        started, threads = [], []

        class NoThread:                                # captures the exit thread instead of running it
            def __init__(self, target=None, daemon=False):
                threads.append((target, daemon))

            def start(self):
                pass

        monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: started.append((args, kw)))
        monkeypatch.setattr(threading, "Thread", NoThread)
        # what the running program of a single-file build carries in its environment
        for key, value in {"_MEIPASS2": "C:/Temp/_MEIold", "_PYI_PARENT_PROCESS_LEVEL": "1",
                           "_PYI_ARCHIVE_FILE": "C:/Temp/_MEIold/SFG_Processor.exe",
                           "_PYI_APPLICATION_HOME_DIR": "C:/Temp/_MEIold"}.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("SFG_KEEP_ME", "yes")
        exe = "C:\\Users\\Li Jia\\应用 with spaces\\SFG Processor\\SFG_Processor.exe"
        sfg_app._relaunch_and_exit(exe)
        (args, kw), = started
        assert args == [exe]                           # the program itself: no cmd, no quoting
        assert kw["cwd"] == os.path.dirname(exe)
        env = kw["env"]
        # Inherited, these tell the new program "your files are already unpacked
        # over there" — it then runs from the OLD program's temp folder and dies
        # when that is cleaned up. Seen for real in the packaged app.
        assert not {k: v for k, v in env.items() if k.startswith(("_MEIPASS", "_PYI_"))}
        assert env["SFG_KEEP_ME"] == "yes" and env[sfg_app.PREVIOUS_PID_VAR].isdigit()
        ((target, daemon),) = threads
        assert daemon is True and target.__name__ == "_quit"

    def test_new_instance_waits_for_the_previous_one_to_exit(self):
        """The program started by an update first waits until the old one is gone."""
        import subprocess
        import sys
        short = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.6)"])
        t0 = time.time()
        assert sfg_app._wait_for_process(short.pid, timeout=10) is True
        assert 0.2 < time.time() - t0 < 8              # it really waited for the exit
        assert sfg_app._wait_for_process(999_999) is True     # no such process: nothing to wait for
        long = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            t0 = time.time()
            assert sfg_app._wait_for_process(long.pid, timeout=0.3) is False
            assert time.time() - t0 < 5                # gives up after the timeout
        finally:
            long.kill()
            long.wait()
