"""Send messages to, or read history from, a Lantern room.

  python msg.py --url wss://chat.example.com --token TOKEN --msg "hello"
  python msg.py --url ... --token ... --room build-log --msgfile notes.txt
  python msg.py --url ... --token ... --room general --history 20
"""
import argparse
import json
import os
import sys
from datetime import datetime

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect


def get(ws, *kinds):
    """Read until a message of one of these types arrives. Errors end the program."""
    while True:
        m = json.loads(ws.recv(timeout=10))
        if m["type"] == "error":
            sys.exit(f"error: {m['message']}")
        if m["type"] in kinds:
            return m


def show(m):
    t = datetime.fromisoformat(m["time"]).astimezone().strftime("%d %b %H:%M")
    print(f"[{t}] {m['user']}: {m['text']}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.environ.get("LANTERN_URL"), help="ws:// or wss:// address of the server")
    p.add_argument("--token", default=os.environ.get("LANTERN_TOKEN"), help="your login token")
    p.add_argument("--room", default="general")
    p.add_argument("--msg", help="text to send")
    p.add_argument("--msgfile", help="send the contents of this file as one message")
    p.add_argument("--history", type=int, metavar="N", help="print the last N messages (up to 100)")
    a = p.parse_args()
    if not a.url or not a.token:
        p.error("--url and --token are required (or set LANTERN_URL and LANTERN_TOKEN)")
    texts = [a.msg] if a.msg else []
    if a.msgfile:
        with open(a.msgfile, encoding="utf-8") as f:
            texts.append(f.read().strip())
    if not texts and not a.history:
        p.error("nothing to do: give --msg, --msgfile or --history")

    try:
        with connect(a.url, additional_headers={"Authorization": f"Bearer {a.token}"}, open_timeout=10) as ws:
            get(ws, "ready")
            ws.send(json.dumps({"type": "join", "room": a.room}))
            get(ws, "joined")
            get(ws, "history")                  # the automatic history sent on join
            if a.history:
                ws.send(json.dumps({"type": "history", "room": a.room, "limit": a.history}))
                for m in get(ws, "history")["messages"]:
                    show(m)
            for text in texts:
                ws.send(json.dumps({"type": "msg", "room": a.room, "text": text}))
                get(ws, "msg")
                print(f"sent to #{a.room}")
    except (OSError, InvalidStatus) as e:
        sys.exit(f"could not connect: {e}")
    except ConnectionClosed:
        sys.exit("connection closed by the server")


if __name__ == "__main__":
    main()
