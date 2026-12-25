"""Exercise osu! registration, IRC snapshots, and idempotent score imports."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import create_app
from app.models.member import ensure_member_schema
from app.services.osu import Monitor, MonitorSupervisor, ensure_schema, fill_room_pp, sync_match
from app.services.osu_accounts import ensure_account_schema
from app.services.osu_irc import decrypt_password, save_irc
from app.sql import SQLManager


class OsuTests(unittest.TestCase):
    def test_room_playlist_and_score_import(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'),
                              'LOG_DIRECTORY': directory})
            client = app.test_client()
            self.assertEqual(client.get('/api/osu').status_code, 401)
            with client.session_transaction() as session:
                session['csrf'] = 'test'
            headers = {'X-CSRF-Token': 'test'}
            with patch('app.api.osu.current_user', return_value={'id': '1'}), patch.dict('os.environ', {'OSU_CLIENT_ID': '', 'OSU_CLIENT_SECRET': ''}):
                playlist = client.post('/api/osu/playlists', json={'name': 'Test'}, headers=headers).json['id']
                response = client.post(f'/api/osu/playlists/{playlist}/maps', json={'beatmap': 'https://osu.ppy.sh/beatmapsets/12#osu/34'}, headers=headers)
                self.assertEqual(response.status_code, 201)
                room = {'id': 'https://osu.ppy.sh/community/matches/123', 'name': 'Room', 'playlist_id': playlist}
                self.assertEqual(client.post('/api/osu/rooms', json=room, headers=headers).status_code, 403)
                self.assertEqual(client.post('/api/osu/account/irc', json={'password': 'test'}, headers=headers).status_code, 403)
                sql = app.extensions['sql']
                with sql.transaction(immediate=True) as tx:
                    ensure_account_schema(tx)
                    tx.execute("INSERT INTO member (userId,username,createdAt,lastLoginAt) VALUES ('1','Owner',1,1)")
                    tx.execute("INSERT INTO osu_account_links VALUES ('1',9,'test bot',NULL,1)")
                response = client.post('/api/osu/account/irc', json={'password': 'test'}, headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json['irc']['verified'])
                self.assertEqual(client.post('/api/osu/rooms', json=room, headers=headers).status_code, 403)
                with sql.transaction() as tx:
                    credential = tx.query("SELECT * FROM osu_irc_credentials WHERE discord_user_id='1'")[0]
                monitor = Monitor(sql, credential, decrypt_password('test', credential))
                sock = MagicMock()
                sock.recv.return_value = b':cho.ppy.sh 001 test_bot :Welcome\r\n'
                with patch('app.services.osu.socket.create_connection', return_value=sock):
                    monitor.run_connected()
                self.assertTrue(client.get('/api/osu/account/irc').json['irc']['verified'])
                self.assertEqual(client.post('/api/osu/rooms', json=room, headers=headers).status_code, 201)
                self.assertEqual(client.post('/api/osu/rooms', json={**room, 'id': 'https://osu.ppy.sh/mp/123'}, headers=headers).status_code, 409)
                self.assertEqual(client.post('/api/osu/rooms', json={**room, 'id': 'https://example.com/mp/123'}, headers=headers).status_code, 400)
                second = client.post('/api/osu/playlists', json={'name': 'Second'}, headers=headers).json['id']
                self.assertEqual(client.post('/api/osu/rooms/123/playlist', json={'playlist_id': second}, headers=headers).status_code, 200)
                self.assertEqual(client.get('/api/osu/rooms/123').json['room']['playlist_id'], second)
                self.assertEqual(client.post('/api/osu/rooms/123/playlist', json={'playlist_id': 999}, headers=headers).status_code, 404)
                self.assertEqual(client.post('/api/osu/rooms/123/playlist', json={'playlist_id': None}, headers=headers).status_code, 200)
                self.assertIsNone(client.get('/api/osu/rooms/123').json['room']['playlist_id'])
                self.assertEqual(client.post('/api/osu/rooms/123/refresh', json={}, headers=headers).status_code, 200)
                self.assertEqual(client.get('/api/osu/rooms/123').json['room']['refresh_pending'], 1)
                self.assertEqual(client.post('/api/osu/rooms/refresh', json={}, headers=headers).status_code, 200)
                with sql.transaction() as tx:
                    monitor.refresh_sent[123] = tx.query('SELECT requested_at FROM osu_room_refresh WHERE room_id=123')[0]['requested_at']
                with patch.object(monitor, 'send'):
                    monitor.handle(':test_bot!x JOIN :#mp_123')
                    monitor.handle(':BanchoBot!x PRIVMSG #mp_123 :Room name: Room')
                    monitor.handle(':BanchoBot!x PRIVMSG #mp_123 :Beatmap: https://osu.ppy.sh/b/34')
                    monitor.handle(':BanchoBot!x PRIVMSG #mp_123 :Active mods: Freemod, DoubleTime')
                    monitor.handle(':BanchoBot!x PRIVMSG #mp_123 :Players: 1')
                    monitor.handle(':BanchoBot!x PRIVMSG #mp_123 :Slot 1 Not Ready https://osu.ppy.sh/u/9 Player Name [Host / Hidden, HardRock]')
                detail = client.get('/api/osu/rooms/123').json['room']
                self.assertEqual(detail['players'], [{'id': 9, 'username': 'Player Name', 'mods': ['DT', 'HD', 'HR']}])
                self.assertEqual(detail['beatmap_id'], 34)
                self.assertEqual(detail['refresh_pending'], 0)
                with sql.transaction(immediate=True) as tx:
                    tx.execute("INSERT INTO osu_player_statistics VALUES (9,'osu',100,20,1234.5)")
                stats = client.get('/api/osu/rooms/123').json['player_statistics']
                self.assertEqual(stats, {'9': {'global_rank': 100, 'country_rank': 20, 'pp': 1234.5}})
                with patch.object(monitor.api, 'get', return_value={
                    'id': 34, 'version': 'Hard', 'difficulty_rating': 4.2, 'bpm': 180, 'total_length': 185,
                    'cs': 4, 'ar': 9, 'accuracy': 8, 'drain': 5,
                    'beatmapset': {'title': 'Song', 'artist': 'Artist', 'covers': {'cover': 'https://assets.ppy.sh/cover.jpg'}},
                }) as get:
                    monitor.cache_beatmap(34)
                    monitor.cache_beatmap(34)
                    get.assert_called_once_with('beatmaps/34')
                beatmap = client.get('/api/osu/rooms/123').json['beatmap']
                self.assertEqual(beatmap['title'], 'Song')
                self.assertEqual(beatmap['stars'], 4.2)
                self.assertEqual(beatmap['total_length'], 185)
                self.assertEqual(beatmap['od'], 8)
                self.assertEqual(beatmap['hp'], 5)
                self.assertEqual(beatmap['cover'], 'https://assets.ppy.sh/cover.jpg')
                random_path = '/api/osu/rooms/123/random'
                self.assertEqual(client.post(random_path, json={'min_stars': 5, 'max_stars': 4}, headers=headers).status_code, 400)
                self.assertEqual(client.post(random_path, json={'mode': 'invalid'}, headers=headers).status_code, 400)
                chart = {'id': 36, 'mode': 'mania', 'difficulty_rating': 4.5, 'bpm': 180,
                         'cs': 4, 'ar': 9, 'accuracy': 8, 'drain': 5}
                filters = {'mode': 'mania', 'min_stars': 4.5, 'max_bpm': 180,
                           'min_cs': 4, 'max_ar': 9, 'min_od': 8, 'max_hp': 5}
                conditions_path = '/api/osu/rooms/123/conditions'
                self.assertEqual(client.post(conditions_path, json=filters, headers=headers).status_code, 200)
                with patch('app.api.osu.current_user', return_value={'id': '2'}):
                    self.assertEqual(client.post(conditions_path, json={'mode': 'osu'}, headers=headers).status_code, 403)
                    shared = client.get('/api/osu/rooms/123').json['room']
                    self.assertFalse(shared['can_manage'])
                    self.assertEqual(shared['random_conditions']['min_stars'], 4.5)
                    self.assertEqual(client.get('/api/osu').json['rooms'][0]['random_conditions'], shared['random_conditions'])
                with patch.dict('os.environ', {'OSU_CLIENT_ID': 'test', 'OSU_CLIENT_SECRET': 'test'}), \
                        patch('app.services.osu.OsuAPI.get') as search:
                    search.return_value = {'beatmapsets': [{'title': 'Song', 'beatmaps': [
                        {**chart, 'id': 34}, {**chart, 'id': 37, 'mode': 'osu'},
                        {**chart, 'id': 38, 'cs': 3}, {**chart, 'id': 39, 'ar': 10},
                        {**chart, 'id': 40, 'accuracy': 7}, {**chart, 'id': 43, 'drain': 6},
                        {**chart, 'id': 41, 'bpm': 181},
                        {**chart, 'id': 42, 'difficulty_rating': 4},
                    ]}]}
                    self.assertEqual(client.post(random_path, json={}, headers=headers).status_code, 404)
                    self.assertIn('m=3', search.call_args.args[0])
                    search.return_value['beatmapsets'][0]['beatmaps'].append(chart)
                    self.assertEqual(client.post(random_path, json={}, headers=headers).status_code, 200)
                    with patch.object(monitor, 'send') as send:
                        self.assertTrue(monitor.choose_random_map(123))
                        send.assert_called_once_with('PRIVMSG #mp_123 :!mp map 36')
                    self.assertEqual(client.post(conditions_path, json={'mode': 'osu'}, headers=headers).status_code, 200)
                    self.assertEqual(client.get('/api/osu/rooms/123').json['room']['random_conditions'], {'mode': 'osu'})
                    self.assertEqual(client.post(random_path, json={}, headers=headers).status_code, 200)
                    self.assertEqual(client.post('/api/osu/rooms/123/playlist', json={'playlist_id': playlist}, headers=headers).status_code, 200)
                    self.assertFalse(monitor.choose_random_map(123))
                self.assertEqual(client.post(f'/api/osu/playlists/{playlist}/maps', json={'beatmap': 35}, headers=headers).status_code, 201)
                self.assertEqual(client.post('/api/osu/rooms/123/playlist', json={'playlist_id': playlist}, headers=headers).status_code, 200)
                self.assertEqual(client.post('/api/osu/rooms/123/random', json={}, headers=headers).status_code, 200)
                self.assertEqual(client.post('/api/osu/rooms/123/random', json={}, headers=headers).status_code, 409)
                queued = client.get('/api/osu/rooms/123').json['room']
                self.assertEqual(queued['random_pending'], 1)
                self.assertEqual(queued['refresh_pending'], 1)
                with sql.transaction() as tx:
                    monitor.refresh_sent[123] = tx.query('SELECT requested_at FROM osu_room_refresh WHERE room_id=123')[0]['requested_at']
                with patch.object(monitor, 'send') as send:
                    self.assertTrue(monitor.choose_random_map(123))
                    send.assert_called_once_with('PRIVMSG #mp_123 :!mp map 35')
                    monitor.handle(':BanchoBot!x PRIVMSG #mp_123 :Room name: Room')
                    monitor.handle(':BanchoBot!x PRIVMSG #mp_123 :Beatmap: https://osu.ppy.sh/b/35')
                    monitor.handle(':BanchoBot!x PRIVMSG #mp_123 :Players: 0')
                refreshed = client.get('/api/osu/rooms/123').json['room']
                self.assertEqual(refreshed['beatmap_id'], 35)
                self.assertEqual(refreshed['random_pending'], 0)
                self.assertEqual(refreshed['refresh_pending'], 0)
                event = {'id': 1, 'game': {'id': 7, 'end_time': '2099-01-01T00:00:00Z',
                         'beatmap_id': 34, 'beatmap': {'id': 34}, 'scores': [
                             {'user_id': 9, 'score': 555, 'accuracy': 0.9575, 'max_combo': 123, 'statistics': {'count_300': 10}}]}}
                with patch.object(monitor.api, 'get', return_value={
                    'events': [event], 'first_event_id': 1, 'users': [{'id': 9, 'username': 'Player Name'}],
                    'match': {'end_time': None},
                }):
                    sync_match(sql, monitor.api, detail)
                    sync_match(sql, monitor.api, detail)
                recent = {'user_id': 9, 'beatmap_id': 34, 'ended_at': '2099-01-01T00:00:06Z',
                          'legacy_total_score': 555, 'accuracy': .9575, 'max_combo': 123, 'pp': 42.5}
                with patch.object(monitor.pp_api, 'get', return_value=[
                    {**recent, 'beatmap_id': 35, 'pp': 100}, {**recent, 'max_combo': 12, 'pp': 200}, recent,
                ]) as get:
                    fill_room_pp(sql, monitor.pp_api, 123, monitor.stop_event)
                    fill_room_pp(sql, monitor.pp_api, 123, monitor.stop_event)
                    get.assert_called_once_with('users/9/scores/recent?mode=osu&limit=100', version='20220705')
                self.assertEqual(client.get('/api/osu/rooms/123').json['scores'][0]['pp'], 42.5)
                history = client.get('/api/osu/players/9').json['scores']
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]['statistics']['count_300'], 10)
                self.assertEqual(history[0]['accuracy'], 0.9575)
                self.assertEqual(history[0]['max_combo'], 123)
                self.assertEqual(client.post('/api/osu/rooms/123/stop', json={}, headers=headers).status_code, 200)
                self.assertEqual(client.get('/api/osu').json['rooms'], [])


    def test_accuracy_migration_preserves_existing_scores(self):
        with tempfile.TemporaryDirectory() as directory:
            sql = SQLManager(str(Path(directory) / 'old.db'))
            with sql.transaction(immediate=True) as tx:
                tx.execute("""CREATE TABLE osu_scores (
                    room_id INTEGER NOT NULL, game_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                    username TEXT NOT NULL, beatmap_id INTEGER NOT NULL, title TEXT NOT NULL,
                    played_at TEXT NOT NULL, score INTEGER NOT NULL, statistics TEXT NOT NULL,
                    PRIMARY KEY (room_id, game_id, user_id))""")
                tx.execute('INSERT INTO osu_scores VALUES (?,?,?,?,?,?,?,?,?)',
                           (1, 2, 3, 'Player', 4, 'Song', '2025-01-01T00:00:00Z', 123, '{}'))
                ensure_schema(tx)
                ensure_schema(tx)
                self.assertEqual(tx.query('SELECT score, accuracy, max_combo FROM osu_scores'), [{'score': 123, 'accuracy': None, 'max_combo': None}])
                tx.execute("INSERT INTO osu_beatmaps VALUES (?,?)", (4, '{"id": 4}'))
            monitor = Monitor(sql)
            with patch.object(monitor.api, 'get', return_value={'id': 4, 'total_length': 200}) as get:
                monitor.cache_beatmap(4)
                monitor.cache_beatmap(4)
                get.assert_called_once_with('beatmaps/4')
            with sql.transaction() as tx:
                self.assertIn('"total_length": 200', tx.query('SELECT metadata FROM osu_beatmaps WHERE id=4')[0]['metadata'])


    def test_playlist_owner_editor_and_legacy_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'),
                              'LOG_DIRECTORY': directory})
            sql = app.extensions['sql']
            with sql.transaction(immediate=True) as tx:
                # Existing playlists have no recorded creator.
                tx.execute('CREATE TABLE osu_playlists (id INTEGER PRIMARY KEY, name TEXT NOT NULL)')
                tx.execute("INSERT INTO osu_playlists VALUES (1, 'Legacy')")
                ensure_schema(tx)
                ensure_member_schema(tx)
                for uid, username in [('1', 'Owner'), ('2', 'Editor'), ('3', 'Other')]:
                    tx.execute('INSERT INTO member (userId,username,displayName,createdAt,lastLoginAt) VALUES (?,?,?,?,?)',
                               (uid, username, username, 1, 1))
            client = app.test_client()
            with client.session_transaction() as session:
                session['csrf'] = 'test'
            headers = {'X-CSRF-Token': 'test'}
            with patch('app.api.osu.current_user', return_value={'id': '1', 'name': 'Owner'}) as user, patch.dict('os.environ', {'OSU_CLIENT_ID': '', 'OSU_CLIENT_SECRET': ''}):
                self.assertEqual(client.post('/api/osu/playlists/1/maps', json={'beatmap': 34}, headers=headers).status_code, 403)
                self.assertEqual(client.post('/api/osu/playlists', json={'name': 'Invalid', 'min_stars': 7, 'max_stars': 3}, headers=headers).status_code, 400)
                self.assertEqual(client.post('/api/osu/playlists', json={'name': 'Invalid', 'editor_ids': ['99']}, headers=headers).status_code, 400)
                response = client.post('/api/osu/playlists', json={'name': 'New', 'min_stars': 4, 'max_stars': 6, 'editor_ids': ['2']}, headers=headers)
                self.assertEqual(response.status_code, 201)
                pid = response.json['id']
                path = f'/api/osu/playlists/{pid}'
                self.assertEqual(client.get('/api/osu/members?q=Editor').json['members'][0]['userId'], '2')
                self.assertEqual(client.post(path + '/maps', json={'beatmap': 34}, headers=headers).status_code, 201)
                with patch.dict('os.environ', {'OSU_CLIENT_ID': 'test', 'OSU_CLIENT_SECRET': 'test'}), patch('app.api.osu.OsuAPI.get', return_value={
                    'beatmaps': [{'id': 34, 'difficulty_rating': 5.25, 'version': 'Hard', 'bpm': 180, 'ar': 9, 'total_length': 205,
                                 'beatmapset': {'title': 'Keyword Song', 'artist': 'Artist'}}]
                }) as get:
                    self.assertEqual(client.post('/api/osu/playlists/refresh', json={}, headers=headers).status_code, 200)
                    get.assert_called_once_with('beatmaps?ids%5B%5D=34')
                owned = client.get('/api/osu').json['playlists'][1]
                self.assertEqual(owned['maps'][0]['stars'], 5.25)
                self.assertEqual(owned['maps'][0]['bpm'], 180)
                self.assertEqual(owned['maps'][0]['ar'], 9)
                self.assertEqual(owned['maps'][0]['total_length'], 205)
                self.assertIn('Keyword Song', owned['maps'][0]['title'])
                self.assertTrue(owned['is_owner'])
                self.assertTrue(owned['can_edit'])
                self.assertEqual(owned['creator'], 'Owner')
                self.assertEqual((owned['min_stars'], owned['max_stars']), (4, 6))
                self.assertEqual(owned['editors'][0]['userId'], '2')

                user.return_value = {'id': '3', 'name': 'Other'}
                self.assertFalse(client.get('/api/osu').json['playlists'][1]['can_edit'])
                self.assertEqual(client.post(path + '/maps', json={'beatmap': 35}, headers=headers).status_code, 403)
                self.assertEqual(client.post(path + '/maps/34/remove', json={}, headers=headers).status_code, 403)
                self.assertEqual(client.post(path, json={'name': 'Other'}, headers=headers).status_code, 403)

                user.return_value = {'id': '2', 'name': 'Editor'}
                shared = client.get('/api/osu').json['playlists'][1]
                self.assertTrue(shared['can_edit'])
                self.assertFalse(shared['is_owner'])
                self.assertEqual(client.post(path + '/maps', json={'beatmap': 35}, headers=headers).status_code, 201)
                self.assertEqual(client.post(path + '/maps/34/remove', json={}, headers=headers).status_code, 200)
                self.assertEqual(client.post(path, json={'name': 'Editor', 'editor_ids': ['3']}, headers=headers).status_code, 403)
                self.assertEqual(client.post(path, json={'name': 'Edited', 'min_stars': 5, 'max_stars': 6}, headers=headers).status_code, 200)

                user.return_value = {'id': '1', 'name': 'Owner'}
                self.assertEqual(client.post(path, json={'name': 'Edited', 'editor_ids': []}, headers=headers).status_code, 200)
                user.return_value = {'id': '2', 'name': 'Editor'}
                self.assertEqual(client.post(path + '/maps', json={'beatmap': 36}, headers=headers).status_code, 403)

    def test_playlist_delete_permissions_detaches_rooms_and_keeps_scores(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test', 'DISCORD_BOT_TOKEN': 'test',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'), 'LOG_DIRECTORY': directory})
            sql = app.extensions['sql']
            discord = app.extensions['discord']
            with sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                ensure_member_schema(tx)
                for uid in ('1', '2', '3'):
                    tx.execute('INSERT INTO member (userId,username,createdAt,lastLoginAt) VALUES (?,?,?,?)', (uid, uid, 1, 1))
            client = app.test_client()
            with client.session_transaction() as session:
                session['csrf'] = 'test'
            headers = {'X-CSRF-Token': 'test'}
            with patch('app.api.osu.current_user', return_value={'id': '1', 'name': 'Owner'}) as user:
                pid = client.post('/api/osu/playlists', json={'name': 'Delete me', 'editor_ids': ['2']}, headers=headers).json['id']
                path = f'/api/osu/playlists/{pid}/delete'
                with sql.transaction(immediate=True) as tx:
                    tx.execute('INSERT INTO osu_maps VALUES (?,?,?)', (pid, 34, 'Map'))
                    tx.execute('INSERT INTO osu_rooms (id,name,playlist_id,random_pending) VALUES (?,?,?,?)', (55, 'Room', pid, 1))
                    tx.execute('''INSERT INTO osu_scores (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics)
                        VALUES (?,?,?,?,?,?,?,?,?)''', (55, 1, 2, 'Player', 34, 'Map', '2026-01-01T00:00:00Z', 100, '{}'))
                self.assertTrue(client.get('/api/osu').json['playlists'][0]['can_delete'])
                self.assertEqual(client.post(path, json={}).status_code, 403)

                user.return_value = {'id': '2', 'name': 'Editor'}
                self.assertFalse(client.get('/api/osu').json['playlists'][0]['can_delete'])
                with patch.object(discord, '_request', return_value={'user': {'id': '2'}, 'roles': ['578156037589172244']}):
                    self.assertEqual(client.post(path, json={}, headers=headers).status_code, 403)

                user.return_value = {'id': '3', 'name': 'Admin', 'access_role': {'key': 'web_admin'}}
                self.assertTrue(client.get('/api/osu').json['playlists'][0]['can_delete'])
                with patch.object(discord, '_request', return_value={'user': {'id': '3'}, 'roles': ['513295891482804250']}):
                    self.assertEqual(client.post(path, json={}, headers=headers).status_code, 403)
                with patch.object(discord, '_request', return_value={'user': {'id': '3'}, 'roles': ['1555051124334137468']}):
                    self.assertEqual(client.post(path, json={}, headers=headers).status_code, 200)
                with sql.transaction() as tx:
                    self.assertEqual(tx.query('SELECT * FROM osu_maps WHERE playlist_id=?', (pid,)), [])
                    self.assertEqual(tx.query('SELECT * FROM osu_playlist_editors WHERE playlist_id=?', (pid,)), [])
                    self.assertEqual(tx.query('SELECT playlist_id,random_pending FROM osu_rooms WHERE id=55'), [{'playlist_id': None, 'random_pending': 0}])
                    self.assertEqual(tx.query('SELECT score FROM osu_scores WHERE room_id=55'), [{'score': 100}])

                user.return_value = {'id': '1', 'name': 'Owner'}
                new_id = client.post('/api/osu/playlists', json={'name': 'New'}, headers=headers).json['id']
                self.assertGreater(new_id, pid)
                with patch.object(discord, '_request') as network:
                    self.assertEqual(client.post(f'/api/osu/playlists/{new_id}/delete', json={}, headers=headers).status_code, 200)
                    network.assert_not_called()

    def test_rankings_aggregate_players_and_choose_independent_beatmap_bests(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'), 'LOG_DIRECTORY': directory})
            sql = app.extensions['sql']
            with sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                for room, game, user, username, beatmap, score, accuracy in (
                    (1, 1, 10, 'Old name', 34, 1000, 0.90),
                    (1, 2, 10, 'Player A', 34, 800, 0.99),
                    (2, 3, 10, 'Player A', 35, 500, None),
                    (1, 1, 20, 'Player B', 34, 900, 0.95),
                    (2, 4, 20, 'Player B', 35, 200, 1.00),
                    (1, 2, 30, 'Player C', 34, 1200, None),
                ):
                    tx.execute('''INSERT INTO osu_scores
                        (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics,accuracy,passed)
                        VALUES (?,?,?,?,?,?,?,?,?,?,1)''',
                               (room, game, user, username, beatmap, f'Map {beatmap}',
                                f'2026-01-01T00:00:0{game}Z', score, '{}', accuracy))
                tx.execute("""INSERT INTO osu_scores
                    (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics,accuracy,passed)
                    VALUES (2,5,10,'Player A',35,'Map 35','2026-01-01T00:00:05Z',5000,'{}',0.5,0)""")
                tx.execute("""UPDATE osu_scores SET mods='["HD"]',pp=100,max_combo=50,statistics='{"count_300":42}'
                    WHERE room_id=1 AND game_id=1 AND user_id=10""")
                tx.execute("INSERT INTO osu_beatmaps VALUES (?,?)", (34, '{"stars": 5.4}'))
            client = app.test_client()
            self.assertEqual(client.get('/api/osu/rankings').status_code, 401)
            with patch('app.api.osu.current_user', return_value={'id': '1'}):
                result = client.get('/api/osu/rankings').json
                self.assertEqual([player['user_id'] for player in result['players']], [10, 30, 20])
                a, c, b = result['players']
                self.assertEqual(a['username'], 'Player A')
                self.assertEqual(a['total_score'], 2300)
                self.assertEqual(a['plays'], 3)
                self.assertEqual(a['accuracy_plays'], 2)
                self.assertAlmostEqual(a['average_accuracy'], 0.945)
                self.assertIsNone(c['average_accuracy'])
                self.assertAlmostEqual(b['average_accuracy'], 0.975)
                self.assertEqual({entry['beatmap_id'] for entry in result['maps']}, {34, 35})
                self.assertEqual(next(entry for entry in result['maps'] if entry['beatmap_id'] == 34)['stars'], 5.4)

                ranking = client.get('/api/osu/rankings/maps/34').json
                self.assertEqual([entry['user_id'] for entry in ranking['scores']], [30, 10, 20])
                self.assertEqual([entry['user_id'] for entry in ranking['accuracies']], [10, 20])
                self.assertEqual(ranking['scores'][1]['score'], 1000)
                self.assertAlmostEqual(ranking['scores'][1]['accuracy'], 0.90)
                self.assertEqual(ranking['scores'][1]['mods'], ['HD'])
                self.assertEqual(ranking['scores'][1]['pp'], 100)
                self.assertEqual(ranking['scores'][1]['max_combo'], 50)
                self.assertEqual(ranking['scores'][1]['statistics'], {'count_300': 42})
                self.assertEqual(ranking['accuracies'][0]['score'], 800)
                self.assertAlmostEqual(ranking['accuracies'][0]['accuracy'], 0.99)
                self.assertEqual(client.get('/api/osu/rankings/maps/999').json, {'scores': [], 'accuracies': []})


    def test_selected_player_import_merges_scores_and_ranks_cached_data(self):
        from app.services.osu_player_scores import sync_selected_player

        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'), 'LOG_DIRECTORY': directory})
            sql = app.extensions['sql']
            with sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                tx.execute('''INSERT INTO osu_scores
                    (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics,
                     accuracy,max_combo,mode,legacy_score_id,metadata_checked)
                    VALUES (1,1,10,'Player',34,'Map 34','2026-01-01T00:00:00Z',1000,
                            '{"count_300":20}',0.95,50,'osu','321',1)''')
                tx.execute("INSERT INTO osu_player_sync VALUES (10,'token','running',0,NULL,NULL)")
            multi = {'id': 123, 'legacy_score_id': 321, 'user_id': 10, 'beatmap_id': 34,
                     'ended_at': '2026-01-01T00:00:00Z', 'legacy_total_score': 1000,
                     'accuracy': .95, 'max_combo': 50, 'ruleset_id': 0,
                     'mods': [{'acronym': 'HD'}], 'pp': 25, 'statistics': {'great': 20}}
            solo = {**multi, 'id': 124, 'legacy_score_id': 322, 'beatmap_id': 35,
                    'ended_at': '2026-01-02T00:00:00Z', 'legacy_total_score': 2000}
            with patch('app.services.osu_player_scores.OsuAPI.get',
                       side_effect=lambda path, **kwargs: (
                           {'username': 'Player', 'statistics': {'global_rank': 100, 'country_rank': 20, 'pp': 1234.5}}
                           if '/scores/' not in path else [multi, solo] if 'mode=osu' in path else [])) as get:
                sync_selected_player(sql, 10, 'token', 'Player')
                self.assertEqual(get.call_count, 12)
            client = app.test_client()
            with patch('app.api.osu.current_user', return_value={'id': '1'}), \
                    patch('app.services.osu.OsuAPI.get') as get:
                first = client.get('/api/osu/players/10?limit=1').json
                self.assertEqual(first['summary']['plays'], 2)
                self.assertEqual(first['summary']['total_score'], 3000)
                self.assertEqual(first['summary']['count_300'], 40)
                self.assertEqual(first['scores'][0]['play_type'], 'solo')
                self.assertEqual(first['scores'][0]['pp'], 25)
                self.assertEqual(first['nextOffset'], 1)
                profile = client.get('/api/osu/players/10?limit=1&mode=osu').json['summary']
                self.assertEqual((profile['global_rank'], profile['country_rank'], profile['pp']), (100, 20, 1234.5))
                filtered = client.get('/api/osu/players/10?limit=1&mode=osu&mode=mania').json
                self.assertEqual(filtered['scores'][0]['record_id'], first['scores'][0]['record_id'])
                self.assertEqual(filtered['nextOffset'], 1)
                self.assertEqual(client.get('/api/osu/players/10?limit=1&mode=taiko').json['scores'], [])
                self.assertEqual(client.get('/api/osu/players/10?mode=invalid').status_code, 400)
                second = client.get('/api/osu/players/10?limit=1&offset=1').json
                self.assertEqual(second['scores'][0]['play_type'], 'multi')
                self.assertEqual(second['scores'][0]['pp'], 25)
                self.assertEqual(second['scores'][0]['mods'], ['HD'])
                self.assertIsNone(second['nextOffset'])
                ranked = client.get('/api/osu/rankings').json['players'][0]
                self.assertEqual(ranked['total_score'], 3000)
                self.assertEqual((ranked['pp'], ranked['global_rank'], ranked['country_rank']), (1234.5, 100, 20))
                self.assertEqual(client.get('/api/osu/players/10/sync').json['sync']['status'], 'done')
                get.assert_not_called()

    def test_profile_match_reconciles_completion_timestamp_skew(self):
        from app.services.osu_player_scores import import_page

        with tempfile.TemporaryDirectory() as directory:
            sql = SQLManager(str(Path(directory) / 'test.db'))
            with sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                tx.execute('''INSERT INTO osu_scores
                    (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics,
                     accuracy,max_combo,mode,game_started_at,metadata_checked)
                    VALUES (1,1,10,'Player',34,'Map 34','2026-12-21T17:47:45Z',1000,
                            '{}',0.95,50,'osu','2026-12-21T17:45:00Z',1)''')
                tx.execute("INSERT INTO osu_player_sync VALUES (10,'token','running',0,NULL,NULL)")
            score = {'id': 123, 'user_id': 10, 'beatmap_id': 34,
                     'ended_at': '2026-12-21T17:47:51Z', 'legacy_total_score': 1000,
                     'accuracy': .95, 'max_combo': 50, 'ruleset_id': 0, 'pp': 25}
            separate = {**score, 'id': 124, 'ended_at': '2026-12-21T17:49:00Z'}
            import_page(sql, 10, 'token', 'Player', 'osu', [score, separate])
            with sql.transaction() as tx:
                rows = tx.query('SELECT play_type,pp FROM osu_recorded_scores ORDER BY played_at')
                self.assertEqual(rows, [{'play_type': 'multi', 'pp': 25.0}, {'play_type': 'solo', 'pp': 25.0}])

    def test_player_completion_filter_and_summary(self):
        from app.services.osu_player_scores import import_page

        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'), 'LOG_DIRECTORY': directory})
            sql = app.extensions['sql']
            with sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                tx.execute("INSERT INTO osu_player_sync VALUES (10,'token','running',0,NULL,NULL)")
            base = {'user_id': 10, 'beatmap_id': 34, 'ended_at': '2026-12-21T17:47:51Z',
                    'legacy_total_score': 1000, 'accuracy': .95, 'ruleset_id': 0,
                    'statistics': {'great': 20, 'miss': 2}}
            import_page(sql, 10, 'token', 'Player', 'osu', [
                {**base, 'id': 1, 'passed': True},
                {**base, 'id': 2, 'passed': False, 'pp': 25},
                {**base, 'id': 3, 'pp': 0},
                {**base, 'id': 4},
                {**base, 'id': 5, 'match': {'pass': 1}},
            ])
            client = app.test_client()
            with patch('app.api.osu.current_user', return_value={'id': '1'}):
                completed = client.get('/api/osu/players/10?status=completed').json
                incomplete = client.get('/api/osu/players/10?status=incomplete').json
                self.assertEqual(len(completed['scores']), 3)
                self.assertEqual(len(incomplete['scores']), 2)
                self.assertEqual(completed['summary'], incomplete['summary'])
                self.assertEqual(completed['summary']['plays'], 3)
                self.assertEqual(completed['summary']['total_score'], 3000)
                self.assertEqual(completed['summary']['count_300'], 60)
                self.assertEqual(completed['summary']['count_miss'], 6)
                self.assertEqual(client.get('/api/osu/players/10?status=invalid').status_code, 400)

    def test_player_previous_day_changes_use_cached_baseline_and_completed_scores(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'), 'LOG_DIRECTORY': directory})
            with app.extensions['sql'].transaction(immediate=True) as tx:
                ensure_schema(tx)
                tx.execute("INSERT INTO osu_player_statistics VALUES (10,'osu',100,20,1234.5)")
                tx.execute("""INSERT INTO osu_player_statistics_history VALUES
                    (10,'osu',date('now','+8 hours','-2 days'),180,13,1100,1),
                    (10,'osu',date('now','+8 hours','-1 day'),150,15,1200,1),
                    (10,'osu',date('now','+8 hours'),100,20,1234.5,1),
                    (10,'taiko',date('now','+8 hours','-1 day'),50,10,999,NULL)""")
                for game, played_at, accuracy, passed in (
                    (1, '-1 second', .8, 1), (2, '+0 seconds', 1.0, 1), (3, '+0 seconds', .1, 0),
                ):
                    tx.execute("""INSERT INTO osu_scores
                        (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics,accuracy,passed)
                        VALUES (1,?,10,'Player',34,'Map',datetime('now','+8 hours','start of day','-8 hours',?),1000,'{"count_300":20,"count_100":3,"count_50":2,"count_miss":1}',?,?)""",
                        (game, played_at, accuracy, passed))
            client = app.test_client()
            with patch('app.api.osu.current_user', return_value={'id': '1'}):
                result = client.get('/api/osu/players/10?mode=osu').json['summary']
                self.assertEqual(result['global_rank_change_1d'], 50)
                self.assertEqual(result['country_rank_change_1d'], -5)
                self.assertEqual(result['pp_change_1d'], 34.5)
                self.assertAlmostEqual(result['average_accuracy_change_1d'], .1)
                self.assertEqual(result['plays_change_1d'], 1)
                self.assertEqual(result['total_score_change_1d'], 1000)
                self.assertEqual(result['count_300_change_1d'], 20)
                self.assertEqual(result['count_100_change_1d'], 3)
                self.assertEqual(result['count_50_change_1d'], 2)
                self.assertEqual(result['count_miss_change_1d'], 1)
                missing = client.get('/api/osu/players/10?mode=mania').json['summary']
                self.assertIsNone(missing['global_rank_change_1d'])
                self.assertIsNone(missing['pp_change_1d'])

    def test_closed_room_combo_backfill_only_updates_recorded_scores(self):
        with tempfile.TemporaryDirectory() as directory:
            sql = SQLManager(str(Path(directory) / 'old.db'))
            with sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                tx.execute("INSERT INTO osu_rooms (id,name,active,started_at) VALUES (1,'Old room',0,'2025-01-01 00:00:00')")
                tx.execute('''INSERT INTO osu_scores (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics)
                    VALUES (?,?,?,?,?,?,?,?,?)''', (1, 7, 3, 'Player', 34, 'Song', '2025-01-02T00:00:00Z', 123, '{}'))
                room = tx.query('SELECT * FROM osu_rooms WHERE id=1')[0]
            monitor = Monitor(sql)
            with patch.object(monitor.api, 'get', return_value={
                'events': [{'id': 1, 'game': {'id': 7, 'beatmap_id': 34, 'end_time': '2025-01-02T00:00:00Z',
                    'scores': [{'user_id': 3, 'score': 999, 'accuracy': 0.8, 'max_combo': 42},
                               {'user_id': 4, 'score': 200, 'max_combo': 100}]}}],
                'first_event_id': 1, 'users': [], 'match': {'end_time': '2025-01-03T00:00:00Z'}
            }):
                sync_match(sql, monitor.api, room, existing_only=True)
            with sql.transaction() as tx:
                self.assertEqual(tx.query('SELECT user_id,score,accuracy,max_combo FROM osu_scores'),
                                 [{'user_id': 3, 'score': 123, 'accuracy': 0.8, 'max_combo': 42}])
                updated = tx.query('SELECT active,synced_at FROM osu_rooms WHERE id=1')[0]
                self.assertEqual(updated['active'], 0)
                self.assertIsNotNone(updated['synced_at'])

    def test_member_irc_connections_are_verified_encrypted_and_isolated(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test-irc-secret',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'), 'LOG_DIRECTORY': directory})
            sql = app.extensions['sql']
            with sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                ensure_account_schema(tx)
                for owner, osu_id, username in [('1', 101, 'Host A'), ('2', 202, 'Host B')]:
                    tx.execute('INSERT INTO member (userId,username,createdAt,lastLoginAt) VALUES (?,?,?,?)',
                               (owner, username, 1, 1))
                    tx.execute('INSERT INTO osu_account_links VALUES (?,?,?,NULL,1)', (owner, osu_id, username))
            client = app.test_client()
            with client.session_transaction() as session:
                session['csrf'] = 'test'
            headers = {'X-CSRF-Token': 'test'}
            supervisor = MonitorSupervisor(sql, app.config['SECRET_KEY'])
            with patch('app.api.osu.current_user', return_value={'id': '1', 'name': 'Host A'}) as user:
                self.assertEqual(client.post('/api/osu/account/irc', json={'password': 'secret-a'}).status_code, 403)
                self.assertEqual(client.post('/api/osu/account/irc', json={'password': 'bad\r\nJOIN #mp_9'}, headers=headers).status_code, 400)
                first = client.post('/api/osu/account/irc', json={'password': 'secret-a'}, headers=headers)
                self.assertEqual(first.status_code, 200)
                self.assertNotIn('secret-a', first.get_data(as_text=True))
                self.assertNotIn('encrypted_password', first.get_data(as_text=True))
                user.return_value = {'id': '2', 'name': 'Host B'}
                self.assertEqual(client.post('/api/osu/account/irc', json={'password': 'secret-b'}, headers=headers).status_code, 200)
                pending = {row['discord_user_id']: row for row in supervisor.desired_credentials()}
                self.assertEqual(set(pending), {'1', '2'})
                monitors = {}
                for owner, password, username in [('1', 'secret-a', 'Host_A'), ('2', 'secret-b', 'Host_B')]:
                    credential = pending[owner]
                    self.assertNotIn(password.encode(), credential['encrypted_password'])
                    self.assertEqual(decrypt_password(app.config['SECRET_KEY'], credential), password)
                    monitor = Monitor(sql, credential, password)
                    monitors[owner] = monitor
                    sock = MagicMock()
                    sock.recv.return_value = f':cho.ppy.sh 001 {username} :Welcome\r\n'.encode()
                    with patch('app.services.osu.socket.create_connection', return_value=sock):
                        monitor.run_connected()
                    sock.sendall.assert_any_call(f'PASS {password}\r\n'.encode())
                    sock.sendall.assert_any_call(f'NICK {username}\r\n'.encode())
                self.assertEqual(supervisor.desired_credentials(), [])

                self.assertEqual(client.post('/api/osu/rooms', json={'id': 456, 'name': 'B room'}, headers=headers).status_code, 201)
                self.assertEqual(client.post('/api/osu/rooms/456/stop', json={}, headers={}).status_code, 403)
                user.return_value = {'id': '1', 'name': 'Host A'}
                self.assertEqual(client.post('/api/osu/rooms', json={'id':123, 'name':'A room'}, headers=headers).status_code, 201)
                self.assertEqual(client.post('/api/osu/rooms/456/random', json={}, headers=headers).status_code, 403)
                self.assertEqual(client.post('/api/osu/rooms/456/playlist', json={'playlist_id': None}, headers=headers).status_code, 403)
                self.assertEqual(client.post('/api/osu/rooms/456/stop', json={}, headers=headers).status_code, 403)
                overview = client.get('/api/osu').json
                self.assertEqual(overview['irc']['username'], 'Host_A')
                self.assertEqual({room['id']: room['can_manage'] for room in overview['rooms']}, {123: True, 456: False})
                self.assertEqual({row['discord_user_id'] for row in supervisor.desired_credentials()}, {'1','2'})
                with sql.transaction() as tx:
                    self.assertEqual([room['id'] for room in monitors['1'].owned_rooms(tx)], [123])
                    self.assertEqual([room['id'] for room in monitors['2'].owned_rooms(tx)], [456])
                # Exercise the real socket loop and ensure each login joins only its own room.
                for owner, username, rid, other in [('1', 'Host_A', 123, 456), ('2', 'Host_B', 456, 123)]:
                    sock = MagicMock()
                    sock.recv.side_effect = [
                        f':cho.ppy.sh 001 {username} :Welcome\r\n'.encode(),
                        f':{username}!x JOIN :#mp_{rid}\r\n'.encode(),
                        f':BanchoBot!x PRIVMSG #mp_{rid} :Room name: Room\r\n:BanchoBot!x PRIVMSG #mp_{rid} :Players: 0\r\n'.encode(),
                        ConnectionError(),
                    ]
                    with patch('app.services.osu.socket.create_connection', return_value=sock), patch.dict(
                            'os.environ', {'OSU_CLIENT_ID': '', 'OSU_CLIENT_SECRET': ''}):
                        with self.assertRaises(ConnectionError):
                            monitors[owner].run_connected()
                    sent = [call.args[0] for call in sock.sendall.call_args_list]
                    self.assertIn(f'JOIN #mp_{rid}\r\n'.encode(), sent)
                    self.assertNotIn(f'JOIN #mp_{other}\r\n'.encode(), sent)
                with patch.object(monitors['1'], 'send') as send:
                    monitors['1'].handle(':Host_A!x JOIN :#mp_456')
                    self.assertFalse(monitors['1'].choose_random_map(456))
                    send.assert_not_called()

                # Replacing credentials invalidates the previous connection generation.
                with patch('app.services.osu.threading.Thread') as create_thread:
                    create_thread.side_effect = lambda **kwargs: MagicMock()
                    supervisor.reconcile()
                    self.assertEqual(set(supervisor.workers), {'1', '2'})
                    first_monitor, first_thread = supervisor.workers['1']
                    second_monitor, _ = supervisor.workers['2']
                    self.assertEqual((first_monitor.username, second_monitor.username), ('Host_A', 'Host_B'))
                    self.assertEqual(create_thread.call_count, 2)
                    self.assertEqual(client.post('/api/osu/account/irc', json={'password': 'new-secret-a'}, headers=headers).status_code, 200)
                    supervisor.reconcile()
                    self.assertTrue(first_monitor.stop_event.is_set())
                    self.assertFalse(second_monitor.stop_event.is_set())
                    self.assertEqual(create_thread.call_count, 2)
                    first_thread.is_alive.return_value = False
                    supervisor.reconcile()
                    self.assertEqual(create_thread.call_count, 3)
                    self.assertNotEqual(supervisor.workers['1'][0].revision, first_monitor.revision)
                    self.assertIs(supervisor.workers['2'][0], second_monitor)
                with sql.transaction() as tx:
                    self.assertFalse(monitors['1'].current(tx))
                    self.assertTrue(monitors['2'].current(tx))
                self.assertEqual(client.post('/api/osu/rooms', json={'id': 789, 'name': 'Pending'}, headers=headers).status_code, 403)
                self.assertEqual(client.post('/api/osu/account/irc', json={'password': None}, headers=headers).status_code, 200)
                self.assertIsNone(client.get('/api/osu/account/irc').json['irc'])
                self.assertEqual([room['id'] for room in client.get('/api/osu').json['rooms']], [456])
                self.assertEqual({row['discord_user_id'] for row in supervisor.desired_credentials()}, {'2'})

    def test_wrong_irc_password_does_not_enable_room_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({'TESTING': True, 'SECRET_KEY': 'test',
                              'SQL_DATABASE_PATH': str(Path(directory) / 'test.db'), 'LOG_DIRECTORY': directory})
            sql = app.extensions['sql']
            with sql.transaction(immediate=True) as tx:
                ensure_schema(tx)
                ensure_account_schema(tx)
                tx.execute("INSERT INTO member (userId,username,createdAt,lastLoginAt) VALUES ('1','Host',1,1)")
                tx.execute("INSERT INTO osu_account_links VALUES ('1',101,'Host',NULL,1)")
                save_irc(tx, '1', {'osu_user_id': 101, 'osu_username': 'Host'}, 'invalid', 'test')
                credential = tx.query('SELECT * FROM osu_irc_credentials')[0]
            monitor = Monitor(sql, credential, 'invalid')
            sock = MagicMock()
            sock.recv.return_value = b':cho.ppy.sh 464 Host :Bad Authentication Token\r\n'
            with patch('app.services.osu.socket.create_connection', return_value=sock):
                monitor.run()
            with sql.transaction() as tx:
                self.assertEqual(tx.query('SELECT status,verified_at FROM osu_irc_credentials'),
                                 [{'status': 'invalid', 'verified_at': None}])
            self.assertEqual(MonitorSupervisor(sql, 'test').desired_credentials(), [])

    def test_legacy_room_migration_keeps_scores_and_retires_global_monitor(self):
        with tempfile.TemporaryDirectory() as directory:
            sql = SQLManager(str(Path(directory) / 'legacy.db'))
            with sql.transaction(immediate=True) as tx:
                tx.execute("""CREATE TABLE osu_rooms (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, playlist_id INTEGER,
                    active INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT '監聽中',
                    players TEXT NOT NULL DEFAULT '[]', beatmap_id INTEGER, random_pending INTEGER NOT NULL DEFAULT 0,
                    synced_at INTEGER, started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                tx.execute("INSERT INTO osu_rooms (id,name,random_pending) VALUES (123,'Legacy',1)")
                ensure_schema(tx)
                self.assertEqual(tx.query('SELECT active,owner_id,random_pending FROM osu_rooms'),
                                 [{'active': 0, 'owner_id': None, 'random_pending': 0}])
                tx.execute("""INSERT INTO osu_scores (room_id,game_id,user_id,username,beatmap_id,title,played_at,score,statistics)
                    VALUES (123,1,1,'Player',42,'Song','2026-01-01T00:00:00Z',100,'{}')""")
                ensure_schema(tx)
                self.assertEqual(tx.query('SELECT score FROM osu_scores'), [{'score': 100}])
