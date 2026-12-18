"use strict";
// Lantern web client. Message text only ever goes into the page through textContent.
(() => {
  const $ = (id) => document.getElementById(id);
  const NAME_RE = /^[a-z0-9_-]{3,20}$/;
  const ROOM_RE = /^[a-z0-9-]{2,24}$/;
  const STRANGER = "@stranger";       // the view key for the private chat with a random person
  const PAGE = 50;
  const KEEP = 500;

  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode: the token just will not persist */ } },
    del(k) { try { localStorage.removeItem(k); } catch { /* nothing to remove */ } },
  };

  const S = {
    token: store.get("lantern.token"),
    name: store.get("lantern.name") || "",
    room: store.get("lantern.room") || STRANGER,
    ws: null, ready: false, everReady: false, registering: false, halt: false,
    delay: 1000, retry: null, catchup: null, wantRoom: null, pending: null, bannerTimer: null, errTimer: null,
    online: 0, stranger: { state: "idle", room: null, partner: null },
    rooms: [], msgs: {}, members: {}, unread: {}, hasMore: {}, loaded: {}, askq: {}, joined: new Set(),
  };

  const screens = ["connecting", "register", "token", "chat"];
  function show(name) {
    screens.forEach((s) => { $("screen-" + s).hidden = s !== name; });
    S.screen = name;
  }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  const inStranger = () => S.room === STRANGER;
  const keyOf = (room) => (room === S.stranger.room ? STRANGER : room);

  // ---------- connection ----------
  const authHello = () => ({ type: "auth", token: S.token });

  function send(obj) {
    if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send(JSON.stringify(obj));
  }

  function open(hello) {
    clearTimeout(S.retry);
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}/ws`);
    S.ws = ws;
    ws.onopen = () => ws.send(JSON.stringify(hello()));
    ws.onmessage = (e) => handle(JSON.parse(e.data));
    ws.onclose = () => {
      if (S.ws !== ws) return;
      S.ws = null;
      S.ready = false;
      dropped();
    };
  }

  function dropped() {
    if (S.registering) {
      S.registering = false;
      regFail("Could not reach the server. Try again.");
      return;
    }
    if (!S.token || S.halt) return;
    setOffline(true);
    S.retry = setTimeout(() => open(authHello), S.delay);
    S.delay = Math.min(S.delay * 1.7, 15000);
  }

  function setOffline(off) {
    if (!S.everReady) {
      $("connecting-text").textContent = off ? "Cannot reach the server. Trying again" : "Connecting";
      return;
    }
    $("status-dot").classList.toggle("off", off);
    $("status-text").textContent = off ? "Reconnecting" : "Connected";
    if (off) banner("Connection lost. Reconnecting now. Anything you missed will load when it is back.", false);
    syncComposer();
  }

  function banner(text, good, ms) {
    const b = $("banner");
    clearTimeout(S.bannerTimer);
    b.hidden = !text;
    b.textContent = text || "";
    b.classList.toggle("good", !!good);
    if (ms) S.bannerTimer = setTimeout(() => { b.hidden = true; }, ms);
  }

  // ---------- incoming ----------
  function handle(m) {
    switch (m.type) {
      case "registered":
        S.token = m.token; S.name = m.name; S.registering = false;
        store.set("lantern.token", m.token); store.set("lantern.name", m.name);
        showToken();
        break;
      case "ready": onReady(m); break;
      case "online": S.online = m.n; renderOnline(); break;
      case "rooms": onRooms(m.rooms); break;
      case "joined":
        S.members[m.room] = m.members;
        if (S.catchup) askSince(m.room);
        if (m.room === S.wantRoom) { S.wantRoom = null; switchRoom(m.room); }
        break;
      case "history": onHistory(m); break;
      case "msg": addMessages(m.room, [m], { live: true }); break;
      case "presence": onPresence(m); break;
      case "waiting": S.stranger.state = "searching"; renderAll(); break;
      case "matched": onMatched(m); break;
      case "ended": onEnded(m); break;
      case "idle": S.stranger = { state: "idle", room: null, partner: null }; renderAll(); break;
      case "error": onError(m); break;
    }
  }

  function sysLine(key, text) {
    const arr = S.msgs[key] = S.msgs[key] || [];
    arr.push({ sys: true, text, k: lastId(key) + 0.5 });
    arr.sort((a, b) => a.k - b.k);
  }

  function onReady(m) {
    const again = S.everReady;
    S.name = m.user; S.ready = true; S.everReady = true; S.delay = 1000;
    store.set("lantern.name", S.name);
    S.joined.clear(); S.askq = {};
    $("me-name").textContent = S.name;
    if (again) {
      // the server forgot any private chat when the old connection dropped
      if (S.stranger.state === "chatting") {
        sysLine(STRANGER, "Connection lost. This chat has ended.");
        S.stranger.state = "ended";
      } else if (S.stranger.state === "searching") {
        S.stranger = { state: "idle", room: null, partner: null };
      }
      S.catchup = { added: 0 };
      setTimeout(() => {
        const n = S.catchup ? S.catchup.added : 0;
        S.catchup = null;
        banner(n ? `Back online. ${n} missed message${n === 1 ? "" : "s"} loaded.` : "Back online.", true, 4500);
      }, 1500);
    }
    $("status-dot").classList.remove("off");
    $("status-text").textContent = "Connected";
    if (S.screen === "connecting") show("chat");
    renderAll();
  }

  function onRooms(list) {
    S.rooms = list;
    if (!inStranger() && !list.includes(S.room)) S.room = STRANGER;
    list.forEach((r) => {
      if (S.joined.has(r)) return;
      S.joined.add(r);
      (S.askq[r] = S.askq[r] || []).push("latest");
      send({ type: "join", room: r });
    });
    renderAll();
  }

  function onHistory(m) {
    const kind = (S.askq[m.room] || []).shift() || "since";
    const first = !(S.msgs[m.room] || []).some((x) => !x.sys);
    if (kind === "latest" && first) S.hasMore[m.room] = m.messages.length >= PAGE;
    if (kind === "before") S.hasMore[m.room] = m.messages.length >= PAGE;
    S.loaded[m.room] = true;
    addMessages(m.room, m.messages, { keepScroll: kind === "before" });
  }

  function lastId(key) {
    return (S.msgs[key] || []).reduce((a, x) => (x.id && x.id > a ? x.id : a), 0);
  }

  function askSince(room) {
    const id = lastId(room);
    if (!id) return;
    (S.askq[room] = S.askq[room] || []).push("since");
    send({ type: "history", room, since_id: id, limit: 100 });
  }

  function addMessages(room, list, opts = {}) {
    if (room.startsWith("~") && room !== S.stranger.room) return;   // a chat we already left
    const key = keyOf(room);
    const arr = S.msgs[key] = S.msgs[key] || [];
    const seen = new Set(arr.filter((x) => x.id).map((x) => x.id));
    let added = 0;
    list.forEach((m) => {
      if (seen.has(m.id)) return;
      arr.push({ ...m, k: m.id });
      added++;
      if (S.catchup && key !== STRANGER) S.catchup.added++;
      if (opts.live && m.user !== S.name && (key !== S.room || document.hidden)) {
        S.unread[key] = (S.unread[key] || 0) + 1;
      }
    });
    if (!added) return;
    arr.sort((a, b) => a.k - b.k);
    if (arr.length > KEEP) arr.splice(0, arr.length - KEEP);
    if (key === S.room) renderMessages(opts.keepScroll);
    renderNav();
  }

  function onPresence(m) {
    const set = new Set(S.members[m.room] || []);
    if (m.event === "joined") set.add(m.user); else set.delete(m.user);
    S.members[m.room] = [...set].sort();
  }

  function onMatched(m) {
    S.stranger = { state: "chatting", room: m.room, partner: m.partner };
    S.msgs[STRANGER] = [];
    sysLine(STRANGER, `You are now chatting with ${m.partner}. Say hi.`);
    S.unread[STRANGER] = inStranger() ? 0 : 1;
    renderAll();
    if (inStranger() && matchMedia("(pointer: fine)").matches) $("draft").focus();
  }

  function onEnded(m) {
    S.stranger.state = "ended";
    sysLine(STRANGER, `${m.by} left the chat.`);
    renderAll();
  }

  function onError(m) {
    if (S.registering) {
      S.registering = false;
      if (m.code === "name_taken") hint(m.message, "bad");
      regFail(m.message);
      return;
    }
    if (m.code === "bad_token") {
      store.del("lantern.token");
      S.token = null;
      showRegister("Your saved login is not valid any more. Pick a name to start again.");
      return;
    }
    if (m.code === "rate_limited" && !S.everReady) {
      $("connecting-text").textContent = m.message;
      return;
    }
    sendError(m.message);
    if (S.pending && m.room === S.pending.room && !$("draft").value) {
      $("draft").value = S.pending.text;
      syncComposer();
    }
    S.pending = null;
  }

  // ---------- register ----------
  function hint(text, tone) {
    const h = $("reg-hint");
    h.textContent = text;
    h.className = "hint" + (tone ? " " + tone : "");
  }

  function regFail(text) {
    const a = $("reg-error");
    a.textContent = text; a.hidden = false;
    $("reg-submit").disabled = false;
    $("reg-submit").textContent = "Get my token";
  }

  async function showRegister(notice) {
    S.halt = true;
    if (S.ws) { const w = S.ws; S.ws = null; w.close(); }
    show("register");
    $("reg-error").hidden = !notice;
    if (notice) $("reg-error").textContent = notice;
    try {
      const cfg = await (await fetch("/config.json")).json();
      $("code-field").hidden = !cfg.invite;
      $("online-line").hidden = !cfg.online;
      $("online-line").textContent = `${cfg.online} ${cfg.online === 1 ? "person" : "people"} online right now`;
    } catch { /* the server will still say if a code is needed */ }
    $("reg-name").focus();
  }

  $("reg-name").addEventListener("input", (e) => {
    const n = e.target.value.trim().toLowerCase();
    $("reg-error").hidden = true;
    if (!n) hint("3 to 20 characters: letters, numbers, _ and -");
    else if (!/^[a-z0-9_-]+$/.test(n)) hint("Only letters, numbers, _ and - are allowed", "bad");
    else if (n.length < 3) hint("A little longer: at least 3 characters");
    else hint("Looks good. We check if it is free when you continue.", "good");
  });

  $("register-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const name = $("reg-name").value.trim().toLowerCase();
    const code = $("reg-code").value.trim();
    if (!NAME_RE.test(name)) return regFail("Pick a name with 3 to 20 letters, numbers, _ or -.");
    if (!$("code-field").hidden && !code) return regFail("Enter the invite code to continue.");
    $("reg-error").hidden = true;
    $("reg-submit").disabled = true;
    $("reg-submit").textContent = "Creating";
    S.registering = true; S.halt = false;
    open(() => ({ type: "register", name, code }));
  });

  // ---------- token screen ----------
  function showToken() {
    $("token-title").textContent = `Save your token, ${S.name}`;
    $("token-value").textContent = S.token;
    $("token-cmd").textContent = `python msg.py --url ${location.protocol === "https:" ? "wss" : "ws"}://${location.host} --token ${S.token} --room general --msg "hello"`;
    $("token-saved").checked = false;
    $("token-open").disabled = true;
    show("token");
  }

  $("token-saved").addEventListener("change", (e) => { $("token-open").disabled = !e.target.checked; });
  $("token-copy").addEventListener("click", async () => {
    const b = $("token-copy");
    try { await navigator.clipboard.writeText(S.token); b.textContent = "Copied"; } catch { b.textContent = "Select it"; }
    setTimeout(() => { b.textContent = "Copy"; }, 2000);
  });
  $("token-open").addEventListener("click", () => {
    show("chat"); renderAll();
    if (!S.ws) open(authHello);
  });

  // ---------- strangers ----------
  $("find").addEventListener("click", () => send({ type: "match" }));
  $("again-btn").addEventListener("click", () => send({ type: "match" }));
  $("cancel").addEventListener("click", () => send({ type: "leave" }));
  $("end").addEventListener("click", () => send({ type: "leave" }));
  $("next").addEventListener("click", () => { send({ type: "leave" }); send({ type: "match" }); });

  // ---------- rooms ----------
  function switchRoom(room) {
    S.room = room; S.unread[room] = 0;
    store.set("lantern.room", room);
    $("send-error").hidden = true;
    renderAll();
    if (matchMedia("(pointer: fine)").matches && !$("composer").hidden) $("draft").focus();
  }

  $("room-add").addEventListener("click", () => {
    const f = $("room-form");
    f.hidden = !f.hidden;
    $("room-add").setAttribute("aria-expanded", String(!f.hidden));
    $("room-error").textContent = "";
    if (!f.hidden) $("room-new").focus();
  });
  const closeRoomForm = () => {
    $("room-form").hidden = true; $("room-new").value = ""; $("room-error").textContent = "";
    $("room-add").setAttribute("aria-expanded", "false"); $("room-add").focus();
  };
  $("room-cancel").addEventListener("click", closeRoomForm);
  $("room-new").addEventListener("keydown", (e) => { if (e.key === "Escape") closeRoomForm(); });
  $("room-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const r = $("room-new").value.trim().toLowerCase();
    if (!ROOM_RE.test(r)) { $("room-error").textContent = "Use 2 to 24 letters, numbers or -"; return; }
    if (S.rooms.includes(r)) { switchRoom(r); closeRoomForm(); return; }
    if (!S.ready) { $("room-error").textContent = "You are offline. Try again when reconnected."; return; }
    S.wantRoom = r; S.joined.add(r);
    (S.askq[r] = S.askq[r] || []).push("latest");
    send({ type: "join", room: r });
    closeRoomForm();
  });

  $("load-older").addEventListener("click", () => {
    const ids = (S.msgs[S.room] || []).filter((x) => x.id).map((x) => x.id);
    if (!ids.length || !S.ready || inStranger()) return;
    (S.askq[S.room] = S.askq[S.room] || []).push("before");
    send({ type: "history", room: S.room, before_id: Math.min(...ids), limit: PAGE });
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden || !S.unread[S.room]) return;
    S.unread[S.room] = 0;
    renderNav();
  });

  // ---------- composer ----------
  function syncComposer() {
    const d = $("draft"), left = 500 - d.value.length;
    $("send-btn").disabled = !S.ready || !d.value.trim();
    d.placeholder = !S.ready ? "Waiting for connection" : inStranger() ? "Say something" : `Message #${S.room}`;
    $("count").hidden = left > 100;
    $("count").textContent = `${left} left`;
  }
  $("draft").addEventListener("input", syncComposer);

  function sendError(text) {
    const a = $("send-error");
    a.textContent = text; a.hidden = false;
    clearTimeout(S.errTimer);
    S.errTimer = setTimeout(() => { a.hidden = true; }, 5000);
  }

  $("send-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const d = $("draft"), text = d.value.trim();
    const room = inStranger() ? S.stranger.room : S.room;
    if (!text || !S.ready || !room) return;
    S.pending = { room, text };
    send({ type: "msg", room, text });
    d.value = "";
    $("send-error").hidden = true;
    syncComposer();
  });

  // ---------- rendering ----------
  const clock = (iso) => {
    const d = new Date(iso), now = new Date();
    const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return d.toDateString() === now.toDateString() ? t : `${d.toLocaleDateString([], { day: "numeric", month: "short" })} ${t}`;
  };

  function renderAll() { renderNav(); renderOnline(); renderLayout(); renderMessages(); syncComposer(); }

  function renderOnline() {
    $("online").textContent = S.online ? `${S.online} ${S.online === 1 ? "person" : "people"} online` : "";
  }

  function navButton(label, sub, key, extra) {
    const li = el("li"), b = el("button", "nav-btn" + (extra ? " " + extra : "")), un = S.unread[key] || 0;
    b.type = "button";
    b.setAttribute("aria-current", String(key === S.room));
    if (un && key !== S.room) b.classList.add("unread");
    const text = el("span");
    if (typeof label === "string") text.textContent = label; else text.append(...label);
    if (sub) text.append(el("span", "nav-sub", sub));
    b.append(text);
    if (un && key !== S.room) {
      const bd = el("span", "badge", String(un));
      bd.setAttribute("aria-label", `${un} unread`);
      b.append(bd);
    }
    b.addEventListener("click", () => switchRoom(key));
    li.append(b);
    return li;
  }

  function renderNav() {
    const st = S.stranger;
    const sub = { idle: "Meet someone new", searching: "Looking for someone", chatting: `Chatting with ${st.partner}`, ended: "Chat ended" }[st.state];
    $("stranger-list").replaceChildren(navButton("Random stranger", sub, STRANGER, "stranger"));
    $("room-list").replaceChildren(...S.rooms.map((r) => navButton([el("span", "hash", "# "), document.createTextNode(r)], "", r)));
    const n = Object.values(S.unread).reduce((a, b) => a + b, 0);
    document.title = n ? `(${n}) Lantern` : "Lantern";
  }

  function renderLayout() {
    const inS = inStranger(), st = S.stranger.state;
    const picking = inS && (st === "idle" || st === "searching");
    const h = $("room-title");
    if (inS) h.textContent = st === "chatting" ? `Chatting with ${S.stranger.partner}` : "Random stranger";
    else h.replaceChildren(el("span", "hash", "# "), document.createTextNode(S.room));
    $("start").hidden = !picking;
    $("log").hidden = picking;
    $("again").hidden = !(inS && st === "ended");
    $("composer").hidden = inS && st !== "chatting";
    $("next").hidden = $("end").hidden = !(inS && st === "chatting");
    if (picking) {
      const searching = st === "searching";
      $("start-title").textContent = searching ? "Looking for someone" : "Meet someone new";
      $("start-text").textContent = searching
        ? "Hang tight. You are connected as soon as another person is looking too."
        : "You are matched with a random person who is looking for a chat right now. Chats are not saved, and end when either of you leaves.";
      $("find").hidden = searching;
      $("cancel").hidden = !searching;
      $("find").disabled = !S.ready;
    }
  }

  function renderMessages(keepScroll) {
    const log = $("log"), list = S.msgs[S.room] || [];
    const near = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
    const before = log.scrollHeight;
    const names = !inStranger();            // in a private chat the header already says who it is
    let prev = null;
    $("messages").replaceChildren(...list.map((m) => {
      const li = el("li");
      if (m.sys) { li.className = "sys"; li.textContent = m.text; prev = null; return li; }
      const first = prev !== m.user;
      prev = m.user;
      const mine = m.user === S.name;
      li.className = "msg" + (mine ? " mine" : "") + (first ? " first" : "");
      if (first) {
        const meta = el("div", "msg-meta");
        if (names && !mine) meta.append(el("span", "msg-name", m.user));
        const t = el("time", "msg-time", clock(m.time));
        t.dateTime = m.time;
        meta.append(t);
        li.append(meta);
      }
      li.append(el("div", "bubble", m.text));
      return li;
    }));
    $("load-older").hidden = !S.hasMore[S.room] || inStranger();
    $("empty").hidden = inStranger() || !(S.loaded[S.room] && !list.length);
    if (keepScroll) log.scrollTop += log.scrollHeight - before;
    else if (near) log.scrollTop = log.scrollHeight;
  }

  document.querySelectorAll(".theme-btn").forEach((b) => b.addEventListener("click", () => window.lanternTheme.toggle()));

  // ---------- start ----------
  if (S.token) {
    show("connecting");
    open(authHello);
  } else {
    showRegister();
  }
})();
