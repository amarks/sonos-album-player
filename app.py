#!/usr/bin/env python3
"""
Sonos Album Player - Backend Service
Run with: python app.py
"""

from flask import Flask, render_template, jsonify, request, send_from_directory, Response
from flask_cors import CORS
import sqlite3
import json
import os
import re
import sys
import subprocess
import datetime
from pathlib import Path
import base64
import time
import threading
from collections import Counter, defaultdict
from mutagen import File
from mutagen.id3 import ID3, APIC
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4
import soco
from soco.exceptions import SoCoException
import logging
from logging.handlers import RotatingFileHandler

app = Flask(__name__)
CORS(app)
app.config['TEMPLATES_AUTO_RELOAD'] = True  # pick up index.html edits without a restart
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def setup_file_logging():
    """Add a rotating file handler so logs survive after the launching shell dies.

    The app is normally started detached from an SSH session; without this, stdout/
    stderr point at a socket that closes when that session ends and all logs are lost.
    """
    try:
        log_dir = os.path.dirname(os.path.abspath(config.get('database_path', '.'))) or '.'
        log_path = os.path.join(log_dir, 'app.log')
        handler = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=5)
        handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s [%(name)s] %(message)s'))
        logging.getLogger().addHandler(handler)
        logger.info(f"File logging enabled: {log_path}")
    except Exception as e:
        logger.warning(f"Could not enable file logging: {e}")

# Load configuration
CONFIG_FILE = 'config.json'
config = {}

def load_config():
    global config
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r') as f:
            config = json.load(f)
    else:
        config = {
            "sonos_ip": "192.168.1.100",
            "music_directory": "/volume1/music",
            "database_path": "./sonos_albums.db",
            "port": 5000,
            "items_per_page": 50
        }
        with open(CONFIG_FILE, 'w') as f:
            json.dump(config, f, indent=2)
        logger.info(f"Created default config file: {CONFIG_FILE}")
    return config

# Database functions
def init_db():
    """Initialize the SQLite database"""
    conn = sqlite3.connect(config['database_path'])
    c = conn.cursor()

    # WAL lets the page keep reading while a background rescan writes,
    # so the incremental scan never blocks album/art requests.
    c.execute('PRAGMA journal_mode=WAL')

    c.execute('''CREATE TABLE IF NOT EXISTS albums
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  title TEXT NOT NULL,
                  artist TEXT,
                  genre TEXT,
                  year INTEGER,
                  path TEXT UNIQUE NOT NULL,
                  cover_art TEXT,
                  track_count INTEGER DEFAULT 0,
                  scan_sig TEXT)''')

    # Migrate existing databases that predate the scan_sig column
    try:
        c.execute('ALTER TABLE albums ADD COLUMN scan_sig TEXT')
    except sqlite3.OperationalError:
        pass  # Column already exists

    # Disc-2+ folders folded into another album keep their row (so incremental
    # scans recognise them as unchanged) but point at the album they merged into
    # and are hidden from album lists.
    try:
        c.execute('ALTER TABLE albums ADD COLUMN merged_into INTEGER')
    except sqlite3.OperationalError:
        pass  # Column already exists
    
    c.execute('''CREATE TABLE IF NOT EXISTS tracks
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  album_id INTEGER,
                  track_number INTEGER,
                  title TEXT,
                  path TEXT UNIQUE NOT NULL,
                  duration INTEGER,
                  FOREIGN KEY (album_id) REFERENCES albums(id))''')

    # Migrate older databases that predate the disc_number column
    try:
        c.execute('ALTER TABLE tracks ADD COLUMN disc_number INTEGER DEFAULT 0')
    except sqlite3.OperationalError:
        pass  # Column already exists

    c.execute('''CREATE INDEX IF NOT EXISTS idx_album_artist ON albums(artist)''')
    c.execute('''CREATE INDEX IF NOT EXISTS idx_album_title ON albums(title)''')
    c.execute('''CREATE INDEX IF NOT EXISTS idx_album_genre ON albums(genre)''')

    c.execute('''CREATE TABLE IF NOT EXISTS settings
                 (key TEXT PRIMARY KEY, value TEXT)''')

    # Tracks the user has winnowed out of the holiday player. Keyed by file
    # path, not track id: scans delete and re-insert track rows (a full scan
    # rebuilds every id), but a file's path is stable.
    c.execute('''CREATE TABLE IF NOT EXISTS holiday_excluded
                 (path TEXT PRIMARY KEY)''')

    conn.commit()
    conn.close()

def get_cover_art(file_path):
    """Extract cover art from audio file and return as base64"""
    try:
        audio = File(file_path)
        if audio is None:
            return None
        
        # MP3
        if isinstance(audio, ID3) or hasattr(audio, 'tags'):
            for tag in audio.tags.values() if hasattr(audio, 'tags') and audio.tags else []:
                if isinstance(tag, APIC):
                    return base64.b64encode(tag.data).decode('utf-8')
        
        # FLAC
        if isinstance(audio, FLAC):
            if audio.pictures:
                return base64.b64encode(audio.pictures[0].data).decode('utf-8')
        
        # M4A/MP4
        if isinstance(audio, MP4):
            if 'covr' in audio.tags:
                return base64.b64encode(audio.tags['covr'][0]).decode('utf-8')
        
    except Exception as e:
        logger.error(f"Error extracting cover art from {file_path}: {e}")

    return None

def get_folder_art(album_dir):
    """Fall back to a cover image sitting alongside the tracks (cover.jpg etc.)."""
    import glob
    preferred = ('cover', 'folder', 'front', 'albumart', 'album')
    img_ext = ('.jpg', '.jpeg', '.png')
    candidates = []
    try:
        for f in glob.glob(os.path.join(str(album_dir), '*')):
            ext = os.path.splitext(f)[1].lower()
            if ext in img_ext:
                stem = os.path.splitext(os.path.basename(f))[0].lower()
                # Preferred names first, then any image
                rank = preferred.index(stem) if stem in preferred else len(preferred)
                candidates.append((rank, f))
        for _rank, f in sorted(candidates):
            with open(f, 'rb') as fh:
                return base64.b64encode(fh.read()).decode('utf-8')
    except Exception as e:
        logger.warning(f"Error reading folder art in {album_dir}: {e}")
    return None

def _norm(s):
    """Lowercase alphanumeric-only form, for fuzzy artist/album matching."""
    return ''.join(ch for ch in (s or '').lower() if ch.isalnum())

def _names_match(query, candidate):
    """True if two names correspond (either contains the other, normalized)."""
    q, c = _norm(query), _norm(candidate)
    if not q or not c:
        return False
    return q in c or c in q

def _majority(values):
    """Most common non-empty value, or None. Used to derive album-level fields
    from all tracks in a folder rather than trusting one arbitrary first file."""
    vals = [v for v in values if v]
    if not vals:
        return None
    return Counter(vals).most_common(1)[0][0]

def _tag_lookup(tags, keys):
    """Raw value of the first key present, or None.

    Vorbis comments (FLAC/OGG) raise ValueError from `k in tags` for anything
    that isn't a legal Vorbis key — including the MP4 atom names ('\xa9gen')
    we try as fallbacks — so membership has to be guarded, not assumed."""
    for k in keys:
        try:
            if k in tags:
                return tags[k]
        except (ValueError, KeyError):
            continue
    return None

