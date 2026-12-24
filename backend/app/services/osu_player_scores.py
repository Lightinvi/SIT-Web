"""On-demand import of the public scores available for a selected osu! player."""
import hashlib
import json
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from uuid import uuid4
import threading

from app.services.osu import (OsuAPI, enrich_match_score, ensure_schema, match_pages,
                             match_score_attributes, map_title, score_ids, score_mode, score_mods, score_passed, store_beatmap)

MODES = ('osu', 'taiko', 'fruits', 'mania')
SYNC_TIMEOUT = 600


def sync_status(tx, uid):
    rows = tx.query('SELECT status,started_at,finished_at,error FROM osu_player_sync WHERE user_id=?', (uid,))
    if not rows:
        return None
    row = rows[0]
    if row['status'] == 'running' and time.time() - row['started_at'] >= SYNC_TIMEOUT:
        return {**row, 'status': 'error', 'error': '成績同步逾時，重新選擇玩家即可重試。'}
    return row


def profile_score(uid, username, mode, score):
    beatmap = score.get('beatmap') or {}
    bid = score.get('beatmap_id') or beatmap.get('id')
    played = score.get('ended_at') or score.get('created_at')
    if not bid or not played or score.get('user_id', uid) != uid:
        return None
    mode = score_mode(score, mode)
    value = score.get('score')
    if value is None:
        value = score.get('legacy_total_score') or score.get('total_score', 0)
    mods = score_mods(score.get('mods'))
    api_id, legacy_id = score_ids(score)
    # Recent failed plays may have no persistent score ID.
    identity = f'api:{api_id}' if api_id else f'legacy:{legacy_id}' if legacy_id else None
    if identity is None:
        identity = hashlib.sha256(json.dumps([bid, played, value, score.get('accuracy'),
                                              score.get('max_combo'), mods], sort_keys=True).encode()).hexdigest()
    source_key = f"{uid}:{mode}:{identity}"
    beatmap = {**beatmap, 'id': bid, 'beatmapset': score.get('beatmapset') or beatmap.get('beatmapset')}
    play_type = 'multi' if any(score.get(key) for key in ('room_id', 'playlist_item_id', 'match')) or score.get('type') == 'multiplayer_score' else 'solo'
    username = (score.get('user') or {}).get('username') or username
    return (source_key, uid, username, bid, map_title(beatmap), played, value,
            json.dumps(score.get('statistics') or {}), score.get('accuracy'), score.get('max_combo'),
            mode, json.dumps(mods) if mods is not None else None, score.get('pp'),
            play_type, api_id, legacy_id, score_passed(score)), beatmap


def import_page(sql, uid, token, username, mode, page):
    keys = set()
    with sql.transaction(immediate=True) as tx:
        if not tx.query('SELECT 1 FROM osu_player_sync WHERE user_id=? AND token=?', (uid, token)):
            return None
        for score in page:
            entry = profile_score(uid, username, mode, score)
            if entry is None:
                continue
            values, beatmap = entry
            keys.add(values[0])
            tx.execute("""INSERT INTO osu_profile_scores
                (source_key,user_id,username,beatmap_id,title,played_at,score,statistics,accuracy,
                 max_combo,mode,mods,pp,play_type,api_score_id,legacy_score_id,passed)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_key) DO UPDATE SET
                username=excluded.username,title=excluded.title,score=excluded.score,statistics=excluded.statistics,
                accuracy=COALESCE(excluded.accuracy,osu_profile_scores.accuracy),
                max_combo=COALESCE(excluded.max_combo,osu_profile_scores.max_combo),
                mods=COALESCE(excluded.mods,osu_profile_scores.mods),pp=COALESCE(excluded.pp,osu_profile_scores.pp),
                passed=COALESCE(excluded.passed,osu_profile_scores.passed),
                play_type=CASE WHEN excluded.play_type='multi' THEN 'multi' ELSE osu_profile_scores.play_type END""", values)
            # User score responses may include only a compact beatmap. Do not replace richer cached metadata.
            if beatmap.get('beatmapset') and beatmap.get('total_length') is not None and not tx.query('SELECT 1 FROM osu_beatmaps WHERE id=?', (beatmap['id'],)):
                store_beatmap(tx, beatmap)
    return keys


def enrich_player_matches(sql, api, uid, token):
    """Fill new fields on the selected player's old multiplayer records only."""
    with sql.transaction() as tx:
        rooms = tx.query('SELECT DISTINCT room_id FROM osu_scores WHERE user_id=? AND metadata_checked=0', (uid,))
    failed = False
    for room in rooms:
        rid = room['room_id']
        with sql.transaction() as tx:
            if not tx.query('SELECT 1 FROM osu_player_sync WHERE user_id=? AND token=?', (uid, token)):
                return False
        try:
            pages = match_pages(api, rid)
        except (OSError, ValueError, KeyError, TypeError):
            failed = True
            continue
        with sql.transaction(immediate=True) as tx:
            if not tx.query('SELECT 1 FROM osu_player_sync WHERE user_id=? AND token=?', (uid, token)):
                return False
            for page in pages:
                for event in page['events']:
                    game = event.get('game')
                    if not game or not game.get('end_time'):
                        continue
                    for score in game['scores']:
                        if score['user_id'] == uid:
                            enrich_match_score(tx, rid, game['id'], uid, match_score_attributes(score, game))
            tx.execute('UPDATE osu_scores SET metadata_checked=1 WHERE room_id=? AND user_id=?', (rid, uid))
    return not failed


