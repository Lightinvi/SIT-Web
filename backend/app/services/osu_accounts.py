"""Store member-declared osu! profile associations with unique account IDs."""
import re
import sqlite3
import time
from urllib.error import HTTPError

from app.models.member import ensure_member_schema
from app.services.osu import OsuAPI, ensure_schema
from app.services.osu_irc import ensure_irc_schema, irc_username, remove_irc


class OsuAccountError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def ensure_account_schema(tx):
    ensure_member_schema(tx)
    tx.execute("""CREATE TABLE IF NOT EXISTS osu_account_links (
        discord_user_id TEXT PRIMARY KEY REFERENCES member(userId) ON DELETE CASCADE,
        osu_user_id INTEGER NOT NULL UNIQUE,
        osu_username TEXT NOT NULL,
        avatar_url TEXT,
        linked_at INTEGER NOT NULL
    )""")
    ensure_irc_schema(tx)


def profile_id(value):
    text = str(value).strip()
    match = re.fullmatch(r'(?:https?://osu\.ppy\.sh/(?:users|u)/)?([0-9]{1,10})(?:/(?:osu|taiko|fruits|catch|mania))?/?(?:[?#].*)?', text)
    if not match or not 0 < int(match[1]) < 2**31:
        raise OsuAccountError('請輸入有效的 osu! 個人頁面網址或玩家 ID')
    return int(match[1])


def account_link(tx, discord_user_id):
    rows = tx.query('SELECT * FROM osu_account_links WHERE discord_user_id=?', (discord_user_id,))
    return rows[0] if rows else None


def ensure_member(tx, discord_user_id):
    if not tx.query('SELECT userId FROM member WHERE userId=?', (discord_user_id,)):
        raise OsuAccountError('網站成員不存在', 404)


def set_account(sql, discord_user_id, profile):
    """Validate profile existence and atomically save or remove the association."""
    discord_user_id = str(discord_user_id)
    with sql.transaction(immediate=True) as tx:
        ensure_account_schema(tx)
        ensure_member(tx, discord_user_id)
        if profile is None:
            ensure_schema(tx)
            remove_irc(tx, discord_user_id)
            tx.execute('DELETE FROM osu_account_links WHERE discord_user_id=?', (discord_user_id,))
            return None

    uid = profile_id(profile)
    api = OsuAPI()
    if not api.configured:
        raise OsuAccountError('尚未設定 osu! API 憑證', 503)
    try:
        user = api.get(f'users/{uid}')
    except HTTPError as error:
        if error.code == 404:
            raise OsuAccountError('找不到此 osu! 玩家', 404) from None
        raise OsuAccountError('無法查詢 osu! 玩家，請稍後重試', 502) from None
    except (OSError, ValueError):
        raise OsuAccountError('無法查詢 osu! 玩家，請稍後重試', 502) from None
    if not isinstance(user, dict) or user.get('id') != uid or not isinstance(user.get('username'), str) or not user['username']:
        raise OsuAccountError('找不到此 osu! 玩家', 404)
    try:
        with sql.transaction(immediate=True) as tx:
            ensure_member(tx, discord_user_id)
            prior = account_link(tx, discord_user_id)
            if prior and (prior['osu_user_id'] != uid or irc_username(prior['osu_username']).lower() != irc_username(user['username']).lower()):
                ensure_schema(tx)
                remove_irc(tx, discord_user_id)
            tx.execute("""INSERT INTO osu_account_links
                (discord_user_id, osu_user_id, osu_username, avatar_url, linked_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(discord_user_id) DO UPDATE SET
                osu_user_id=excluded.osu_user_id, osu_username=excluded.osu_username,
                avatar_url=excluded.avatar_url, linked_at=excluded.linked_at""",
                       (discord_user_id, uid, user['username'], user.get('avatar_url'), int(time.time())))
            return account_link(tx, discord_user_id)
    except sqlite3.IntegrityError:
        raise OsuAccountError('此 osu! 帳號已與其他網站成員關聯', 409) from None