def _meta_of(audio):
    """(album, album_artist, track_artist, genre, year) from an opened mutagen file.
    Album-artist (TPE2/albumartist) and track-artist (TPE1/artist) are returned
    separately so callers can prefer the album-artist for display and grouping."""
    album = album_artist = track_artist = genre = year = None
    tags = getattr(audio, 'tags', None)
    if tags:
        if hasattr(tags, 'getall'):  # ID3 (MP3)
            av = tags.getall('TALB'); album = str(av[0]) if av else None
            a2 = tags.getall('TPE2'); album_artist = str(a2[0]) if a2 else None
            a1 = tags.getall('TPE1'); track_artist = str(a1[0]) if a1 else None
            gv = tags.getall('TCON'); genre = str(gv[0]) if gv else None
            yv = tags.getall('TDRC')
            if yv:
                try: year = int(str(yv[0])[:4])
                except Exception: pass
        else:  # Vorbis (FLAC/OGG) / MP4
            def dget(keys):
                v = _tag_lookup(tags, keys)
                if v is None:
                    return None
                return str(v[0]) if isinstance(v, list) else str(v)
            album = dget(['album', 'ALBUM', 'Album', '\xa9alb'])
            album_artist = dget(['albumartist', 'ALBUMARTIST', 'aART'])
            track_artist = dget(['artist', 'ARTIST', 'Artist', '\xa9ART'])
            genre = dget(['genre', 'GENRE', 'Genre', '\xa9gen'])
            ys = dget(['date', 'DATE', 'Date', 'year', 'YEAR', '\xa9day'])
            if ys:
                try: year = int(str(ys)[:4])
                except Exception: pass
    if not album and hasattr(audio, 'info') and hasattr(audio.info, 'album'):
        album = audio.info.album
    return album, album_artist, track_artist, genre, year

def _duration_of(audio):
    """Length in whole seconds from an opened mutagen file, or 0 if unknown."""
    try:
        return int(round(audio.info.length or 0))
    except Exception:
        return 0

def _track_of(audio, path):
    """(title, track_number, disc_number) for one file. Falls back to filename."""
    title = None; track = 0; disc = 0
    tags = getattr(audio, 'tags', None)
    if tags:
        if hasattr(tags, 'getall'):  # ID3
            tv = tags.getall('TIT2'); title = str(tv[0]) if tv else None
            nv = tags.getall('TRCK')
            if nv:
                try: track = int(str(nv[0]).split('/')[0])
                except Exception: pass
            dv = tags.getall('TPOS')
            if dv:
                try: disc = int(str(dv[0]).split('/')[0])
                except Exception: pass
        else:  # Vorbis / MP4
            def dget(keys):
                return _tag_lookup(tags, keys)
            tt = dget(['title', 'TITLE', 'Title', '\xa9nam'])
            if tt is not None:
                title = str(tt[0]) if isinstance(tt, list) else str(tt)
            nn = dget(['tracknumber', 'TRACKNUMBER', 'trkn'])
            if nn is not None:
                val = nn[0] if isinstance(nn, list) else nn
                if isinstance(val, tuple):
                    track = val[0]
                else:
                    try: track = int(str(val).split('/')[0])
                    except Exception: pass
            dd = dget(['discnumber', 'DISCNUMBER', 'disc', 'disk', 'disknumber', 'disk'])
            if dd is not None:
                val = dd[0] if isinstance(dd, list) else dd
                if isinstance(val, tuple):
                    disc = val[0]
                else:
                    try: disc = int(str(val).split('/')[0])
                    except Exception: pass
    if not title:
        title = os.path.basename(str(path))
    return title, track, disc

def consolidate_multidisc(c):
    """Merge albums that are really one multi-disc release split across folders
    (Disc 1 / Disc 2 / ...). Groups album rows by normalized (artist, album) and,
    when the members carry distinct non-zero disc numbers, folds them into the
    lowest-disc album (repointing tracks). Folded rows are kept, marked with
    merged_into, so the next incremental scan sees their folder as unchanged
    instead of re-adding it. Deterministic and idempotent, so it runs at the end
    of every scan. Returns the number of folders newly merged."""
    # Heal: a folder whose primary album disappeared (its folder was removed)
    # takes its tracks back and becomes a normal album again.
    for aid, path in c.execute(
            'SELECT id, path FROM albums WHERE merged_into IS NOT NULL '
            'AND merged_into NOT IN (SELECT id FROM albums)').fetchall():
        c.executemany('UPDATE tracks SET album_id=? WHERE id=?',
                      [(aid, tid) for tid in _folder_track_ids(c, path)])
        c.execute('UPDATE albums SET merged_into=NULL WHERE id=?', (aid,))

    rows = c.execute('SELECT id, artist, title FROM albums '
                     'WHERE merged_into IS NULL').fetchall()
    groups = defaultdict(list)
    for aid, artist, title in rows:
        groups[(_norm(artist), _norm(title))].append(aid)

    merged = 0
    for key, ids in groups.items():
        if len(ids) < 2 or key == ('', ''):
            continue
        # Representative disc per album (min non-zero disc number of its tracks)
        disc_of = {}
        for aid in ids:
            row = c.execute('SELECT MIN(disc_number) FROM tracks '
                            'WHERE album_id=? AND disc_number>0', (aid,)).fetchone()
            disc_of[aid] = row[0] if row and row[0] else 0
        discs = [disc_of[aid] for aid in ids]
        # Only merge a clean multi-disc set: every member has a disc, all distinct
        if 0 in discs or len(set(discs)) != len(discs):
            continue
        primary = min(ids, key=lambda a: disc_of[a])
        for aid in ids:
            if aid == primary:
                continue
            c.execute('UPDATE tracks SET album_id=? WHERE album_id=?', (primary, aid))
            # Anything already folded into aid follows it to the new primary
            c.execute('UPDATE albums SET merged_into=? WHERE merged_into=?', (primary, aid))
            c.execute('UPDATE albums SET merged_into=?, track_count=0 WHERE id=?', (primary, aid))
            merged += 1

    # Keep counts right after merges, heals, and pruned disc folders.
    c.execute('UPDATE albums SET track_count = '
              '(SELECT COUNT(*) FROM tracks WHERE tracks.album_id = albums.id) '
              'WHERE merged_into IS NULL')
    return merged


def _folder_track_ids(c, folder):
    """Ids of tracks whose file sits directly in `folder`. Used instead of
    album_id where a folder's tracks may belong to a different (merged) album."""
    prefix = folder.rstrip(os.sep) + os.sep
    return [tid for tid, p in c.execute(
                'SELECT id, path FROM tracks WHERE substr(path, 1, ?) = ?',
                (len(prefix), prefix))
            if os.path.dirname(p) == folder]


def _delete_folder_tracks(c, folder):
    c.executemany('DELETE FROM tracks WHERE id=?',
                  [(tid,) for tid in _folder_track_ids(c, folder)])

