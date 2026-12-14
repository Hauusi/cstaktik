"""Song einer hochgeladenen Musikdatei automatisch erkennen (Nutzer: nicht jedes Mal den Songnamen eintippen).

Reihenfolge, erster Treffer, den LRCLIB kennt, gewinnt (sonst der erste Kandidat überhaupt):
1. Angaben in der Datei (Titel/Interpret, ffprobe). Kostet nichts, geht ohne Netz.
2. Audio-Fingerabdruck über AcoustID (kostenlos für nicht-kommerzielle Nutzung, braucht einen eigenen
   Anwendungs-Schlüssel in der Umgebungsvariable ACOUSTID_API_KEY). Der Fingerabdruck (Chromaprint) rechnet ffmpeg
   selbst (Muxer "chromaprint"); gesendet werden nur Fingerabdruck und Länge, nicht die Musik.
3. Dateiname ohne YouTube-/Downloader-Zusätze ("y2mate.com - Lady Gaga - Paparazzi (Official Video).mp3").
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

ACOUSTID_URL = "https://api.acoustid.org/v2/lookup"
ACOUSTID_MIN_SCORE = 0.5
FP_SECONDS = 120  # so viel Musik geht in den Fingerabdruck (wie fpcalc)
UA = "cstaktik/1.0"

# Zusätze in Titeln und Dateinamen, die nicht zum Song gehören
_JUNK = re.compile(
    r"\b(official|offizielles?|music|musik|video|videoclip|lyrics?|lyric|audio|visuali[sz]er|hd|hq|4k|1080p|720p|"
    r"remaster(ed)?|explicit|clean|clip|mv|full|version|extended|slowed|reverb|sped up|nightcore|bass boosted|"
    r"tiktok|free download|download|mp3|320kbps|128kbps|kbps)\b", re.I)
_SITES = re.compile(r"^\s*(y2mate(\.com|\.is)?|ssstik(\.io)?|savefrom(\.net)?|ytmp3(\.cc)?|mp3juices|"
                    r"notube(\.net)?|yt1s(\.com)?|ytconverter|onlymp3|cnvmp3|tubidy|snaptik(\.app)?)"
                    r"[\s._-]*(com|net|io|app|cc)?[\s._-]*", re.I)
_GENERIC = {"music", "musik", "audio", "song", "sound", "track", "recording", "aufnahme", "voice", "neue aufnahme",
            "new recording", "whatsapp audio", "untitled", "unbenannt", "download", "file", "datei", "ton"}
_CAMERA = {"vid", "img", "aud", "rec", "ptt", "wa", "dsc", "mov", "pxl", "screenrecorder", "screen", "rpreplay"}


def _clean(text: str) -> str:
    t = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", text)  # (Official Video), [Lyrics], {HD}
    t = _JUNK.sub(" ", t)
    t = re.sub(r"\s*\b(ft|feat|featuring)\.?\s.*$", "", t, flags=re.I)  # Gastkünstler stören die Suche
    t = re.sub(r"[|•·]+", " ", t)
    t = " ".join(t.split()).strip(" -–—_.,")
    return t


def from_filename(name: str | None) -> str | None:
    """Suchtext aus dem Dateinamen, None bei nichtssagenden Namen (Zahlen, "audio_2026…", "Neue Aufnahme")."""
    if not name:
        return None
    base = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", os.path.basename(name.replace("\\", "/")))
    base = _SITES.sub("", base)
    base = re.sub(r"[_]+", " ", base)
    base = re.sub(r"(?<=\w)-(?=\w)", " ", base) if " " not in base else base  # "Lady-Gaga-Paparazzi"
    q = _clean(base)
    letters = re.sub(r"[^A-Za-zÀ-ÿ]", "", q)
    words = [w for w in re.findall(r"[A-Za-zÀ-ÿ]{2,}", q)]
    if len(letters) < 4 or q.lower() in _GENERIC or not words:
        return None
    if all(w.lower() in _GENERIC or w.lower() in _CAMERA for w in words):  # "AUD-20261214-WA0003", "VID_2026…"
        return None
    return q[:120]


def from_tags(path: str) -> str | None:
    """Titel und Interpret aus den Datei-Angaben (ID3, Vorbis, MP4)."""
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags:stream_tags", "-of", "json", path],
                           capture_output=True, text=True, timeout=20)
        data = json.loads(p.stdout or "{}")
    except Exception:  # noqa: BLE001 - kaputte Datei, kein ffprobe: kein Treffer
        return None
    tags: dict = {}
    for src in [data.get("format", {}).get("tags", {})] + [s.get("tags", {}) for s in data.get("streams", [])]:
        for k, v in (src or {}).items():
            tags.setdefault(k.lower(), str(v))
    title = _clean(tags.get("title", ""))
    artist = _clean(tags.get("artist") or tags.get("album_artist") or "")
    if len(re.sub(r"[^A-Za-zÀ-ÿ]", "", title)) < 2 or title.lower() in _GENERIC:
        return None
    if artist and artist.lower() not in title.lower():
        return f"{artist} {title}"[:120]
    return title[:120]


def fingerprint(path: str) -> tuple[str, int] | None:
    """Chromaprint-Fingerabdruck (komprimiert, Base64, wie fpcalc) und Länge in Sekunden, mit ffmpeg berechnet."""
    try:
        d = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=20).stdout.strip()
        fp = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-t", str(FP_SECONDS), "-ac", "2", "-f", "chromaprint",
                             "-fp_format", "base64", "-"], capture_output=True, timeout=120)
    except Exception:  # noqa: BLE001
        return None
    s = fp.stdout.decode("ascii", "ignore").strip()
    if fp.returncode or not s or not d:
        return None
    return s, int(round(float(d)))


def pick_acoustid(data: dict) -> str | None:
    """Bester Treffer aus der AcoustID-Antwort als Suchtext "Interpret Titel"."""
    best = None
    for r in (data or {}).get("results") or []:
        score = float(r.get("score") or 0)
        if score < ACOUSTID_MIN_SCORE:
            continue
        for rec in r.get("recordings") or []:
            title = (rec.get("title") or "").strip()
            artists = " ".join(a.get("name", "") for a in rec.get("artists") or [] if a.get("name"))
            if title and (best is None or score > best[0]):
                best = (score, f"{artists} {title}".strip())
    return best[1][:120] if best else None


def from_acoustid(path: str, key: str | None = None, timeout: float = 10.0) -> tuple[str | None, str]:
    """Song über den Audio-Fingerabdruck. Rückgabe (Suchtext oder None, Grund)."""
    key = key if key is not None else os.environ.get("ACOUSTID_API_KEY", "").strip()
    if not key:
        return None, "AcoustID nicht eingerichtet (kein ACOUSTID_API_KEY)"
    fp = fingerprint(path)
    if not fp:
        return None, "Fingerabdruck nicht berechenbar (ffmpeg ohne chromaprint?)"
    body = urllib.parse.urlencode({"client": key, "meta": "recordings", "duration": fp[1],
                                   "fingerprint": fp[0]}).encode()
    req = urllib.request.Request(ACOUSTID_URL, data=body, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:  # z. B. 400 bei falschem Schlüssel: Meldung steht im Text der Antwort
        try:
            data = json.loads(e.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None, f"AcoustID antwortet mit Fehler {e.code}"
    except Exception as e:  # noqa: BLE001 - kein Netz, Zeitüberschreitung: ohne Erkennung weiter
        return None, f"AcoustID nicht erreichbar ({type(e).__name__})"
    if data.get("status") != "ok":
        return None, f"AcoustID: {(data.get('error') or {}).get('message', 'Fehler')}"
    q = pick_acoustid(data)
    return q, ("AcoustID-Treffer" if q else "AcoustID kennt den Song nicht")


def identify(path: str, filename: str | None = None, check=None) -> tuple[str | None, str]:
    """Song erkennen. ``check(query) -> bool`` prüft einen Kandidaten (z. B. bei LRCLIB); der erste bestätigte
    gewinnt, sonst der erste Kandidat. Rückgabe (Suchtext oder None, Erklärung für die Anzeige)."""
    tried: list[tuple[str, str]] = []
    notes: list[str] = []
    q = from_tags(path)
    if q:
        tried.append((q, "Angaben in der Datei"))
        if check is None or check(q):
            return q, f"„{q}“ aus den Angaben in der Musikdatei"
    q, why = from_acoustid(path)
    if q:
        tried.append((q, "Audio-Fingerabdruck (AcoustID)"))
        if check is None or check(q):
            return q, f"„{q}“ über den Audio-Fingerabdruck (AcoustID)"
    else:
        notes.append(why)
    q = from_filename(filename)
    if q:
        tried.append((q, "Dateiname"))
        if check is None or check(q):
            return q, f"„{q}“ aus dem Dateinamen"
    if tried:
        q, src = tried[0]
        return q, f"„{q}“ aus {src} (bei LRCLIB ohne Songtext)"
    return None, "Song nicht erkannt" + (f" ({'; '.join(notes)})" if notes else "")
