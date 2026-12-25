"""Persistent osu! records and member-owned Bancho monitoring workers."""
import fcntl
import json
import os
import random
import re
import socket
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.services.osu_irc import credential_current, decrypt_password, set_connection_status

# Match public profile scores to previously recorded multiplayer rounds. Older
# match records lack score IDs, so use the map, score and play time as a fallback.
# Profile scores and match completion timestamps can differ by several seconds.
PROFILE_MATCH = """
    m.user_id=p.user_id AND m.beatmap_id=p.beatmap_id
    AND (m.mode IS NULL OR m.mode=p.mode)
    AND (
        (m.api_score_id IS NOT NULL AND m.api_score_id=p.api_score_id)
        OR (m.legacy_score_id IS NOT NULL AND m.legacy_score_id=p.legacy_score_id)
        OR (
            (m.api_score_id IS NULL OR p.api_score_id IS NULL OR m.api_score_id=p.api_score_id)
            AND (m.legacy_score_id IS NULL OR p.legacy_score_id IS NULL OR m.legacy_score_id=p.legacy_score_id)
            AND ((m.score=p.score AND (m.score>0 OR m.game_started_at IS NOT NULL
                OR ABS(julianday(m.played_at)-julianday(p.played_at))<=2.0/86400))
             OR (m.game_started_at IS NOT NULL AND m.accuracy IS NOT NULL
                AND p.accuracy IS NOT NULL AND ABS(m.accuracy-p.accuracy)<0.00001
                AND m.max_combo IS NOT NULL AND m.max_combo=p.max_combo))
            AND (m.max_combo IS NULL OR p.max_combo IS NULL OR m.max_combo=p.max_combo)
            AND (m.accuracy IS NULL OR p.accuracy IS NULL OR ABS(m.accuracy-p.accuracy)<0.0001)
            AND julianday(p.played_at)<=julianday(m.played_at)+30.0/86400
            AND julianday(p.played_at)>=COALESCE(julianday(m.game_started_at),julianday(m.played_at)-120.0/86400)-30.0/86400
        )
    )
"""


