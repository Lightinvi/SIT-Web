"""Encrypted, member-owned Bancho IRC credentials and their connection state."""
import base64
import hmac
import time
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken


def ensure_irc_schema(tx):
    tx.execute("""CREATE TABLE IF NOT EXISTS osu_irc_credentials (
        discord_user_id TEXT PRIMARY KEY REFERENCES osu_account_links(discord_user_id) ON DELETE CASCADE,
        osu_user_id INTEGER NOT NULL,
        username TEXT NOT NULL,
        encrypted_password BLOB NOT NULL,
        revision TEXT NOT NULL,
        status TEXT NOT NULL,
        verified_at INTEGER
    )""")


def cipher(secret):
    if not secret:
        raise ValueError('伺服器尚未設定 SECRET_KEY')
    key = secret.encode() if isinstance(secret, str) else secret
    derived = hmac.digest(key, b'SIT-Web osu IRC credentials v1', 'sha256')
    return Fernet(base64.urlsafe_b64encode(derived))


def irc_username(username):
    return username.replace(' ', '_')


def irc_status(tx, owner_id):
    rows = tx.query("""SELECT c.username,c.status,c.verified_at FROM osu_irc_credentials c
        JOIN osu_account_links a ON a.discord_user_id=c.discord_user_id AND a.osu_user_id=c.osu_user_id
        WHERE c.discord_user_id=?""", (str(owner_id),))
    if not rows:
        return None
    row = rows[0]
    return {**row, 'verified': row['verified_at'] is not None and row['status'] not in ('invalid', 'key_error')}


def stop_owned_rooms(tx, owner_id, status='已停止（IRC 關聯解除）'):
    tx.execute("""DELETE FROM osu_room_refresh WHERE room_id IN
        (SELECT id FROM osu_rooms WHERE owner_id=? AND active=1)""", (str(owner_id),))
    tx.execute("""UPDATE osu_rooms SET active=0,status=?,random_pending=0
        WHERE owner_id=? AND active=1""", (status, str(owner_id)))


def remove_irc(tx, owner_id):
    tx.execute('DELETE FROM osu_irc_credentials WHERE discord_user_id=?', (str(owner_id),))
    stop_owned_rooms(tx, owner_id)


def save_irc(tx, owner_id, account, password, secret):
    if not isinstance(password, str) or not password or len(password) > 256 or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in password):
        raise ValueError('請輸入 osu! 帳號設定頁提供的有效 IRC 密碼')
    username = irc_username(account['osu_username'])
    if not username or len(username) > 64 or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in username):
        raise ValueError('osu! 帳號名稱格式無效')
    encrypted = cipher(secret).encrypt(password.encode())
    tx.execute("""INSERT INTO osu_irc_credentials
        (discord_user_id,osu_user_id,username,encrypted_password,revision,status,verified_at)
        VALUES (?,?,?,?,?,'pending',NULL)
        ON CONFLICT(discord_user_id) DO UPDATE SET
            osu_user_id=excluded.osu_user_id,username=excluded.username,
            encrypted_password=excluded.encrypted_password,revision=excluded.revision,
            status='pending',verified_at=NULL""",
        (str(owner_id), account['osu_user_id'], username, encrypted, uuid4().hex))
    tx.execute("""UPDATE osu_rooms SET status='等待 IRC 驗證',players='[]',random_pending=0
        WHERE owner_id=? AND active=1""", (str(owner_id),))
    return irc_status(tx, owner_id)


def decrypt_password(secret, credential):
    try:
        return cipher(secret).decrypt(credential['encrypted_password']).decode()
    except (InvalidToken, ValueError, UnicodeError):
        raise ValueError('IRC 憑證無法解密，請重新關聯') from None


def credential_current(tx, owner_id, revision):
    return bool(tx.query("SELECT 1 FROM osu_irc_credentials WHERE discord_user_id=? AND revision=? AND status NOT IN ('invalid','key_error')",
                         (owner_id, revision)))


def set_connection_status(tx, owner_id, revision, status, *, verified=False, invalid=False):
    if invalid:
        tx.execute("""UPDATE osu_irc_credentials SET status=?,verified_at=NULL
            WHERE discord_user_id=? AND revision=?""", (status, owner_id, revision))
    elif verified:
        tx.execute("""UPDATE osu_irc_credentials SET status=?,verified_at=COALESCE(verified_at,?)
            WHERE discord_user_id=? AND revision=?""", (status, int(time.time()), owner_id, revision))
    else:
        tx.execute("""UPDATE osu_irc_credentials SET status=?
            WHERE discord_user_id=? AND revision=?""", (status, owner_id, revision))
