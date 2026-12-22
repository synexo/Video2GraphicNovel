"""The web app with a folder library (Flask test client; Convert needs ffmpeg)."""
import base64
import json
import shutil
import time

import pytest

flask = pytest.importorskip("flask")

from vgn.server import app as srv              # noqa: E402
from vgn.server.library import title_from_filename  # noqa: E402

from .conftest import needs_ffmpeg             # noqa: E402


@pytest.mark.parametrize("name,title,year", [
    ("Night.of.the.Living.Dead.1968.mp4", "Night of the Living Dead", 1968),
    ("Sintel (2010) [1080p].mkv", "Sintel", 2010),
    ("tears_of_steel.webm", "tears of steel", None),
])
def test_title_from_filename(name, title, year):
    assert title_from_filename(name) == (title, year)


@pytest.fixture()
def client(clip, tmp_path):
    video, srt = clip
    media = tmp_path / "media" / "Shorts"
    media.mkdir(parents=True)
    shutil.copy(video, media / "Test.Clip.2024.mp4")
    shutil.copy(srt, media / "Test.Clip.2024.en.srt")
    cfg = tmp_path / "cfg.json"
    srv.configure(str(cfg), {"library": "folders",
                             "media_folders": [str(tmp_path / "media")]},
                  log_to_file=False)
    srv.app.config["TESTING"] = True
    c = srv.app.test_client()
    tok = base64.b64encode(f"admin:{srv.CFG['password']}".encode()).decode()
    c.environ_base["HTTP_AUTHORIZATION"] = "Basic " + tok
    return c


def _post(c, url, body=None):
    return c.post(url, data=json.dumps(body or {}), content_type="application/json",
                  headers={"X-VGN-Request": "1"})


def test_auth_and_csrf(client):
    anon = srv.app.test_client()
    assert anon.get("/").status_code == 401
    assert client.get("/").status_code == 200
    r = client.post("/api/convert", data="{}", content_type="application/json")
    assert r.status_code == 403


def test_browse_search_and_bad_keys(client):
    libs = client.get("/api/libraries").get_json()["libraries"]
    assert libs and libs[0]["type"] == "movie"
    items = client.get(f"/api/browse?section={libs[0]['key']}").get_json()["items"]
    assert items[0]["label"].startswith("Test Clip")
    res = client.get("/api/search?q=test clip").get_json()["results"]
    assert len(res) == 1
    assert _post(client, "/api/convert", {"key": "../../etc/passwd"}).status_code == 400
    assert _post(client, "/api/convert", {"key": "deadbeef"}).status_code == 400
    assert client.get("/download/nope/x.pdf").status_code == 404


@needs_ffmpeg
def test_convert_job_runs_to_done(client):
    key = client.get("/api/search?q=clip").get_json()["results"][0]["key"]
    job = _post(client, "/api/convert", {"key": key, "device": "phone"}).get_json()
    deadline = time.time() + 120
    while time.time() < deadline:
        st = client.get(f"/api/status/{job['job_id']}").get_json()
        if st["state"] not in ("queued", "running"):
            break
        time.sleep(0.5)
    assert st["state"] == "done", st
    (f,) = st["files"]
    r = client.get(f"/download/{job['job_id']}/{f}")
    assert r.status_code == 200 and r.data[:4] == b"%PDF"


@needs_ffmpeg
def test_reader_serves_pages(client):
    key = client.get("/api/search?q=clip").get_json()["results"][0]["key"]
    d = _post(client, "/api/read/start",
              {"key": key, "w": 390, "h": 844, "dpr": 2, "mode": "phone"}).get_json()
    assert d["pages"] >= 1, d
    deadline = time.time() + 60
    while time.time() < deadline:
        r = client.get(f"/api/read/{d['sid']}/page/0")
        if r.status_code == 200:
            break
        time.sleep(0.5)
    assert r.status_code == 200 and r.data[:2] == b"\xff\xd8"
    assert _post(client, f"/api/read/{d['sid']}/close").status_code == 200