def fetch_art_online(artist, album):
    """Look up album art via the iTunes Search API. Returns base64 JPEG or None.

    Only accepts a result whose artist AND album name actually correspond to the
    query, so a fuzzy near-miss never yields the wrong cover.
    """
    if not artist or not album:
        return None
    if _norm(artist) in ('', 'unknownartist', 'unknown') or _norm(album).startswith('unknown'):
        return None
    try:
        import urllib.request, urllib.parse, json as _json
        term = urllib.parse.quote(f"{artist} {album}")
        url = f"https://itunes.apple.com/search?term={term}&entity=album&limit=5"
        req = urllib.request.Request(url, headers={'User-Agent': 'sonos-album-player/1.0'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = _json.loads(resp.read().decode('utf-8'))
        for r in (data.get('results') or []):
            if _names_match(artist, r.get('artistName')) and \
               _names_match(album, r.get('collectionName')):
                art_url = r.get('artworkUrl100') or ''
                if not art_url:
                    continue
                # iTunes serves a small thumb by default; request a larger render
                art_url = art_url.replace('100x100bb', '600x600bb').replace('100x100', '600x600')
                with urllib.request.urlopen(
                        urllib.request.Request(art_url, headers={'User-Agent': 'sonos-album-player/1.0'}),
                        timeout=10) as img_resp:
                    img = img_resp.read()
                if img[:2] == b'\xff\xd8':  # sane JPEG
                    logger.info(f"Fetched online art for {artist} - {album}")
                    return base64.b64encode(img).decode('utf-8')
    except Exception as e:
        logger.warning(f"Online art lookup failed for {artist} - {album}: {e}")
    return None

def compute_album_signature(files):
    """Build a change-detection signature for an album folder.

    Combines the file count with the newest file modification time, so the
    signature changes when tracks are added, removed, or re-tagged in place.
    Only stats files (no content reads), so it stays fast over network shares.
    """
    latest_mtime = 0.0
    for f in files:
        try:
            mtime = f.stat().st_mtime
            if mtime > latest_mtime:
                latest_mtime = mtime
        except OSError:
            pass
    return f"{len(files)}:{latest_mtime:.6f}"

def scan_music_library(full=False):
    """Scan music directory and populate database.

    By default this is incremental: albums whose folder signature is unchanged
    since the last scan are skipped without reading tags or cover art. Pass
    full=True to force a complete rebuild from scratch.
    """
    music_dir = Path(config['music_directory'])
    if not music_dir.exists():
        logger.error(f"Music directory not found: {music_dir}")
        return {'error': 'music directory not found'}

    conn = sqlite3.connect(config['database_path'], timeout=30)
    c = conn.cursor()
    # Wait rather than error if a page read briefly holds the DB
    c.execute('PRAGMA busy_timeout=30000')

    if full:
        # Clear existing data for a fresh rebuild
        logger.info("Clearing existing database (full rebuild)...")
        c.execute('DELETE FROM tracks')
        c.execute('DELETE FROM albums')
        conn.commit()

    audio_extensions = {'.mp3', '.flac', '.m4a', '.ogg', '.wav', '.aac'}
    
    # Directories to exclude
    excluded_dirs = {
        '#recycle', '@eaDir', '.DS_Store', 'Thumbs.db',
        '@Transcode', '#snapshot', '.@__thumb', '@tmp',
        '.AppleDouble', '.TemporaryItems', '.Trashes',
        # Holding area for partial/quarantined albums — must not be indexed, or
        # moving something there does not actually take it out of the player.
        '_review'
    }
    
    # Group files by directory (assuming one album per directory)
    albums = {}
    
    logger.info("Scanning music library...")
    for file_path in music_dir.rglob('*'):
        # Skip excluded directories
        if any(excluded in file_path.parts for excluded in excluded_dirs):
            continue
            
        if file_path.suffix.lower() in audio_extensions:
            album_dir = file_path.parent
            if album_dir not in albums:
                albums[album_dir] = []
            albums[album_dir].append(file_path)
    
    logger.info(f"Found {len(albums)} potential albums")

    # Load existing album ids/signatures so we can skip unchanged folders
    existing = {}
    for row in c.execute('SELECT path, id, scan_sig FROM albums'):
        existing[row[0]] = (row[1], row[2])
    seen_paths = set()
    skipped = 0
    added = 0
    updated = 0

    processed = 0
    for album_dir, files in albums.items():
        processed += 1
        album_path = str(album_dir)
        seen_paths.add(album_path)

        # Skip folders whose signature is unchanged since the last scan
        signature = compute_album_signature(files)
        prior = existing.get(album_path)
        if not full and prior and prior[1] == signature:
            skipped += 1
            continue

        try:
            # Read every track's tags once. Derive album-level fields by majority
            # vote (robust to a single mistagged file) and capture per-track disc.
            metas = []
            for f in files:
                audio = File(str(f))
                if audio is None:
                    continue
                alb, aa, ta, gen, yr = _meta_of(audio)
                title, tnum, disc = _track_of(audio, f)
                metas.append({'album': alb, 'albumartist': aa, 'trackartist': ta,
                              'genre': gen, 'year': yr,
                              'title': title, 'track': tnum, 'disc': disc, 'path': str(f),
                              'duration': _duration_of(audio)})
            if not metas:
                continue

            album_title = _majority(m['album'] for m in metas) or album_dir.name
            # Prefer the album-artist tag so a compilation shows "Various Artists"
            # rather than whichever track artist happens to have the most tracks;
            # fall back to the track artist, then Unknown.
            artist = (_majority(m['albumartist'] for m in metas)
                      or _majority(m['trackartist'] for m in metas)
                      or 'Unknown Artist')
            genre = _majority(m['genre'] for m in metas) or 'Unknown'
            year = _majority(m['year'] for m in metas)

            logger.info(f"[{processed}/{len(albums)}] Indexing: {artist} - {album_title}")

            # Cover art: embedded (first file) first, then a folder image, then online
            cover_art = get_cover_art(str(files[0]))
            if not cover_art:
                cover_art = get_folder_art(album_dir)
            if not cover_art and config.get('fetch_art_online', True):
                cover_art = fetch_art_online(artist, album_title)

            # Insert or update the album row (prior is preloaded above)
            if prior:
                album_id = prior[0]
                updated += 1
                # merged_into is cleared so a changed disc folder is re-merged
                # by consolidate_multidisc at the end of the scan.
                c.execute('''UPDATE albums SET title=?, artist=?, genre=?, year=?,
                            cover_art=?, track_count=?, scan_sig=?, merged_into=NULL
                            WHERE id=?''',
                         (album_title, artist, genre, year, cover_art, len(metas), signature, album_id))
                # Drop this folder's stale tracks so removed/renamed files don't
                # linger. By folder, not album_id: a primary album also holds
                # its merged disc folders' tracks, and a merged folder's tracks
                # live under its primary.
                _delete_folder_tracks(c, album_path)
            else:
                added += 1
                c.execute('''INSERT INTO albums (title, artist, genre, year, path, cover_art, track_count, scan_sig)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                         (album_title, artist, genre, year, str(album_dir), cover_art, len(metas), signature))
                album_id = c.lastrowid

            # Add tracks (disc_number lets multi-disc albums order correctly)
            for m in metas:
                c.execute('''INSERT OR REPLACE INTO tracks
                             (album_id, track_number, disc_number, title, path, duration)
                            VALUES (?, ?, ?, ?, ?, ?)''',
                         (album_id, m['track'], m['disc'], m['title'], m['path'], m['duration']))

            conn.commit()

        except Exception as e:
            logger.error(f"Error processing album {album_dir}: {e}")
            continue

    # Prune albums (and their tracks) whose folders no longer exist on disk
    removed = 0
    for path, (album_id, _sig) in existing.items():
        if path not in seen_paths:
            _delete_folder_tracks(c, path)
            c.execute('DELETE FROM albums WHERE id=?', (album_id,))
            removed += 1
    conn.commit()

    # Fold multi-disc releases that live in separate folders into one album
    merged = consolidate_multidisc(c)
    conn.commit()

    # Tracks indexed before durations were recorded (or by an older version)
    # have NULL duration; fill them in once. Unreadable files get 0 so they
    # aren't retried every scan.
    pending = c.execute('SELECT id, path FROM tracks WHERE duration IS NULL').fetchall()
    if pending:
        logger.info(f"Reading durations for {len(pending)} track(s)...")
        for i, (tid, path) in enumerate(pending, 1):
            try:
                audio = File(path)
                secs = _duration_of(audio) if audio is not None else 0
            except Exception:
                secs = 0
            c.execute('UPDATE tracks SET duration=? WHERE id=?', (secs or 0, tid))
            if i % 500 == 0:
                conn.commit()
        conn.commit()
        logger.info("Durations filled in")

    conn.close()
    logger.info(
        f"Music library scan complete "
        f"({added} added, {updated} updated, {skipped} unchanged, "
        f"{removed} removed, {merged} disc-folders merged)"
    )
    return {
        'added': added,
        'updated': updated,
        'skipped': skipped,
        'removed': removed,
        'merged': merged,
        'total_albums': len(albums),
    }

# ---- Background rescan (triggered from the browser on page load) ----
_scan_lock = threading.Lock()
_scan_state = {
    'running': False,
    'last_started': 0.0,
    'last_finished': 0.0,
    'last_result': None,
}

def _persist_last_scan(ts):
    """Record the last scan time so the cooldown survives app restarts."""
    try:
        conn = sqlite3.connect(config['database_path'], timeout=30)
        conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)',
                     ('last_scan_time', str(ts)))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Could not persist last_scan_time: {e}")

def _last_scan_time():
    """Most recent scan time, preferring the persisted value across restarts."""
    if _scan_state['last_finished']:
        return _scan_state['last_finished']
    try:
        conn = sqlite3.connect(config['database_path'], timeout=30)
        row = conn.execute("SELECT value FROM settings WHERE key='last_scan_time'").fetchone()
        conn.close()
        if row:
            return float(row[0])
    except Exception:
        pass
    return 0.0

def _run_scan_bg():
    try:
        result = scan_music_library(full=False)
        _scan_state['last_result'] = result
    except Exception as e:
        logger.error(f"Background rescan failed: {e}")
        _scan_state['last_result'] = {'error': str(e)}
    finally:
        finished = time.time()
        _scan_state['last_finished'] = finished
        _scan_state['running'] = False
        _persist_last_scan(finished)

# Sonos control functions
def get_coordinator(device):
    """Return the group coordinator for a device — required for queue operations."""
    try:
        coordinator = device.group.coordinator
        if coordinator.ip_address != device.ip_address:
            logger.info(f"Routing to group coordinator: {coordinator.ip_address} (selected: {device.ip_address})")
        return coordinator
    except Exception:
        return device

def get_sonos_controller():
    """Get Sonos controller, trying configured IP first then falling back to discovery."""
    sonos_ip = config.get('sonos_ip', '')
    if sonos_ip:
        try:
            device = soco.SoCo(sonos_ip)
            device.get_speaker_info()  # verify reachable
            return get_coordinator(device)
        except Exception:
            logger.warning(f"Configured Sonos IP {sonos_ip} unreachable, attempting discovery...")

    # Fall back to network discovery
    try:
        devices = soco.discover(timeout=5)
        if not devices:
            logger.error("No Sonos devices found on network")
            return None
        device = next(iter(devices))
        # Only persist the discovered IP on first run (no configured IP). If
        # sonos_ip was set but momentarily unreachable, do NOT overwrite it —
        # queues and speaker selection are keyed by sonos_ip, so silently
        # rebinding to whichever device answered first jumps the user to a
        # random group and swaps their saved queue.
        if not sonos_ip:
            logger.info(f"Discovered Sonos device at {device.ip_address}; persisting to config")
            config['sonos_ip'] = device.ip_address
            with open(CONFIG_FILE, 'w') as f:
                json.dump(config, f, indent=2)
        else:
            logger.warning(
                f"Configured Sonos IP {sonos_ip} unreachable; using discovered "
                f"{device.ip_address} for this call only (config not updated)")
        return get_coordinator(device)
    except Exception as e:
        logger.error(f"Sonos discovery failed: {e}")
        return None

# API Routes
def _compute_version():
    """CalVer, e.g. '2026.08.23'.

    Prefers the last git commit date; on server deploys (scp of just app.py, no
    .git present) falls back to today's date, which matches the deploy day in
    practice since use_reloader=True restarts the process the moment app.py is
    replaced.
    """
    try:
        result = subprocess.run(
            ['git', 'log', '-1', '--format=%cs'],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True, text=True, timeout=2
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().replace('-', '.')
    except Exception:
        pass
    return datetime.date.today().isoformat().replace('-', '.')

APP_VERSION = _compute_version()

@app.route('/')
def index():
    return render_template('index.html', version=APP_VERSION)

@app.route('/manifest.json')
def manifest():
    return send_from_directory('static', 'manifest.json', mimetype='application/manifest+json')

@app.route('/sw.js')
def service_worker():
    res = send_from_directory('static', 'sw.js', mimetype='application/javascript')
    res.headers['Service-Worker-Allowed'] = '/'
    res.headers['Cache-Control'] = 'no-cache'
    return res

@app.route('/api/speakers')
def get_speakers():
    """Discover all Sonos groups on the network, returning one entry per group."""
    try:
        devices = soco.discover(timeout=5) or set()
    except Exception as e:
        logger.error(f"Speaker discovery failed: {e}")
        return jsonify([])

    configured_ip = config.get('sonos_ip', '')
    seen_coordinators = set()
    groups = []

    for device in devices:
        try:
            group = device.group
            coordinator = group.coordinator
            coord_ip = coordinator.ip_address
            if coord_ip in seen_coordinators:
                continue
            seen_coordinators.add(coord_ip)

            members_raw = []
            for member in group.members:
                try:
                    members_raw.append({'ip': member.ip_address, 'name': member.player_name})
                except Exception:
                    members_raw.append({'ip': member.ip_address, 'name': member.ip_address})

            member_ips = {m['ip'] for m in members_raw}

            # Deduplicate by name — stereo pairs appear as two devices with identical names
            seen_names = {}
            for m in members_raw:
                if m['name'] not in seen_names or m['ip'] == coord_ip:
                    seen_names[m['name']] = m
            members = sorted(seen_names.values(), key=lambda m: m['name'])

            # Build label with coordinator first, then other rooms
            if len(members) == 1:
                label = members[0]['name']
            else:
                coord_name = next((m['name'] for m in members if m['ip'] == coord_ip), members[0]['name'])
                other_names = sorted(m['name'] for m in members if m['ip'] != coord_ip)
                label = coord_name + ' + ' + ' + '.join(other_names)

            groups.append({
                'coordinator_ip': coord_ip,
                'label': label,
                'members': members,
                'selected': configured_ip in member_ips,
            })
        except Exception:
            pass

    groups.sort(key=lambda g: g['label'])
    return jsonify(groups)

@app.route('/api/speaker/select', methods=['POST'])
def select_speaker():
    """Persist the chosen speaker IP"""
    data = request.get_json()
    ip = (data or {}).get('ip', '').strip()
    if not ip:
        return jsonify({'error': 'ip required'}), 400
    config['sonos_ip'] = ip
    with open(CONFIG_FILE, 'w') as f:
        json.dump(config, f, indent=2)
    logger.info(f"Speaker changed to {ip}")
    return jsonify({'success': True})

@app.route('/api/albums')
def get_albums():
    """Get all albums with optional sorting"""
    sort_by = request.args.get('sort', 'title')  # title, artist, genre
    page = int(request.args.get('page', 1))
    per_page = config.get('items_per_page', 50)
    
    valid_sorts = {'title': 'title', 'artist': 'artist', 'genre': 'genre'}
    sort_column = valid_sorts.get(sort_by, 'title')
    
    conn = sqlite3.connect(config['database_path'])
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    
    offset = (page - 1) * per_page
    c.execute(f'''SELECT id, title, artist, genre, year, track_count
                  FROM albums WHERE merged_into IS NULL ORDER BY {sort_column} COLLATE NOCASE
                  LIMIT ? OFFSET ?''', (per_page, offset))
    
    albums = [dict(row) for row in c.fetchall()]
    
    c.execute('SELECT COUNT(*) FROM albums WHERE merged_into IS NULL')
    total = c.fetchone()[0]
    
    conn.close()
    
    return jsonify({
        'albums': albums,
        'total': total,
        'page': page,
        'per_page': per_page,
        'has_more': offset + per_page < total
    })

@app.route('/api/rescan', methods=['POST'])
def trigger_rescan():
    """Kick off an incremental scan in the background and return immediately.

    Guarded by a lock (one scan at a time across tabs/refreshes) and a cooldown
    so repeated page loads don't re-scan constantly. Pass ?force=1 to bypass the
    cooldown.
    """
    now = time.time()
    cooldown = config.get('rescan_cooldown_seconds', 600)
    force = request.args.get('force') == '1'

    with _scan_lock:
        if _scan_state['running']:
            return jsonify({'status': 'running'})
        since = now - _last_scan_time()
        if not force and since < cooldown:
            return jsonify({'status': 'skipped', 'reason': 'cooldown',
                            'seconds_ago': int(since)})
        _scan_state['running'] = True
        _scan_state['last_started'] = now

    threading.Thread(target=_run_scan_bg, daemon=True).start()
    return jsonify({'status': 'started'})

@app.route('/api/rescan/status')
def rescan_status():
    """Report whether a scan is running and the summary of the last one."""
    return jsonify({
        'running': _scan_state['running'],
        'last_finished': _scan_state['last_finished'],
        'last_result': _scan_state['last_result'],
    })

@app.route('/api/albums/<int:album_id>/art')
def get_album_art(album_id):
    conn = sqlite3.connect(config['database_path'])
    c = conn.cursor()
    c.execute('SELECT cover_art FROM albums WHERE id = ?', (album_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return jsonify({'error': 'Not found'}), 404
    return jsonify({'id': album_id, 'cover_art': row[0]})

@app.route('/api/albums/<int:album_id>/tracks')
def get_album_tracks(album_id):
    """Get all tracks for an album"""
    conn = sqlite3.connect(config['database_path'])
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    
    c.execute('''SELECT * FROM tracks WHERE album_id = ?
                 ORDER BY disc_number, track_number''', (album_id,))
    tracks = [dict(row) for row in c.fetchall()]
    
    conn.close()
    return jsonify(tracks)

def _add_album_tracks(sonos, album_id, keep=None):
    """Resolve an album in the Sonos library and append its tracks to the queue.

    `keep` (optional) limits which tracks are appended: a list of
    {'title', 'number'} dicts for the DB tracks to include. Sonos tracks are
    matched by normalized title first (track numbers repeat across discs in
    consolidated multi-disc albums), then by track number when Sonos's title
    matches no DB track at all. None means the whole album, as before.

    Returns (tracks_added, error) where error is None on success or an
    (payload_dict, http_status) tuple describing why the album couldn't be added.
    Raises on unexpected Sonos/SOAP errors so callers can log with a traceback.
    """
    conn = sqlite3.connect(config['database_path'])
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute('''SELECT title, artist FROM albums WHERE id = ?''', (album_id,))
    album_info = c.fetchone()
    conn.close()

    if not album_info:
        return 0, ({'error': 'Album not found', 'album_id': album_id}, 404)

    album_title = album_info['title']
    artist = album_info['artist']

    logger.info(f"Resolve album id={album_id}: DB title='{album_title}' artist='{artist}'")
    results = list(sonos.music_library.get_albums(search_term=album_title))
    logger.info(f"Sonos returned {len(results)} candidate(s):")
    for i, r in enumerate(results):
        logger.info(f"  [{i}] title='{r.title}' creator='{r.creator}' item_id='{r.item_id}'")

    album_item = None
    match_reason = None
    for i, result in enumerate(results):
        if album_title.lower() in result.title.lower():
            if artist and artist.lower() in result.creator.lower():
                album_item = result
                match_reason = f"title+artist match on [{i}]"
                break
            elif not album_item:
                album_item = result
                match_reason = f"title-only fallback on [{i}] (no artist match found)"

    if not album_item:
        logger.warning(f"Album not found in Sonos library: {artist} - {album_title}")
        return 0, ({'error': 'Album not found in Sonos library',
                    'album': album_title,
                    'artist': artist,
                    'suggestion': 'Make sure Sonos has indexed this music'}, 404)

    logger.info(
        f"→ Chose: title='{album_item.title}' creator='{album_item.creator}' "
        f"item_id='{album_item.item_id}' ({match_reason})")

    tracks = list(sonos.music_library.browse(album_item))

    def _brief(ts):
        return ' | '.join(
            f"#{getattr(t, 'original_track_number', '?')}={getattr(t, 'title', '?')}" for t in ts)

    logger.info(f"browse() returned {len(tracks)} track(s): {_brief(tracks)}")

    # Sonos sometimes indexes one album as several same-named, same-id album
    # entries (seen when per-track album tags differ subtly), and browsing any
    # of them yields only a single track. When browse comes up short against
    # our DB, find each missing song by a track search and keep the hit whose
    # album and artist match.
    conn = sqlite3.connect(config['database_path'])
    db_titles = [r[0] for r in conn.execute(
        'SELECT title FROM tracks WHERE album_id = ?', (album_id,))]
    conn.close()
    if len(tracks) < len(db_titles):
        have = {_norm(getattr(t, 'title', '')) for t in tracks}
        wanted = {_norm(k.get('title')) for k in keep} if keep is not None else None
        missing = [t for t in db_titles
                   if _norm(t) not in have and (wanted is None or _norm(t) in wanted)]
        found = 0
        for title in missing:
            try:
                hits = list(sonos.music_library.get_tracks(search_term=title))
            except Exception as e:
                logger.warning(f"Track search failed for '{title}': {e}")
                continue
            for h in hits:
                if (_norm(getattr(h, 'title', '')) == _norm(title)
                        and _norm(getattr(h, 'album', '')) == _norm(album_item.title)
                        and (not artist or _names_match(artist, getattr(h, 'creator', '')))):
                    tracks.append(h)
                    have.add(_norm(title))
                    found += 1
                    break
        logger.info(f"browse() was short ({len(tracks) - found}/{len(db_titles)}); "
                    f"track search recovered {found} of {len(missing)} missing")

    # Sort by track number so we always append in play order, regardless of
    # what order Sonos's library index returns (which for compilations and
    # sparsely-tagged albums is not guaranteed to be track-number order).
    # Python's sort is stable, so tracks without a number keep their browse
    # order and land after the numbered ones.
    def _sort_key(t):
        n = getattr(t, 'original_track_number', None)
        try:
            return int(n)
        except (TypeError, ValueError):
            return 10**9

    tracks.sort(key=_sort_key)
    logger.info(f"After track-number sort:      {_brief(tracks)}")

    if keep is not None:
        keep_titles = {_norm(k.get('title')) for k in keep}
        keep_numbers = {k.get('number') for k in keep if k.get('number')}
        all_titles = {_norm(t) for t in db_titles}

        def _kept(t):
            nt = _norm(getattr(t, 'title', ''))
            if nt in all_titles:
                return nt in keep_titles
            try:
                return int(getattr(t, 'original_track_number', None)) in keep_numbers
            except (TypeError, ValueError):
                return False

        tracks = [t for t in tracks if _kept(t)]
        logger.info(f"After keep filter ({len(keep)} wanted): {_brief(tracks)}")

    tracks_added = 0
    for track in tracks:
        sonos.add_to_queue(track)
        tracks_added += 1
    logger.info(f"Added {tracks_added} tracks from '{album_title}' to queue")
    return tracks_added, None


@app.route('/api/queue/add/<int:album_id>', methods=['POST'])
def add_to_queue(album_id):
    """Add album to Sonos queue using music library search"""
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500

    try:
        tracks_added, error = _add_album_tracks(sonos, album_id)
        if error:
            payload, status = error
            return jsonify(payload), status

        queue_info = sonos.get_queue()
        logger.info(f"Queue now has {len(queue_info)} items")
        return jsonify({'success': True, 'tracks_added': tracks_added,
                        'queue_length': len(queue_info)})
    except Exception as e:
        logger.error(f"Error adding album to queue: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

@app.route('/api/queue/clear', methods=['POST'])
def clear_queue():
    """Clear Sonos queue"""
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    
    try:
        sonos.clear_queue()
        return jsonify({'success': True})
    except Exception as e:
        logger.error(f"Error clearing queue: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/queue/remove/<int:index>', methods=['POST'])
def remove_from_queue(index):
    """Remove the album at sidebar position `index` from the Sonos queue in place.

    Deletes just that album's block of tracks rather than clearing and rebuilding
    the whole queue, so playback keeps its current track/position. Returns 409 if
    the Sonos queue has drifted from the saved sidebar order (caller should fall
    back to a full rebuild), since removing the wrong block would be worse than a
    restart.
    """
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500

    try:
        ranges = _sonos_queue_album_run_ranges(sonos)
        saved = _saved_queue_albums()
        if index < 0 or index >= len(ranges):
            return jsonify({'error': 'Queue position out of range'}), 400

        # Guard against drift: run count must match the saved sidebar, and the
        # album title at `index` must match, before we delete anything.
        if len(ranges) != len(saved):
            return jsonify({'error': 'Queue out of sync with sidebar'}), 409
        want = (saved[index].get('title') or '').lower()
        got = (ranges[index]['album'] or '').lower()
        if not want or (want not in got and got not in want):
            return jsonify({'error': 'Queue out of sync with sidebar'}), 409

        run = ranges[index]
        # Remove from the end of the block backwards so earlier positions stay valid.
        for pos in range(run['start'] + run['length'] - 1, run['start'] - 1, -1):
            sonos.remove_from_queue(pos)

        remaining = len(sonos.get_queue())
        logger.info(f"Removed album '{run['album']}' ({run['length']} track(s)); "
                    f"queue now has {remaining} items")
        return jsonify({'success': True, 'queue_length': remaining})
    except Exception as e:
        logger.error(f"Error removing from queue: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

@app.route('/api/queue/album/<int:index>/tracks')
def queue_album_tracks(index):
    """The tracks actually queued for the album at sidebar position `index`.

    Unlike /api/albums/<id>/tracks (the library's full track list for an album),
    this reflects what's really in the Sonos queue right now, so the per-track
    remove controls in the queue popup act on reality rather than the catalog.
    """
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500

    try:
        q = sonos.get_queue(max_items=1000)
        ranges = _album_run_ranges_from_queue(q)
        if index < 0 or index >= len(ranges):
            return jsonify({'album': '', 'tracks': []})
        run = ranges[index]
        tracks = [{
            'track_index': i - run['start'],
            'number': getattr(q[i], 'original_track_number', None),
            'title': getattr(q[i], 'title', '') or '',
        } for i in range(run['start'], run['start'] + run['length'])]
        return jsonify({'album': run['album'], 'tracks': tracks})
    except Exception as e:
        logger.error(f"Error listing queue tracks: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

@app.route('/api/queue/album/<int:index>/remove_track/<int:track_index>', methods=['POST'])
def remove_queue_track(index, track_index):
    """Remove one track (position `track_index` within the album run at sidebar
    position `index`) from the Sonos queue in place, preserving playback.

    Same drift guard as remove_from_queue: if the Sonos queue no longer lines up
    with the saved sidebar, refuse (409) rather than delete the wrong track.
    Returns album_empty=True when that was the album's last remaining track.
    """
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500

    try:
        q = sonos.get_queue(max_items=1000)
        ranges = _album_run_ranges_from_queue(q)
        saved = _saved_queue_albums()
        if len(ranges) != len(saved):
            return jsonify({'error': 'Queue out of sync with sidebar'}), 409
        if index < 0 or index >= len(ranges):
            return jsonify({'error': 'Queue position out of range'}), 400
        run = ranges[index]
        want = (saved[index].get('title') or '').lower()
        got = (run['album'] or '').lower()
        if not want or (want not in got and got not in want):
            return jsonify({'error': 'Queue out of sync with sidebar'}), 409
        if track_index < 0 or track_index >= run['length']:
            return jsonify({'error': 'Track position out of range'}), 400

        sonos.remove_from_queue(run['start'] + track_index)
        album_empty = run['length'] == 1
        logger.info(f"Removed track {track_index} of album '{run['album']}'"
                    f"{' (album now empty)' if album_empty else ''}")
        return jsonify({'success': True, 'album_empty': album_empty})
    except Exception as e:
        logger.error(f"Error removing queue track: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

@app.route('/api/queue/move', methods=['POST'])
def move_queue_album():
    """Reorder an album within the Sonos queue in place, without clearing and
    rebuilding it, so playback position and any per-track removals are preserved.

    Body: {"from": <album idx>, "to": <album idx>} in the queue's current album
    ordering, insert-before semantics (to == album count => move to the end) —
    matching the sidebar's drag-drop drop index. Refuses with 409 on drift so the
    caller can fall back to a full rebuild.
    """
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500

    data = request.get_json(silent=True) or {}
    try:
        src, dst = int(data['from']), int(data['to'])
    except (KeyError, TypeError, ValueError):
        return jsonify({'error': 'from and to are required integers'}), 400

    try:
        q = sonos.get_queue(max_items=1000)
        ranges = _album_run_ranges_from_queue(q)
        saved = _saved_queue_albums()
        n = len(ranges)
        if n != len(saved):
            return jsonify({'error': 'Queue out of sync with sidebar'}), 409
        if src < 0 or src >= n or dst < 0 or dst > n:
            return jsonify({'error': 'Queue position out of range'}), 400
        want = (saved[src].get('title') or '').lower()
        got = (ranges[src]['album'] or '').lower()
        if not want or (want not in got and got not in want):
            return jsonify({'error': 'Queue out of sync with sidebar'}), 409
        # Dropped in place (before itself or its immediate successor) — no-op.
        if dst in (src, src + 1):
            return jsonify({'success': True, 'moved': False})

        block = ranges[src]
        total = sum(r['length'] for r in ranges)
        insert_before = (ranges[dst]['start'] if dst < n else total) + 1  # 1-based
        sonos.avTransport.ReorderTracksInQueue([
            ('InstanceID', 0),
            ('UpdateID', 0),
            ('StartingIndex', block['start'] + 1),   # 1-based flat position
            ('NumberOfTracks', block['length']),
            ('InsertBefore', insert_before),
        ])
        logger.info(f"Reordered album '{block['album']}' from slot {src} to {dst}")
        return jsonify({'success': True, 'moved': True})
    except Exception as e:
        logger.error(f"Error reordering queue: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

def _saved_queue_albums():
    """The sidebar queue as an ordered list of {id, title, artist} dicts."""
    conn = sqlite3.connect(config['database_path'])
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    queue_key = f"queue_{config.get('sonos_ip', 'default')}"
    c.execute('SELECT value FROM settings WHERE key = ?', (queue_key,))
    row = c.fetchone()
    if not row:
        conn.close()
        return []
    try:
        ids = json.loads(row['value'])
    except Exception:
        ids = []
    if not ids:
        conn.close()
        return []
    placeholders = ','.join('?' * len(ids))
    c.execute(f'SELECT id, title, artist FROM albums WHERE id IN ({placeholders})', ids)
    by_id = {r['id']: dict(r) for r in c.fetchall()}
    conn.close()
    return [by_id[i] for i in ids if i in by_id]


def _album_run_ranges_from_queue(queue_items):
    """Describe each album's contiguous block within an already-fetched Sonos queue.

    Returns a list of {'album', 'start', 'length'} so a single album (or one of
    its tracks) can be removed in place by flat position without clearing and
    rebuilding the whole queue.
    """
    ranges, last = [], object()
    for idx, t in enumerate(queue_items):
        alb = (getattr(t, 'album', None) or '').strip()
        if alb != last:
            ranges.append({'album': alb, 'start': idx, 'length': 0})
            last = alb
        ranges[-1]['length'] += 1
    return ranges


def _sonos_queue_album_run_ranges(sonos):
    """_album_run_ranges_from_queue over the live Sonos queue."""
    return _album_run_ranges_from_queue(sonos.get_queue(max_items=1000))


@app.route('/api/queue/play', methods=['POST'])
def play_queue():
    """Play from the sidebar queue.

    Play is authoritative: always wipe the Sonos queue and rebuild from the
    saved sidebar order. Anything queued externally (Sonos app, another session,
    stale tracks from an earlier run) is discarded so playback matches what the
    user sees in the sidebar.
    """
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500

    try:
        saved = _saved_queue_albums()
        if not saved:
            return jsonify({'error': 'Queue is empty'}), 400

        sonos.stop()
        sonos.clear_queue()
        for a in saved:
            _, error = _add_album_tracks(sonos, a['id'])
            if error:
                logger.warning(
                    f"Play: could not add album {a['id']} "
                    f"({a.get('title')}): {error[0]}")

        queue = sonos.get_queue()
        if len(queue) == 0:
            return jsonify({'error': 'Queue is empty'}), 400

        sonos.play_from_queue(0)

        logger.info(
            f"Started playing queue with {len(queue)} tracks "
            f"(rebuilt from {len(saved)} album(s))")
        return jsonify({'success': True, 'queue_length': len(queue)})
    except Exception as e:
        logger.error(f"Error playing queue: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

@app.route('/api/player/play', methods=['POST'])
def play():
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    try:
        sonos.play()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/player/pause', methods=['POST'])
def pause():
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    try:
        sonos.pause()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/player/next', methods=['POST'])
def next_track():
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    try:
        sonos.next()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/player/previous', methods=['POST'])
def previous_track():
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    try:
        sonos.previous()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _album_run_starts(sonos):
    """0-based queue indices where each album run begins, e.g. [0, 11]."""
    starts, last = [], object()
    for i, t in enumerate(sonos.get_queue(max_items=1000)):
        alb = (getattr(t, 'album', None) or '').strip()
        if alb != last:
            starts.append(i)
            last = alb
    return starts


def _current_queue_index(sonos):
    """0-based index of the currently selected queue track (0 if unknown)."""
    p = sonos.get_current_track_info().get('playlist_position')
    try:
        return max(0, int(p) - 1)
    except (TypeError, ValueError):
        return 0


@app.route('/api/player/next_album', methods=['POST'])
def next_album():
    """Jump to the first track of the next album in the queue."""
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    try:
        starts = _album_run_starts(sonos)
        cur = _current_queue_index(sonos)
        run = max((i for i, s in enumerate(starts) if s <= cur), default=0)
        if run + 1 < len(starts):
            sonos.play_from_queue(starts[run + 1])
            return jsonify({'success': True, 'index': starts[run + 1]})
        return jsonify({'success': True, 'index': cur, 'at_end': True})
    except Exception as e:
        logger.error(f"Error jumping to next album: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/player/prev_album', methods=['POST'])
def prev_album():
    """Jump to the previous album — or restart the current one if mid-album."""
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    try:
        starts = _album_run_starts(sonos)
        cur = _current_queue_index(sonos)
        run = max((i for i, s in enumerate(starts) if s <= cur), default=0)
        # Mid-album → restart current album; already at its start → previous album
        target = starts[run] if cur > starts[run] else starts[max(0, run - 1)]
        sonos.play_from_queue(target)
        return jsonify({'success': True, 'index': target})
    except Exception as e:
        logger.error(f"Error jumping to previous album: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

@app.route('/api/queue/state', methods=['GET', 'POST'])
def queue_state():
    """Persist the UI queue as an ordered list of album IDs"""
    conn = sqlite3.connect(config['database_path'])
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    queue_key = f"queue_{config.get('sonos_ip', 'default')}"

    if request.method == 'POST':
        album_ids = (request.get_json() or {}).get('album_ids', [])
        c.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)',
                  (queue_key, json.dumps(album_ids)))
        conn.commit()
        conn.close()
        return jsonify({'success': True})

    # GET — return full album objects in saved order
    c.execute('SELECT value FROM settings WHERE key = ?', (queue_key,))
    row = c.fetchone()
    if not row:
        conn.close()
        return jsonify([])

    album_ids = json.loads(row['value'])
    if not album_ids:
        conn.close()
        return jsonify([])

    placeholders = ','.join('?' * len(album_ids))
    c.execute(f'SELECT id, title, artist, genre, year, cover_art, track_count '
              f'FROM albums WHERE id IN ({placeholders})', album_ids)
    by_id = {r['id']: dict(r) for r in c.fetchall()}
    conn.close()

    # Return in the saved order
    return jsonify([by_id[aid] for aid in album_ids if aid in by_id])

@app.route('/api/player/volume', methods=['GET', 'POST'])
def player_volume():
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    try:
        if request.method == 'POST':
            vol = int(request.get_json().get('volume', 0))
            sonos.volume = max(0, min(100, vol))
        return jsonify({'volume': sonos.volume})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/player/status')
def player_status():
    """Get current player status"""
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    
    try:
        transport_info = sonos.get_current_transport_info()
        track_info = sonos.get_current_track_info()
        
        return jsonify({
            'state': transport_info['current_transport_state'],
            'track': track_info.get('title', ''),
            'artist': track_info.get('artist', ''),
            'album': track_info.get('album', ''),
            'play_mode': getattr(sonos, 'play_mode', 'NORMAL')
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/player/play_mode', methods=['GET', 'POST'])
def player_play_mode():
    """Get or set the Sonos coordinator play_mode (NORMAL, SHUFFLE_NOREPEAT, etc.).

    We use SHUFFLE_NOREPEAT for the shuffle toggle so each queue track plays
    once before the queue ends — never twice. Tracks added mid-shuffle join
    the pool automatically because Sonos treats them as unplayed.
    """
    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500
    try:
        if request.method == 'POST':
            mode = (request.get_json() or {}).get('mode', 'NORMAL')
            sonos.play_mode = mode
        return jsonify({'mode': sonos.play_mode})
    except Exception as e:
        logger.error(f"Error setting play_mode: {e}")
        return jsonify({'error': str(e)}), 500

def backfill_art():
    """Fill in cover art for albums that currently have none, without rescanning.

    Tries a folder image, then an online lookup. Only updates rows we can fill,
    so it is safe to re-run.
    """
    conn = sqlite3.connect(config['database_path'], timeout=30)
    conn.execute('PRAGMA busy_timeout=30000')
    c = conn.cursor()
    rows = c.execute('SELECT id, artist, title, path FROM albums WHERE cover_art IS NULL AND merged_into IS NULL').fetchall()
    logger.info(f"Backfilling art for {len(rows)} album(s) with no cover")
    filled = 0
    for album_id, artist, title, path in rows:
        art = get_folder_art(path)
        if not art and config.get('fetch_art_online', True):
            art = fetch_art_online(artist, title)
            time.sleep(1)  # be polite to the iTunes API
        if art:
            c.execute('UPDATE albums SET cover_art=? WHERE id=?', (art, album_id))
            conn.commit()
            filled += 1
            logger.info(f"  filled: {artist} - {title}")
        else:
            logger.info(f"  no art found: {artist} - {title}")
    conn.close()
    logger.info(f"Backfill complete: {filled}/{len(rows)} filled")
    return {'filled': filled, 'total': len(rows)}

# ── Holiday player ────────────────────────────────────────────────────────
# A separate, track-based page (/holiday) layered on the album library: every
# album that looks like holiday music is a candidate, and the user winnows out
# individual tracks or whole albums. Exclusions persist in holiday_excluded.

# Genre is matched loosely ("Christmas / Holiday"), album titles more strictly:
# "holiday" alone in a title or artist would pull in Billie Holiday et al.
HOLIDAY_GENRE_RE = re.compile(r'\b(christmas|xmas|holiday|holidays|noel|yule|hanukkah|navidad)\b', re.I)
HOLIDAY_TITLE_RE = re.compile(r'\b(christmas|xmas|no[eë]l|yule|yuletide|hanukkah|navidad)\b', re.I)
# Single songs on otherwise non-holiday albums, matched by song title. Kept
# strict: bare "snow" or "santa" would pull in "Snow Queen" and "Santa Fe".
HOLIDAY_SONG_RE = re.compile(
    r'\b(christmas|xmas|santa claus|sleigh|jingle|no[eë]l|mistletoe|reindeer|'
    r'yule|yuletide|hanukkah|navidad)\b', re.I)

_holiday_play_lock = threading.Lock()
_holiday_play_gen = [0]  # bumped per Play so a stale background fill stops


def _holiday_albums(c):
    """Candidate albums (dict rows) in artist/title order."""
    c.execute('SELECT id, title, artist, genre, year, track_count FROM albums '
              'WHERE merged_into IS NULL ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE')
    return [dict(r) for r in c.fetchall()
            if HOLIDAY_GENRE_RE.search(r['genre'] or '')
            or HOLIDAY_TITLE_RE.search(r['title'] or '')]


def _holiday_library(kept_only=False):
    """Candidate albums with their tracks nested, each flagged `excluded`."""
    conn = sqlite3.connect(config['database_path'])
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    albums = _holiday_albums(c)
    excluded = {r[0] for r in c.execute('SELECT path FROM holiday_excluded')}
    by_id = {a['id']: a for a in albums}
    for a in albums:
        a['tracks'] = []
    if by_id:
        ph = ','.join('?' * len(by_id))
        c.execute(f'SELECT id, album_id, track_number, disc_number, title, path, duration '
                  f'FROM tracks WHERE album_id IN ({ph}) '
                  f'ORDER BY disc_number, track_number', list(by_id))
        for r in c.fetchall():
            t = dict(r)
            t['excluded'] = t['path'] in excluded
            if kept_only and t['excluded']:
                continue
            by_id[t['album_id']]['tracks'].append(t)

    # Holiday songs on other albums: each source album becomes a `stray`
    # candidate listing only its matching songs, so Sonos play (which works per
    # album with a keep-list) handles them with no special casing.
    c.execute('SELECT t.id, t.album_id, t.track_number, t.disc_number, t.title, t.path, t.duration, '
              'a.title AS album_title, a.artist, a.genre, a.year, a.track_count '
              'FROM tracks t JOIN albums a ON a.id = t.album_id '
              'ORDER BY a.artist COLLATE NOCASE, a.title COLLATE NOCASE, '
              't.disc_number, t.track_number')
    strays = {}
    for r in c.fetchall():
        if r['album_id'] in by_id or not HOLIDAY_SONG_RE.search(r['title'] or ''):
            continue
        a = strays.get(r['album_id'])
        if a is None:
            a = strays[r['album_id']] = {
                'id': r['album_id'], 'title': r['album_title'], 'artist': r['artist'],
                'genre': r['genre'], 'year': r['year'], 'track_count': r['track_count'],
                'stray': True, 'tracks': []}
        t = {k: r[k] for k in ('id', 'album_id', 'track_number', 'disc_number', 'title', 'path', 'duration')}
        t['excluded'] = t['path'] in excluded
        if kept_only and t['excluded']:
            continue
        a['tracks'].append(t)
    albums += list(strays.values())
    conn.close()
    if kept_only:
        albums = [a for a in albums if a['tracks']]
    return albums


@app.route('/holiday')
def holiday_page():
    return render_template('holiday.html', version=APP_VERSION)


@app.route('/api/holiday')
def holiday_list():
    albums = _holiday_library()
    total = sum(len(a['tracks']) for a in albums)
    kept = sum(1 for a in albums for t in a['tracks'] if not t['excluded'])
    return jsonify({'albums': albums, 'total_tracks': total, 'kept_tracks': kept})


@app.route('/api/holiday/exclude', methods=['POST'])
def holiday_exclude():
    """Body: {"paths": [...], "excluded": true|false}. Bulk so an album's
    checkbox is one request."""
    data = request.get_json(silent=True) or {}
    paths = [p for p in (data.get('paths') or []) if isinstance(p, str) and p]
    excluded = bool(data.get('excluded', True))
    conn = sqlite3.connect(config['database_path'])
    c = conn.cursor()
    if excluded:
        c.executemany('INSERT OR IGNORE INTO holiday_excluded (path) VALUES (?)',
                      [(p,) for p in paths])
    else:
        c.executemany('DELETE FROM holiday_excluded WHERE path = ?',
                      [(p,) for p in paths])
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'count': len(paths)})


@app.route('/api/holiday/play', methods=['POST'])
def holiday_play():
    """Replace the Sonos queue with the kept holiday tracks and start playing.

    Like album Play this is authoritative (stop + clear). Resolving each album in
    the Sonos library costs a search + browse, so we queue the first album,
    start playback, and append the rest from a background thread.
    """
    import random
    shuffle = bool((request.get_json(silent=True) or {}).get('shuffle', True))
    albums = _holiday_library(kept_only=True)
    if not albums:
        return jsonify({'error': 'No holiday tracks selected'}), 400
    if shuffle:
        random.shuffle(albums)

    sonos = get_sonos_controller()
    if not sonos:
        return jsonify({'error': 'Cannot connect to Sonos'}), 500

    def _keep(a):
        return [{'title': t['title'], 'number': t['track_number']} for t in a['tracks']]

    with _holiday_play_lock:
        _holiday_play_gen[0] += 1
        gen = _holiday_play_gen[0]
        try:
            sonos.stop()
            sonos.clear_queue()
            sonos.play_mode = 'SHUFFLE_NOREPEAT' if shuffle else 'NORMAL'
            # Queue albums until one actually lands (the first may not be
            # indexed by Sonos), then start playing.
            started_at = 0
            for i, a in enumerate(albums):
                n, error = _add_album_tracks(sonos, a['id'], keep=_keep(a))
                if error:
                    logger.warning(f"Holiday: could not add album {a['id']} ({a['title']}): {error[0]}")
                if n:
                    started_at = i + 1
                    sonos.play_from_queue(random.randrange(n) if shuffle else 0)
                    break
            else:
                return jsonify({'error': 'None of the selected albums were found in the Sonos library'}), 404
        except Exception as e:
            logger.error(f"Holiday play failed: {e}", exc_info=True)
            return jsonify({'error': str(e)}), 500

    rest = albums[started_at:]

    def _fill():
        added = 0
        for a in rest:
            if _holiday_play_gen[0] != gen:
                logger.info("Holiday: newer Play started; stopping background fill")
                return
            try:
                with _holiday_play_lock:
                    if _holiday_play_gen[0] != gen:
                        return
                    n, error = _add_album_tracks(sonos, a['id'], keep=_keep(a))
                added += n
                if error:
                    logger.warning(f"Holiday: could not add album {a['id']} ({a['title']}): {error[0]}")
            except Exception as e:
                logger.error(f"Holiday: error adding album {a['id']}: {e}", exc_info=True)
        logger.info(f"Holiday: background fill added {added} track(s) from {len(rest)} album(s)")

    if rest:
        threading.Thread(target=_fill, daemon=True).start()
    return jsonify({'success': True, 'albums': len(albums), 'pending_albums': len(rest)})


@app.route('/stream/<int:track_id>')
def stream_track(track_id):
    """Stream an audio file with HTTP range request support (required for seeking on iOS/Safari)."""
    conn = sqlite3.connect(config['database_path'])
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute('SELECT path FROM tracks WHERE id = ?', (track_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return jsonify({'error': 'Track not found'}), 404

    path = row['path']
    if not os.path.isfile(path):
        return jsonify({'error': 'File not found on disk'}), 404

    file_size = os.path.getsize(path)
    ext = os.path.splitext(path)[1].lower().lstrip('.')
    mime = {'mp3': 'audio/mpeg', 'flac': 'audio/flac',
            'm4a': 'audio/mp4', 'aac': 'audio/aac',
            'ogg': 'audio/ogg', 'opus': 'audio/ogg'}.get(ext, 'audio/mpeg')

    range_header = request.headers.get('Range', '')
    byte_start, byte_end = 0, file_size - 1
    m = re.match(r'bytes=(\d+)-(\d*)', range_header)
    if m:
        byte_start = int(m.group(1))
        if m.group(2):
            byte_end = int(m.group(2))

    length = byte_end - byte_start + 1

    def generate(start, length):
        with open(path, 'rb') as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    status = 206 if m else 200
    rv = Response(generate(byte_start, length), status,
                  content_type=mime, direct_passthrough=True)
    rv.headers['Accept-Ranges'] = 'bytes'
    rv.headers['Content-Length'] = length
    if m:
        rv.headers['Content-Range'] = f'bytes {byte_start}-{byte_end}/{file_size}'
    return rv


if __name__ == '__main__':
    config = load_config()
    setup_file_logging()

    # Always run init so new tables/indexes are created if missing
    init_db()

    # Check if we should scan library (command line argument)
    if len(sys.argv) > 1 and sys.argv[1] == 'scan':
        full = '--full' in sys.argv[2:]
        logger.info(
            "Starting %s music library scan...",
            "full" if full else "incremental",
        )
        scan_music_library(full=full)
        logger.info("Scan complete. Exiting.")
        sys.exit(0)

    # Backfill missing cover art for albums that have none
    if len(sys.argv) > 1 and sys.argv[1] == 'backfill-art':
        backfill_art()
        logger.info("Backfill complete. Exiting.")
        sys.exit(0)

    port = config.get('port', 5000)
    logger.info(f"Starting Sonos Album Player on port {port}")
    logger.info(f"Run 'python app.py scan' to index your music library")
    
    # Keep the auto-reloader (convenient for scp-to-deploy) but disable the
    # interactive debugger — the Werkzeug debug console is a remote-code-execution
    # risk on an unauthenticated app bound to 0.0.0.0, and its error pages leak source.
    app.run(host='0.0.0.0', port=port, use_reloader=True, use_debugger=False, threaded=True)