def ensure_schema(tx):
    for statement in (
        """CREATE TABLE IF NOT EXISTS osu_playlists (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, creator_id TEXT, creator_name TEXT, min_stars REAL, max_stars REAL)""",
        """CREATE TABLE IF NOT EXISTS osu_playlist_sequence (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1), last_id INTEGER NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS osu_playlist_editors (
            playlist_id INTEGER NOT NULL REFERENCES osu_playlists(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL, PRIMARY KEY (playlist_id, user_id))""",
        """CREATE TABLE IF NOT EXISTS osu_maps (
            playlist_id INTEGER NOT NULL REFERENCES osu_playlists(id),
            beatmap_id INTEGER NOT NULL, title TEXT NOT NULL,
            PRIMARY KEY (playlist_id, beatmap_id))""",
        """CREATE TABLE IF NOT EXISTS osu_rooms (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            playlist_id INTEGER REFERENCES osu_playlists(id),
            active INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT '等待連線',
            players TEXT NOT NULL DEFAULT '[]', beatmap_id INTEGER,
            random_pending INTEGER NOT NULL DEFAULT 0, synced_at INTEGER,
            started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, owner_id TEXT, monitor_osu_user_id INTEGER)""",
        """CREATE TABLE IF NOT EXISTS osu_beatmaps (
            id INTEGER PRIMARY KEY, metadata TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS osu_room_refresh (
            room_id INTEGER PRIMARY KEY REFERENCES osu_rooms(id), requested_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS osu_scores (
            room_id INTEGER NOT NULL, game_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            username TEXT NOT NULL, beatmap_id INTEGER NOT NULL, title TEXT NOT NULL,
            played_at TEXT NOT NULL, score INTEGER NOT NULL, statistics TEXT NOT NULL, accuracy REAL, max_combo INTEGER,
            PRIMARY KEY (room_id, game_id, user_id))""",
        "CREATE INDEX IF NOT EXISTS osu_scores_beatmap_user ON osu_scores (beatmap_id,user_id)",
        """CREATE TABLE IF NOT EXISTS osu_profile_scores (
            source_key TEXT PRIMARY KEY, user_id INTEGER NOT NULL, username TEXT NOT NULL,
            beatmap_id INTEGER NOT NULL, title TEXT NOT NULL, played_at TEXT NOT NULL,
            score INTEGER NOT NULL, statistics TEXT NOT NULL, accuracy REAL, max_combo INTEGER,
            mode TEXT, mods TEXT, pp REAL, play_type TEXT NOT NULL,
            api_score_id TEXT, legacy_score_id TEXT)""",
        "CREATE INDEX IF NOT EXISTS osu_profile_scores_user_map ON osu_profile_scores (user_id,beatmap_id)",
        "CREATE INDEX IF NOT EXISTS osu_profile_scores_map_user ON osu_profile_scores (beatmap_id,user_id)",
        """CREATE TABLE IF NOT EXISTS osu_player_statistics (
            user_id INTEGER NOT NULL, mode TEXT NOT NULL,
            global_rank INTEGER, country_rank INTEGER, pp REAL,
            PRIMARY KEY (user_id,mode))""",
        """CREATE TABLE IF NOT EXISTS osu_player_statistics_history (
            user_id INTEGER NOT NULL, mode TEXT NOT NULL, recorded_on TEXT NOT NULL,
            global_rank INTEGER, country_rank INTEGER, pp REAL,
            PRIMARY KEY (user_id,mode,recorded_on))""",
        """CREATE TABLE IF NOT EXISTS osu_player_sync (
            user_id INTEGER PRIMARY KEY, token TEXT NOT NULL, status TEXT NOT NULL,
            started_at INTEGER NOT NULL, finished_at INTEGER, error TEXT)""",
    ):
        tx.execute(statement)
    tx.execute('INSERT OR IGNORE INTO osu_playlist_sequence SELECT 1, COALESCE(MAX(id),0) FROM osu_playlists')
    playlist_columns = {column['name'] for column in tx.query('PRAGMA table_info(osu_playlists)')}
    for column, kind in (('creator_id', 'TEXT'), ('creator_name', 'TEXT'), ('min_stars', 'REAL'), ('max_stars', 'REAL')):
        if column not in playlist_columns:
            tx.execute(f'ALTER TABLE osu_playlists ADD COLUMN {column} {kind}')
    room_columns = {column['name'] for column in tx.query('PRAGMA table_info(osu_rooms)')}
    for column, kind in (('owner_id', 'TEXT'), ('monitor_osu_user_id', 'INTEGER'), ('random_target', 'INTEGER'),
                         ('random_conditions', "TEXT NOT NULL DEFAULT '{}'")):
        if column not in room_columns:
            tx.execute(f'ALTER TABLE osu_rooms ADD COLUMN {column} {kind}')
    if 'owner_id' not in room_columns:
        # The old global account did not record a member owner. Keep its scores and retire its monitoring.
        tx.execute("UPDATE osu_rooms SET active=0,status='請重新建立監聽',random_pending=0 WHERE active=1 AND owner_id IS NULL")
        tx.execute('DELETE FROM osu_room_refresh WHERE room_id IN (SELECT id FROM osu_rooms WHERE owner_id IS NULL)')
    score_columns = {column['name'] for column in tx.query('PRAGMA table_info(osu_scores)')}
    for column, kind in (('accuracy', 'REAL'), ('max_combo', 'INTEGER'), ('mode', 'TEXT'),
                         ('mods', 'TEXT'), ('pp', 'REAL'), ('api_score_id', 'TEXT'),
                         ('legacy_score_id', 'TEXT'), ('game_started_at', 'TEXT'),
                         ('metadata_checked', 'INTEGER NOT NULL DEFAULT 0'), ('passed', 'INTEGER'),
                         ('pp_checks', 'INTEGER NOT NULL DEFAULT 0')):
        if column not in score_columns:
            tx.execute(f'ALTER TABLE osu_scores ADD COLUMN {column} {kind}')
    if 'passed' not in score_columns:
        tx.execute('UPDATE osu_scores SET metadata_checked=0')
    profile_columns = {column['name'] for column in tx.query('PRAGMA table_info(osu_profile_scores)')}
    if 'passed' not in profile_columns:
        tx.execute('ALTER TABLE osu_profile_scores ADD COLUMN passed INTEGER')
    if not {'accuracy', 'max_combo'}.issubset(score_columns):
        # Revisit existing matches once to populate newly recorded score attributes.
        tx.execute('UPDATE osu_rooms SET synced_at=NULL')
    history_columns = {column['name'] for column in tx.query('PRAGMA table_info(osu_player_statistics_history)')}
    if 'observed_at' not in history_columns:
        tx.execute('ALTER TABLE osu_player_statistics_history ADD COLUMN observed_at INTEGER')
    view_sql = f"""CREATE VIEW osu_recorded_scores AS
        SELECT 'multi:' || m.room_id || ':' || m.game_id || ':' || m.user_id AS record_id,
            m.room_id,m.game_id,m.user_id,m.username,m.beatmap_id,m.title,m.played_at,m.score,
            m.statistics,m.accuracy,m.max_combo,'multi' AS play_type,
            COALESCE(m.mode,p.mode) AS mode,COALESCE(m.mods,p.mods) AS mods,COALESCE(m.pp,p.pp) AS pp,
            COALESCE(m.passed,p.passed,CASE WHEN COALESCE(m.pp,p.pp) IS NOT NULL THEN 1 ELSE 0 END) AS passed
        FROM osu_scores m LEFT JOIN osu_profile_scores p ON p.source_key=(
            SELECT p.source_key FROM osu_profile_scores p WHERE {PROFILE_MATCH}
            ORDER BY p.played_at DESC,p.source_key LIMIT 1)
        UNION ALL
        SELECT 'profile:' || p.source_key,0,0,p.user_id,p.username,p.beatmap_id,p.title,p.played_at,p.score,
            p.statistics,p.accuracy,p.max_combo,p.play_type,p.mode,p.mods,p.pp,COALESCE(p.passed,CASE WHEN p.pp IS NOT NULL THEN 1 ELSE 0 END)
        FROM osu_profile_scores p
        WHERE NOT EXISTS(SELECT 1 FROM osu_scores m WHERE {PROFILE_MATCH})
    """.strip()
    existing_view = tx.query("SELECT sql FROM sqlite_master WHERE type='view' AND name='osu_recorded_scores'")
    if not existing_view or existing_view[0]['sql'].strip() != view_sql:
        tx.execute('DROP VIEW IF EXISTS osu_recorded_scores')
        tx.execute(view_sql)