def sync_selected_player(sql, uid, token, username):
    api = OsuAPI()
    failed = False
    try:
        for mode in MODES:
            try:
                user = api.get(f'users/{uid}/{mode}?key=id')
                username = user.get('username') or username
                statistics = user.get('statistics') or {}
                with sql.transaction(immediate=True) as tx:
                    if not tx.query('SELECT 1 FROM osu_player_sync WHERE user_id=? AND token=?', (uid, token)):
                        return
                    tx.execute("""INSERT INTO osu_player_statistics
                        (user_id,mode,global_rank,country_rank,pp) VALUES (?,?,?,?,?)
                        ON CONFLICT(user_id,mode) DO UPDATE SET global_rank=excluded.global_rank,
                        country_rank=excluded.country_rank,pp=excluded.pp""",
                        (uid, mode, statistics.get('global_rank'), statistics.get('country_rank'), statistics.get('pp')))
                    tx.execute("""INSERT INTO osu_player_statistics_history
                        (user_id,mode,recorded_on,global_rank,country_rank,pp)
                        VALUES (?,?,date('now'),?,?,?)
                        ON CONFLICT(user_id,mode,recorded_on) DO UPDATE SET
                        global_rank=COALESCE(osu_player_statistics_history.global_rank,excluded.global_rank),
                        country_rank=COALESCE(osu_player_statistics_history.country_rank,excluded.country_rank),
                        pp=COALESCE(osu_player_statistics_history.pp,excluded.pp)""",
                        (uid, mode, statistics.get('global_rank'), statistics.get('country_rank'), statistics.get('pp')))
                    rank_history = user.get('rank_history') or {}
                    ranks = rank_history.get('data') or []
                    if rank_history.get('mode') == mode and len(ranks) >= 8:
                        past_rank = ranks[-8]
                        if isinstance(past_rank, int) and past_rank > 0:
                            tx.execute("""INSERT INTO osu_player_statistics_history
                                (user_id,mode,recorded_on,global_rank)
                                VALUES (?,?,date('now','-7 days'),?)
                                ON CONFLICT(user_id,mode,recorded_on) DO UPDATE SET
                                global_rank=COALESCE(osu_player_statistics_history.global_rank,excluded.global_rank)""",
                                (uid, mode, past_rank))
            except HTTPError as error:
                failed = True
                if error.code == 429:
                    return
            except (OSError, ValueError, KeyError, TypeError):
                failed = True
            for kind in ('recent', 'best'):
                seen = set()
                offset = 0
                while True:
                    params = {'mode': mode, 'limit': 100, 'offset': offset}
                    if kind == 'recent':
                        params['include_fails'] = 1
                    try:
                        page = api.get(f'users/{uid}/scores/{kind}?' + urlencode(params), version='20220705')
                        keys = import_page(sql, uid, token, username, mode, page)
                    except HTTPError as error:
                        failed = True
                        if error.code == 429:
                            return
                        break
                    except (OSError, ValueError, KeyError, TypeError):
                        failed = True
                        break
                    if keys is None:
                        return
                    if kind == 'best' or len(page) < 100 or not keys - seen:
                        break
                    seen.update(keys)
                    offset += len(page)
        if not enrich_player_matches(sql, api, uid, token):
            failed = True
    except Exception:
        failed = True
    finally:
        with sql.transaction(immediate=True) as tx:
            tx.execute("""UPDATE osu_player_sync SET status=?,finished_at=?,error=?
                WHERE user_id=? AND token=?""",
                ('error' if failed else 'done', int(time.time()),
                 '部分 osu! 成績同步失敗，已保留可取得的紀錄。' if failed else None, uid, token))


def start_player_sync(sql, uid, username):
    with sql.transaction(immediate=True) as tx:
        ensure_schema(tx)
        state = sync_status(tx, uid)
        now = int(time.time())
        if state and state['status'] == 'running':
            return state
        token = uuid4().hex
        tx.execute("""INSERT INTO osu_player_sync VALUES (?,?,'running',?,NULL,NULL)
            ON CONFLICT(user_id) DO UPDATE SET token=excluded.token,status='running',
            started_at=excluded.started_at,finished_at=NULL,error=NULL""", (uid, token, now))
    threading.Thread(target=sync_selected_player, args=(sql, uid, token, username),
                     daemon=True, name='osu-player-sync').start()
    return {'status': 'running', 'started_at': now, 'finished_at': None, 'error': None}
