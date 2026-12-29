"use strict";
// The phone never schedules anything itself. It shows cards, records what was tapped and when,
// and keeps those records in an outbox until the server has them.

const $ = (s) => document.querySelector(s);
const store = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(key, JSON.stringify(value)); },
};
const UNDO_MS = 5000;
const PATIENCE_MS = 20_000;  // a phone coming back from sleep can hold a dead connection for minutes
const BATCH_KEY = "/_batch";

let outbox = store.get("outbox", []);
let queue = [];     // cards not shown yet
let waiting = [];   // {card, dueAt}: learning cards that come back today
let current = null;
let side = "q";
let shownAt = 0;
let lastMove = null; // what undo puts back
let doneToday = 0;
let flushing = null;
let found = null;
let loads = 0;
let endTimer = 0;

// ── server ──────────────────────────────────────────────────────────────────

async function api(path, body) {
  const init = body === undefined ? {} : {
    method: "POST", body: JSON.stringify(body), headers: { "content-type": "application/json", "x-app": "1" },
  };
  const res = await fetch("/api/" + path, { ...init, signal: AbortSignal.timeout(PATIENCE_MS) });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) { screen("login"); throw new Error("login"); }
  if (!res.ok) throw new Error(data.error || "HTTP " + res.status);
  return data;
}

function push(op) {
  const full = { uid: crypto.randomUUID(), at: Date.now(), hold: 0, ...op };
  outbox.push(full);
  store.set("outbox", outbox);
  return full;
}

async function flush(force = false) {
  while (flushing) await flushing.catch(() => {});
  const ops = outbox.filter((o) => force || o.hold <= Date.now());
  if (!ops.length) return;
  flushing = (async () => {
    const { results } = await api("ops", { ops });
    const sent = new Set(results.map((r) => r.uid));
    outbox = outbox.filter((o) => !sent.has(o.uid));
    store.set("outbox", outbox);
    if (lastMove && sent.has(lastMove.uid)) setUndo(null);
    for (const r of results) {
      const again = r.buttons && waiting.find((w) => w.card.id === r.card);
      if (again) again.card.buttons = r.buttons;
    }
  })();
  try { await flushing; } finally { flushing = null; }
}

const flushQuietly = () => flush().then(() => notice(), offlineNotice);

function offlineNotice() {
  notice(outbox.length ? `没连上服务器，${outbox.length} 条记录先存在手机里，连上后自动补交` : "没连上服务器，用的是上次存下的卡片");
}

async function load(deck = store.get("deck", "")) {
  const turn = ++loads;  // a newer load (another deck, say) wins
  clearTimeout(endTimer);
  let batch;
  let offline = false;
  try {
    await flush(true);
    batch = await api(`batch?deck=${encodeURIComponent(deck)}`);
    if (turn !== loads || renew(batch.version)) return;
    const cache = await caches.open("data");
    await cache.put(BATCH_KEY, new Response(JSON.stringify(batch)));
    store.set("seen", {});
    waiting = batch.cards.filter((c) => c.due_at).map((c) => ({ card: c, dueAt: c.due_at }));
    queue = batch.cards.filter((c) => !c.due_at);
    notice(batch.sync === "waiting_for_desktop" ? "还没有卡片：先在电脑版 Anki 里点一次「同步」，选上传"
      : batch.sync === "error" ? "和电脑版的同步暂时没成功，复习照常记录" : "");
    saveAudio(batch.cards);
  } catch (err) {
    if (err.message === "login" || turn !== loads) return;
    offline = true;
    const saved = await caches.open("data").then((c) => c.match(BATCH_KEY));
    if (!saved) { screen("app"); offlineNotice(); finish("offline"); return; }
    batch = await saved.json();
    const seen = store.get("seen", {});  // card id -> 0 (finished) or the time it comes back
    queue = batch.cards.filter((c) => !(c.id in seen) && !c.due_at);
    waiting = batch.cards.filter((c) => (c.id in seen ? seen[c.id] : c.due_at))
      .map((c) => ({ card: c, dueAt: seen[c.id] || c.due_at }));
    offlineNotice();
  }
  for (const c of batch.cards) c.css ??= batch.styles[c.style];
  doneToday = batch.done_today;
  store.set("deck", batch.deck);
  $("#deck").replaceChildren(...batch.decks.map((d) => new Option(d.name, d.id, false, d.id === batch.deck)));
  setUndo(null);
  screen("app");
  if (queue.length || waiting.length) next();
  else finish(offline ? "offline" : batch.sync === "waiting_for_desktop" ? "empty" : "done", batch.new_left);
}

// A phone keeps an app open for days, so a new version has to bring itself in.
// Once per version: with a bad connection the old page may come back, and that must not loop.
function renew(version) {
  if (version === document.documentElement.dataset.version || sessionStorage.getItem("renewed") === version) return false;
  sessionStorage.setItem("renewed", version);
  location.reload();
  return true;
}

// ── reviewing ───────────────────────────────────────────────────────────────