def beatmap_id(value):
    value = str(value).strip()
    match = re.fullmatch(r'(?:https://osu\.ppy\.sh/(?:beatmaps/|b/|beatmapsets/\d+#(?:osu|taiko|fruits|mania)/))?(\d+)', value)
    if not match or not 0 < int(match[1]) < 2**31:
        raise ValueError('請輸入有效的圖譜難度 ID 或 osu! 圖譜連結')
    return int(match[1])


class OsuAPI:
    def __init__(self):
        self.token = ''
        self.expires = 0

    @property
    def configured(self):
        return bool(os.getenv('OSU_CLIENT_ID') and os.getenv('OSU_CLIENT_SECRET'))

    def get(self, path, *, version=None):
        if not self.configured:
            raise ValueError('尚未設定 osu! API 憑證')
        if time.time() >= self.expires:
            body = json.dumps(dict(client_id=os.environ['OSU_CLIENT_ID'],
                                   client_secret=os.environ['OSU_CLIENT_SECRET'],
                                   grant_type='client_credentials', scope='public')).encode()
            with urlopen(Request('https://osu.ppy.sh/oauth/token', data=body,
                                 headers={'Content-Type': 'application/json'}), timeout=10) as response:
                data = json.load(response)
            self.token = data['access_token']
            self.expires = time.time() + data['expires_in'] - 60
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json'}
        if version:
            headers['x-api-version'] = version
        with urlopen(Request('https://osu.ppy.sh/api/v2/' + path, headers=headers), timeout=10) as response:
            return json.load(response)


def map_title(beatmap):
    beatmap = beatmap or {}
    beatmapset = beatmap.get('beatmapset') or {}
    title = beatmapset.get("title")
    if not title:
        return f"Beatmap #{beatmap.get('id', '?')} [{beatmap.get('version', '')}]"
    return f"{beatmapset.get('artist', '')} - {title} [{beatmap.get('version', '')}]"



def beatmap_metadata(beatmap):
    beatmapset = beatmap.get('beatmapset') or {}
    covers = beatmapset.get('covers') or {}
    return {
        'id': beatmap['id'],
        'title': beatmapset.get('title'),
        'artist': beatmapset.get('artist'),
        'version': beatmap.get('version'),
        'creator': beatmapset.get('creator'),
        'cover': covers.get('cover@2x') or covers.get('cover'),
        'mode': beatmap.get('mode'),
        'stars': beatmap.get('difficulty_rating'),
        'bpm': beatmap.get('bpm'),
        'cs': beatmap.get('cs'),
        'ar': beatmap.get('ar'),
        'od': beatmap.get('accuracy'),
        'hp': beatmap.get('drain'),
        'total_length': beatmap.get('total_length'),
    }


def store_beatmap(tx, beatmap):
    metadata = beatmap_metadata(beatmap)
    tx.execute('INSERT OR REPLACE INTO osu_beatmaps VALUES (?,?)', (metadata['id'], json.dumps(metadata)))


def search_random_beatmap(api, ranges, current_id, mode):
    """Search sets, then enforce the bounds on each individual difficulty."""
    terms = []
    for field, (low, high) in ranges.items():
        if low is not None:
            terms.append(f'{field}>={low}')
        if high is not None:
            terms.append(f'{field}<={high}')
    params = {'q': ' '.join(terms), 'm': ('osu', 'taiko', 'fruits', 'mania').index(mode),
              'sort': random.choice(('ranked_desc', 'plays_desc', 'favourites_desc', 'difficulty_desc'))}
    for _ in range(3):
        page = api.get('beatmapsets/search?' + urlencode(params))
        candidates = []
        for beatmapset in page['beatmapsets']:
            for beatmap in beatmapset.get('beatmaps') or []:
                if beatmap.get('mode') != mode or beatmap['id'] == current_id:
                    continue
                entry = {**beatmap, 'beatmapset': beatmapset}
                metadata = beatmap_metadata(entry)
                if all(metadata[field] is not None
                       and (low is None or metadata[field] >= low)
                       and (high is None or metadata[field] <= high)
                       for field, (low, high) in ranges.items()):
                    candidates.append(entry)
        if candidates:
            return random.choice(candidates)
        if not page.get('cursor_string'):
            break
        params['cursor_string'] = page['cursor_string']
    return None


def parse_mods(value):
    """Convert Bancho long names and acronyms to common mod abbreviations."""
    aliases = {
        'nofail': 'NF', 'easy': 'EZ', 'hidden': 'HD', 'hardrock': 'HR',
        'suddendeath': 'SD', 'doubletime': 'DT', 'relax': 'RX',
        'halftime': 'HT', 'nightcore': 'NC', 'flashlight': 'FL',
        'autoplay': 'AT', 'spunout': 'SO', 'autopilot': 'AP', 'perfect': 'PF',
        'fadein': 'FI', 'random': 'RD', 'mirror': 'MR', 'scorev2': 'V2',
        'key1': '1K', 'key2': '2K', 'key3': '3K', 'key4': '4K',
        'key5': '5K', 'key6': '6K', 'key7': '7K', 'key8': '8K', 'key9': '9K',
    }
    mods = []
    for mod in re.split(r'[,/\s]+', value):
        mod = mod.strip()
        key = re.sub(r'\s+', '', mod).lower()
        if key in ('', 'none', 'nomod', 'nm', 'freemod', 'host', 'teamblue', 'teamred'):
            continue
        mods.append(aliases.get(key, mod))
    return mods


