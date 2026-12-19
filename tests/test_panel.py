import base64
import os
import subprocess
import tempfile

from observice import panel
from observice.panel import _nmcli_fields, authorized, check_updates, parse_config, parse_log


def _basic(password: str) -> str:
    return "Basic " + base64.b64encode(f"any:{password}".encode()).decode()


def test_parse_config_accepts_valid_and_rejects_bad_types():
    config = parse_config({"motion": {"min_area_percent": 2, "enabled": False}, "discord": {"listening_users": [1, 2]}})
    assert config.motion.min_area_percent == 2 and config.motion.enabled is False
    assert config.camera.width == 1280  # missing fields keep defaults

    for bad in (
        {"motion": {"enabled": "yes"}},
        {"camera": {"width": True}},
        {"camera": {"rtsp_port": 1.5}},
        {"discord": {"listening_users": ["x"]}},
        {"camera": {"nope": 1}},
        {"camera": {"rotation": 45}},  # not one of the options
        {"motion": {"quiet_seconds": 0}},  # below min
        {"panel": {"preview_quality": 101}},  # above max
        {"nope": {}},
        [],
    ):
        try:
            parse_config(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_authorized():
    assert authorized(None, "")  # no password configured = open
    assert authorized(_basic("s3cret"), "s3cret")
    assert not authorized(_basic("wrong"), "s3cret")
    assert not authorized(None, "s3cret")
    assert not authorized("Basic !!!notbase64", "s3cret")


def test_check_updates_follows_release_tags():
    def git(*args, cwd):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)

    with tempfile.TemporaryDirectory() as tmp:
        origin, clone = f"{tmp}/origin", f"{tmp}/clone"
        git("init", "-q", origin, cwd=tmp)
        git("commit", "-q", "--allow-empty", "-m", "one", cwd=origin)
        git("tag", "v0.9.0", cwd=origin)
        git("commit", "-q", "--allow-empty", "-m", "two", cwd=origin)
        git("tag", "v0.10.0", cwd=origin)  # version sort, not string sort
        git("clone", "-q", origin, clone, cwd=tmp)
        git("checkout", "-q", "v0.9.0", cwd=clone)

        cwd = os.getcwd()
        os.chdir(clone)
        try:
            r = check_updates()
            assert r["ok"] and r["latest"] == "v0.10.0" and r["current"] == "v0.9.0" and r["available"], r

            # Cloned from GitHub: a tag is only offered once its release is published, not as a draft.
            def github(releases):
                class Response:
                    raise_for_status = staticmethod(lambda: None)
                    json = staticmethod(lambda: releases)
                panel.github_repo = lambda: "owner/repo"
                panel.requests.get = lambda *a, **kw: Response()

            real = panel.github_repo, panel.requests.get
            try:
                release = {"tag_name": "v0.10.0", "name": "", "body": "notes", "published_at": None, "draft": True}
                github([release])
                r = check_updates()
                assert r["ok"] and not r["available"] and r["latest"] == "v0.9.0" and r["releases"] == [], r
                github([{**release, "draft": False}])
                r = check_updates()
                assert r["available"] and r["latest"] == "v0.10.0" and r["releases"][0]["notes"] == "notes", r
            finally:
                panel.github_repo, panel.requests.get = real
            git("commit", "-q", "--allow-empty", "-m", "three", cwd=origin)  # main ahead of newest tag
            git("pull", "-q", "origin", "HEAD", cwd=clone)
            r = check_updates()
            assert r["ok"] and not r["available"], r  # never offers a downgrade
        finally:
            os.chdir(cwd)


def test_parse_log_groups_tracebacks():
    entries = parse_log(
        "2026-11-28 16:14:52,382 - observice - INFO - RTSP stream ready\n"
        "2026-11-28 16:15:00,001 - observice - ERROR - Could not write clip\n"
        "Traceback (most recent call last):\n"
        '  File "x.py", line 1\n'
        "ValueError: boom\n"
    )
    assert [e["level"] for e in entries] == ["INFO", "ERROR"]
    assert entries[0] == {"time": "2026-11-28 16:14:52", "level": "INFO", "message": "RTSP stream ready"}
    assert entries[1]["message"].endswith("ValueError: boom")