function next() {
  waiting.sort((a, b) => a.dueAt - b.dueAt);
  if (waiting.length && (waiting[0].dueAt <= Date.now() || !queue.length)) current = waiting.shift().card;
  else current = queue.shift() || null;
  counts();
  if (!current) return endOfSet();
  side = "q";
  shownAt = Date.now();
  $("#done").hidden = true;
  $("#card").hidden = $("#controls").hidden = false;
  draw();
  play(current.q_audio);
}

function draw() {
  $("#card").srcdoc = page(current, side);
  $("#show").hidden = side === "a";
  $("#ratings").hidden = side === "q";
  $("#play").hidden = !audioOf(current).length;
  document.querySelectorAll("#ratings button").forEach((b, i) => {
    b.querySelector("small").textContent = current.buttons[i].label;
  });
}

function page(card, which) {
  return `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>html{-webkit-text-size-adjust:100%}body{margin:0;padding:16px;overflow-wrap:anywhere}img{max-width:100%;height:auto}</style>
<style>${card.css}</style><body class="card card${card.ord}"><div id="qa">${which === "q" ? card.q : card.a}</div>`;
}

function reveal() {
  if (!current || side === "a") return;
  side = "a";
  draw();
  play(current.a_audio);
}

function rate(rating) {
  if (!current || side !== "a") return;
  const card = current;
  const op = push({ type: "answer", card: card.id, rating, took: Date.now() - shownAt, hold: Date.now() + UNDO_MS });
  const { secs } = card.buttons[rating];
  const before = card.buttons;
  if (secs != null) {
    card.buttons = guess(before, rating);
    waiting.push({ card, dueAt: Date.now() + secs * 1000 });
  }
  leave(card, op.uid, secs == null ? 0 : Date.now() + secs * 1000, before);
}

// Only used until the server answers with the real buttons, or all along when offline.
function guess(before, rating) {
  if (rating === 2) return before.map((b, i) => (i < 2 ? b : { label: "", secs: null }));
  return before;
}

function known() {
  if (!current) return;
  const op = push({ type: "suspend", card: current.id, hold: Date.now() + UNDO_MS });
  leave(current, op.uid, 0, current.buttons);
}

function leave(card, uid, backAt, buttons) {
  const seen = store.get("seen", {});
  setUndo({ uid, card, buttons, seenBefore: seen[card.id] });
  seen[card.id] = backAt;
  store.set("seen", seen);
  doneToday++;
  setTimeout(flushQuietly, UNDO_MS + 200);
  flushQuietly();
  next();
}

function undo() {
  const move = lastMove;
  if (!move || !outbox.some((o) => o.uid === move.uid)) return setUndo(null);
  outbox = outbox.filter((o) => o.uid !== move.uid);
  store.set("outbox", outbox);
  const seen = store.get("seen", {});
  if (move.seenBefore === undefined) delete seen[move.card.id]; else seen[move.card.id] = move.seenBefore;
  store.set("seen", seen);
  clearTimeout(endTimer);
  waiting = waiting.filter((w) => w.card.id !== move.card.id);
  if (current && current.id !== move.card.id) queue.unshift(current);
  move.card.buttons = move.buttons;
  queue.unshift(move.card);
  doneToday--;
  setUndo(null);
  const later = waiting;  // show the undone card first, whatever else is due
  waiting = [];
  next();
  waiting = later;
  counts();
}

function setUndo(move) {
  lastMove = move;
  $("#undo").disabled = !move;
}

// The cards on the phone are used up. Ask the server for more, once the last tap can no longer be undone.
function endOfSet() {
  finish("checking");
  endTimer = setTimeout(load, lastMove ? UNDO_MS : 0);
}

function finish(state, newLeft = 0) {
  current = null;
  const time = new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const [title, text] = {
    loading: ["正在取今天的卡片…", ""],
    checking: ["这一组背完了", "正在看还有没有下一组…"],
    done: ["今天的背完了", `今天复习了 ${doneToday} 次。${time} 看过，没有要复习的了`],
    offline: ["手机里存的都背完了", "连上网以后再看有没有新的"],
    empty: ["还没有卡片", "电脑版 Anki 上传以后再来看"],
  }[state];
  $("#card").hidden = $("#controls").hidden = true;
  $("#done").hidden = false;
  $("#done-title").textContent = title;
  $("#done-text").textContent = text;
  $("#more").hidden = state !== "done" || !newLeft;
  $("#reload").hidden = state === "checking" || state === "loading";
}

function more() {
  push({ type: "more", deck: store.get("deck", ""), count: 10 });
  finish("loading");
  load();
}

function counts() {
  const all = [...queue, ...(current ? [current] : [])];
  const n = (kind) => all.filter((c) => c.kind === kind).length;
  const cell = (cls, value) => Object.assign(document.createElement("span"), { className: cls, textContent: value });
  $("#counts").replaceChildren(cell("new", n("new")), cell("learn", n("learn") + waiting.length), cell("review", n("review")));
}

// ── sound ───────────────────────────────────────────────────────────────────

const player = new Audio();
let playing = 0;
const audioOf = (card) => (side === "a" && card.a_audio.length ? card.a_audio : card.q_audio);
const mediaUrl = (name) => "/media/" + encodeURIComponent(name);

