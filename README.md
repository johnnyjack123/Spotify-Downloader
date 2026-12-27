<div align="center">

# Spotify to Local Music Library

**[🇩🇪 Deutsch](#deutsch) | [🇬🇧 English](#english)**

</div>

---

<a id="deutsch"></a>

## Deutsch

Ein kleiner Server mit Weboberfläche (läuft in Docker, z. B. auf einem Raspberry Pi), der deine Spotify-Playlists, „Liked Songs“ und Alben als lokale Musikbibliothek spiegelt, z. B. für Navidrome. Die Audiodateien werden über die ISRC (die eindeutige ID der Aufnahme) auf YouTube Music gesucht und mit vollständigen Metadaten, Cover, Genres und Lyrics versehen. Zusätzlich kannst du **gerippte CDs importieren**: Sie ersetzen die YouTube-Versionen, Cover und Metadaten von Spotify bleiben erhalten.

### Features

- **Weboberfläche mit Login**, Live-Fortschritt aller Aufträge
- **Hinzufügen** von Songs, Alben, Playlists und Liked Songs per Spotify-Link, einmalig oder als **Abo**
- **Automatischer Abgleich** der Abos in einem einstellbaren Intervall
- **Bibliothek als Explorer:** Ordnerbaum wie auf der Platte, pro Song sichtbar, ob er von **CD** oder **YouTube** stammt, mit Abspielfunktion
- **CD-Import** per Drag & Drop im Browser:
  - erkennt das Album über Barcode, ISRC oder Suche
  - zeigt eine Zuordnungstabelle zur Kontrolle
  - ersetzt vorhandene YouTube-Versionen
  - übernimmt Spotify-Cover und -Metadaten, lädt Lyrics (LRCLIB) und Genres (MusicBrainz)
  - Alben, die es nicht auf Spotify gibt, werden mit den Tags und dem Cover aus dem Rip übernommen
- **Speicherformat für CDs** wählbar: Opus 192 kbit/s (Standard, ≈ 1/5 von FLAC, klanglich praktisch nicht unterscheidbar), MP3 V0 oder FLAC
- **Genaue Zuordnung:** Suche per ISRC, sonst über Titel, Interpret, Länge und Album. Andere Versionen (Live, Remix, Cover, Karaoke …) werden abgelehnt und als Problem gemeldet statt falsch geladen
- **Probleme-Seite:** unsichere oder fehlgeschlagene YouTube-Treffer per Link korrigieren
- **Bibliothek prüfen:** gleicht alle von YouTube geladenen Songs neu ab und listet falsche Aufnahmen mit altem und neuem Link auf. Neu geladen wird nur, was du bestätigst; abgelehnte Vorschläge werden nicht erneut gemeldet. CD-Songs und Songs mit eigenem YouTube-Link bleiben unberührt
- **Aufräumen:** Songs, die auf Spotify aus einem Abo entfernt wurden, werden zum Löschen vorgeschlagen (nie automatisch; CD-Songs nie)
- **Navidrome:** neue Liked Songs werden in Spotify-Reihenfolge favorisiert, nach Änderungen wird ein Scan angestoßen

### Voraussetzungen

- Docker mit Compose auf einem arm64-Gerät, z. B. Raspberry Pi 4/5 (andere Architekturen: siehe unten)
- Eine Spotify-App auf [developer.spotify.com](https://developer.spotify.com/dashboard) mit der Redirect-URI `http://127.0.0.1:8080/callback`.
  Seit 2026 braucht der Besitzer einer App im Development Mode ein Premium-Konto.

### Installation

Das Image wird per GitHub Actions gebaut und liegt unter `ghcr.io/johnnyjack123/spotify-downloader`. Du brauchst nur die `docker-compose.yml` und eine `.env`:

```bash
mkdir spotify-downloader && cd spotify-downloader
curl -O https://raw.githubusercontent.com/johnnyjack123/Spotify-Downloader/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/johnnyjack123/Spotify-Downloader/main/.env.example
mkdir data                      # vorher anlegen, damit der Ordner deinem Benutzer gehört
nano .env                       # ausfüllen, siehe Tabelle unten
docker compose up -d
```

Danach `http://<IP-des-Pi>:8484` öffnen, den Benutzer für die Weboberfläche anlegen und unter **Spotify** anmelden.

| Variable in `.env` | Beschreibung |
|---|---|
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | Zugangsdaten deiner Spotify-App |
| `SPOTIFY_REDIRECT_URI` | *(optional)* Standard `http://127.0.0.1:8080/callback`, muss mit der Spotify-App übereinstimmen |
| `OUTPUT_DIR` | Musikordner auf dem Pi, also der Ordner, den auch Navidrome liest (wie bei der alten Kommandozeilen-Version) |
| `NAVIDROME_URL` / `NAVIDROME_USER` / `NAVIDROME_PASS` | *(optional)* für Favoriten und automatischen Scan. Die URL muss aus dem Container erreichbar sein, also die IP des Pi statt `localhost` |
| `PUID` / `PGID` | *(optional)* Benutzer-/Gruppen-ID für die erzeugten Dateien, Standard `1000` |
| `WEB_PORT` | *(optional)* Port der Weboberfläche, Standard `8484` |
| `TZ` | *(optional)* Zeitzone, Standard `Europe/Berlin` |

Alle weiteren Einstellungen (Intervall, Formate, Lyrics, Genres, Navidrome-Verhalten) werden in der Weboberfläche gesetzt.

**Update:** `docker compose pull && docker compose up -d`. Das Image wird zusätzlich jede Woche neu gebaut, damit yt-dlp mit YouTube-Änderungen Schritt hält.

**Andere Architekturen (z. B. amd64):** Repository klonen, in der `docker-compose.yml` die Zeile `image:` durch `build: .` ersetzen und `docker compose up -d --build` ausführen.

### Umstieg von der alten Kommandozeilen-Version

- Die `library.db` im Musikordner wird beim ersten Start nach `data/library.db` kopiert, die Pfade werden umgerechnet. Nichts wird neu heruntergeladen. Die alte Datei bleibt als Sicherung liegen und wird nicht mehr benutzt.
- Eine vorhandene `overrides.txt` im Musikordner wird importiert; neue Korrekturen macht man auf der Seite **Probleme**.
- Kopiere `.spotify_cache` aus dem bisherigen Projektordner (dort, wo du `main.py` ausgeführt hast) nach `data/.spotify_cache`, dann entfällt die Spotify-Anmeldung.
- Beim ersten Abgleich von „Liked Songs“ werden in Navidrome einmalig alle Songs in Spotify-Reihenfolge favorisiert, danach nur noch neue.

### CDs importieren

1. CD rippen, am besten als **FLAC**:
   - **dBpoweramp CD Ripper** (kostenpflichtig, am einfachsten)
   - kostenlos **CUERipper** und anschließend **MusicBrainz Picard** zum Taggen
2. In der Weboberfläche unter **CD-Import** den Album-Ordner in das Feld ziehen. Alternativ in der **Bibliothek** beim Album auf „Durch CD-Version ersetzen“ klicken.
3. Zuordnung prüfen und **Import starten**.

Je mehr der Ripper taggt (Barcode, ISRC), desto sicherer klappt die automatische Zuordnung. Ohne diese Angaben wird über Interpret, Album, Tracknummer und Länge gesucht.

### Kommandozeile

Die bisherigen Befehle funktionieren weiter, z. B. im Container:

```bash
docker compose exec spotify-downloader python main.py --playlist "Liked Songs"
docker compose exec spotify-downloader python main.py --album "https://open.spotify.com/album/..."
docker compose exec spotify-downloader python main.py --sync-all
```

### Hinweise

- Spotify gibt seit 2026 nur noch Playlists heraus, die dir gehören oder bei denen du mitarbeitest. Fremde Playlists vorher in eine eigene kopieren.
- `utils/star_favorites.py` gibt es weiterhin, um beliebige Ordner in Navidrome zu favorisieren.

---

<a id="english"></a>

## English

A small server with a web UI (runs in Docker, e.g. on a Raspberry Pi) that mirrors your Spotify playlists, Liked Songs and albums into a local music library, for example for Navidrome. Audio is matched on YouTube Music by ISRC (the unique ID of a recording) and tagged with full metadata, cover art, genres and lyrics. You can also **import ripped CDs**: they replace the YouTube versions while keeping Spotify's cover and metadata.

### Features

- **Web UI with login** and live progress of all jobs
- **Add** tracks, albums, playlists and Liked Songs by Spotify link, once or as a **subscription**
- **Automatic sync** of subscriptions at a configurable interval
- **Library explorer:** folder tree mirroring the disk, each track marked as **CD** or **YouTube**, with playback
- **CD import** via drag & drop in the browser:
  - identifies the album by barcode, ISRC or search
  - shows a mapping table for review
  - replaces existing YouTube versions
  - keeps Spotify's cover and metadata, fetches lyrics (LRCLIB) and genres (MusicBrainz)
  - albums missing on Spotify are imported with the rip's tags and cover
- **CD storage format:** Opus 192 kbit/s (default, about 1/5 of FLAC and practically transparent), MP3 V0 or FLAC
- **Accurate matching:** lookup by ISRC, otherwise by title, artist, duration and album. Other versions (live, remix, cover, karaoke, ...) are rejected and reported as an issue instead of being downloaded
- **Issues page:** fix uncertain or failed YouTube matches with a link
- **Library check:** matches all tracks downloaded from YouTube again and lists wrong recordings with their old and new link. Only what you confirm is downloaded again, and declined suggestions are not reported twice. CD tracks and tracks with your own YouTube link are left alone
- **Cleanup:** tracks removed from a subscribed source on Spotify are offered for deletion (never automatic, never CD tracks)
- **Navidrome:** new Liked Songs are starred in Spotify order, and a scan is triggered after changes

### Installation

The image is built by GitHub Actions for **arm64** (Raspberry Pi 4/5) and published as `ghcr.io/johnnyjack123/spotify-downloader`. All you need is `docker-compose.yml` and a `.env`:

```bash
mkdir spotify-downloader && cd spotify-downloader
curl -O https://raw.githubusercontent.com/johnnyjack123/Spotify-Downloader/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/johnnyjack123/Spotify-Downloader/main/.env.example
mkdir data
nano .env          # SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, OUTPUT_DIR, optional NAVIDROME_*
docker compose up -d
```

Open `http://<host>:8484`, create the web UI user, then log in to Spotify on the **Spotify** page. The Spotify app needs the redirect URI `http://127.0.0.1:8080/callback`. Since 2026, Development Mode apps require the owner to have Premium.

Update with `docker compose pull && docker compose up -d`; the image is also rebuilt weekly to keep yt-dlp current. On other architectures, clone the repository, replace `image:` with `build: .` in `docker-compose.yml` and run `docker compose up -d --build`.

Coming from the CLI version: `library.db` in the music folder is copied to `data/library.db`, `overrides.txt` is imported, and copying `.spotify_cache` from the old project folder to `data/` skips the Spotify login.

The CLI still works: `docker compose exec spotify-downloader python main.py --playlist "Liked Songs"`.

Since 2026, Spotify only returns playlists you own or collaborate on; copy other playlists into one of your own first.