def test_wifi_networks_parsing():
    assert _nmcli_fields(r"Cafe\: Gast:57:WPA2:wlan1") == ["Cafe: Gast", "57", "WPA2", "wlan1"]
    original = panel.run
    panel.run = lambda *cmd, **kw: (True, "HomeNet:49:WPA2:wlan0\nHomeNet:60:WPA2:wlan1\nHomeNet:30:WPA2:wlan1\n:40:WPA2:wlan1\nOpen:70::wlan1")
    try:
        networks = panel.wifi_networks()
    finally:
        panel.run = original
    assert [n["ssid"] for n in networks] == ["Open", "HomeNet"]  # strongest first, hidden SSIDs skipped
    assert networks[1] == {"ssid": "HomeNet", "secure": True, "signal": {"wlan0": 49, "wlan1": 60}}
    assert networks[0]["secure"] is False


if __name__ == "__main__":
    test_parse_config_accepts_valid_and_rejects_bad_types()
    test_authorized()
    test_check_updates_follows_release_tags()
    test_parse_log_groups_tracebacks()
    test_wifi_networks_parsing()
    print("ok")


def test_live_frame_falls_back_to_no_feed_when_stale_or_missing(tmp_path, monkeypatch):
    frame = tmp_path / "live.jpg"
    monkeypatch.setattr(panel, "LIVE_FRAME_PATH", frame)
    no_feed = panel.NO_FEED_PATH.read_bytes()
    assert panel.live_frame() == no_feed  # camera service not running

    frame.write_bytes(b"jpeg")
    assert panel.live_frame() == b"jpeg"

    old = frame.stat().st_mtime - panel.LIVE_FRAME_MAX_AGE - 1
    os.utime(frame, (old, old))
    assert panel.live_frame() == no_feed  # camera stopped delivering


def test_rtsp_viewers_empty_when_camera_service_stopped(tmp_path, monkeypatch):
    path = tmp_path / "viewers.json"
    monkeypatch.setattr(panel, "RTSP_VIEWERS_PATH", path)
    assert panel.rtsp_viewers() == []

    path.write_text('[{"ip": "10.0.0.2"}]')
    assert panel.rtsp_viewers() == [{"ip": "10.0.0.2"}]

    old = path.stat().st_mtime - panel.LIVE_FRAME_MAX_AGE - 1
    os.utime(path, (old, old))
    assert panel.rtsp_viewers() == []  # left over from a stopped camera service


def test_panel_password_follows_the_config_file(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(panel, "CONFIG_PATH", path)
    assert panel.panel_password() == ""  # no config yet = open
    path.write_text("panel: {password: one}")
    assert panel.panel_password() == "one"
    path.write_text("panel: {password: two}")
    os.utime(path, ns=(1, 1))  # both writes can land in the same clock tick
    assert panel.panel_password() == "two"


def test_keep_alive_serves_several_requests_on_one_connection(tmp_path, monkeypatch):
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    monkeypatch.setattr(panel, "CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr(panel, "LIVE_FRAME_PATH", tmp_path / "live.jpg")
    server = ThreadingHTTPServer(("127.0.0.1", 0), panel.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.request("GET", "/live.jpg")
        first = conn.getresponse()
        assert first.status == 200 and first.read() == panel.NO_FEED_PATH.read_bytes()
        sock = conn.sock
        conn.request("GET", "/live.jpg", headers={"If-None-Match": first.headers["ETag"]})
        second = conn.getresponse()
        assert second.status == 304 and second.read() == b""
        # A rejected POST must not leave its body in the connection for the next request to trip over.
        conn.request("POST", "/api/restart", body=b'{"x": 1}')
        assert conn.getresponse().read() == b"missing X-Observice header"
        conn.request("GET", "/nope")
        last = conn.getresponse()
        assert last.status == 404 and last.read() == b"not found"
        assert conn.sock is sock  # same connection throughout
    finally:
        server.shutdown()
        server.server_close()
