"""Lantern: a small WebSocket chat server with rooms, token auth and SQLite history.

Run:      python server.py
Add user: python server.py adduser NAME
"""
import asyncio
import hashlib
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.server import broadcast, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

WEB = Path(__file__).parent / "web"
NAME_RE = re.compile(r"^[a-z0-9_-]{3,20}$")
ROOM_RE = re.compile(r"^[a-z0-9-]{2,24}$")
MAX_TEXT = 500
MAX_FRAME = 8192
MSG_LIMIT, MSG_WINDOW = 5, 10          # messages per connection per seconds
FAIL_LIMIT, FAIL_WINDOW = 10, 60       # failed logins per IP per seconds
REG_LIMIT, REG_WINDOW = 5, 3600        # registrations per IP per seconds
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; "
       "connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'")


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def over(bucket, limit, window):
    """True if the bucket already holds `limit` events inside the window."""
    t = time.monotonic()
    while bucket and t - bucket[0] > window:
        bucket.popleft()
    return len(bucket) >= limit


class DB:
    def __init__(self, path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(path, check_same_thread=False, timeout=15)
        self.c.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.c.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                token_hash TEXT UNIQUE NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS rooms(name TEXT PRIMARY KEY, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL,
                user_id INTEGER NOT NULL REFERENCES users(id),
                text TEXT NOT NULL, ts TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS messages_room ON messages(room, id);
            INSERT OR IGNORE INTO rooms VALUES('general', datetime('now'));
        """)

    def q(self, sql, args=()):
        """Run one statement, commit, and return (rows, lastrowid, rowcount)."""
        with self.lock:
            cur = self.c.execute(sql, args)
            self.c.commit()
            return [dict(r) for r in cur.fetchall()], cur.lastrowid, cur.rowcount

    def create_user(self, name):
        """Return a new token for `name`, or None if the name is taken."""
        token = "tk_" + secrets.token_urlsafe(24)
        try:
            self.q("INSERT INTO users(name, token_hash, created_at) VALUES(?,?,?)",
                   (name, token_hash(token), now_iso()))
        except sqlite3.IntegrityError:
            return None
        return token

    def user_for(self, token):
        rows, _, _ = self.q("SELECT name FROM users WHERE token_hash=?", (token_hash(token),))
        return rows[0]["name"] if rows else None

    def add_room(self, room):
        return self.q("INSERT OR IGNORE INTO rooms VALUES(?,?)", (room, now_iso()))[2] == 1

    def room_names(self):
        return [r["name"] for r in self.q("SELECT name FROM rooms ORDER BY created_at, name")[0]]

    def add_message(self, room, user, text):
        ts = now_iso()
        _, mid, _ = self.q(
            "INSERT INTO messages(room, user_id, text, ts) "
            "SELECT ?, id, ?, ? FROM users WHERE name=?", (room, text, ts, user))
        return {"type": "msg", "id": mid, "room": room, "user": user, "text": text, "time": ts}

    def history(self, room, limit, before_id=None, since_id=None):
        sel = ("SELECT m.id, m.room, u.name AS user, m.text, m.ts AS time "
               "FROM messages m JOIN users u ON u.id=m.user_id WHERE m.room=?")
        if since_id is not None:
            rows = self.q(sel + " AND m.id>? ORDER BY m.id ASC LIMIT ?", (room, since_id, limit))[0]
        else:
            cond, args = (" AND m.id<?", (room, before_id, limit)) if before_id is not None \
                else ("", (room, limit))
            rows = self.q(sel + cond + " ORDER BY m.id DESC LIMIT ?", args)[0][::-1]
        return [{"type": "msg", **r} for r in rows]


class Conn:
    def __init__(self, ws, ip):
        self.ws, self.ip, self.user = ws, ip, None
        self.pair = None                    # name of the private stranger chat, if any
        self.rooms = set()
        self.sent = deque()


class App:
    def __init__(self, db_path, web_dir=WEB, code="", origins=(), trust_proxy=False, auth_timeout=5):
        self.db = DB(db_path)
        self.web, self.code, self.trust_proxy = Path(web_dir).resolve(), code, trust_proxy
        self.origins, self.auth_timeout = set(origins), auth_timeout
        self.members = defaultdict(set)              # room -> {Conn}
        self.conns = set()
        self.waiting = []                            # connections looking for a stranger
        self.eid = 0                                 # ids for stranger messages, which are never stored
        # shortcut: per-IP buckets live in memory and are never pruned, fine for one small server
        self.fails, self.regs = defaultdict(deque), defaultdict(deque)

    async def start(self, host, port):
        return await serve(self.handle, host, port, process_request=self.http, max_size=MAX_FRAME)

    async def run(self, host, port):
        server = await self.start(host, port)
        await server.serve_forever()

    async def db_call(self, fn, *args):
        return await asyncio.to_thread(fn, *args)

    # ---- plain HTTP: static files and the origin check ----

    def http(self, connection, request):
        h = request.headers
        if h.get("Upgrade", "").lower() == "websocket":
            origin = h.get("Origin")
            if origin and not self.origin_ok(origin, h.get("Host", "")):
                return connection.respond(HTTPStatus.FORBIDDEN, "origin not allowed\n")
            return None
        path = urlsplit(request.path).path
        if path == "/config.json":
            return connection.respond(HTTPStatus.OK, json.dumps({"invite": bool(self.code), "online": len({x.user for x in self.conns})}) + "\n")
        target = (self.web / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
        if not target.is_relative_to(self.web) or not target.is_file():
            return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        headers = Headers([("Content-Type", ctype), ("X-Content-Type-Options", "nosniff"),
                           ("Content-Security-Policy", CSP), ("Referrer-Policy", "no-referrer")])
        if target.suffix == ".woff2":
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        body = target.read_bytes()
        headers["Content-Length"] = str(len(body))
        return Response(200, "OK", headers, body)

    def origin_ok(self, origin, host):
        if self.origins:
            return origin in self.origins
        return urlsplit(origin).netloc == host

    # ---- websocket ----

    def ip_of(self, ws):
        fwd = ws.request.headers.get("X-Forwarded-For")
        if self.trust_proxy and fwd:
            return fwd.split(",")[0].strip()
        return (ws.remote_address or ("?",))[0]

    @staticmethod
    async def send(ws, **obj):
        try:
            await ws.send(json.dumps(obj))
        except ConnectionClosed:
            pass

    async def fail(self, c, code, message, close=4401):
        self.fails[c.ip].append(time.monotonic())
        await self.send(c.ws, type="error", code=code, message=message)
        await c.ws.close(close)

    async def authenticate(self, c):
        """Return True once c.user is set; otherwise the connection has been closed."""
        if over(self.fails[c.ip], FAIL_LIMIT, FAIL_WINDOW):
            await self.send(c.ws, type="error", code="rate_limited", message="Too many failed attempts. Wait a minute.")
            await c.ws.close(4429)
            return False
        auth = c.ws.request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            c.user = await self.db_call(self.db.user_for, auth[7:].strip())
            if not c.user:
                await self.fail(c, "bad_token", "That token is not valid.")
                return False
            return True
        try:
            first = json.loads(await asyncio.wait_for(c.ws.recv(), self.auth_timeout))
        except asyncio.TimeoutError:
            await self.send(c.ws, type="error", code="auth_timeout", message="Sign in within 5 seconds.")
            await c.ws.close(4401)
            return False
        except (ValueError, TypeError):
            first = {}
        kind = first.get("type") if isinstance(first, dict) else None
        if kind == "auth":
            token = first.get("token")
            c.user = await self.db_call(self.db.user_for, token) if isinstance(token, str) else None
            if not c.user:
                await self.fail(c, "bad_token", "That token is not valid.")
                return False
            return True
        if kind == "register":
            return await self.register(c, first)
        await self.fail(c, "auth_required", "Send auth or register first.")
        return False

    async def register(self, c, msg):
        name = str(msg.get("name", "")).strip().lower()
        if over(self.regs[c.ip], REG_LIMIT, REG_WINDOW):
            await self.send(c.ws, type="error", code="rate_limited", message="Too many sign-ups from here. Try later.")
            await c.ws.close(4429)
            return False
        if self.code and not secrets.compare_digest(str(msg.get("code", "")), self.code):
            await self.fail(c, "bad_code", "That invite code is not right.")
            return False
        if not NAME_RE.match(name):
            await self.send(c.ws, type="error", code="bad_name", message="Use 3 to 20 letters, numbers, _ or -.")
            await c.ws.close(4400)
            return False
        token = await self.db_call(self.db.create_user, name)
        if token is None:
            await self.send(c.ws, type="error", code="name_taken", message=f"{name} is already taken.")
            await c.ws.close(4409)
            return False
        self.regs[c.ip].append(time.monotonic())
        c.user = name
        await self.send(c.ws, type="registered", name=name, token=token)
        return True

    def users_in(self, room):
        return sorted({x.user for x in self.members[room]})

    async def handle(self, ws):
        c = Conn(ws, self.ip_of(ws))
        try:
            if not await self.authenticate(c):
                return
            self.conns.add(c)
            self.announce_online()
            await self.send(ws, type="ready", user=c.user)
            await self.send(ws, type="rooms", rooms=await self.db_call(self.db.room_names))
            async for raw in ws:
                await self.dispatch(c, raw)
        except ConnectionClosed:
            pass
        finally:
            self.conns.discard(c)
            await self.leave_stranger(c)
            self.announce_online()
            for room in list(c.rooms):
                self.members[room].discard(c)
                if c.user not in self.users_in(room):
                    broadcast([x.ws for x in self.members[room]],
                              json.dumps({"type": "presence", "room": room, "user": c.user, "event": "left"}))

    def announce_online(self):
        broadcast([x.ws for x in self.conns],
                  json.dumps({"type": "online", "n": len({x.user for x in self.conns})}))

    async def match(self, c):
        if c.pair:
            return await self.err(c, "already_paired", "You are already chatting. Leave first.")
        if c in self.waiting:
            return
        other = next((w for w in self.waiting if w.user != c.user), None)
        if other is None:
            self.waiting.append(c)
            return await self.send(c.ws, type="waiting")
        self.waiting.remove(other)
        room = "~" + secrets.token_hex(6)       # clients cannot join this name, only the server can place them
        self.members[room] = {c, other}
        c.pair = other.pair = room
        await self.send(c.ws, type="matched", room=room, partner=other.user)
        await self.send(other.ws, type="matched", room=room, partner=c.user)

    async def leave_stranger(self, c):
        """Stop waiting, or end the private chat and tell the other person."""
        if c in self.waiting:
            self.waiting.remove(c)
        room = c.pair
        for x in self.members.pop(room, set()) if room else ():
            x.pair = None
            if x is not c:
                await self.send(x.ws, type="ended", room=room, by=c.user)

    async def err(self, c, code, message, room=None):
        await self.send(c.ws, type="error", code=code, message=message, room=room)

    async def dispatch(self, c, raw):
        try:
            m = json.loads(raw)
            kind, room = m["type"], m.get("room")
        except (ValueError, TypeError, KeyError):
            return await self.err(c, "bad_json", "Send JSON with a type.")
        if kind == "rooms":
            return await self.send(c.ws, type="rooms", rooms=await self.db_call(self.db.room_names))
        if kind == "match":
            return await self.match(c)
        if kind == "leave":
            await self.leave_stranger(c)
            return await self.send(c.ws, type="idle")
        if kind == "msg" and isinstance(room, str) and room.startswith("~"):
            if c.pair != room:
                return await self.err(c, "not_in_room", "That chat has ended.", room)
            return await self.post(c, room, m.get("text"))
        if kind not in ("join", "msg", "history"):
            return await self.err(c, "bad_type", f"Unknown type: {kind}")
        if not isinstance(room, str) or not ROOM_RE.match(room):
            return await self.err(c, "bad_room", "Room names use 2 to 24 letters, numbers or -.", room if isinstance(room, str) else None)
        if kind == "join":
            return await self.join(c, room)
        if c not in self.members[room]:
            return await self.err(c, "not_in_room", f"Join #{room} first.", room)
        if kind == "history":
            return await self.send_history(c, room, m)
        await self.post(c, room, m.get("text"))

    async def join(self, c, room):
        if await self.db_call(self.db.add_room, room):
            broadcast([x.ws for x in self.conns],
                      json.dumps({"type": "rooms", "rooms": await self.db_call(self.db.room_names)}))
        new_here = c.user not in self.users_in(room)
        self.members[room].add(c)
        c.rooms.add(room)
        await self.send(c.ws, type="joined", room=room, members=self.users_in(room))
        await self.send(c.ws, type="history", room=room,
                        messages=await self.db_call(self.db.history, room, 50))
        if new_here:
            broadcast([x.ws for x in self.members[room] if x is not c],
                      json.dumps({"type": "presence", "room": room, "user": c.user, "event": "joined"}))

    async def send_history(self, c, room, m):
        def num(key):
            v = m.get(key)
            return v if isinstance(v, int) and not isinstance(v, bool) else None
        limit = min(max(num("limit") or 50, 1), 100)
        msgs = await self.db_call(self.db.history, room, limit, num("before_id"), num("since_id"))
        await self.send(c.ws, type="history", room=room, messages=msgs)

    async def post(self, c, room, text):
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            return await self.err(c, "empty", "Write something first.", room)
        if len(text) > MAX_TEXT:
            return await self.err(c, "too_long", f"Messages are limited to {MAX_TEXT} characters.", room)
        if over(c.sent, MSG_LIMIT, MSG_WINDOW):
            return await self.err(c, "rate_limited", "You are sending messages too fast.", room)
        c.sent.append(time.monotonic())
        if room.startswith("~"):                # stranger chats are not stored
            self.eid += 1
            msg = {"type": "msg", "id": self.eid, "room": room, "user": c.user, "text": text, "time": now_iso()}
        else:
            msg = await self.db_call(self.db.add_message, room, c.user, text)
        broadcast([x.ws for x in self.members[room]], json.dumps(msg))


def main():
    db_path = os.environ.get("DB_PATH", "data/lantern.db")
    if sys.argv[1:2] == ["adduser"] and len(sys.argv) == 3:
        name = sys.argv[2].strip().lower()
        if not NAME_RE.match(name):
            sys.exit("Names use 3 to 20 letters, numbers, _ or -.")
        token = DB(db_path).create_user(name)
        if token is None:
            sys.exit(f"{name} already exists.")
        print(f"user: {name}\ntoken: {token}\nShown once; only a hash is stored.")
        return
    app = App(
        db_path,
        code=os.environ.get("REGISTRATION_CODE", ""),
        origins=[o for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o],
        trust_proxy=os.environ.get("TRUST_PROXY") == "1",
    )
    host, port = os.environ.get("HOST", "0.0.0.0"), int(os.environ.get("PORT", "8765"))
    print(f"Lantern listening on {host}:{port}", flush=True)
    asyncio.run(app.run(host, port))


if __name__ == "__main__":
    main()