def score_mode(score, fallback=None):
    mode = next((score[key] for key in ('mode', 'ruleset_id', 'mode_int') if score.get(key) is not None), fallback)
    if isinstance(mode, int):
        return {0: 'osu', 1: 'taiko', 2: 'fruits', 3: 'mania'}.get(mode)
    return 'fruits' if mode == 'catch' else mode


def score_mods(value):
    if value is None:
        return None
    if isinstance(value, str):
        return parse_mods(value)
    return [mod.get('acronym') if isinstance(mod, dict) else mod for mod in value
            if isinstance(mod, str) or (isinstance(mod, dict) and mod.get('acronym'))]


def score_ids(score):
    api_id = score.get('id')
    legacy_id = score.get('legacy_score_id')
    if 'score' in score and 'total_score' not in score:
        legacy_id = legacy_id or api_id
        api_id = None
    return (str(api_id) if api_id else None, str(legacy_id) if legacy_id else None)


def score_reference(score, mode):
    """Normalize the fields used to match a public score to a multiplayer round."""
    api_id, legacy_id = score_ids(score)
    value = score.get('score')
    if value is None:
        value = score.get('legacy_total_score') or score.get('total_score', 0)
    return {
        'user_id': score.get('user_id'), 'beatmap_id': score.get('beatmap_id') or (score.get('beatmap') or {}).get('id'),
        'mode': score_mode(score, mode), 'played_at': score.get('ended_at') or score.get('created_at'),
        'score': value, 'accuracy': score.get('accuracy'), 'max_combo': score.get('max_combo'),
        'api_score_id': api_id, 'legacy_score_id': legacy_id,
    }


def score_passed(score):
    for value in (score.get('passed'), (score.get('match') or {}).get('pass')):
        if isinstance(value, (bool, int)) and value in (0, 1):
            return int(value)
    return None


def match_score_attributes(score, game):
    mods = score_mods(score.get('mods'))
    game_mods = score_mods(game.get('mods'))
    combined = None if mods is None and game_mods is None else json.dumps(list(dict.fromkeys((game_mods or []) + (mods or []))))
    api_id, legacy_id = score_ids(score)
    return (score.get('accuracy'), score.get('max_combo'), score_mode(score, score_mode(game)), combined,
            score.get('pp'), api_id, legacy_id, game.get('start_time'), score_passed(score))


def enrich_match_score(tx, room_id, game_id, user_id, attributes):
    tx.execute('''UPDATE osu_scores SET accuracy=COALESCE(?,accuracy),max_combo=COALESCE(?,max_combo),
        mode=COALESCE(?,mode),mods=COALESCE(?,mods),pp=COALESCE(?,pp),
        api_score_id=COALESCE(?,api_score_id),legacy_score_id=COALESCE(?,legacy_score_id),
        game_started_at=COALESCE(?,game_started_at),passed=COALESCE(?,passed),metadata_checked=1
        WHERE room_id=? AND game_id=? AND user_id=?''', (*attributes, room_id, game_id, user_id))

def match_pages(api, room_id, synced_at=None, cancel=None):
    path = f"matches/{room_id}?limit=100"
    pages = []
    cursor = None
    while True:
        if cancel is not None and cancel.is_set():
            return
        page = api.get(path)
        pages.append(page)
        events = page['events']
        if not events or events[0]['id'] <= page['first_event_id']:
            break
        oldest = events[0]['id']
        if cursor is not None and oldest >= cursor:
            raise ValueError('osu! match pagination did not advance')
        cursor = oldest
        if synced_at:
            cutoff = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(synced_at - 3600))
            if events[0]['timestamp'][:19] < cutoff:
                break
        path = f"matches/{room_id}?limit=100&before={oldest}"
    return pages


