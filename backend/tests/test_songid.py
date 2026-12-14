"""Song-Erkennung aus Datei-Angaben, Dateiname und AcoustID-Antwort (ohne Netz)."""

import subprocess

from cstaktik import songid


def test_filename_strips_downloader_and_video_junk():
    f = songid.from_filename
    assert f("Wham_-_Last_Christmas_Official_Video.mp3") == "Wham - Last Christmas"
    assert f("y2mate.com - Lady Gaga - Paparazzi (Official Music Video).mp3") == "Lady Gaga - Paparazzi"
    assert f("Tom Odell - Another Love [Lyrics] HD.m4a") == "Tom Odell - Another Love"
    assert f("Imagine-Dragons-Believer.mp3") == "Imagine Dragons Believer"
    assert f("Artist - Song feat. Someone.mp3") == "Artist - Song"
    for junk in ("ssstik.io_1795439050334.mp3", "AUD-20261214-WA0003.mp3", "VID_20261214_101010.mp4",
                 "audio.mp3", "Neue Aufnahme.m4a", "123.mp3", "", None):
        assert f(junk) is None, junk


def test_tags_from_file(tmp_path):
    p = tmp_path / "x.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=1", "-metadata",
                    "title=Paparazzi (Official Video)", "-metadata", "artist=Lady Gaga", str(p)], check=True)
    assert songid.from_tags(str(p)) == "Lady Gaga Paparazzi"
    q = tmp_path / "y.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=1", str(q)], check=True)
    assert songid.from_tags(str(q)) is None


def test_acoustid_pick_best_recording():
    data = {"status": "ok", "results": [
        {"score": 0.3, "recordings": [{"title": "Falsch", "artists": [{"name": "X"}]}]},
        {"score": 0.93, "recordings": [{"title": "Last Christmas", "artists": [{"name": "Wham!"}]}]},
        {"score": 0.95}]}  # Treffer ohne Aufnahme-Angaben
    assert songid.pick_acoustid(data) == "Wham! Last Christmas"
    assert songid.pick_acoustid({"status": "ok", "results": []}) is None


def test_acoustid_needs_key_and_fingerprint(tmp_path, monkeypatch):
    monkeypatch.delenv("ACOUSTID_API_KEY", raising=False)
    assert songid.from_acoustid("egal.mp3") == (None, "AcoustID nicht eingerichtet (kein ACOUSTID_API_KEY)")
    p = tmp_path / "s.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=12", str(p)], check=True)
    fp = songid.fingerprint(str(p))
    assert fp and fp[0].startswith("AQA") and fp[1] == 12


def test_identify_order_and_check(tmp_path, monkeypatch):
    p = tmp_path / "m.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=1", "-metadata",
                    "title=Unbekannt Remix", str(p)], check=True)
    monkeypatch.setattr(songid, "from_acoustid", lambda path: ("Wham! Last Christmas", "AcoustID-Treffer"))
    seen = []

    def check(q):
        seen.append(q)
        return q == "Wham! Last Christmas"

    q, why = songid.identify(str(p), "Wham_-_Last_Christmas.mp3", check=check)
    assert q == "Wham! Last Christmas" and "Fingerabdruck" in why and seen == ["Unbekannt Remix", q]
    q, why = songid.identify(str(p), "Wham_-_Last_Christmas.mp3", check=lambda q: False)
    assert q == "Unbekannt Remix" and "ohne Songtext" in why  # nichts bestätigt: erster Kandidat


def test_acoustid_reports_wrong_key(tmp_path, monkeypatch):
    import io
    import urllib.error

    p = tmp_path / "s.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=12", str(p)], check=True)

    def wrong_key(req, timeout):
        body = b'{"status": "error", "error": {"code": 4, "message": "invalid API key"}}'
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr(songid.urllib.request, "urlopen", wrong_key)
    assert songid.from_acoustid(str(p), key="falsch") == (None, "AcoustID: invalid API key")

    class Ok:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"status": "ok", "results": []}'

    monkeypatch.setattr(songid.urllib.request, "urlopen", lambda req, timeout: Ok())
    assert songid.from_acoustid(str(p), key="richtig") == (None, "AcoustID kennt den Song nicht")
