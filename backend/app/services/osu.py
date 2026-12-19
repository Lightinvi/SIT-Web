"""Persistent osu! match records and a single Bancho monitoring worker."""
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
from urllib.request import Request, urlopen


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
            started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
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
    ):
        tx.execute(statement)
    tx.execute('INSERT OR IGNORE INTO osu_playlist_sequence SELECT 1, COALESCE(MAX(id),0) FROM osu_playlists')
    playlist_columns = {column['name'] for column in tx.query('PRAGMA table_info(osu_playlists)')}
    for column, kind in (('creator_id', 'TEXT'), ('creator_name', 'TEXT'), ('min_stars', 'REAL'), ('max_stars', 'REAL')):
        if column not in playlist_columns:
            tx.execute(f'ALTER TABLE osu_playlists ADD COLUMN {column} {kind}')
    score_columns = {column['name'] for column in tx.query('PRAGMA table_info(osu_scores)')}
    for column, kind in (('accuracy', 'REAL'), ('max_combo', 'INTEGER')):
        if column not in score_columns:
            tx.execute(f'ALTER TABLE osu_scores ADD COLUMN {column} {kind}')
    if not {'accuracy', 'max_combo'}.issubset(score_columns):
        # Revisit existing matches once to populate newly recorded score attributes.
        tx.execute('UPDATE osu_rooms SET synced_at=NULL')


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

    def get(self, path):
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
        with urlopen(Request('https://osu.ppy.sh/api/v2/' + path,
                             headers={'Authorization': 'Bearer ' + self.token,
                                      'Accept': 'application/json'}), timeout=10) as response:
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

def sync_match(sql, api, room, *, existing_only=False):
    """Import completed games or fill missing attributes on already saved scores."""
    path = f"matches/{room['id']}?limit=100"
    pages = []
    cursor = None
    while True:
        page = api.get(path)
        pages.append(page)
        events = page['events']
        if not events or events[0]['id'] <= page['first_event_id']:
            break
        oldest = events[0]['id']
        if cursor is not None and oldest >= cursor:
            raise ValueError('osu! match pagination did not advance')
        cursor = oldest
        if room['synced_at']:
            cutoff = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(room['synced_at'] - 3600))
            if events[0]['timestamp'][:19] < cutoff:
                break
        path = f"matches/{room['id']}?limit=100&before={oldest}"
    users = {u['id']: u['username'] for page in pages for u in page['users']}
    with sql.transaction(immediate=True) as tx:
        current = tx.query('SELECT active,started_at FROM osu_rooms WHERE id=?', (room['id'],))
        if not current or bool(current[0]['active']) != (not existing_only) or current[0]['started_at'] != room['started_at']:
            return
        for page in reversed(pages):
            for event in page['events']:
                game = event.get('game')
                if not game or not game.get('end_time'):
                    continue
                before_monitoring = game['end_time'].replace('T', ' ')[:19] < room['started_at']
                for score in game['scores']:
                    accuracy = score.get('accuracy')
                    max_combo = score.get('max_combo')
                    if existing_only or before_monitoring:
                        # Only enrich existing records outside the active monitoring period.
                        tx.execute('''UPDATE osu_scores SET accuracy=COALESCE(?,accuracy),max_combo=COALESCE(?,max_combo)
                            WHERE room_id=? AND game_id=? AND user_id=?''',
                                   (accuracy, max_combo, room['id'], game['id'], score['user_id']))
                        continue
                    tx.execute("""INSERT INTO osu_scores
                        (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics,accuracy,max_combo)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(room_id,game_id,user_id) DO UPDATE SET
                        username=excluded.username, score=excluded.score, statistics=excluded.statistics,
                        title=excluded.title, accuracy=COALESCE(excluded.accuracy,osu_scores.accuracy),
                        max_combo=COALESCE(excluded.max_combo,osu_scores.max_combo)""",
                        (room['id'], game['id'], score['user_id'], users.get(score['user_id'], str(score['user_id'])),
                         game['beatmap_id'], map_title(game.get('beatmap')), game['end_time'],
                         score.get('score', score.get('total_score', 0)), json.dumps(score.get('statistics') or {}), accuracy, max_combo))
        tx.execute('UPDATE osu_rooms SET synced_at=?, active=CASE WHEN ? THEN 0 ELSE active END WHERE id=?',
                   (int(time.time()), bool(pages[0]['match'].get('end_time')), room['id']))