async function play(names) {
  const turn = ++playing;
  player.pause();
  for (const name of names) {
    try {
      const url = mediaUrl(name);
      const res = (await caches.match(url)) || (await fetch(url));
      if (!res.ok || turn !== playing) return;
      const src = URL.createObjectURL(await res.blob());
      if (turn !== playing) return URL.revokeObjectURL(src);
      player.src = src;
      await player.play();
      await new Promise((done) => { player.onended = player.onpause = player.onerror = done; });
      URL.revokeObjectURL(src);
    } catch { return; }  // no sound yet, or the browser wants a tap first
  }
}

async function saveAudio(cards) {
  const cache = await caches.open("media");
  const wanted = new Set(cards.flatMap((c) => [...c.q_audio, ...c.a_audio]).map(mediaUrl));
  for (const req of await cache.keys()) if (!wanted.has(new URL(req.url).pathname)) await cache.delete(req);
  for (const url of wanted) {
    if (await cache.match(url)) continue;
    try { const res = await fetch(url); if (res.ok) await cache.put(url, res); } catch { return; }
  }
}

// ── looking up and adding ───────────────────────────────────────────────────

function resetAdd(status = "") {
  found = null;
  $("#preview").hidden = $("#promote").hidden = $("#new-card").hidden = true;
  $("#add-status").textContent = status;
}

async function lookup(event) {
  event.preventDefault();
  resetAdd("在查…");
  try {
    const hit = await api("lookup?w=" + encodeURIComponent($("#word").value.trim()));
    resetAdd();
    if (!hit.found) { $("#new-card").hidden = false; return; }
    found = hit.card;
    $("#preview").hidden = false;
    $("#preview").srcdoc = page(hit.card, "a");
    $("#promote").hidden = !(hit.is_new || hit.suspended);
    if (!hit.is_new && !hit.suspended) $("#add-status").textContent = "这个词已经在学了";
  } catch (err) {
    if (err.message === "login") return $("#add").close();
    resetAdd("现在连不上，查不了词表；可以先写下来");
    $("#new-card").hidden = false;
  }
}

function promote() {
  push({ type: "promote", card: found.id });
  flushQuietly();
  $("#word").value = "";
  resetAdd("排好了，下一批新词里就有它");
}

function addCard(event) {
  event.preventDefault();
  push({ type: "add", front: $("#word").value.trim(), back: $("#back").value.trim() });
  flushQuietly();
  $("#word").value = $("#back").value = "";
  resetAdd("加好了，在「我的生词」里");
}

// ── wiring ──────────────────────────────────────────────────────────────────

function screen(name) {
  $("#login").hidden = name !== "login";
  $("#app").hidden = name !== "app";
}

function notice(text = "") {
  $("#notice").textContent = text;
  $("#notice").hidden = !text;
}

async function pair(code) {
  $("#login-error").textContent = "";
  try {
    await api("login", { code });
    $("#code").value = "";
    screen("app");
    finish("loading");
  } catch (err) {
    screen("login");
    $("#login-error").textContent = err.message === "wrong code" ? "配对码不对，或者已经用过、过期了"
      : err.message.startsWith("too many") ? "试太多次了，等 10 分钟" : "连不上服务器";
    return;
  }
  await load();
}

$("#login").addEventListener("submit", (event) => { event.preventDefault(); pair($("#code").value); });
$("#show").addEventListener("click", reveal);
$("#ratings").addEventListener("click", (e) => {
  const button = e.target.closest("button");
  if (button) rate(Number(button.dataset.rating));
});
$("#known").addEventListener("click", known);
$("#play").addEventListener("click", () => play(audioOf(current)));
$("#undo").addEventListener("click", undo);
$("#reload").addEventListener("click", () => { finish("loading"); load(); });
$("#more").addEventListener("click", more);
$("#deck").addEventListener("change", (e) => load(e.target.value));
$("#open-add").addEventListener("click", () => { resetAdd(); $("#add").showModal(); $("#word").focus(); });
$("#close-add").addEventListener("click", () => $("#add").close());
$("#lookup").addEventListener("submit", lookup);
$("#promote").addEventListener("click", promote);
$("#new-card").addEventListener("submit", addCard);
document.addEventListener("keydown", (e) => {
  if ($("#add").open || $("#app").hidden || e.target.matches("input, textarea, select")) return;
  if (e.key === " ") { e.preventDefault(); side === "q" ? reveal() : rate(2); }
  else if (side === "a" && "1234".includes(e.key)) rate(Number(e.key) - 1);
});
window.addEventListener("online", flushQuietly);
let hiddenAt = 0;
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { hiddenAt = Date.now(); flush(true).catch(() => {}); }
  else if (!$("#app").hidden && !current) { finish("loading"); load(); }
  else if (!$("#app").hidden && Date.now() - hiddenAt > 10 * 60_000) load();
});

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
const invite = location.hash.match(/^#pair=(.+)$/);
if (invite) {
  history.replaceState(null, "", "/");
  pair(invite[1]);
} else {
  screen("app");
  finish("loading");
  load();
}
