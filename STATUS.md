# cstaktik – Projektstand

Diese Datei ist die Quelle für den Stand des Projekts. Vor jeder Änderung zuerst hier lesen, nicht den Chat-Verlauf.
Nach jeder Änderung im selben Commit aktualisieren (Abschnitte "Funktionen", "Offen", "Änderungsprotokoll").

Stand: 2026-11-04 · Branches `ccr-cd3bec95-38h7uj` und `ccr-b08d5abb-e1pzde` (Server) gleich · Tests: 557 grün (`cd backend && python -m pytest -q`)

## 1. Was das Projekt ist

Selbst gehosteter CS2-Coach nach dem Match für zwei Spieler (Brüder). Demos der eigenen Matches werden
automatisch geholt, geparst und ausgewertet. Die App (PWA, am Handy) bespricht jedes Match wie ein Coach: was
passiert ist, das eine Thema, eine Abmachung fürs nächste Match, ein Kurs mit Lektionen, Pro-Taktiken und Lineups.

- Spieler: "Hausi" (Steam-Name cntoz, 76561199689755671) und Bruder (entozs, 76561199203948380).
- Ziel des Nutzers: "perfekter Coach" – ein roter Faden, ganze Sätze, ein Coach, der CS beibringt. Keine
  Ansammlung von Infos.

## 2. Feste Regeln (immer einhalten)

- Nichts erfinden: keine Koordinaten, Timings, Lineups oder Statistiken ohne Quelle in den geparsten Demo-Daten.
  Fehlen Daten, klar melden statt raten. Gilt auch für den KI-Coach (Prompt und Runden-Prüfung).
- Demos, `players.yaml`, `secret.key`, `cstaktik.db`, `data/` (außer README) werden nie committet.
- Passwörter, SSH-Schlüssel, API-Schlüssel nie im Code, im Repo oder im Chat. Den Nutzer nie danach fragen.
- Keine Umgehung von HLTV-Cloudflare, keine Tricks gegen Steam-Sicherheit (kein VPN-Trick).
- Tests schreiben nie echte Daten (conftest isoliert alle Pfade, Accounts, API-Schlüssel).
- Nur committen, wenn alle Tests grün sind. Nur auf den Branch der aktuellen Sitzung pushen (zuletzt
  `ccr-cd3bec95-38h7uj`), kein PR ohne Auftrag.
- Commit-Trailer genau so:
  ```
  Co-Authored-By: <Modell der Sitzung> <noreply@anthropic.com>
  Claude-Session: <Link der aktuellen Sitzung>
  ```
  Sonst nirgends Modellnamen (Code, Kommentare, Texte).
- Antworten an den Nutzer: Deutsch, klar, ehrlich, kurz, keine Emojis, bei Unklarheit nachfragen.

## 3. Server und Betrieb

- Hetzner, IP 62.238.39.31, Hostname PeakClip. Domain https://cs2coach.duckdns.org hinter nginx (auf demselben
  nginx läuft noch eine andere Website), Zertifikat über certbot.
- App läuft als Nutzer `cstaktik` in `/home/cstaktik/cstaktik`, systemd-Dienst `cstaktik`, auf 127.0.0.1:8000.
- Song-Erkennung per Fingerabdruck (optional): `ACOUSTID_API_KEY=...` in `/etc/cstaktik-ai.env` (eigener kostenloser Anwendungs-Schlüssel von acoustid.org, nie ins Repo/in den Chat), danach `systemctl restart cstaktik`. Ohne Schlüssel nur Datei-Angaben und Dateiname. Prüfen (als root, zeigt den Schlüssel nicht): Testton erzeugen, Env-Datei laden, `backend/.venv/bin/python -c "from cstaktik import songid; print(songid.from_acoustid('/tmp/acoustid-test.wav'))"`; "AcoustID kennt den Song nicht" = Schlüssel gültig. Läuft er im Dienst: `tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value cstaktik)/environ | grep -c '^ACOUSTID_API_KEY='` (1 = ja).
- KI-Schlüssel: `/etc/cstaktik-ai.env` (`ANTHROPIC_API_KEY=...`, chmod 600), eingebunden per Drop-in
  `/etc/systemd/system/cstaktik.service.d/ai.conf` mit `EnvironmentFile=`.
- Root-git meldet "dubious ownership": git immer mit `runuser -u cstaktik --`.

Befehle für den Nutzer (als root):
- Normal: `cd /home/cstaktik/cstaktik && runuser -u cstaktik -- git pull && systemctl restart cstaktik`
- Mit Neuberechnung (neue Felder im Verlauf, Reports neu bauen):
  `cd /home/cstaktik/cstaktik && runuser -u cstaktik -- git pull && cd backend && runuser -u cstaktik -- .venv/bin/cstaktik pro-update && systemctl restart cstaktik`
