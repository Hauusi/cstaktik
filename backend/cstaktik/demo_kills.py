"""Alle eigenen Kills aus einer Demo als Video, aufgenommen auf dem eigenen PC mit CS Demo Manager (CSDM).

Der Server kann CS2 nicht rendern (keine Grafikkarte, kein Windows, kein Steam). CSDM (Open Source, ab 3.21) hat
dafür eine Kommandozeile (`csdm.cmd` im Installationsordner, geprüft im Quellcode, Tag v3.21.1):
- `csdm analyze <demo>`: Demo in die CSDM-Datenbank aufnehmen (bereits analysierte werden übersprungen),
- `csdm video <demo> --mode player --steamids <id> --event kills`: je Kill eine Sequenz (Start x s vor dem Kill,
  Ende y s danach; Kills unter 10 s Abstand landen in einer Sequenz), `--concatenate-sequences` = ein Video,
  ohne `--output` im Ordner der Demo. Braucht HLAE und FFmpeg (in CSDM installierbar), Steam an, FACEIT-Anticheat aus.

`script(steamid)` baut eine Windows-Datei (.cmd): Demo auf die Datei ziehen, beide Schritte laufen nacheinander.
Nur ASCII im Skript (cmd zeigt Umlaute je nach Codepage falsch).
"""

from __future__ import annotations

import re

BEFORE_S, AFTER_S = 3, 2  # Sekunden vor/nach dem Kill: genug Anlauf für den Clip-Schnitt danach
CSDM_DIRS = (r"%LOCALAPPDATA%\Programs\cs-demo-manager", r"%ProgramFiles%\CS Demo Manager")


def script(steamid: str) -> str:
    """Windows-Skript für die Kills dieses Spielers. Zeilenende CRLF (cmd)."""
    if not re.fullmatch(r"\d{17}", steamid or ""):
        raise ValueError("SteamID64 mit 17 Ziffern erwartet.")
    find = [f'if not defined CSDM if exist "{d}\\csdm.cmd" set "CSDM={d}\\csdm.cmd"' for d in CSDM_DIRS]
    lines = [
        "@echo off",
        "setlocal",
        "rem cstaktik: alle eigenen Kills aus einer CS2-Demo als Video (mit CS Demo Manager).",
        "rem Benutzung: eine .dem-Datei auf diese Datei ziehen.",
        f'set "STEAMID={steamid}"',
        "rem Wird CS Demo Manager nicht gefunden: vollen Pfad zu csdm.cmd in der naechsten Zeile eintragen, z. B.",
        'rem set "CSDM=D:\\Programme\\CS Demo Manager\\csdm.cmd"',
        'set "CSDM="',
        *find,
        "if not defined CSDM (",
        "  echo CS Demo Manager nicht gefunden.",
        '  echo Rechtsklick auf die Verknuepfung von CS Demo Manager, "Dateipfad oeffnen".',
        "  echo Dort liegt csdm.cmd. Den vollen Pfad oben in dieser Datei bei set CSDM= eintragen.",
        "  pause",
        "  exit /b 1",
        ")",
        'if "%~1"=="" (',
        "  echo Zieh eine .dem-Datei auf diese Datei.",
        "  pause",
        "  exit /b 1",
        ")",
        'if /i not "%~x1"==".dem" (',
        "  echo Das ist keine .dem-Datei.",
        "  pause",
        "  exit /b 1",
        ")",
        "echo Vorher: Steam an, FACEIT-Anticheat aus, in CS Demo Manager HLAE und FFmpeg installiert.",
        "echo.",
        "echo Schritt 1 von 2: Demo analysieren ...",
        'call "%CSDM%" analyze "%~1"',
        "if errorlevel 1 (",
        "  echo Analyse fehlgeschlagen. Meldung oben lesen.",
        "  pause",
        "  exit /b 1",
        ")",
        "echo.",
        "echo Schritt 2 von 2: Kills aufnehmen. CS2 startet, bitte nichts anklicken, bis es fertig ist.",
        f'call "%CSDM%" video "%~1" --mode player --steamids %STEAMID% --event kills '
        f"--start-seconds-before {BEFORE_S} --end-seconds-after {AFTER_S} --concatenate-sequences "
        "--close-game-after-recording",
        "if errorlevel 1 (",
        "  echo Aufnahme fehlgeschlagen. Meldung oben lesen.",
        "  pause",
        "  exit /b 1",
        ")",
        "echo.",
        "echo Fertig. Das Video liegt im Ordner der Demo:",
        'echo "%~dp1"',
        "echo Das Video auf der Clips-Seite hochladen, dann schneidet cstaktik daraus den Edit.",
        'explorer "%~dp1"',
        "pause",
    ]
    return "\r\n".join(lines) + "\r\n"
