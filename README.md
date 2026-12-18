# Lantern

[![tests](https://github.com/XhienLee/wss-chat-lantern/actions/workflows/tests.yml/badge.svg)](https://github.com/XhienLee/wss-chat-lantern/actions/workflows/tests.yml)

An open, text-only chat network. Anyone can show up, pick a username, get a token and start talking: to a random stranger one to one, or in public rooms. It runs in a browser or from the command line, and both speak the same WebSocket protocol.

![Lantern in the dark theme: a private chat with a stranger](docs/screenshot.png)
![Lantern in the light theme](docs/screenshot-light.png)

```
browser page ─┐
              ├─ wss:// ─ Caddy (TLS) ─ ws:// ─ Python server ─ SQLite
msg.py CLI ───┘
```

- **Random stranger.** "Find a stranger" pairs you with another person who is looking right now. Either of you can end the chat or move on with "Next stranger". These chats are never stored.
- **Rooms.** Public rooms are created the first time someone joins them. Their history is stored in SQLite and sent when you join, and the page reloads anything missed after a dropped connection.
- **Open sign-up.** A browser with no saved token asks for a username and the server issues a token, shown once with a prompt to save it. Only a hash of each token is stored. Set `REGISTRATION_CODE` if you want to close the door.
- The page renders message text as plain text, never as HTML.
- **Light and dark themes.** The page follows the system setting at first, and the sun or moon button switches it. The choice is remembered in the browser.

Out of scope: password reset, file uploads, end-to-end encryption, moderation tools, running more than one server process.

## Run it locally

Python 3.11 or newer.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
```

Open http://localhost:8765. With no saved token you are asked for a username, then shown a token once. Keep it: it is your login, and there is no recovery.

Settings come from environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `HOST`, `PORT` | `0.0.0.0`, `8765` | Where to listen |
| `DB_PATH` | `data/lantern.db` | SQLite file |
| `REGISTRATION_CODE` | empty | Empty means anyone can sign up. If set, new users must enter this invite code |
| `ALLOWED_ORIGINS` | empty | Comma separated list, for example `https://chat.example.com`. Empty means a browser's origin must match the host it connected to |
| `TRUST_PROXY` | off | Set to `1` behind a reverse proxy so rate limits use the `X-Forwarded-For` address |

## Create a user without the web page

```bash
.venv/bin/python server.py adduser river_9
```

It prints the token once. Names use 3 to 20 letters, numbers, `_` or `-`.

## Command line client

```bash
export LANTERN_URL=wss://chat.example.com
export LANTERN_TOKEN=tk_...

python msg.py --msg "deploy finished"                      # send to #general
python msg.py --room build-log --msg "build 214 passed"    # pick a room
python msg.py --room build-log --msgfile notes.txt         # send a file as one message
python msg.py --room general --history 20                  # print the last 20 messages
```

`--url` and `--token` work as flags too and win over the environment variables. `--msg` and `--msgfile` can be combined, and either can be combined with `--history`.

## Protocol

JSON text frames over one WebSocket at `/ws`.

Client to server:

| Message | Fields | Notes |
| --- | --- | --- |
| `register` | `name`, `code` | First message from a browser with no token. Replies `registered`, then `ready` |
| `auth` | `token` | First message from a browser with a token. The CLI sends `Authorization: Bearer <token>` instead |
| `rooms` | | List rooms |
| `join` | `room` | Creates the room if it is new. Replies `joined`, then `history` |
| `match` | | Look for a stranger. Replies `waiting`, or `matched` if someone was already looking |
| `leave` | | Stop looking, or end your private chat. Replies `idle` |
| `msg` | `room`, `text` | You must have joined the room, or be matched into that private chat |
| `history` | `room`, `limit`, `before_id` or `since_id` | `limit` is at most 100 |

Server to client: `ready` (`user`), `registered` (`name`, `token`), `online` (`n`, people connected), `rooms` (`rooms`), `joined` (`room`, `members`), `msg` (`id`, `room`, `user`, `text`, `time`), `history` (`room`, `messages`), `presence` (`room`, `user`, `event` is `joined` or `left`), `waiting`, `matched` (`room`, `partner`), `ended` (`room`, `by`), `idle`, `error` (`code`, `message`).

A private chat uses a room name that starts with `~`. Clients cannot join such a name, only the server can place two people in it, and an `ended` message arrives when the other person leaves or disconnects. Someone with two tabs open is never matched with themselves.

Connections that send nothing for 5 seconds are closed. Error codes: `bad_token`, `bad_code`, `bad_name`, `name_taken`, `auth_required`, `auth_timeout`, `rate_limited`, `bad_json`, `bad_type`, `bad_room`, `not_in_room`, `already_paired`, `empty`, `too_long`.

## Safety

- Messages are limited to 500 characters and frames to 8 KB.
- Each connection can send 5 messages per 10 seconds.
- Failed logins are limited to 10 a minute per address, and sign-ups to 5 an hour per address.
- Room names are checked against `[a-z0-9-]{2,24}`.
- Browsers must send an allowed `Origin`. Clients with no `Origin`, such as the CLI, still need a valid token.
- The server sends a strict content security policy, so the page cannot load or run anything it does not ship.

## Running an open network

Open sign-up and anonymous chat attract abuse, and this server has no moderation tools: no reporting, blocking or banning. The built-in protection is rate limiting (messages, sign-ups and failed logins), a 500 character limit and plain-text rendering. Before pointing strangers at it, decide how you will handle harassment, and consider setting `REGISTRATION_CODE` or putting it behind something you control. Private chats are not stored, but the operator can still see connections and traffic on the server.

## Deploy with Docker and Caddy

You need a server with Docker and a domain name pointing at it. Caddy gets and renews the certificate.

```bash
cp .env.example .env        # set DOMAIN, and REGISTRATION_CODE if you want an invite code
docker compose up -d --build
docker compose exec app python server.py adduser river_9
```

Then open `https://your-domain`, or connect a client to `wss://your-domain`. The database lives in the `lantern-data` volume, so history survives `docker compose down` and `up`.

To back it up, copy the volume's `lantern.db` while the server is stopped.

## Tests

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest -q tests
```

The tests start a real server on a random port and talk to it over WebSocket. They cover sign-up, wrong tokens, invite codes, rooms, presence, history after a restart, paging, the rate limit, the origin check, static file safety, stranger matching, and the online count.

## Files

```
server.py            server and the adduser command
msg.py               command line client
web/                 index.html, style.css, app.js, theme.js, fonts
tests/               automated tests
Dockerfile  docker-compose.yml  Caddyfile  .env.example
```