def sync_match(sql, api, room, *, existing_only=False, cancel=None):
    """Import completed games or fill missing attributes on already saved scores."""
    pages = match_pages(api, room['id'], room['synced_at'], cancel)
    if pages is None:
        return
    users = {u['id']: u['username'] for page in pages for u in page['users']}
    with sql.transaction(immediate=True) as tx:
        if cancel is not None and cancel.is_set():
            return
        current = tx.query('SELECT active,started_at,owner_id,monitor_osu_user_id FROM osu_rooms WHERE id=?', (room['id'],))
        if not current:
            return
        saved = current[0]
        if (bool(saved['active']) != (not existing_only)
                or saved['started_at'] != room['started_at']
                or saved['owner_id'] != room.get('owner_id')
                or saved['monitor_osu_user_id'] != room.get('monitor_osu_user_id')):
            return
        for page in reversed(pages):
            for event in page['events']:
                game = event.get('game')
                if not game or not game.get('end_time'):
                    continue
                before_monitoring = game['end_time'].replace('T', ' ')[:19] < room['started_at']
                for score in game['scores']:
                    attributes = match_score_attributes(score, game)
                    if existing_only or before_monitoring:
                        # Only enrich existing records outside the active monitoring period.
                        enrich_match_score(tx, room['id'], game['id'], score['user_id'], attributes)
                        continue
                    tx.execute("""INSERT INTO osu_scores
                        (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics,accuracy,max_combo,
                         mode,mods,pp,api_score_id,legacy_score_id,game_started_at,passed,metadata_checked)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
                        ON CONFLICT(room_id,game_id,user_id) DO UPDATE SET
                        username=excluded.username, score=excluded.score, statistics=excluded.statistics,
                        title=excluded.title, accuracy=COALESCE(excluded.accuracy,osu_scores.accuracy),
                        max_combo=COALESCE(excluded.max_combo,osu_scores.max_combo),
                        mode=COALESCE(excluded.mode,osu_scores.mode),mods=COALESCE(excluded.mods,osu_scores.mods),
                        pp=COALESCE(excluded.pp,osu_scores.pp),api_score_id=COALESCE(excluded.api_score_id,osu_scores.api_score_id),
                        legacy_score_id=COALESCE(excluded.legacy_score_id,osu_scores.legacy_score_id),
                        game_started_at=COALESCE(excluded.game_started_at,osu_scores.game_started_at),
                        passed=COALESCE(excluded.passed,osu_scores.passed),metadata_checked=1""",
                        (room['id'], game['id'], score['user_id'], users.get(score['user_id'], str(score['user_id'])),
                         game['beatmap_id'], map_title(game.get('beatmap')), game['end_time'],
                         score.get('score', score.get('total_score', 0)), json.dumps(score.get('statistics') or {}), *attributes))
        tx.execute('UPDATE osu_rooms SET synced_at=?, active=CASE WHEN ? THEN 0 ELSE active END WHERE id=?',
                   (int(time.time()), bool(pages[0]['match'].get('end_time')), room['id']))


def fill_room_pp(sql, api, rid, cancel):
    """Only update matching room scores. Never import unrelated profile plays."""
    with sql.transaction() as tx:
        players = tx.query(f"""SELECT m.user_id,COALESCE(m.mode,'osu') AS mode,
            GROUP_CONCAT(DISTINCT m.beatmap_id) AS beatmap_ids
            FROM osu_scores m WHERE m.room_id=? AND m.pp IS NULL AND m.passed IS NOT 0
            AND m.pp_checks<3 AND NOT EXISTS (
                SELECT 1 FROM osu_profile_scores p WHERE p.pp IS NOT NULL AND {PROFILE_MATCH})
            GROUP BY m.user_id,COALESCE(m.mode,'osu')
            ORDER BY MIN(m.pp_checks),MAX(m.played_at) DESC LIMIT 16""", (rid,))
    for player in players:
        if cancel.is_set():
            return
        uid, mode = player['user_id'], player['mode']
        beatmap_ids = set(player['beatmap_ids'].split(','))
        try:
            recent = api.get(f'users/{uid}/scores/recent?mode={mode}&limit=100', version='20220705')
            if not isinstance(recent, list):
                return
            references = [(score_reference(score, mode), score['pp']) for score in recent
                          if score.get('pp') is not None and score.get('user_id') == uid]
        except (OSError, ValueError, KeyError, TypeError):
            return
        if cancel.is_set():
            return
        with sql.transaction(immediate=True) as tx:
            for reference, pp in references:
                if str(reference['beatmap_id']) not in beatmap_ids or not reference['played_at']:
                    continue
                tx.execute(f"""WITH p AS (SELECT :user_id AS user_id,:beatmap_id AS beatmap_id,
                    :mode AS mode,:played_at AS played_at,:score AS score,:accuracy AS accuracy,
                    :max_combo AS max_combo,:api_score_id AS api_score_id,:legacy_score_id AS legacy_score_id)
                    UPDATE osu_scores AS m SET pp=:pp WHERE m.room_id=:rid AND m.pp IS NULL
                    AND m.passed IS NOT 0 AND EXISTS (SELECT 1 FROM p WHERE {PROFILE_MATCH})""",
                    {**reference, 'rid': rid, 'pp': pp})
            tx.execute("""UPDATE osu_scores SET pp_checks=pp_checks+1
                WHERE room_id=? AND user_id=? AND COALESCE(mode,'osu')=? AND pp IS NULL
                AND passed IS NOT 0 AND pp_checks<3""", (rid, uid, mode))


class IrcAuthenticationError(ConnectionError):
    pass