- Neue Abhängigkeiten zusätzlich: `runuser -u cstaktik -- backend/.venv/bin/pip install -q -e backend`
  (bisher nachträglich dazugekommen: cryptography, zstandard, anthropic).

Automatischer Download (Valve-Matches): Docker-Container `cs-demo-downloader` (claabs, MIT), Bot-Account
"Hausii1995", Image fest auf `@sha256:4f8346bc...`, eigene korrigierte `steam-gc.js` aus
`backend/cstaktik/vendor/cs_demo_downloader/` wird hineingelegt (GC-Anmeldung, 30 s Warten nicht fatal,
requestGame alle 10 s bis 90 s). Läuft alle 20 Minuten. QR- und Passwort-Login mit dem eigenen Account wurden
entfernt (Steam blockte). FACEIT-Demos (.dem.zst) werden beim Upload entpackt.

## 4. Technik

- Python 3.13, FastAPI + Jinja2, awpy 2.0.2 / demoparser2, pydantic, SQLite (Accounts), PWA mit Service Worker
  und Web Push (RFC 8291/8292, `notify.py`). KI: offizielles `anthropic`-SDK (1.x).
- Paket: `backend/cstaktik`, Tests: `backend/tests` (pytest, `synth.py` baut synthetische Matches).
- Daten (`backend/data/`, gitignored): `demos_raw/`, `cache/` (geparste Matches, `CACHE_SCHEMA` 16 = mit Assists),
  `history/` (ein JSON je Match), `reports/` (HTML je Match), `pro/`, `pro_demos/`, `maps/`, `icons/`, `fonts/`,
  `autodl/`, `ai/` (KI-Gespräche, Notizen, Kosten), `drills/` (Plan, Entscheidungen, Sessions, Warm-ups je Spieler), `coaching.json`, `goals.json`, `cstaktik.db`, `secret.key`.
- Konfiguration: `backend/cstaktik/config/rules.yaml` (Abschnitte parser, report, rules, utility_cmp, mapbook,
  situation, coach, goals, course, mechanics, faceit, playbook, ai), `players.yaml` (gitignored, Vorlage
  `players.example.yaml`).
- Sichtbarkeit: Mit Accounts sieht jeder eingeloggte Nutzer nur Matches, in denen seine SteamID mitspielte
  (`_visible`, `_me()`, `_mine()`). Ohne Accounts alles. POSTs prüfen die Herkunft (Origin/Referer).

### Ablauf einer Demo (`pipeline.run`)
Demo (auch .bz2/.gz/.zst/.zip/.rar) -> `parser/awpy_adapter.py` -> `MatchData` (`model.py`, gecacht) ->
Regeln (`rules/`) + Coach (`coach.py`, `coach_voice.py`, `situation.py`, `duels.py`, `impact.py` ...) ->
`history.summarize` (Verlauf-Eintrag) -> Ziele/Kurs-Auftrag (`goals.py`, `coaching.py`, `course.py`) ->
Report-HTML (`report/render.py`) -> Push-Nachricht.

### Wichtige Felder im Verlauf-Eintrag (`history.summarize`)
players (K/D, ADR, Opening, Utility-Zähler), score_by, by_round [Runde, Seite, gewonnen, Kills, gestorben,
Schaden], lessons {sid: {lektion: anzahl}}, scenes (Tod-Szenen mit happened/next/frame/snap und clip =
Wiederholung der letzten Sekunden mit `dec` = Entscheidungsmoment, siehe scene_clip.py), moments (beste
Momente, die zwei besten je Spieler mit clip), duel_stats, mech,
util_stats, nade_eff (Granaten-Wirkung), board (Scoreboard-Rohzahlen für Stats), impact, moments, clutch, plays/ct_plays (Taktiken), timeline, deaths,
duo (zusammen/getrennt, Trades je SteamID, ab diesem Update; ältere Matches nach Neuberechnung), focus_check (Auftrag-Check), goal_check, lead/lead_by (das eine Thema je Spieler).

## 5. Module (backend/cstaktik)

