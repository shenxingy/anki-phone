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
let view = "";      // login, home or review
let info = null;    // the last batch: decks, today's numbers, when it was fetched
let link = "loading";  // loading, ok or offline
let queue = [];     // cards not shown yet
let waiting = [];   // {card, dueAt}: learning cards that come back today
let rest = {};      // cards of each kind that did not fit in the batch
let current = null;
let side = "q";
let shownAt = 0;
let taps = [];       // {uid, card, at, answer}: what a batch already on its way cannot know yet
let lastMove = null; // what undo puts back
let flushing = null;
let found = null;
let loads = 0;
let loadTimer = 0;
let moreNote = "";

// ── server ──────────────────────────────────────────────────────────────────

async function api(path, body) {
  const init = body === undefined ? {} : {
    method: "POST", body: JSON.stringify(body), headers: { "content-type": "application/json", "x-app": "1" },
  };
  const res = await fetch("/api/" + path, { ...init, signal: AbortSignal.timeout(PATIENCE_MS) });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) { show("login"); throw new Error("login"); }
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
  if (!ops.length) return false;
  flushing = (async () => {
    const { results } = await api("ops", { ops });
    const sent = new Set(results.map((r) => r.uid));
    outbox = outbox.filter((o) => !sent.has(o.uid));
    store.set("outbox", outbox);
    if (lastMove && sent.has(lastMove.uid)) setUndo(null);
    for (const r of results) {
      if (!r.buttons) continue;
      const card = current?.id === r.card ? current : waiting.find((w) => w.card.id === r.card)?.card;
      if (card?.lastUid !== r.uid) continue;  // answered again since; these buttons describe an older step
      card.buttons = r.buttons;
      if (card === current) label();
    }
  })();
  try { await flushing; } finally { flushing = null; }
  return true;
}

const flushQuietly = () => flush().then((sent) => {
  if (sent && link === "offline" && info) link = "ok";
  render();
}, () => { link = "offline"; render(); });

// Fetches cards and numbers. Reviewing can go on meanwhile: whatever was tapped after the request
// left, or has not been handed in, stays as it is on the phone. A quiet load leaves undo alone.
async function load({ deck = store.get("deck", ""), quiet = false } = {}) {
  const turn = ++loads;
  clearTimeout(loadTimer);
  if (!quiet) { link = "loading"; render(); }
  try {
    await flush(!quiet);
    const asked = Date.now();
    const pending = new Set(outbox.map((o) => o.uid));
    const app = document.documentElement.dataset.version;
    const batch = await api(`batch?deck=${encodeURIComponent(deck)}&app=${app}`);
    if (turn !== loads) return;
    await (await caches.open("data")).put(BATCH_KEY, new Response(JSON.stringify(batch)));
    if (turn !== loads) return;
    taps = taps.filter((t) => t.at >= asked || pending.has(t.uid));
    const mine = new Set(taps.map((t) => t.card));
    store.set("seen", Object.fromEntries(Object.entries(store.get("seen", {})).filter(([id]) => mine.has(id))));
    store.set("extra", taps.filter((t) => t.answer).length);
    take(batch, mine);
    link = "ok";
    saveAudio(batch.cards);
  } catch (err) {
    if (err.message === "login" || turn !== loads) return;
    link = "offline";
    if (!info) await restore();
  }
  if (view === "review" && !current) queue.length || waiting.length ? next() : show("home");
  render();
  if (view === "home" && link === "ok") renew(info.version);
}

// The batch saved on the phone, minus what was answered since.
async function restore() {
  const saved = await caches.open("data").then((c) => c.match(BATCH_KEY));
  const batch = saved && await saved.json();
  if (!batch?.week || info) return;  // nothing there, or written by an older version
  const seen = store.get("seen", {});  // card id -> 0 (finished) or the time it comes back
  take(batch, new Set(Object.keys(seen)));
  for (const c of batch.cards) if (seen[c.id]) waiting.push({ card: c, dueAt: seen[c.id] });
}