class Monitor:
    def __init__(self, sql, credential=None, password=''):
        self.sql = sql
        self.api = OsuAPI()
        self.pp_api = OsuAPI()
        self.pp_workers = {}
        credential = credential or {}
        self.owner_id = credential.get('discord_user_id')
        self.osu_user_id = credential.get('osu_user_id')
        self.revision = credential.get('revision')
        self.username = credential.get('username', '')
        self.password = password
        self.stop_event = threading.Event()
        self.sock = None
        self.joined = set()
        self.settings_received = set()
        self.slots = {}
        self.player_counts = {}
        self.room_mods = {}
        self.refresh_sent = {}
        self.buffer = b''

    def send(self, message):
        self.sock.sendall((message + '\r\n').encode())

    def current(self, tx):
        return not self.stop_event.is_set() and credential_current(tx, self.owner_id, self.revision)

    def owned_rooms(self, tx):
        if not self.current(tx):
            return []
        return tx.query('''SELECT r.*,q.requested_at AS refresh_requested_at
            FROM osu_rooms r LEFT JOIN osu_room_refresh q ON q.room_id=r.id
            WHERE r.active=1 AND r.owner_id=? AND r.monitor_osu_user_id=?''',
            (self.owner_id, self.osu_user_id))

    def owns_room(self, tx, room):
        return self.current(tx) and bool(tx.query(
            'SELECT 1 FROM osu_rooms WHERE id=? AND active=1 AND owner_id=? AND monitor_osu_user_id=?',
            (room, self.owner_id, self.osu_user_id)))

    def status(self, room, status):
        with self.sql.transaction(immediate=True) as tx:
            if self.owns_room(tx, room):
                tx.execute('UPDATE osu_rooms SET status=? WHERE id=?', (status, room))

    def connection_status(self, status, *, verified=False, invalid=False, room_status=None):
        with self.sql.transaction(immediate=True) as tx:
            if not self.current(tx):
                return False
            set_connection_status(tx, self.owner_id, self.revision, status, verified=verified, invalid=invalid)
            if room_status:
                tx.execute("UPDATE osu_rooms SET status=?,players='[]',random_pending=0 WHERE active=1 AND owner_id=? AND monitor_osu_user_id=?",
                           (room_status, self.owner_id, self.osu_user_id))
            return True

    def stop(self):
        self.stop_event.set()
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle(self, line):
        if line.startswith('PING '):
            self.send('PONG ' + line[5:])
            return
        kick = re.match(r'^:[^ ]+ KICK #mp_(\d+) (\S+)(?: :.*)?$', line)
        if kick:
            if kick[2].lower() == self.username.lower():
                room = int(kick[1])
                self.joined.discard(room)
                self.settings_received.discard(room)
                self.status(room, '等待加入房間')
            return
        match = re.match(r'^:([^! ]+)(?:![^ ]+)? (\S+) :?(#mp_(\d+))(?: :(.*))?$', line)
        if not match:
            return
        sender, command, channel, room, message = match.groups()
        room = int(room)
        with self.sql.transaction() as tx:
            if not self.owns_room(tx, room):
                return
        if command == 'JOIN' and sender.lower() == self.username.lower():
            self.joined.add(room)
            self.status(room, '等待房間資料')
            self.send(f'PRIVMSG {channel} :!mp settings')
        if command == 'PART' and sender.lower() == self.username.lower():
            self.joined.discard(room)
            self.settings_received.discard(room)
            self.status(room, '等待加入房間')
        if command != 'PRIVMSG' or sender.lower() != 'banchobot' or message is None:
            return
        if re.match(r'^(?:You are not allowed|You do not have permission|You must be (?:the host|a referee))', message, re.IGNORECASE):
            self.settings_received.discard(room)
            self.status(room, '房間權限不足')
            return
        if message.startswith('Room name:'):
            self.room_mods[room] = []
        if message.startswith('Active mods:'):
            self.room_mods[room] = parse_mods(message.partition(':')[2])
        if message.startswith('Room name:') or message.startswith('Players:'):
            self.slots[room] = []
        count = re.match(r'Players: (\d+)', message)
        if count:
            self.player_counts[room] = int(count[1])
        beatmap = re.search(r'Beatmap(?: changed to)?(?::)? (?:.*?)https://osu\.ppy\.sh/(?:b|beatmaps)/(\d+)', message)
        slot = re.match(r'Slot \d+\s+.+?\s+https://osu\.ppy\.sh/(?:u|users)/(\d+)\s+(.+)', message)
        if slot:
            player_text = slot[2].strip()
            metadata = re.search(r'\s+\[([^]]*)\]$', player_text)
            username = player_text[:metadata.start()].strip() if metadata else player_text
            mods = parse_mods(metadata[1]) if metadata else []
            global_mods = self.room_mods.get(room)
            combined = list(dict.fromkeys((global_mods or []) + mods))
            self.slots.setdefault(room, []).append(dict(id=int(slot[1]), username=username,
                                                       mods=combined if global_mods is not None or mods else None))
        if beatmap or slot or message.startswith('Players:'):
            with self.sql.transaction(immediate=True) as tx:
                if not self.owns_room(tx, room):
                    return
                if beatmap:
                    tx.execute('UPDATE osu_rooms SET beatmap_id=? WHERE id=?', (int(beatmap[1]), room))
                if slot or message.startswith('Players:'):
                    tx.execute('UPDATE osu_rooms SET players=? WHERE id=?', (json.dumps(self.slots.get(room, [])), room))
                    if self.player_counts.get(room) == len(self.slots.get(room, [])):
                        self.settings_received.add(room)
                        tx.execute("UPDATE osu_rooms SET status='監聽中' WHERE id=?", (room,))
                        if room in self.refresh_sent:
                            requested_at = self.refresh_sent.pop(room)
                            tx.execute('DELETE FROM osu_room_refresh WHERE room_id=? AND requested_at=?', (room, requested_at))

        if beatmap and self.api.configured:
            self.cache_beatmap(int(beatmap[1]))

    def cache_beatmap(self, bid):
        with self.sql.transaction() as tx:
            cached = tx.query('SELECT metadata FROM osu_beatmaps WHERE id=?', (bid,))
            if cached and 'total_length' in json.loads(cached[0]['metadata']):
                return
        try:
            beatmap = self.api.get(f'beatmaps/{bid}')
            with self.sql.transaction(immediate=True) as tx:
                store_beatmap(tx, beatmap)
        except (OSError, ValueError, KeyError, TypeError):
            # A failed lookup can be retried on the next settings response.
            return

    def choose_random_map(self, rid):
        with self.sql.transaction(immediate=True) as tx:
            if not self.owns_room(tx, rid):
                return False
            pending = tx.query('SELECT playlist_id,beatmap_id,random_target FROM osu_rooms WHERE id=? AND active=1 AND random_pending=1', (rid,))
            if not pending:
                return False
            room = pending[0]
            chosen = room['random_target']
            if room['playlist_id'] is not None:
                maps = tx.query('SELECT beatmap_id FROM osu_maps WHERE playlist_id=?', (room['playlist_id'],))
                alternatives = [entry for entry in maps if entry['beatmap_id'] != room['beatmap_id']]
                chosen = random.choice(alternatives or maps)['beatmap_id'] if maps else None
            if chosen:
                self.send(f'PRIVMSG #mp_{rid} :!mp map {chosen}')
            tx.execute('UPDATE osu_rooms SET random_pending=0,random_target=NULL WHERE id=?', (rid,))
            return bool(chosen)

    def run_connected(self):
        self.joined.clear()
        self.settings_received.clear()
        self.refresh_sent.clear()
        self.player_counts.clear()
        self.room_mods.clear()
        requested = set()
        self.buffer = b''
        self.sock = socket.create_connection(('irc.ppy.sh', 6667), timeout=10)
        with self.sock:
            self.sock.settimeout(1)
            with self.sql.transaction(immediate=True) as tx:
                if not self.current(tx):
                    return
                self.send('PASS ' + self.password)
                self.send('NICK ' + self.username)
                self.send(f'USER {self.username} 0 * :{self.username}')
            ready = False
            last_poll = {}
            last_score_poll = {}
            last_check = 0
            login_deadline = time.monotonic() + 20
            while not self.stop_event.is_set():
                try:
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        raise ConnectionError()
                    self.buffer += chunk
                    while b'\n' in self.buffer:
                        raw, self.buffer = self.buffer.split(b'\n', 1)
                        line = raw.decode(errors='replace').rstrip('\r')
                        numeric = re.match(r'^:\S+ (\d{3}) ', line)
                        code = numeric[1] if numeric else None
                        if code == '464' or (not ready and 'bad authentication token' in line.lower()):
                            raise IrcAuthenticationError()
                        if code == '433' or line.startswith('ERROR'):
                            raise ConnectionError()
                        if code in ('403', '471', '473', '474', '475', '482'):
                            channel = re.search(r'#mp_(\d+)', line)
                            if channel:
                                self.status(int(channel[1]), '無法加入房間或房間權限不足')
                        if code == '001' and not ready:
                            with self.sql.transaction(immediate=True) as tx:
                                if not self.current(tx):
                                    return
                                rooms = self.owned_rooms(tx)
                                set_connection_status(tx, self.owner_id, self.revision,
                                                      'connected' if rooms else 'verified', verified=True)
                            ready = True
                            if not rooms:
                                return
                        self.handle(line)
                except socket.timeout:
                    pass
                now = time.monotonic()
                if not ready and now >= login_deadline:
                    raise ConnectionError()
                if not ready or now - last_check < 1:
                    continue
                last_check = now
                with self.sql.transaction() as tx:
                    if not self.current(tx):
                        return
                    rooms = self.owned_rooms(tx)
                if not rooms:
                    self.connection_status('verified', verified=True)
                    return
                active = {room['id'] for room in rooms}
                for room in requested - active:
                    self.send(f'PART #mp_{room}')
                    self.pp_workers.pop(room, None)
                    self.joined.discard(room)
                    self.settings_received.discard(room)
                    last_poll.pop(room, None)
                    last_score_poll.pop(room, None)
                    self.refresh_sent.pop(room, None)
                requested &= active
                for room in rooms:
                    rid = room['id']
                    manual = room['refresh_requested_at']
                    due = now - last_poll.get(rid, -60) >= 60 or (manual is not None and self.refresh_sent.get(rid) != manual)
                    score_due = self.api.configured and (
                        now - last_score_poll.get(rid, -60) >= 60 or (due and manual is not None))
                    if not due and not score_due and not (rid in self.joined and room['random_pending']):
                        continue
                    if due:
                        last_poll[rid] = now
                        if manual is not None:
                            self.refresh_sent[rid] = manual
                    if rid not in self.joined:
                        if due:
                            self.send(f'JOIN #mp_{rid}')
                            requested.add(rid)
                            self.status(rid, '等待加入房間')
                    else:
                        changed = self.choose_random_map(rid) if room['random_pending'] else False
                        if due or changed:
                            self.send(f'PRIVMSG #mp_{rid} :!mp settings')
                    if score_due and rid in self.joined and not room['random_pending'] and (due or rid not in self.refresh_sent):
                        last_score_poll[rid] = now
                        try:
                            sync_match(self.sql, self.api, room, cancel=self.stop_event)
                            worker = self.pp_workers.get(rid)
                            if not worker or not worker.is_alive():
                                worker = threading.Thread(target=fill_room_pp,
                                    args=(self.sql, self.pp_api, rid, self.stop_event),
                                    daemon=True, name='osu-room-pp')
                                self.pp_workers[rid] = worker
                                worker.start()
                        except (OSError, ValueError, KeyError, TypeError):
                            self.status(rid, 'IRC 已連線，成績同步失敗' if rid in self.settings_received else '等待房間資料／成績同步失敗')

    def run(self):
        while not self.stop_event.is_set():
            try:
                with self.sql.transaction() as tx:
                    if not self.current(tx):
                        return
                    if not self.owned_rooms(tx) and tx.query(
                            'SELECT 1 FROM osu_irc_credentials WHERE discord_user_id=? AND revision=? AND verified_at IS NOT NULL',
                            (self.owner_id, self.revision)):
                        return
                self.run_connected()
                return
            except IrcAuthenticationError:
                self.connection_status('invalid', invalid=True, room_status='IRC 驗證失敗')
                return
            except (OSError, ValueError, sqlite3.Error):
                if self.stop_event.is_set():
                    return
                if not self.connection_status('offline', room_status='IRC 斷線，等待重連'):
                    return
                self.stop_event.wait(15)


