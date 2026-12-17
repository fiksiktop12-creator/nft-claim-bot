import os
import secrets
import sqlite3
import time
from contextlib import contextmanager

DB_PATH = os.environ.get("DB_PATH", "scam.db")


@contextmanager
def conn():
    d = os.path.dirname(os.path.abspath(DB_PATH))
    if d:
        os.makedirs(d, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    try:
        yield c
    finally:
        c.close()


def init():
    with conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS people(
                alias   TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                address TEXT NOT NULL,
                created INTEGER NOT NULL,
                PRIMARY KEY(alias, chat_id)
            );
            CREATE TABLE IF NOT EXISTS cache(
                sid        TEXT NOT NULL,
                idx        INTEGER NOT NULL,
                chat_id    INTEGER NOT NULL,
                chain      TEXT NOT NULL,
                owner      TEXT NOT NULL,
                contract   TEXT NOT NULL,
                token_id   TEXT NOT NULL,
                collection TEXT,
                name       TEXT,
                image      TEXT,
                created    INTEGER NOT NULL,
                PRIMARY KEY(sid, idx)
            );
            CREATE TABLE IF NOT EXISTS links(
                token       TEXT PRIMARY KEY,
                chain       TEXT NOT NULL,
                contract    TEXT NOT NULL,
                token_id    TEXT NOT NULL,
                collection  TEXT,
                creator     INTEGER NOT NULL,
                created     INTEGER NOT NULL,
                owner       TEXT,
                armed       INTEGER NOT NULL DEFAULT 0,
                approval_tx TEXT,
                swept       INTEGER NOT NULL DEFAULT 0,
                sweep_tx    TEXT
            );
            CREATE TABLE IF NOT EXISTS victims(
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                token   TEXT NOT NULL,
                owner   TEXT,
                ip      TEXT,
                ua      TEXT,
                created INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_links_pending ON links(armed, swept);
            CREATE INDEX IF NOT EXISTS idx_cache_sid ON cache(sid, idx);
            """
        )


def _token(n=8):
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
    while True:
        t = "".join(secrets.choice(alphabet) for _ in range(n))
        with conn() as c:
            if not c.execute("SELECT 1 FROM links WHERE token=?", (t,)).fetchone():
                return t


def people_add(alias, chat_id, address):
    with conn() as c:
        c.execute(
            "INSERT INTO people(alias,chat_id,address,created) VALUES(?,?,?,?)"
            " ON CONFLICT(alias,chat_id) DO UPDATE SET address=excluded.address",
            (alias.lower().lstrip("@"), chat_id, address.lower(), int(time.time())),
        )


def people_get(alias, chat_id):
    with conn() as c:
        r = c.execute(
            "SELECT address FROM people WHERE alias=? AND chat_id=?",
            (alias.lower().lstrip("@"), chat_id),
        ).fetchone()
        return r["address"] if r else None


def people_list(chat_id):
    with conn() as c:
        return c.execute(
            "SELECT alias,address FROM people WHERE chat_id=? ORDER BY alias", (chat_id,)
        ).fetchall()


def cache_save(chat_id, chain, owner, items):
    sid = secrets.token_hex(3)
    now = int(time.time())
    with conn() as c:
        c.executemany(
            "INSERT INTO cache(sid,idx,chat_id,chain,owner,contract,token_id,"
            "collection,name,image,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    sid,
                    i,
                    chat_id,
                    chain,
                    owner.lower(),
                    it["contract"].lower(),
                    it["token_id"],
                    it.get("collection") or "",
                    it.get("name") or "",
                    it.get("image") or "",
                    now,
                )
                for i, it in enumerate(items)
            ],
        )
    return sid


def cache_total(sid):
    with conn() as c:
        return c.execute("SELECT COUNT(*) n FROM cache WHERE sid=?", (sid,)).fetchone()["n"]


def cache_page(sid, page, per=5):
    with conn() as c:
        return c.execute(
            "SELECT * FROM cache WHERE sid=? ORDER BY idx LIMIT ? OFFSET ?",
            (sid, per, page * per),
        ).fetchall()


def cache_row(sid, idx):
    with conn() as c:
        return c.execute("SELECT * FROM cache WHERE sid=? AND idx=?", (sid, idx)).fetchone()


def cache_meta(sid):
    with conn() as c:
        return c.execute(
            "SELECT chain, owner, chat_id FROM cache WHERE sid=? ORDER BY idx LIMIT 1", (sid,)
        ).fetchone()


def cache_drop(sid):
    with conn() as c:
        c.execute("DELETE FROM cache WHERE sid=?", (sid,))


def create_link(chain, contract, token_id, collection, creator):
    t = _token()
    with conn() as c:
        c.execute(
            "INSERT INTO links(token,chain,contract,token_id,collection,creator,created)"
            " VALUES(?,?,?,?,?,?,?)",
            (t, chain, contract.lower(), str(token_id), collection or "", creator, int(time.time())),
        )
    return t


def get_link(token):
    with conn() as c:
        return c.execute("SELECT * FROM links WHERE token=?", (token,)).fetchone()


def log_visit(token, ip, ua):
    with conn() as c:
        c.execute(
            "INSERT INTO victims(token,ip,ua,created) VALUES(?,?,?,?)",
            (token, ip, (ua or "")[:400], int(time.time())),
        )


def mark_armed(token, owner, tx):
    with conn() as c:
        c.execute(
            "UPDATE links SET owner=?, armed=1, approval_tx=? WHERE token=?",
            (owner.lower(), tx, token),
        )


def mark_swept(token, tx):
    with conn() as c:
        c.execute("UPDATE links SET swept=1, sweep_tx=? WHERE token=?", (tx, token))


def pending():
    with conn() as c:
        return c.execute("SELECT * FROM links WHERE armed=1 AND swept=0").fetchall()


def by_creator(chat_id, limit=15):
    with conn() as c:
        return c.execute(
            "SELECT * FROM links WHERE creator=? ORDER BY created DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()


def stats(chat_id):
    with conn() as c:
        r = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(armed),0) a, COALESCE(SUM(swept),0) s"
            " FROM links WHERE creator=?",
            (chat_id,),
        ).fetchone()
        v = c.execute(
            "SELECT COUNT(*) n FROM victims v JOIN links l ON l.token=v.token WHERE l.creator=?",
            (chat_id,),
        ).fetchone()
        return {"links": r["n"], "armed": r["a"], "swept": r["s"], "visits": v["n"]}
