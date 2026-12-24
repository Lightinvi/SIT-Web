"""Authenticated osu! room, playlist, and play history endpoints."""
import json
import math
import re
import secrets
import sqlite3
import time
from urllib.parse import urlencode
from flask import Blueprint, current_app, g, jsonify, request, session
from app.api.auth import current_user
from app.api.admin import authorize_web_admin
from app.models.member import ensure_member_schema
from app.services.osu import OsuAPI, beatmap_id, ensure_schema, map_title, search_random_beatmap, store_beatmap
from app.services.osu_accounts import OsuAccountError, account_link, ensure_account_schema, set_account
from app.services.osu_irc import irc_status, remove_irc, save_irc
from app.services.osu_player_scores import start_player_sync, sync_status

osu_bp = Blueprint('osu', __name__)


@osu_bp.before_request
def authorize():
    user = current_user()
    if user is None:
        return jsonify(error='請先登入'), 401
    g.osu_user = user
    if request.method != 'GET':
        token = session.get('csrf', '')
        if not token or not secrets.compare_digest(token, request.headers.get('X-CSRF-Token', '')):
            return jsonify(error='登入驗證已失效'), 403


@osu_bp.after_request
def no_cache(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


@osu_bp.errorhandler(OsuAccountError)
def account_error(error):
    return jsonify(error=str(error)), error.status


@osu_bp.errorhandler(ValueError)
def invalid(error):
    return jsonify(error=str(error)), 400


@osu_bp.errorhandler(sqlite3.IntegrityError)
def conflict(error):
    return jsonify(error='資料已存在或引用的清單不存在'), 409


def payload():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError('資料格式錯誤')
    return data


def name(data):
    value = str(data.get('name', '')).strip()
    if not value or len(value) > 100:
        raise ValueError('請輸入 1 至 100 字的名稱')
    return value


def positive(value):
    if not str(value).isdigit() or not 0 < int(value) < 2**31:
        raise ValueError('請輸入有效的 ID')
    return int(value)


def transaction():
    return current_app.extensions['sql'].transaction(immediate=True)


def scores(tx, condition='', params=(), *, limit=None, offset=0):
    query = 'SELECT * FROM osu_recorded_scores ' + condition + ' ORDER BY played_at DESC, game_id DESC, record_id DESC'
    if limit is not None:
        query += ' LIMIT ? OFFSET ?'
        params = (*params, limit, offset)
    rows = tx.query(query, params)
    for row in rows:
        row['statistics'] = json.loads(row['statistics'])
        row['mods'] = json.loads(row['mods']) if row['mods'] is not None else None
    return rows


def star_bound(value):
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ValueError('星數必須為非負數')
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError('星數必須為非負數') from None
    if not math.isfinite(value) or value < 0:
        raise ValueError('星數必須為非負數')
    return value


def star_range(data):
    minimum, maximum = star_bound(data.get('min_stars')), star_bound(data.get('max_stars'))
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError('最低星數不可大於最高星數')
    return minimum, maximum


def playlist_access(tx, pid):
    rows = tx.query('SELECT * FROM osu_playlists WHERE id=?', (pid,))
    if not rows:
        return None, False, False
    playlist = rows[0]
    owner = playlist['creator_id'] == str(g.osu_user['id'])
    editable = owner or bool(tx.query('SELECT user_id FROM osu_playlist_editors WHERE playlist_id=? AND user_id=?',
                                      (pid, str(g.osu_user['id']))))
    return playlist, owner, editable


def editor_ids(tx, data):
    values = data.get('editor_ids', [])
    if not isinstance(values, list) or any(not isinstance(value, str) or not value.isdigit() for value in values):
        raise ValueError('請選擇有效的編輯者')
    ids = set(values) - {str(g.osu_user['id'])}
    ensure_member_schema(tx)
    if any(not tx.query('SELECT userId FROM member WHERE userId=?', (value,)) for value in ids):
        raise ValueError('編輯者必須為已登記成員')
    return sorted(ids)


def replace_editors(tx, pid, ids):
    tx.execute('DELETE FROM osu_playlist_editors WHERE playlist_id=?', (pid,))
    for user_id in ids:
        tx.execute('INSERT INTO osu_playlist_editors VALUES (?,?)', (pid, user_id))


@osu_bp.get('/members')
def playlist_members():
    query = request.args.get('q', '').strip()[:100]
    with transaction() as tx:
        ensure_member_schema(tx)
        rows = tx.query("""SELECT userId, username, displayName FROM member
            WHERE userId != ? AND (instr(lower(coalesce(username, '')), lower(?)) > 0
            OR instr(lower(coalesce(displayName, '')), lower(?)) > 0 OR userId = ?)
            ORDER BY coalesce(displayName,username,userId),userId LIMIT 50""",
                        (str(g.osu_user['id']), query, query, query))
    return jsonify(members=rows)


@osu_bp.get('')
def overview():
    with transaction() as tx:
        ensure_schema(tx)
        ensure_account_schema(tx)
        rooms = tx.query('''SELECT r.*, q.requested_at IS NOT NULL AS refresh_pending,
            COALESCE(m.displayName,m.username) AS owner_name FROM osu_rooms r
            LEFT JOIN osu_room_refresh q ON q.room_id=r.id LEFT JOIN member m ON m.userId=r.owner_id
            WHERE r.active=1 ORDER BY r.id''')
        for room in rooms:
            room['players'] = json.loads(room['players'])
            room['random_conditions'] = json.loads(room['random_conditions'])
            room['can_manage'] = room['owner_id'] == str(g.osu_user['id'])
        linked_account = account_link(tx, str(g.osu_user['id']))
        linked_irc = irc_status(tx, str(g.osu_user['id']))
        playlists = tx.query('''SELECT p.*, COALESCE(m.displayName,m.username,p.creator_name) AS creator
            FROM osu_playlists p LEFT JOIN member m ON m.userId=p.creator_id ORDER BY p.id''')
        editors = tx.query('''SELECT e.playlist_id, e.user_id AS userId, m.username, m.displayName
            FROM osu_playlist_editors e LEFT JOIN member m ON m.userId=e.user_id ORDER BY e.user_id''')
        for playlist in playlists:
            playlist['editors'] = [{key: value for key, value in editor.items() if key != 'playlist_id'}
                                   for editor in editors if editor['playlist_id'] == playlist['id']]
            playlist['is_owner'] = playlist['creator_id'] == str(g.osu_user['id'])
            playlist['can_delete'] = playlist['is_owner'] or (g.osu_user.get('access_role') or {}).get('key') == 'web_admin'
            playlist['can_edit'] = playlist['is_owner'] or any(editor['userId'] == str(g.osu_user['id']) for editor in playlist['editors'])
            playlist['maps'] = tx.query('''SELECT p.beatmap_id, p.title, b.metadata
                FROM osu_maps p LEFT JOIN osu_beatmaps b ON b.id=p.beatmap_id
                WHERE p.playlist_id=? ORDER BY p.beatmap_id''', (playlist['id'],))
            for entry in playlist['maps']:
                metadata = json.loads(entry.pop('metadata') or '{}')
                for field in ('stars', 'bpm', 'cs', 'ar', 'od', 'hp', 'mode', 'total_length', 'cover'):
                    entry[field] = metadata.get(field)
                if metadata.get('title'):
                    entry['title'] = f"{metadata.get('artist') or ''} - {metadata['title']} [{metadata.get('version') or ''}]"
        players = tx.query("""SELECT user_id,MAX(username) AS username,SUM(plays) AS plays FROM (
            SELECT user_id,username,1 AS plays FROM osu_recorded_scores
            UNION ALL SELECT osu_user_id,osu_username,0 FROM osu_account_links
            ) GROUP BY user_id ORDER BY username""")
    return jsonify(rooms=rooms, playlists=playlists, players=players, account=linked_account, csrfToken=session.get('csrf', ''),
                   irc=linked_irc, ircConfigured=bool(linked_irc and linked_irc['verified']),
                   apiConfigured=OsuAPI().configured)


@osu_bp.get('/account')
def own_account():
    with transaction() as tx:
        ensure_account_schema(tx)
        linked = account_link(tx, str(g.osu_user['id']))
    return jsonify(account=linked)


@osu_bp.post('/account')
def update_own_account():
    data = payload()
    if 'profile' not in data:
        raise OsuAccountError('請提供 osu! 個人頁面網址或玩家 ID')
    linked = set_account(current_app.extensions['sql'], g.osu_user['id'], data['profile'])
    return jsonify(account=linked)


@osu_bp.get('/account/irc')
def own_irc():
    with transaction() as tx:
        ensure_account_schema(tx)
        return jsonify(irc=irc_status(tx, g.osu_user['id']))


@osu_bp.post('/account/irc')
def update_own_irc():
    data = payload()
    if 'password' not in data:
        raise ValueError('請提供 IRC 密碼')
    with transaction() as tx:
        ensure_schema(tx)
        ensure_account_schema(tx)
        owner_id = str(g.osu_user['id'])
        account = account_link(tx, owner_id)
        if data['password'] is None:
            remove_irc(tx, owner_id)
            return jsonify(irc=None)
        if account is None:
            return jsonify(error='請先關聯 osu! 帳號'), 403
        linked = save_irc(tx, owner_id, account, data['password'], current_app.config['SECRET_KEY'])
    return jsonify(irc=linked)


def owned_room(tx, rid, *, active=True):
    rows = tx.query('SELECT * FROM osu_rooms WHERE id=?' + (' AND active=1' if active else ''), (rid,))
    if not rows:
        raise OsuAccountError('監聽房間不存在', 404)
    if rows[0]['owner_id'] != str(g.osu_user['id']):
        raise OsuAccountError('只有房間建立者可操作其 IRC 連線', 403)
    return rows[0]


@osu_bp.post('/rooms')
def add_room():
    data = payload()
    raw_id = str(data.get('id', '')).strip()
    match = re.fullmatch(r'https?://osu\.ppy\.sh/(?:community/matches|mp)/(\d+)/?(?:[?#].*)?', raw_id)
    rid = positive(match[1] if match else raw_id)
    playlist = data.get('playlist_id') or None
    if playlist is not None:
        playlist = positive(playlist)
    with transaction() as tx:
        ensure_schema(tx)
        ensure_account_schema(tx)
        owner_id = str(g.osu_user['id'])
        account = account_link(tx, owner_id)
        linked_irc = irc_status(tx, owner_id)
        if account is None or not linked_irc or not linked_irc['verified']:
            return jsonify(error='建立監聽前請先完成 osu! 與 IRC 帳號關聯及驗證'), 403
        result = tx.execute("""INSERT INTO osu_rooms (id,name,playlist_id,owner_id,monitor_osu_user_id) VALUES (?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name, playlist_id=excluded.playlist_id,
            owner_id=excluded.owner_id,monitor_osu_user_id=excluded.monitor_osu_user_id,
            active=1,status='等待連線',players='[]',beatmap_id=NULL,random_pending=0,random_target=NULL,random_conditions='{}',
            started_at=CURRENT_TIMESTAMP,synced_at=NULL WHERE osu_rooms.active=0""", (rid, name(data), playlist, owner_id, account['osu_user_id']))
    if not result['rowcount']:
        return jsonify(error='此房間已在監聽清單中'), 409
    return jsonify(id=rid), 201


@osu_bp.get('/rooms/<int:rid>')
def room_detail(rid):
    with transaction() as tx:
        ensure_schema(tx)
        ensure_account_schema(tx)
        rows = tx.query('''SELECT r.*,q.requested_at IS NOT NULL AS refresh_pending,
            COALESCE(m.displayName,m.username) AS owner_name FROM osu_rooms r
            LEFT JOIN osu_room_refresh q ON q.room_id=r.id LEFT JOIN member m ON m.userId=r.owner_id WHERE r.id=?''', (rid,))
        if not rows:
            return jsonify(error='房間不存在'), 404
        room = rows[0]
        room['players'] = json.loads(room['players'])
        room['random_conditions'] = json.loads(room['random_conditions'])
        room['can_manage'] = room['owner_id'] == str(g.osu_user['id']) and bool(room['active'])
        history = scores(tx, 'WHERE room_id=?', (rid,))
        best = tx.query('SELECT user_id, MAX(score) AS score FROM osu_scores WHERE beatmap_id=? GROUP BY user_id', (room['beatmap_id'],))
        maps = tx.query('SELECT metadata FROM osu_beatmaps WHERE id=?', (room['beatmap_id'],))
        beatmap = json.loads(maps[0]['metadata']) if maps else None
        mode = (beatmap or {}).get('mode') or 'osu'
        player_ids = [player['id'] for player in room['players']]
        player_statistics = {}
        if player_ids:
            placeholders = ','.join('?' for _ in player_ids)
            stats = tx.query(f"""SELECT user_id,global_rank,country_rank,pp FROM osu_player_statistics
                WHERE mode=? AND user_id IN ({placeholders})""", (mode, *player_ids))
            player_statistics = {row.pop('user_id'): row for row in stats}
    return jsonify(room=room, scores=history, best=best, beatmap=beatmap, player_statistics=player_statistics)


@osu_bp.post('/rooms/<int:rid>/playlist')
def change_playlist(rid):
    data = payload()
    if 'playlist_id' not in data:
        raise ValueError('請選擇歌曲清單')
    playlist = data['playlist_id']
    if playlist is not None:
        playlist = positive(playlist)
    with transaction() as tx:
        ensure_schema(tx)
        owned_room(tx, rid)
        if playlist is not None and not tx.query('SELECT id FROM osu_playlists WHERE id=?', (playlist,)):
            return jsonify(error='歌曲清單不存在'), 404
        result = tx.execute('UPDATE osu_rooms SET playlist_id=?, random_pending=0,random_target=NULL WHERE id=? AND active=1', (playlist, rid))
        if not result['rowcount']:
            return jsonify(error='監聽房間不存在'), 404
    return jsonify(ok=True)


@osu_bp.post('/rooms/refresh')
@osu_bp.post('/rooms/<int:rid>/refresh')
def refresh_rooms(rid=None):
    with transaction() as tx:
        ensure_schema(tx)
        ensure_account_schema(tx)
        rooms = tx.query('''SELECT r.id FROM osu_rooms r JOIN osu_irc_credentials c
            ON c.discord_user_id=r.owner_id AND c.osu_user_id=r.monitor_osu_user_id
            WHERE r.active=1 AND c.verified_at IS NOT NULL AND c.status NOT IN ('invalid','key_error')'''
            + (' AND r.id=?' if rid is not None else ''), (rid,) if rid is not None else ())
        if rid is not None and not rooms:
            return jsonify(error='房間尚未完成 IRC 關聯或監聽已停止'), 404
        requested_at = time.time()
        for room in rooms:
            tx.execute('INSERT OR IGNORE INTO osu_room_refresh VALUES (?,?)', (room['id'], requested_at))
    return jsonify(ok=True, queued=len(rooms))


def random_ranges(data):
    ranges = {}
    for field in ('stars', 'bpm', 'cs', 'ar', 'od', 'hp'):
        try:
            low = star_bound(data.get('min_' + field))
            high = star_bound(data.get('max_' + field))
        except ValueError:
            raise ValueError(f'{field.upper()} 範圍須為非負數') from None
        if low is not None and high is not None and low > high:
            raise ValueError(f'{field.upper()} 下限不可大於上限')
        if low is not None or high is not None:
            ranges[field] = (low, high)
    return ranges


@osu_bp.post('/rooms/<int:rid>/conditions')
def save_room_conditions(rid):
    with transaction() as tx:
        ensure_schema(tx)
        room = owned_room(tx, rid)
        if room['playlist_id'] is not None or room['random_pending']:
            return jsonify(error='請在未指定清單且沒有待處理選歌時修改條件'), 409
        data = payload()
        mode = data.get('mode')
        if mode not in ('osu', 'taiko', 'fruits', 'mania'):
            raise ValueError('無效的遊玩模式')
        conditions = {'mode': mode}
        for field, (low, high) in random_ranges(data).items():
            conditions['min_' + field] = low
            conditions['max_' + field] = high
        tx.execute('UPDATE osu_rooms SET random_conditions=? WHERE id=?', (json.dumps(conditions), rid))
    return jsonify(ok=True)


@osu_bp.post('/rooms/<int:rid>/random')
def random_map(rid):
    with transaction() as tx:
        ensure_schema(tx)
        room = owned_room(tx, rid)
        if not room['status'].startswith(('監聽中', 'IRC 已連線')):
            raise ValueError('房間尚未連線')
        if room['random_pending']:
            return jsonify(error='房間已有選歌請求，請稍後再試'), 409
        playlist = room['playlist_id']
        if playlist is not None and not tx.query('SELECT 1 FROM osu_maps WHERE playlist_id=?', (playlist,)):
            raise ValueError('歌曲清單沒有歌曲')
        maps = tx.query('SELECT metadata FROM osu_beatmaps WHERE id=?', (room['beatmap_id'],))
        mode = json.loads(maps[0]['metadata']).get('mode') if maps else None

    target = None
    if playlist is None:
        data = json.loads(room['random_conditions']) or payload()
        ranges = random_ranges(data)
        mode = data.get('mode', mode or 'osu')
        if mode not in ('osu', 'taiko', 'fruits', 'mania'):
            raise ValueError('無效的遊玩模式')
        api = OsuAPI()
        if not api.configured:
            return jsonify(error='隨機選歌需要設定 osu! API 憑證'), 503
        try:
            target = search_random_beatmap(api, ranges, room['beatmap_id'], mode)
        except (OSError, ValueError, KeyError, TypeError):
            return jsonify(error='無法取得 osu! 圖譜，請稍後再試'), 502
        if target is None:
            return jsonify(error='搜尋結果中沒有符合條件的其他圖譜，請調整範圍'), 404

    with transaction() as tx:
        current = owned_room(tx, rid)
        if current['random_pending'] or any(current[key] != room[key] for key in
                                            ('playlist_id', 'started_at', 'monitor_osu_user_id', 'beatmap_id', 'random_conditions')):
            return jsonify(error='房間狀態已變更，請重新選歌'), 409
        if target:
            store_beatmap(tx, target)
        tx.execute('UPDATE osu_rooms SET random_pending=1,random_target=? WHERE id=?',
                   (target['id'] if target else None, rid))
        tx.execute('''INSERT INTO osu_room_refresh VALUES (?,?)
            ON CONFLICT(room_id) DO UPDATE SET requested_at=excluded.requested_at''', (rid, time.time()))
    return jsonify(ok=True)


@osu_bp.post('/rooms/<int:rid>/stop')
def stop_room(rid):
    with transaction() as tx:
        ensure_schema(tx)
        owned_room(tx, rid, active=False)
        tx.execute("UPDATE osu_rooms SET active=0,status='已停止',random_pending=0 WHERE id=?", (rid,))
        tx.execute('DELETE FROM osu_room_refresh WHERE room_id=?', (rid,))
    return jsonify(ok=True)


@osu_bp.post('/playlists')
def add_playlist():
    data = payload()
    minimum, maximum = star_range(data)
    with transaction() as tx:
        ensure_schema(tx)
        ids = editor_ids(tx, data)
        # Keep deleted playlist IDs retired so old links cannot address newly created playlists.
        pid = tx.query('''UPDATE osu_playlist_sequence
            SET last_id=MAX(last_id,(SELECT COALESCE(MAX(id),0) FROM osu_playlists))+1
            WHERE singleton=1 RETURNING last_id''')[0]['last_id']
        tx.execute('''INSERT INTO osu_playlists (id,name,creator_id,creator_name,min_stars,max_stars)
            VALUES (?,?,?,?,?,?)''', (pid, name(data), str(g.osu_user['id']), g.osu_user.get('name') or str(g.osu_user['id']), minimum, maximum))
        replace_editors(tx, pid, ids)
    return jsonify(id=pid), 201


@osu_bp.post('/playlists/refresh')
def refresh_playlists():
    """Populate missing beatmap metadata for playlists created before API configuration."""
    api = OsuAPI()
    if not api.configured:
        return jsonify(ok=True)
    with transaction() as tx:
        ensure_schema(tx)
        rows = tx.query("""SELECT DISTINCT p.beatmap_id,b.metadata FROM osu_maps p
            LEFT JOIN osu_beatmaps b ON b.id=p.beatmap_id ORDER BY p.beatmap_id""")
    fields = {'stars', 'bpm', 'cs', 'ar', 'od', 'hp', 'mode', 'total_length', 'cover'}
    ids = [row['beatmap_id'] for row in rows if not fields.issubset(json.loads(row['metadata'] or '{}'))]
    for start in range(0, len(ids), 50):
        query = urlencode([('ids[]', bid) for bid in ids[start:start + 50]])
        try:
            result = api.get('beatmaps?' + query)
        except OSError:
            return jsonify(error='無法更新圖譜資料，請稍後重試'), 502
        with transaction() as tx:
            for beatmap in result['beatmaps']:
                store_beatmap(tx, beatmap)
    return jsonify(ok=True)


@osu_bp.post('/playlists/<int:pid>')
def update_playlist(pid):
    data = payload()
    minimum, maximum = star_range(data)
    with transaction() as tx:
        ensure_schema(tx)
        playlist, owner, editable = playlist_access(tx, pid)
        if playlist is None:
            return jsonify(error='歌曲清單不存在'), 404
        if not editable or ('editor_ids' in data and not owner):
            return jsonify(error='沒有清單編輯權限'), 403
        tx.execute('UPDATE osu_playlists SET name=?,min_stars=?,max_stars=? WHERE id=?',
                   (name(data), minimum, maximum, pid))
        if 'editor_ids' in data:
            replace_editors(tx, pid, editor_ids(tx, data))
    return jsonify(ok=True)


def delete_playlist_rows(tx, pid):
    # Detach room references before deleting a playlist and its membership rows.
    tx.execute('UPDATE osu_rooms SET playlist_id=NULL,random_pending=0 WHERE playlist_id=?', (pid,))
    tx.execute('DELETE FROM osu_maps WHERE playlist_id=?', (pid,))
    tx.execute('DELETE FROM osu_playlist_editors WHERE playlist_id=?', (pid,))
    tx.execute('DELETE FROM osu_playlists WHERE id=?', (pid,))


@osu_bp.post('/playlists/<int:pid>/delete')
def delete_playlist(pid):
    with transaction() as tx:
        ensure_schema(tx)
        playlist, owner, _ = playlist_access(tx, pid)
        if playlist is None:
            return jsonify(error='歌曲清單不存在'), 404
        if owner:
            delete_playlist_rows(tx, pid)
            return jsonify(ok=True)

    denied = authorize_web_admin(g.osu_user)
    if denied is not None:
        return denied

    with transaction() as tx:
        current, _, _ = playlist_access(tx, pid)
        if current is None:
            return jsonify(error='歌曲清單不存在'), 404
        if current != playlist:
            return jsonify(error='歌曲清單已變更，請刷新後再確認刪除'), 409
        delete_playlist_rows(tx, pid)
    return jsonify(ok=True)


@osu_bp.post('/playlists/<int:pid>/maps')
def add_map(pid):
    bid = beatmap_id(payload().get('beatmap', ''))
    with transaction() as tx:
        ensure_schema(tx)
        playlist, _, editable = playlist_access(tx, pid)
        if playlist is None:
            return jsonify(error='歌曲清單不存在'), 404
        if not editable:
            return jsonify(error='沒有清單編輯權限'), 403
    api = OsuAPI()
    title = f'Beatmap #{bid}'
    beatmap = None
    if api.configured:
        try:
            beatmap = api.get(f'beatmaps/{bid}')
            title = map_title(beatmap)
        except OSError:
            return jsonify(error='無法取得圖譜，請確認 ID 或稍後重試'), 502
    with transaction() as tx:
        ensure_schema(tx)
        playlist, _, editable = playlist_access(tx, pid)
        if playlist is None:
            return jsonify(error='歌曲清單不存在'), 404
        if not editable:
            return jsonify(error='沒有清單編輯權限'), 403
        tx.execute('INSERT INTO osu_maps VALUES (?,?,?)', (pid, bid, title))
        if beatmap is not None:
            store_beatmap(tx, beatmap)
    return jsonify(id=bid), 201


@osu_bp.post('/playlists/<int:pid>/maps/<int:bid>/remove')
def remove_map(pid, bid):
    with transaction() as tx:
        ensure_schema(tx)
        playlist, _, editable = playlist_access(tx, pid)
        if playlist is None:
            return jsonify(error='歌曲清單不存在'), 404
        if not editable:
            return jsonify(error='沒有清單編輯權限'), 403
        result = tx.execute('DELETE FROM osu_maps WHERE playlist_id=? AND beatmap_id=?', (pid, bid))
        if not result['rowcount']:
            return jsonify(error='歌曲不存在'), 404
    return jsonify(ok=True)


@osu_bp.get('/rankings')
def rankings():
    """Rank all recorded players and list beatmaps that have recorded scores."""
    with transaction() as tx:
        ensure_schema(tx)
        players = tx.query("""
            WITH recent AS (
                SELECT user_id,username,score,accuracy,passed,
                    ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY played_at DESC,game_id DESC,room_id DESC) AS newest
                FROM osu_recorded_scores
            )
            SELECT r.user_id,MAX(CASE WHEN newest=1 THEN username END) AS username,
                   COALESCE(SUM(CASE WHEN passed=1 THEN score END),0) AS total_score,
                   AVG(CASE WHEN passed=1 THEN accuracy END) AS average_accuracy,
                   COUNT(CASE WHEN passed=1 THEN 1 END) AS plays,
                   COUNT(CASE WHEN passed=1 THEN accuracy END) AS accuracy_plays,
                   p.pp,p.global_rank,p.country_rank
            FROM recent r LEFT JOIN osu_player_statistics p ON p.user_id=r.user_id AND p.mode='osu'
            GROUP BY r.user_id ORDER BY total_score DESC,r.user_id
        """)
        maps = tx.query("""
            WITH recent AS (
                SELECT beatmap_id,title,played_at,
                    ROW_NUMBER() OVER (PARTITION BY beatmap_id ORDER BY played_at DESC,game_id DESC,room_id DESC,user_id) AS newest
                FROM osu_recorded_scores
            )
            SELECT r.beatmap_id,r.title,b.metadata FROM recent r
            LEFT JOIN osu_beatmaps b ON b.id=r.beatmap_id
            WHERE r.newest=1 ORDER BY r.played_at DESC,r.beatmap_id
        """)
        for entry in maps:
            metadata = json.loads(entry.pop('metadata') or '{}')
            entry['stars'] = metadata.get('stars')
            if metadata.get('title'):
                entry['title'] = f"{metadata.get('artist') or ''} - {metadata['title']} [{metadata.get('version') or ''}]"
    return jsonify(players=players, maps=maps)


@osu_bp.get('/rankings/maps/<int:bid>')
def map_rankings(bid):
    """Pick each player's best score and best accuracy independently for a beatmap."""
    with transaction() as tx:
        ensure_schema(tx)
        rows = tx.query("""
            WITH ranked AS (
                SELECT user_id,username,score,accuracy,played_at,room_id,game_id,mods,pp,max_combo,statistics,mode,
                    ROW_NUMBER() OVER (
                        PARTITION BY user_id ORDER BY score DESC,accuracy DESC,played_at DESC,game_id DESC,room_id DESC
                    ) AS score_position,
                    ROW_NUMBER() OVER (
                        PARTITION BY user_id ORDER BY accuracy DESC,score DESC,played_at DESC,game_id DESC,room_id DESC
                    ) AS accuracy_position
                FROM osu_recorded_scores WHERE beatmap_id=?
            )
            SELECT r.*,p.global_rank,p.country_rank,p.pp AS player_pp
            FROM ranked r LEFT JOIN osu_player_statistics p ON p.user_id=r.user_id AND p.mode=COALESCE(r.mode,'osu')
            WHERE score_position=1 OR (accuracy_position=1 AND accuracy IS NOT NULL)
        """, (bid,))
    score_ranking = []
    accuracy_ranking = []
    for row in rows:
        row['mods'] = json.loads(row['mods']) if row['mods'] is not None else None
        row['statistics'] = json.loads(row['statistics'])
        row['player_ranking'] = {
            'global_rank': row.pop('global_rank'), 'country_rank': row.pop('country_rank'), 'pp': row.pop('player_pp'),
        }
        score_position = row.pop('score_position')
        accuracy_position = row.pop('accuracy_position')
        if score_position == 1:
            score_ranking.append(row)
        if accuracy_position == 1 and row['accuracy'] is not None:
            accuracy_ranking.append(row)
    score_ranking.sort(key=lambda row: (-row['score'], row['user_id']))
    accuracy_ranking.sort(key=lambda row: (-row['accuracy'], row['user_id']))
    return jsonify(scores=score_ranking, accuracies=accuracy_ranking)


@osu_bp.get('/players/<int:uid>')
def player(uid):
    limit = request.args.get('limit')
    try:
        limit = None if limit is None else int(limit)
        offset = int(request.args.get('offset', 0))
    except (ValueError, TypeError):
        raise ValueError('無效的分頁參數') from None
    if offset < 0 or (limit is not None and not 1 <= limit <= 100):
        raise ValueError('無效的分頁參數')
    modes = request.args.getlist('mode')
    if any(mode not in ('osu', 'taiko', 'fruits', 'mania', 'unknown') for mode in modes):
        raise ValueError('無效的遊玩模式')
    condition = 'WHERE user_id=?'
    params = [uid]
    if modes:
        condition += " AND COALESCE(mode,'unknown') IN (" + ','.join('?' for _ in modes) + ')'
        params.extend(modes)
    status = request.args.get('status')
    if status not in (None, 'completed', 'incomplete'):
        raise ValueError('無效的完成狀態')
    if status:
        condition += ' AND passed=?'
        params.append(int(status == 'completed'))
    with transaction() as tx:
        ensure_schema(tx)
        history = scores(tx, condition, params, limit=limit + 1 if limit is not None else None, offset=offset)
        summary_sql = """SELECT COUNT(*) AS plays,COALESCE(SUM(score),0) AS total_score,
            AVG(accuracy) AS average_accuracy,
            COALESCE(SUM(COALESCE(json_extract(statistics,'$.count_300'),json_extract(statistics,'$.great'),0)),0) AS count_300,
            COALESCE(SUM(COALESCE(json_extract(statistics,'$.count_100'),json_extract(statistics,'$.ok'),0)),0) AS count_100,
            COALESCE(SUM(COALESCE(json_extract(statistics,'$.count_50'),json_extract(statistics,'$.meh'),0)),0) AS count_50,
            COALESCE(SUM(COALESCE(json_extract(statistics,'$.count_miss'),json_extract(statistics,'$.miss'),0)),0) AS count_miss
            FROM osu_recorded_scores WHERE user_id=? AND passed=1"""
        summary = tx.query(summary_sql, (uid,))[0] if offset == 0 else None
        if summary is not None:
            profile = tx.query('SELECT global_rank,country_rank,pp FROM osu_player_statistics WHERE user_id=? AND mode=?',
                               (uid, modes[0])) if len(modes) == 1 else []
            summary.update(profile[0] if profile else {'global_rank': None, 'country_rank': None, 'pp': None})
            previous = tx.query("""SELECT recorded_on,global_rank,country_rank,pp FROM osu_player_statistics_history
                WHERE user_id=? AND mode=? AND recorded_on=date('now','+8 hours','-1 day') AND observed_at IS NOT NULL""",
                (uid, modes[0])) if len(modes) == 1 else []
            for field in ('global_rank', 'country_rank', 'pp'):
                baseline = previous[0] if previous else {}
                current, old = summary[field], baseline.get(field)
                summary[field + '_baseline_date'] = baseline.get('recorded_on')
                summary[field + '_change_1d'] = (current - old if field == 'pp' else old - current) if current is not None and old is not None else None
            previous_totals = tx.query(summary_sql + " AND julianday(played_at)<julianday('now','+8 hours','start of day','-8 hours')", (uid,))[0]
            for field in ('plays', 'total_score', 'average_accuracy', 'count_300', 'count_100', 'count_50', 'count_miss'):
                current, old = summary[field], previous_totals[field]
                summary[field + '_change_1d'] = current - old if current is not None and old is not None else None
    next_offset = offset + limit if limit is not None and len(history) > limit else None
    return jsonify(scores=history[:limit] if limit is not None else history, summary=summary, nextOffset=next_offset)


@osu_bp.get('/players/<int:uid>/sync')
def player_sync_status(uid):
    with transaction() as tx:
        ensure_schema(tx)
        return jsonify(sync=sync_status(tx, uid))


@osu_bp.post('/players/<int:uid>/sync')
def request_player_sync(uid):
    if not 0 < uid < 2**31:
        raise ValueError('無效的玩家 ID')
    if not OsuAPI().configured:
        return jsonify(error='尚未設定 osu! API 憑證，顯示已儲存的紀錄。'), 503
    with transaction() as tx:
        ensure_schema(tx)
        ensure_account_schema(tx)
        rows = tx.query("""SELECT username FROM (
            SELECT username,played_at FROM osu_recorded_scores WHERE user_id=?
            UNION ALL SELECT osu_username,'' FROM osu_account_links WHERE osu_user_id=?
            ) ORDER BY played_at DESC LIMIT 1""", (uid, uid))
        username = rows[0]['username'] if rows else str(uid)
    return jsonify(sync=start_player_sync(current_app.extensions['sql'], uid, username)), 202