function take(batch, mine) {
  for (const c of batch.cards) {
    c.css ??= batch.styles[c.style];
    if (c.kind === "new") c.first = c.buttons;
  }
  const open = current?.id;
  const fresh = batch.cards.filter((c) => !mine.has(c.id) && c.id !== open);
  waiting = waiting.filter((w) => mine.has(w.card.id));
  waiting.push(...fresh.filter((c) => c.due_at).map((c) => ({ card: c, dueAt: c.due_at })));
  queue = fresh.filter((c) => !c.due_at);
  const deck = batch.decks.find((d) => d.id === batch.deck);
  rest = {};
  for (const kind of ["new", "learn", "review"]) {
    rest[kind] = Math.max(0, (deck?.[kind] || 0) - batch.cards.filter((c) => c.kind === kind).length);
  }
  info = batch;
  store.set("deck", batch.deck);
}

// A phone keeps an app open for days, so a new version has to bring itself in.
// Once per version: with a bad connection the old page may come back, and that must not loop.
async function renew(version) {
  if (version === document.documentElement.dataset.version || sessionStorage.getItem("renewed") === version) return;
  try {
    const page = await fetch("/", { cache: "reload", signal: AbortSignal.timeout(PATIENCE_MS) });
    const shell = (await caches.keys()).find((k) => k.startsWith("shell-"));
    if (!page.ok) return;
    if (shell) await (await caches.open(shell)).put("/", page);
  } catch { return; }
  if (view !== "home" || $("#add").open) return;  // busy; the next load tries again
  sessionStorage.setItem("renewed", version);
  location.reload();
}

// ── home ────────────────────────────────────────────────────────────────────

const clock = (ms, seconds) => new Date(ms).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", ...(seconds && { second: "2-digit" }) });
const when = (ms) => (new Date(ms).toDateString() === new Date().toDateString() ? "" : new Date(ms).toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" }) + " ") + clock(ms, true);
const make = (tag, props = {}, ...children) => {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...children);
  return el;
};

function left() {
  const all = [...queue, ...(current ? [current] : [])];
  const n = (kind) => all.filter((c) => c.kind === kind).length + (rest[kind] || 0);
  const count = { new: n("new"), learn: n("learn") + waiting.length, review: n("review") };
  return { ...count, total: count.new + count.learn + count.review };
}

function statusText() {
  const unsent = outbox.length ? `${outbox.length} 条记录先存在手机里，连上后自动补交` : "";
  if (link === "loading") return "正在更新…";
  if (link === "offline") return ["没连上服务器", info && `用的是 ${when(info.fetched_at)} 存下的卡片`, unsent].filter(Boolean).join("，");
  if (info.sync === "waiting_for_desktop") return "还没有卡片：先在电脑版 Anki 里点一次「同步」，选上传";
  if (info.sync === "error") return `${when(info.fetched_at)} 更新。和电脑版的同步暂时没成功，复习照常记录`;
  return `${when(info.fetched_at)} 更新，复习记录${outbox.length ? "正在上传" : "都已上传"}`;
}

function render() {
  const n = left();
  const cell = (cls, value) => make("span", { className: cls, textContent: value });
  $("#counts").replaceChildren(cell("new", n.new), cell("learn", n.learn), cell("review", n.review));
  $("#notice").hidden = link !== "offline";
  if (link === "offline") $("#notice").textContent = statusText();
  if (view !== "home") return;

  $("#status").textContent = statusText();
  $("#refresh").disabled = link === "loading";
  $("#version").textContent = "版本 " + document.documentElement.dataset.version.slice(0, 7);
  $("#headline").textContent = n.total ? `今天还有 ${n.total} 张`
    : link === "loading" ? "正在取今天的卡片…"
      : !info ? "还没取到卡片" : link === "offline" ? "手机里存的都背完了" : info.decks.some((d) => d.id !== info.deck && d.new + d.learn + d.review) ? "这个牌组今天背完了" : "今天的背完了";
  $("#start").disabled = !n.total;
  $("#more").hidden = !info?.new_left;
  const deck = info?.decks.find((d) => d.id === info.deck);
  $("#more-note").textContent = moreNote || `加到「${deck?.name}」，只管今天，明天恢复原来的数量`;
  $("#deck-section").hidden = !info?.decks.length;
  if (!info) { $("#start").replaceChildren("开始背"); return; }

  const today = Date.now() < info.day_ends;
  const extra = store.get("extra", 0);
  const done = (today ? info.done_today : 0) + extra;
  $("#start").replaceChildren(done ? "继续背" : "开始背", ...(n.total ? [make("small", { textContent: n.total + " 张" })] : []));
  $("#s-done").textContent = done + " 次";
  $("#s-new").textContent = (today ? info.new_today : 0) + " 个";
  $("#s-streak").textContent = (today && !info.done_today && extra ? info.streak + 1 : info.streak) + " 天";
  $("#later").hidden = !info.later?.count;
  if (info.later?.count) $("#later").textContent = `还有 ${info.later.count} 个正在学的词，${clock(info.later.at)} 起再出现`;

  const week = [...info.week.slice(0, 6), info.week[6] + (today ? extra : 0)];
  const most = Math.max(...week, 1);
  $("#week").replaceChildren(...week.map((count, i) => {
    const day = new Date(info.day_ends - (6.5 - i) * 86400000).toLocaleDateString("zh-CN", { weekday: "narrow" });
    const bar = make("i");
    bar.style.height = Math.round(48 * count / most) + "px";
    return make("li", { className: i === 6 ? "today" : "" }, count || "", bar, i === 6 ? "今天" : day);
  }));

  $("#decks").replaceChildren(...info.decks.map((d) => {
    const c = d.id === info.deck ? n : { ...d, total: d.new + d.learn + d.review };
    const parts = [["new", "新词"], ["learn", "学习中"], ["review", "复习"]].filter(([k]) => c[k]).map(([k, text]) => `${text} ${c[k]}`);
    const row = make("button", { onclick: () => pick(d.id) }, make("b", { textContent: d.name }), make("small", { textContent: parts.join(" · ") || "今天的背完了" }));
    row.setAttribute("role", "radio");
    row.setAttribute("aria-checked", d.id === info.deck);
    return row;
  }));
}