| Modul | Zweck |
|---|---|
| api.py | FastAPI-App, alle Seiten und Endpunkte (siehe Abschnitt 6) |
| pipeline.py | Gemeinsamer Ablauf CLI/Web, Pfade (DATA_DIR, AI_DIR ...), Neuberechnung `rerender_reports` |
| cli.py | `cstaktik` analyze, players, maps, pro, diagnose, check-spotted, pro-update, faceit-test, faceit-sync, icons, progress, user, steam-sync, https-adresse, serve |
| parser/awpy_adapter.py, parser/loader.py | Einzige Stelle mit awpy; MatchData <-> JSON |
| model.py | Datenmodell (Kill, Damage, Blind, GrenadeThrow, UtilityArea, Duel, Round ...) |
| rules/ | Einzelregeln: death_review, untraded_death, unused_utility, entry_deaths, no_damage_death, repeated_death_spot, economy, positives |
| coach.py, coach_voice.py | Diagnose und Coach-Ansagen je Tod, Lektions-IDs (`LESSONS`) |
| situation.py, duels.py, impact.py, clutch.py, mechanics.py, stats.py, tilt.py (summary über Matches, match_facts je Match, progress) | Lagebild/Gewinnchance, Duell-Werte, Win Probability Added, Clutches, Mechanik, Statistik, Tilt |
| scene_clip.py | Szenen-Clip je Tod: Positionen aller Spieler bis 8 s (max. 12 s) davor bis 1 s danach, Kills, Smokes/Molotovs/Flashes; Weltkoordinaten, Zeit relativ zum Tod |
| academy.py, academy_texts.py | CS-Wissen: 11 Bereiche (`AREAS`), 47 Themen (`TOPICS`) mit Kernsatz, Erklärung, Beispiel in Schritten, Fehlern, Übung, Schlüsselwort, Frage für die eigene Demo, Wissens-Check; `answer` (Abstände 1/3/7/21 Tage, falsch = morgen), `due` (falsche zuerst, neue nur aus gelesenen Themen oder der aktuellen Lektion, Bereiche gemischt), `overview`, `related` (Lektion -> Themen), `mine` ("Bei dir": Kennzahlen aus dem Spielerprofil laut `MEASURES`, Stand der verwandten Lektionen, bis 2 eigene Szenen, T/CT-Siegquote laut `SIDE_TOPICS`). Lernstand in data/drills/<sid>.json unter `quiz` und `read` |
| drills.py | Coaching-Session und Warm-up: Wenn-dann-Plan mit Hindernis (set_plan, plan_before), Selbsteinschätzung (attach_check, rate_plan), Plan-Verlauf mit gemessenen Fehlern gegen das Auftragsziel (plan_log), Begründung je Entscheidung (record reason/cue_ok), Tilt-Check (set_tilt, tilt_state: Gefühl je Match, Reset an/aus), Entscheidungen (record), fällige Szenen mit Abständen 1/3/7/21 Tage und gemischten Lektionen (due), erledigte Sessions, Warm-up-Serie |
| evening.py | Spielabend: Rating je Match-Nummer des Tages (curve), Rat "Pause nach k Matches" erst ab 3 Tagen mit 2+ Matches und Abfall >= 0,10; index_today |
| coach_memory.py | Gedächtnis für Entscheidungen: je Lage (Unterzahl/Überzahl/gleich) häufigste Wahl, wie oft wie die Pros, Treffer bei „worauf es ankam“; erst ab 5 Szenen je Lage. In Session (Schritt „muster“) und Warm-up |
| coach_story.py | Der Coach spricht, ohne KI: Eröffnung (Ergebnis, Rating gegen Schnitt), Rückblick auf den Plan (gemessen), das eine Muster mit Belegen (Runden, verlorene, Seite, Ort, Abstand zum Mitspieler, Granaten in der Tasche, Vergleich mit deinen Matches davor), Weg seit Lektionsstart (Gedächtnis), Ansage zur Szene, Plan, Übung, was im nächsten Match geprüft wird; `home_message` für die Startseite, `milestones` (Lektion geschafft, Rückfall, neues Thema, bestes Rating seit ≥5 Matches, Warm-up-Serie 3/7/14/30), `pick` (Formulierungen je Match abwechselnd), `map_brief` (Ansprache oben im Briefing: Bilanz auf der Map, T/CT, häufigster Fehler, häufigster Todesort, Abmachungen, Schlüsselwort). Keine „pro 10 Runden“ in Sätzen, nur Anzahl in Runden |
| duo.py | Gemeinsame Abmachung (`PLANS`, `get_plan`/`set_plan` in data/drills/duo_<a>_<b>.json, `recommend` aus den Duo-Zahlen, `plan_check` seit der Abmachung, `partner`); Duo über die letzten 10 Matches mit demselben Partner: Runden zusammen/getrennt mit Siegquote, Anteil zusammen, Ø Abstand, gegenseitige Trades, erste Tode; Aussage erst ab 20 Runden je Gruppe und 10 Punkten Abstand. Daten je Match: `h["duo"]` (coach.duo mit `sids`, `trades_by`, `first_by`), nur bei genau zwei Fokus-Spielern |
| notify.py (Ergänzung) | `_pause_line`: Push nach dem Match mit Pausen-Hinweis, wenn dieses Match das k-te des Tages ist und die eigene Spielabend-Kurve danach deutlich sinkt |
| memeclip.py | Prototyp Meme-Clip (eigener Bereich, noch ohne Seite): eigene Kills im hochgeladenen Video über den roten Killfeed-Rahmen finden (`detect`, `kills_from_counts`), Schnittplan (`plan`: Anlauf normal ohne Zoom; `hit` = Zoom schlägt kurz vor dem Kill zu, Kill läuft in Zeitlupe 0,4x aus, Zähler/Killfeed/Sound genau im Kill-Moment; `hold` nur am Ende mit Summe; Totzeit fällt weg; kein Wackeln, kein langsamer Zoom), Aufbau: Spielbild als Quadrat in der Mitte auf unscharfem Hintergrund, Killfeed darüber, Zähler darunter (`_vf`), Rendern mit ffmpeg ins Hochformat 1080x1920 (`make`). Aufruf: `python -m cstaktik.memeclip clip.mp4 out.mp4`. Sound selbst erzeugt, keine KI |
| demo_kills.py | Alle eigenen Kills aus einer Demo als Video, auf dem eigenen Windows-PC mit CS Demo Manager (CSDM, Kommandozeile `csdm.cmd`, geprüft im Quellcode v3.21.1): `script(steamid)` baut eine .cmd-Datei (Demo draufziehen → `csdm analyze`, dann `csdm video --mode player --steamids <id> --event kills --start-seconds-before 3 --end-seconds-after 2 --concatenate-sequences --close-game-after-recording`, Video im Ordner der Demo). Sucht csdm.cmd unter %LOCALAPPDATA%\Programs\cs-demo-manager und %ProgramFiles%\CS Demo Manager, sonst Pfad von Hand eintragen. Nur ASCII, CRLF |
| memeclip.py (Stil, Ton) | `make_beat(style="hart"|"clean")`. Hart: nach dem Drop Treffer-Puls auf jedem Kill-Schuss (`punch_times`/`punch_vf`: Zoom +4,5 % mit 85 ms Abklingzeit, Helligkeit +0,08, Farbversatz 7/3 px bis 45/100 ms; am Drop doppelt) und Tempo-Schub nach dem letzten Kill eines Stücks (`plan_push`/`push_pts`: 0,3 s nach dem Kill-Schuss echtes Tempo, dann in 0,12 s auf bis 1,8x bis zum Schnitt; Stücklänge und Beat bleiben, nur so viel Schub wie Material im Clip ist, ohne Stellen späterer Stücke desselben Clips; Spielton blendet dort aus). Ton für beide Stile (`sfx_wave`, `music_gain`): Whoosh an jedem Wisch-Übergang, Riser nur über einen Takt in den Drop, keine Atempause vor dem Drop mehr (`DROP_GAP_MAX` 0, siehe Protokoll 2026-12-15), großer Schlag auf dem Drop, kleiner auf jedem Kill; Musik beim Kill nur 30 % für 0,25 s leiser (vorher 60 % für ~0,8 s), bei Schüssen 25 % |
| memeclip.py (Text-Effekte) | Nach dem Vorbild-Clip (Branch `clipper-neu`, Schalter `TEXT_FX`): `word_fx` je Wort der Textspur: "zoom" = letztes flaches Wort vor dem Drop + höchstens ein Schlagwort (`HYPE_WORDS`, z. B. GO), max. `ZOOM_MAX` 2, nie zwei direkt hintereinander: fliegt in 0,16 s von 1,9-fach grau mit Zoom-Unschärfe herein, 0,12 s später rot; "echo" = Ausrufe (`ECHO_WORDS`: whoa, oh, yeah …), direkt wiederholtes Wort oder ≥ 0,8 s gezogen, nur wenn das Wort ≥ 0,35 s steht: alle 0,16 s lösen sich hohle Kopien in der Echo-Farbe nach oben und unten und verblassen (`_fx_frame`, `_echo_ghost`); kein Farbwechsel (FLICKER) bei Effekt-Wörtern. Untertitel (seit 2026-12-15 aus, `SUBTITLES` False, siehe Protokoll): `sub_lines` machte aus schnellen Zeilen vor dem Drop (mind. 4 Wörter, < 0,32 s je Wort, Zeilenende aus dem Songtext) eine kleine Serifen-Zeile (Libre Baskerville Bold, OFL, 50 px, sonst zwei Reihen/kleiner), Schreibweise wie gesungen (`printable(upper=False)`), baut sich beim Singen auf (aktuelles Wort Buchstabe für Buchstabe), eigene Spur `render_sub_track`, im Hochformat unter dem Spielbild (`sub_y`), quer im unteren Drittel; Wand-Wörter der Zeile bleiben an der Wand. Live-Vorschau zeigt die Zeile klein (`preview_words`). |
| memeclip.py (Profi-Durchgang 2026-12-15) | Branch `clipper-neu`, je Punkt am Nutzer-Clip gemessen: nach dem Drop lange Zeilen in Abschnitte bis `EMPH_SPAN_S` 2,5 s geteilt, je Abschnitt ein betontes Wort (mind. `EMPH_GAP_S` 1 s Abstand); `filler()` erkennt Kurzformen (it's, 'bout = about, 'cause, ya, gonna …) als Füllwörter; gelbe betonte Wörter mit engem dunklen Rand (`EMPH_EDGE`, Kante auf Sand 1,6-1,9:1 -> 4,7-5,5:1); Ton: `level_mix` statt reinem `level_chain`: Limiter 4-fach überabgetastet (True Peak), Start −2 dBFS (`LIMIT_DB`), AAC 256k (`AUDIO_RATE`); probeweise kodiert und gemessen (`true_peak`), über `TP_MAX` −1 dBTP wird die Grenze um den Überschuss gesenkt (bis 3 Versuche). `wall_text.viewmodel_mask`: Nahes, das vom oberen Bildrand bis in den Textbereich reicht, ist Wand, keine Waffe. Zweiter Durchgang (Clip 101426): Drop bleibt an der Hook (Schlag-Rundung `on_beat` zurückgenommen, siehe Protokoll); `printable` zeigt große Wörter ohne Komma/Punkt/Semikolon/Doppelpunkt am Wortende (Untertitel unverändert). |
| songid.py | Song der hochgeladenen Musik erkennen, wenn kein Songname eingetippt ist (`clips.detect_song`): 1. Datei-Angaben Titel/Interpret (ffprobe), 2. Audio-Fingerabdruck über AcoustID (Chromaprint per ffmpeg-Muxer `chromaprint`, gesendet nur Fingerabdruck + Länge; nur mit `ACOUSTID_API_KEY`, kostenlos für nicht-kommerzielle Nutzung), 3. Dateiname ohne Downloader-/Video-Zusätze. Erster Kandidat, den LRCLIB mit Zeitstempeln kennt, gewinnt, sonst der erste. Ergebnis im Auftrag (`song_auto`, `song_found`), danach weiter wie mit eingetipptem Song (Deezer-Hook, LRCLIB-Text) |
| tools/clipbench.py (Testbank) | Branch `clipper-neu`, kein Teil der App und nicht in pytest. Schneidet mit echten Spielclips und den Deezer-Hörproben von 30 Songs (Tempi, Rap/Pop/EDM, Deutsch/Spanisch) komplette Edits über `make_beat` wie auf dem Server (Songname, Drop auf einem Zeilenanfang ~10 s in der Hörprobe, vor dem in den 8 s davor gesungen wird, Musik 8 s davor; Hörprobe über LRCLIB + Erkennung an ihre Stelle im Song gelegt, Datei so lang wie der Song). Misst: Abdeckung = Anteil der Gesangszeit im Text-Teil mit großem Wort (Pegel der getrennten Gesangsspur, ohne Erkennung). Sync, Text-Treffer und stehen gebliebene Wörter gegen eine zweite Erkennung ohne Songtext-Vorgabe; deren Wortzeiten streuen 0,1-0,3 s (Song 1: dort sagt sie bis 0,34 s, am Nutzer-Clip Bild für Bild 0-0,07 s gemessen), darum zählt beim Sync nur ein grober Fehler über 0,5 s (falsche oder verschobene Zeile), erkannte Wörter über 1 s Länge zählen nicht (kleben am Abschnittsbeginn). Gesangseinsätze nach Stille gab es in Song 0-2 fast keine, taugen nicht als Sync-Maß. Weiter: Einblendungen unter 0,15 s (unter 5 Bildern), Satzzeichen, Untertitel, True Peak, Ton-Lücken. Grenzen in `LIMITS`. Braucht Netz zu api.deezer.com, cdnt-preview.dzcdn.net, lrclib.net, huggingface.co + us.aws.cdn.hf.co (Cloud-Umgebung "cstaktik"). Daten in `data/bench/` (gitignored). Aufruf: `python tools/clipbench.py --clips <mp4> ...` |