def backfill_closed_rooms(sql):
    """Keep historical score enrichment single-instance across all account connections."""
    api = OsuAPI()
    retry = {}
    while True:
        now = time.monotonic()
        if api.configured:
            try:
                with sql.transaction() as tx:
                    pending = tx.query('''SELECT r.* FROM osu_rooms r WHERE r.active=0 AND r.synced_at IS NULL
                        AND EXISTS (SELECT 1 FROM osu_scores s WHERE s.room_id=r.id AND s.max_combo IS NULL)
                        ORDER BY r.id''')
                room = next((room for room in pending if retry.get(room['id'], 0) <= now), None)
                if room is not None:
                    try:
                        sync_match(sql, api, room, existing_only=True)
                        retry.pop(room['id'], None)
                    except (OSError, ValueError, KeyError, TypeError):
                        retry[room['id']] = now + 300
            except sqlite3.Error:
                pass
        time.sleep(60)


class MonitorSupervisor:
    def __init__(self, sql, secret):
        self.sql = sql
        self.secret = secret
        self.workers = {}

    def desired_credentials(self):
        with self.sql.transaction(immediate=True) as tx:
            # Credentials removed outside the osu API must not retain an active monitor.
            tx.execute("""UPDATE osu_rooms SET active=0,status='IRC 關聯已解除',random_pending=0
                WHERE active=1 AND NOT EXISTS (
                    SELECT 1 FROM osu_irc_credentials c WHERE c.discord_user_id=osu_rooms.owner_id
                    AND c.osu_user_id=osu_rooms.monitor_osu_user_id)""")
            tx.execute('DELETE FROM osu_room_refresh WHERE room_id IN (SELECT id FROM osu_rooms WHERE active=0)')
            return tx.query("""SELECT c.* FROM osu_irc_credentials c
                JOIN osu_account_links a ON a.discord_user_id=c.discord_user_id AND a.osu_user_id=c.osu_user_id
                WHERE c.status NOT IN ('invalid','key_error') AND (c.verified_at IS NULL OR EXISTS (
                    SELECT 1 FROM osu_rooms r WHERE r.active=1 AND r.owner_id=c.discord_user_id
                    AND r.monitor_osu_user_id=c.osu_user_id))""")

    def reconcile(self):
        desired = {credential['discord_user_id']: credential for credential in self.desired_credentials()}
        for owner, (monitor, thread) in list(self.workers.items()):
            credential = desired.get(owner)
            if credential is None or credential['revision'] != monitor.revision:
                monitor.stop()
                if credential is None:
                    with self.sql.transaction(immediate=True) as tx:
                        tx.execute("""UPDATE osu_irc_credentials SET status='verified'
                            WHERE discord_user_id=? AND revision=? AND status IN ('connected','offline') AND verified_at IS NOT NULL""",
                            (owner, monitor.revision))
            if not thread.is_alive():
                del self.workers[owner]
        for owner, credential in desired.items():
            if owner in self.workers:
                continue
            try:
                password = decrypt_password(self.secret, credential)
            except ValueError:
                with self.sql.transaction(immediate=True) as tx:
                    if credential_current(tx, owner, credential['revision']):
                        set_connection_status(tx, owner, credential['revision'], 'key_error', invalid=True)
                        tx.execute("UPDATE osu_rooms SET status='IRC 憑證無法解密',random_pending=0 WHERE owner_id=? AND active=1", (owner,))
                continue
            monitor = Monitor(self.sql, credential, password)
            thread = threading.Thread(target=monitor.run, daemon=True, name='osu-irc-member')
            self.workers[owner] = (monitor, thread)
            thread.start()

    def run(self, lock_path):
        from app.services.osu_accounts import ensure_account_schema

        Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                ensure_account_schema(tx)
                tx.execute("UPDATE osu_irc_credentials SET status='verified' WHERE status='connected'")
                tx.execute("UPDATE osu_rooms SET status='等待 IRC 連線',players='[]',random_pending=0 WHERE active=1")
            threading.Thread(target=backfill_closed_rooms, args=(self.sql,), daemon=True, name='osu-score-backfill').start()
            while True:
                try:
                    self.reconcile()
                except sqlite3.Error:
                    pass
                time.sleep(1)


def start_monitor(app):
    supervisor = MonitorSupervisor(app.extensions['sql'], app.config['SECRET_KEY'])
    threading.Thread(target=supervisor.run, args=(app.config['SQL_DATABASE_PATH'] + '.osu.lock',),
                     daemon=True, name='osu-monitor').start()
