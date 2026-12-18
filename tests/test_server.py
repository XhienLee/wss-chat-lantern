import asyncio
import contextlib
import json
import sys
from pathlib import Path

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

sys.path.insert(0, str(Path(__file__).parent.parent))
from server import App  # noqa: E402


def run(coro):
    return asyncio.run(coro)


@contextlib.asynccontextmanager
async def running(tmp_path, **kw):
    app = App(str(tmp_path / "t.db"), **kw)
    server = await app.start("127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield app, f"ws://127.0.0.1:{port}"
    finally:
        server.close()
        await server.wait_closed()


class Client:
    def __init__(self, ws):
        self.ws = ws

    async def send(self, **obj):
        await self.ws.send(json.dumps(obj))

    async def get(self, kind=None, timeout=2):
        while True:
            m = json.loads(await asyncio.wait_for(self.ws.recv(), timeout))
            if kind is None or m["type"] == kind:
                return m


async def register(url, name, **extra):
    c = Client(await connect(url))
    await c.send(type="register", name=name, **extra)
    reg = await c.get("registered")
    await c.get("ready")
    return c, reg["token"]


async def login(url, token):
    c = Client(await connect(url))
    await c.send(type="auth", token=token)
    await c.get("ready")
    return c


async def join(c, room):
    await c.send(type="join", room=room)
    return await c.get("joined")


def test_wrong_token_is_rejected(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            c = Client(await connect(url))
            await c.send(type="auth", token="tk_nope")
            assert (await c.get("error"))["code"] == "bad_token"
            with pytest.raises(ConnectionClosed):
                await c.get(timeout=1)
    run(go())


def test_cli_style_header_auth(tmp_path):
    async def go():
        async with running(tmp_path) as (app, url):
            token = app.db.create_user("cli")
            ws = await connect(url, additional_headers={"Authorization": f"Bearer {token}"})
            assert (await Client(ws).get("ready"))["user"] == "cli"
            bad = await connect(url, additional_headers={"Authorization": "Bearer tk_nope"})
            assert (await Client(bad).get("error"))["code"] == "bad_token"
    run(go())


def test_duplicate_name_and_invite_code(tmp_path):
    async def go():
        async with running(tmp_path, code="spring") as (_, url):
            c = Client(await connect(url))
            await c.send(type="register", name="river", code="wrong")
            assert (await c.get("error"))["code"] == "bad_code"
            await register(url, "river", code="spring")
            c2 = Client(await connect(url))
            await c2.send(type="register", name="River", code="spring")
            assert (await c2.get("error"))["code"] == "name_taken"
    run(go())


def test_silent_connection_is_closed(tmp_path):
    async def go():
        async with running(tmp_path, auth_timeout=0.3) as (_, url):
            c = Client(await connect(url))
            assert (await c.get("error"))["code"] == "auth_timeout"
    run(go())


def test_two_clients_share_a_room(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            a, _ = await register(url, "maya")
            b, _ = await register(url, "bob")
            await join(a, "general")
            joined = await join(b, "general")
            assert joined["members"] == ["bob", "maya"]
            assert (await a.get("presence")) == {"type": "presence", "room": "general", "user": "bob", "event": "joined"}
            await b.send(type="msg", room="general", text="  hello  ")
            for c in (a, b):
                m = await c.get("msg")
                assert (m["user"], m["text"]) == ("bob", "hello")
    run(go())


def test_presence_left_only_after_last_connection(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            a, _ = await register(url, "maya")
            b1, token = await register(url, "bob")
            b2 = await login(url, token)
            for c in (a, b1, b2):
                await join(c, "general")
            await b1.ws.close()
            await b2.send(type="msg", room="general", text="still here")
            msgs = []
            while not msgs:
                m = await a.get()
                assert not (m["type"] == "presence" and m["event"] == "left")
                if m["type"] == "msg":
                    msgs.append(m)
            await b2.ws.close()
            while True:
                m = await a.get()
                if m["type"] == "presence" and m["event"] == "left":
                    assert m["user"] == "bob"
                    break
    run(go())


def test_history_survives_restart_and_pages(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            a, token = await register(url, "maya")
            await join(a, "general")
            for i in range(5):
                await a.send(type="msg", room="general", text=f"m{i}")
                await a.get("msg")
        async with running(tmp_path) as (_, url):
            a = await login(url, token)
            await a.send(type="join", room="general")
            hist = await a.get("history")
            ids = [m["id"] for m in hist["messages"]]
            assert [m["text"] for m in hist["messages"]] == [f"m{i}" for i in range(5)]
            await a.send(type="history", room="general", since_id=ids[2])
            assert [m["text"] for m in (await a.get("history"))["messages"]] == ["m3", "m4"]
            await a.send(type="history", room="general", before_id=ids[2], limit=2)
            assert [m["text"] for m in (await a.get("history"))["messages"]] == ["m0", "m1"]
    run(go())


def test_message_rules(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            a, _ = await register(url, "maya")
            await a.send(type="msg", room="general", text="hi")
            assert (await a.get("error"))["code"] == "not_in_room"
            await join(a, "general")
            await a.send(type="msg", room="general", text="x" * 501)
            assert (await a.get("error"))["code"] == "too_long"
            await a.send(type="msg", room="general", text="   ")
            assert (await a.get("error"))["code"] == "empty"
            await a.send(type="join", room="Bad Room!")
            assert (await a.get("error"))["code"] == "bad_room"
            for i in range(6):
                await a.send(type="msg", room="general", text=f"n{i}")
            codes = []
            while len(codes) < 1:
                m = await a.get()
                if m["type"] == "error":
                    codes.append(m["code"])
            assert codes == ["rate_limited"]
    run(go())


def test_new_room_is_announced(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            a, _ = await register(url, "maya")
            b, _ = await register(url, "bob")
            await join(a, "design-notes")
            while "design-notes" not in (await b.get("rooms"))["rooms"]:
                pass  # the first rooms message predates the new room
    run(go())


def test_origin_check(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            host = url.split("//")[1]
            with pytest.raises(InvalidStatus) as e:
                await connect(url, origin="https://evil.example")
            assert e.value.response.status_code == 403
            ok = await connect(url, origin=f"http://{host}")
            await ok.close()
            await (await connect(url)).close()
        async with running(tmp_path, origins=["https://chat.example.com"]) as (_, url):
            await (await connect(url, origin="https://chat.example.com")).close()
            with pytest.raises(InvalidStatus):
                await connect(url, origin="https://other.example")
    run(go())


def test_serves_static_files_safely(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<h1>hi</h1>")
    (tmp_path / "secret.txt").write_text("nope")

    async def go():
        async with running(tmp_path, web_dir=web) as (_, url):
            port = url.rsplit(":", 1)[1]
            async def get(path):
                r, w = await asyncio.open_connection("127.0.0.1", int(port))
                w.write(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
                data = await r.read()
                w.close()
                return data.decode()
            assert "<h1>hi</h1>" in await get("/")
            assert "Content-Security-Policy" in await get("/")
            assert "404" in (await get("/../secret.txt")).split("\r\n")[0]
            assert "nope" not in await get("/%2e%2e/secret.txt")
    run(go())


def test_strangers_are_paired_and_chat_is_not_stored(tmp_path):
    async def go():
        async with running(tmp_path) as (app, url):
            a, _ = await register(url, "maya")
            b, _ = await register(url, "bob")
            await a.send(type="match")
            await a.get("waiting")
            await b.send(type="match")
            ma, mb = await a.get("matched"), await b.get("matched")
            assert (ma["partner"], mb["partner"]) == ("bob", "maya")
            assert ma["room"] == mb["room"] and ma["room"].startswith("~")
            await a.send(type="msg", room=ma["room"], text="hi stranger")
            for c in (a, b):
                assert (await c.get("msg"))["text"] == "hi stranger"
            assert app.db.q("SELECT COUNT(*) AS n FROM messages")[0][0]["n"] == 0
            await b.send(type="leave")
            ended = await a.get("ended")
            assert ended["by"] == "bob"
            await b.get("idle")
            await a.send(type="msg", room=ma["room"], text="anyone?")
            assert (await a.get("error"))["code"] == "not_in_room"
    run(go())


def test_one_person_is_not_matched_with_themselves(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            a1, token = await register(url, "maya")
            a2 = await login(url, token)
            await a1.send(type="match")
            await a2.send(type="match")
            await a1.get("waiting")
            await a2.get("waiting")
            await a1.send(type="leave")
            await a1.get("idle")
            with pytest.raises(asyncio.TimeoutError):
                await a2.get("matched", timeout=0.5)
    run(go())


def test_disconnect_ends_the_chat_and_cannot_hijack_it(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            a, _ = await register(url, "maya")
            b, _ = await register(url, "bob")
            c, _ = await register(url, "eve")
            await a.send(type="match")
            await b.send(type="match")
            room = (await a.get("matched"))["room"]
            await c.send(type="join", room=room)
            assert (await c.get("error"))["code"] == "bad_room"
            await c.send(type="msg", room=room, text="let me in")
            assert (await c.get("error"))["code"] == "not_in_room"
            await b.ws.close()
            assert (await a.get("ended"))["by"] == "bob"
    run(go())


def test_online_count(tmp_path):
    async def go():
        async with running(tmp_path) as (_, url):
            a, _ = await register(url, "maya")
            b, _ = await register(url, "bob")
            assert (await a.get("online"))["n"] == 2
            await b.ws.close()
            assert (await a.get("online"))["n"] == 1
    run(go())