class Monitor:
    def __init__(self, sql):
        self.sql = sql
        self.api = OsuAPI()
        self.username = os.getenv('OSU_IRC_USERNAME', '').replace(' ', '_')
        self.password = os.getenv('OSU_IRC_PASSWORD', '')
        self.joined = set()
        self.slots = {}
        self.player_counts = {}
        self.room_mods = {}
        self.refresh_sent = {}
        self.buffer = b''

    def send(self, message):
        self.sock.sendall((message + '\r\n').encode())

    def status(self, room, status):
        with self.sql.transaction(immediate=True) as tx:
            tx.execute('UPDATE osu_rooms SET status=? WHERE id=?', (status, room))

    def handle(self, line):
        if line.startswith('PING '):
            self.send('PONG ' + line[5:])
            return
        match = re.match(r'^:([^! ]+)(?:![^ ]+)? (\S+) :?(#mp_(\d+))(?: :(.*))?$', line)
        if not match:
            return
        sender, command, channel, room, message = match.groups()
        room = int(room)
        if command == 'JOIN' and sender.lower() == self.username.lower():
            self.joined.add(room)
            self.status(room, '監聽中')
            self.send(f'PRIVMSG {channel} :!mp settings')
        if command in ('PART', 'KICK') and (sender.lower() == self.username.lower() or command == 'KICK'):
            self.joined.discard(room)
        if command != 'PRIVMSG' or sender.lower() != 'banchobot':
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
                if beatmap:
                    tx.execute('UPDATE osu_rooms SET beatmap_id=? WHERE id=?', (int(beatmap[1]), room))
                if slot or message.startswith('Players:'):
                    tx.execute('UPDATE osu_rooms SET players=? WHERE id=?', (json.dumps(self.slots.get(room, [])), room))
                    if room in self.refresh_sent and self.player_counts.get(room) == len(self.slots.get(room, [])):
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
            pending = tx.query('SELECT playlist_id,beatmap_id FROM osu_rooms WHERE id=? AND active=1 AND random_pending=1', (rid,))
            if not pending:
                return False
            maps = tx.query('SELECT beatmap_id FROM osu_maps WHERE playlist_id=?', (pending[0]['playlist_id'],))
            if maps:
                alternatives = [entry for entry in maps if entry['beatmap_id'] != pending[0]['beatmap_id']]
                chosen = random.choice(alternatives or maps)['beatmap_id']
                self.send(f'PRIVMSG #mp_{rid} :!mp map {chosen}')
            tx.execute('UPDATE osu_rooms SET random_pending=0 WHERE id=?', (rid,))
            return bool(maps)

    def run_connected(self):
        self.joined.clear()
        self.refresh_sent.clear()
        self.player_counts.clear()
        self.room_mods.clear()
        requested = set()
        self.buffer = b''
        self.sock = socket.create_connection(('irc.ppy.sh', 6667), timeout=10)
        with self.sock:
            self.send('PASS ' + self.password)
            self.send('NICK ' + self.username)
            self.send(f'USER {self.username} 0 * :{self.username}')
            self.sock.settimeout(1)
            ready = False
            last_poll = {}
            last_score_poll = {}
            last_backfill = -60
            backfill_retry = {}
            last_check = 0
            while True:
                try:
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        raise ConnectionError()
                    self.buffer += chunk
                    while b'\n' in self.buffer:
                        raw, self.buffer = self.buffer.split(b'\n', 1)
                        line = raw.decode(errors='replace').rstrip('\r')
                        if ' 001 ' in line:
                            ready = True
                        if ' 464 ' in line or ' 433 ' in line:
                            raise ConnectionError()
                        self.handle(line)
                except socket.timeout:
                    pass
                now = time.monotonic()
                if not ready or now - last_check < 1:
                    continue
                last_check = now
                with self.sql.transaction() as tx:
                    rooms = tx.query('''SELECT r.*, q.requested_at AS refresh_requested_at
                        FROM osu_rooms r LEFT JOIN osu_room_refresh q ON q.room_id=r.id WHERE r.active=1''')
                active = {room['id'] for room in rooms}
                for room in requested - active:
                    self.send(f'PART #mp_{room}')
                    self.joined.discard(room)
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
                            self.status(rid, '監聽中')
                            self.send(f'PRIVMSG #mp_{rid} :!mp settings')
                    if score_due and not room['random_pending'] and (due or rid not in self.refresh_sent):
                        last_score_poll[rid] = now
                        try:
                            sync_match(self.sql, self.api, room)
                        except (OSError, ValueError, KeyError, TypeError):
                            self.status(rid, 'IRC 已連線，成績同步失敗' if rid in self.joined else '等待加入房間／成績同步失敗')
                if self.api.configured and now - last_backfill >= 60:
                    last_backfill = now
                    with self.sql.transaction() as tx:
                        pending = tx.query('''SELECT r.* FROM osu_rooms r WHERE r.active=0 AND r.synced_at IS NULL
                            AND EXISTS (SELECT 1 FROM osu_scores s WHERE s.room_id=r.id AND s.max_combo IS NULL)
                            ORDER BY r.id''')
                    room = next((room for room in pending if backfill_retry.get(room['id'], 0) <= now), None)
                    if room is not None:
                        try:
                            sync_match(self.sql, self.api, room, existing_only=True)
                            backfill_retry.pop(room['id'], None)
                        except (OSError, ValueError, KeyError, TypeError):
                            backfill_retry[room['id']] = now + 300

    def run(self, lock_path):
        Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
            while True:
                try:
                    with self.sql.transaction(immediate=True) as tx:
                        tx.execute("UPDATE osu_rooms SET status='等待 IRC 連線',players='[]' WHERE active=1")
                    self.run_connected()
                except (OSError, ValueError, sqlite3.Error):
                    with self.sql.transaction(immediate=True) as tx:
                        tx.execute("UPDATE osu_rooms SET status='IRC 斷線，等待重連' WHERE active=1")
                    time.sleep(15)


def start_monitor(app):
    monitor = Monitor(app.extensions['sql'])
    if monitor.username and monitor.password:
        threading.Thread(target=monitor.run, args=(app.config['SQL_DATABASE_PATH'] + '.osu.lock',),
                         daemon=True, name='osu-monitor').start()