function pick(deck) {
  if (deck === info.deck || link === "loading") return;
  moreNote = "";
  queue = [];
  waiting = [];
  rest = {};
  info.deck = deck;
  info.cards = [];
  load({ deck }).then(() => { if (link === "offline") { info = null; return restore().then(render); } });
}

async function more(count) {
  const op = push({ type: "more", deck: info.deck, count });
  moreNote = "正在加…";
  $("#more").querySelectorAll("button").forEach((b) => { b.disabled = true; });
  await load();
  $("#more").querySelectorAll("button").forEach((b) => { b.disabled = false; });
  moreNote = outbox.some((o) => o.uid === op.uid) ? `没连上服务器，连上后自动加 ${count} 个`
    : `加好了，今天还有 ${left().new} 个新词`;
  render();
}

function goHome() {
  if (current) queue.unshift(current);
  current = null;
  playing++;
  player.pause();
  moreNote = "";
  show("home");
  load();
}

function startReview() {
  show("review");
  next();
}

// ── reviewing ───────────────────────────────────────────────────────────────

function next() {
  waiting.sort((a, b) => a.dueAt - b.dueAt);
  if (waiting.length && (waiting[0].dueAt <= Date.now() || !queue.length)) current = waiting.shift().card;
  else current = queue.shift() || null;
  render();
  $("#done").hidden = !!current;
  $("#card").hidden = $("#controls").hidden = !current;
  if (!current) {  // ask for more, once the last tap can no longer be undone
    loadTimer = setTimeout(load, lastMove ? UNDO_MS : 0);
    return;
  }
  side = "q";
  shownAt = Date.now();
  $("#known").textContent = current.kind === "new" ? "早就会，换一个新词" : "早就会，别再出现";
  draw();
  play(current.q_audio);
}

function draw() {
  $("#card").srcdoc = page(current, side);
  $("#show").hidden = side === "a";
  $("#ratings").hidden = side === "q";
  $("#play").hidden = !audioOf(current).length;
  label();
}

function label() {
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
  const op = push({ type: "answer", card: card.id, kind: card.kind, rating, took: Date.now() - shownAt, hold: Date.now() + UNDO_MS });
  const { secs } = card.buttons[rating];
  const before = { buttons: card.buttons, lastUid: card.lastUid, kind: card.kind };
  card.lastUid = op.uid;
  if (secs != null) {
    card.buttons = guess(card, rating);
    card.kind = "learn";
    waiting.push({ card, dueAt: Date.now() + secs * 1000 });
  }
  leave(card, op, secs == null ? 0 : Date.now() + secs * 1000, before);
}

// Only used until the server answers with the real buttons, or all along when offline.
function guess(card, rating) {
  if (rating === 0) return card.first || card.buttons;  // back to the first step
  if (rating === 2) return card.buttons.map((b, i) => (i < 2 ? b : { label: "", secs: null }));
  return card.buttons;
}

function known() {
  if (!current) return;
  const op = push({ type: "suspend", card: current.id, hold: Date.now() + UNDO_MS });
  const isNew = current.kind === "new";
  leave(current, op, 0, { buttons: current.buttons, lastUid: current.lastUid, kind: current.kind });
  // Anki fills the day's new cards up again. Fetch the replacement now, not as a surprise at the end.
  if (!isNew || !current) return;
  clearTimeout(loadTimer);
  loadTimer = setTimeout(() => load({ quiet: true }), UNDO_MS + 300);
}

function leave(card, op, backAt, before) {
  const seen = store.get("seen", {});
  setUndo({ uid: op.uid, answer: op.type === "answer", card, before, seenBefore: seen[card.id] });
  seen[card.id] = backAt;
  store.set("seen", seen);
  const answer = op.type === "answer";
  taps.push({ uid: op.uid, card: card.id, at: op.at, answer });
  if (answer) store.set("extra", store.get("extra", 0) + 1);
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
  clearTimeout(loadTimer);
  taps = taps.filter((t) => t.uid !== move.uid);
  if (move.answer) store.set("extra", Math.max(0, store.get("extra", 0) - 1));
  waiting = waiting.filter((w) => w.card.id !== move.card.id);
  if (current && current.id !== move.card.id) queue.unshift(current);
  Object.assign(move.card, move.before);
  queue.unshift(move.card);
  setUndo(null);
  const later = waiting;  // show the undone card first, whatever else is due
  waiting = [];
  next();
  waiting = later;
  render();
}

function setUndo(move) {
  lastMove = move;
  $("#undo").disabled = !move;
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

function show(name) {
  view = name;
  $("#login").hidden = name !== "login";
  $("#home").hidden = name !== "home";
  $("#app").hidden = name !== "review";
  if (name !== "login") render();
}

async function pair(code) {
  $("#login-error").textContent = "";
  try {
    await api("login", { code });
    $("#code").value = "";
    show("home");
  } catch (err) {
    show("login");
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
$("#refresh").addEventListener("click", () => load());
$("#start").addEventListener("click", startReview);
$("#go-home").addEventListener("click", goHome);
$("#more").addEventListener("click", (e) => { if (e.target.dataset.count) more(Number(e.target.dataset.count)); });
for (const id of ["#open-add", "#home-add"]) {
  $(id).addEventListener("click", () => { resetAdd(); $("#add").showModal(); $("#word").focus(); });
}
// A home screen app has no pull-to-refresh of its own.
let pullFrom = null;
$("#scroll").addEventListener("touchstart", (e) => { pullFrom = $("#scroll").scrollTop <= 0 ? e.touches[0].clientY : null; }, { passive: true });
$("#scroll").addEventListener("touchmove", (e) => {
  if (pullFrom !== null && link !== "loading") $("#status").textContent = e.touches[0].clientY - pullFrom > 80 ? "松开就刷新" : statusText();
}, { passive: true });
$("#scroll").addEventListener("touchend", (e) => {
  if (pullFrom !== null && link !== "loading" && e.changedTouches[0].clientY - pullFrom > 80) load();
}, { passive: true });
$("#close-add").addEventListener("click", () => $("#add").close());
$("#lookup").addEventListener("submit", lookup);
$("#promote").addEventListener("click", promote);
$("#new-card").addEventListener("submit", addCard);
document.addEventListener("keydown", (e) => {
  if ($("#add").open || view !== "review" || e.target.matches("input, textarea, select")) return;
  if (e.key === " ") { e.preventDefault(); side === "q" ? reveal() : rate(2); }
  else if (side === "a" && "1234".includes(e.key)) rate(Number(e.key) - 1);
});
window.addEventListener("online", flushQuietly);
let hiddenAt = 0;
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { hiddenAt = Date.now(); flush(true).catch(() => {}); }
  else if (view === "home" || (view === "review" && (!current || Date.now() - hiddenAt > 10 * 60_000))) load();
});

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
const invite = location.hash.match(/^#pair=(.+)$/);
if (invite) {
  history.replaceState(null, "", "/");
  pair(invite[1]);
} else {
  restore().catch(() => {}).then(() => { show("home"); return load(); });
}
