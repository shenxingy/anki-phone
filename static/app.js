"use strict";
// The phone never schedules anything itself. It shows cards, records what was tapped and when,
// and keeps those records in an outbox until the server has them.

const $ = (s) => document.querySelector(s);
const T = TEXT[document.documentElement.dataset.lang] || TEXT[navigator.language.slice(0, 2)] || TEXT.en;
const store = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { localStorage.setItem(key, JSON.stringify(value)); },
};
const UNDO_MS = 60_000;      // or until the next answer, whichever comes first
const SETTLE_MS = 300;       // the second half of a double tap must not hit the button that just took its place
const BATCH_KEY = "/_batch";
const night = matchMedia("(prefers-color-scheme: dark)");
let setSize = 20;            // answers, about three minutes
let patienceMs = 20_000;     // a phone coming back from sleep can hold a dead connection for minutes

let outbox = store.get("outbox", []).map((o) => ({ ...o, hold: 0 }));  // no undo across a restart
let view = "";      // login, home or review
let info = null;    // the last batch: decks, today's numbers, when it was fetched
let link = "loading";  // loading, ok or offline
let queue = [];     // cards not shown yet
let waiting = [];   // {card, dueAt}: learning cards that come back today
let rest = {};      // cards of each kind that did not fit in the batch
let current = null;
let side = "q";
let shownAt = 0;
let round = null;   // the set being worked through: {size, done, forgot, ms, missed, at, over}; size 0 runs to the end of the day
let taps = [];      // {uid, card, at, words, fresh, ms}: what a batch already on its way cannot know yet
let lastMove = null;  // what undo puts back
let plan = 0;       // new words added to today or taken off it, not handed in yet
let extras = outbox.filter((o) => o.type === "more");  // the same, but handed in, and not in the last batch
let flushing = null;
let found = null;
let loads = 0;
let news = "";      // what the refresh button says for a moment after it did something
let planTimer = 0;
let newsTimer = 0;
let settleTimer = 0;

// ── server ──────────────────────────────────────────────────────────────────

async function api(path, body) {
  const init = body === undefined ? {} : {
    method: "POST", body: JSON.stringify(body), headers: { "content-type": "application/json", "x-app": "1" },
  };
  const res = await fetch("/api/" + path, { ...init, signal: AbortSignal.timeout(patienceMs) });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) { show("login"); throw new Error("login"); }
  if (!res.ok) throw new Error(data.error || "HTTP " + res.status);
  return data;
}

function push(op) {
  for (const o of outbox) o.hold = 0;  // only the last tap can still be undone
  const full = { uid: crypto.randomUUID(), at: Date.now(), hold: 0, ...op };
  outbox.push(full);
  store.set("outbox", outbox);
  return full;
}

async function flush(force = false) {
  while (flushing) await flushing.catch(() => {});
  const ops = outbox.filter((o) => force || o.hold <= Date.now());
  if (!ops.length) return ops;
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
  return ops;
}

const flushQuietly = () => flush().then((sent) => {
  if (sent.length && link === "offline" && info) link = "ok";
  render();
  // Anki fills the day's new words up again. Fetch the replacement now, not as a surprise at the end.
  if (sent.some((o) => o.refill)) load({ quiet: true });
}, () => { link = "offline"; render(); });

// Fetches cards and numbers. Reviewing can go on meanwhile: whatever was tapped after the request
// left, or has not been handed in, stays as it is on the phone. A quiet load leaves undo alone.
async function load({ deck = store.get("deck", ""), quiet = false } = {}) {
  const turn = ++loads;
  handInPlan();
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
    const unknown = (x) => x.at >= asked || pending.has(x.uid);
    taps = taps.filter(unknown);
    extras = extras.filter(unknown);
    const mine = new Set(taps.map((t) => t.card));
    store.set("seen", Object.fromEntries(Object.entries(store.get("seen", {})).filter(([id]) => mine.has(id))));
    store.set("tally", NOTHING);
    for (const t of taps) count(t);
    take(batch, mine);
    link = "ok";
    saveAudio(batch.cards);
  } catch (err) {
    if (err.message === "login" || turn !== loads) return;
    link = "offline";
    if (!info) await restore();
  }
  if (view === "review" && !current && !round.over) next(true);
  render();
  if (view === "home" && link === "ok") renew(info.version);
}

// The batch saved on the phone, minus what was answered since.
async function restore() {
  const saved = await caches.open("data").then((c) => c.match(BATCH_KEY));
  const batch = saved && await saved.json();
  if (!batch?.pace || info) return;  // nothing there, or written by an older version
  const seen = store.get("seen", {});  // card id -> 0 (finished) or the time it comes back
  take(batch, new Set(Object.keys(seen)));
  for (const c of batch.cards) {
    if (c.id in seen) c.today = true;
    if (seen[c.id]) waiting.push({ card: c, dueAt: seen[c.id] });
  }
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

// What was done on this phone since the last batch.
const NOTHING = { words: 0, fresh: 0, ms: 0 };
function count(tap, sign = 1) {
  const sum = store.get("tally", NOTHING);
  store.set("tally", Object.fromEntries(Object.keys(NOTHING).map((k) => [k, sum[k] + sign * tap[k]])));
}

// A phone keeps an app open for days, so a new version has to bring itself in.
// Once per version: with a bad connection the old page may come back, and that must not loop.
async function renew(version) {
  if (version === document.documentElement.dataset.version || sessionStorage.getItem("renewed") === version) return;
  try {
    const page = await fetch("/", { cache: "reload", signal: AbortSignal.timeout(patienceMs) });
    const shell = (await caches.keys()).find((k) => k.startsWith("shell-"));
    if (!page.ok) return;
    if (shell) await (await caches.open(shell)).put("/", page);
  } catch { return; }
  if (view !== "home" || $("#add").open) return;  // busy; the next load tries again
  sessionStorage.setItem("renewed", version);
  location.reload();
}

// ── numbers ─────────────────────────────────────────────────────────────────

const locale = navigator.language.startsWith(T.locale.slice(0, 2)) ? navigator.language : T.locale;
const clock = (ms, timeStyle = "short") => new Date(ms).toLocaleTimeString(locale, { timeStyle });
const when = (ms) => (new Date(ms).toDateString() === new Date().toDateString() ? "" : new Date(ms).toLocaleDateString(locale, { month: "numeric", day: "numeric" }) + " ") + clock(ms, "medium");
const make = (tag, props = {}, ...children) => {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...children);
  return el;
};
const parts = (n) => Object.keys(T.count).filter((k) => n[k]).map((k) => T.count[k](n[k]));

function left() {
  const all = [...queue, ...(current ? [current] : [])];
  const n = (kind) => all.filter((c) => c.kind === kind).length + (rest[kind] || 0);
  const added = extras.reduce((sum, o) => sum + (o.deck === info?.deck ? o.count : 0), plan);
  const sum = { new: Math.max(0, n("new") + added), learn: n("learn") + waiting.length, review: n("review") };
  return { ...sum, total: sum.new + sum.learn + sum.review };
}

// In minutes, from this person's own pace: "91 cards" alone does not say whether there is time for it.
const minutes = (n) => (n.new * info.pace.new + n.learn * 1.5 * info.pace.answer + n.review * info.pace.review) / 60;
// A new word comes round about three times on its first day, a known one mostly once.
const answers = (n) => n.new * 3 + n.learn * 1.5 + n.review * 1.2;
const sizeFor = (n) => (answers(n) > setSize * 1.25 ? setSize : 0);  // no tiny set left over at the end
const unseen = () => Math.max(0, (info?.new_left || 0) - store.get("tally", NOTHING).fresh);
const tenMore = () => Math.min(10, unseen());

// Within half an hour, a set that was left in the middle can be picked up again.
const unfinished = () => round && !round.over && round.done > 0 && Date.now() - round.at < 30 * 60_000;

// What the button that starts a set says.
function offer(n) {
  const text = (words, note) => [words, " ", make("small", { textContent: note })];
  if (!n.total) return text(T.learnMore(tenMore()), T.about(tenMore() * info.pace.new / 60));
  if (unfinished()) return text(T.resume, round.size ? T.toGo(round.size - round.done) : T.left(n.total));
  const size = sizeFor(n);
  return size ? text(round?.done ? T.another : T.start, `${T.cards(size)} · ${T.about(size * info.pace.answer / 60)}`)
    : text(T.finish, `${T.cards(n.total)} · ${T.about(minutes(n))}`);
}

const tomorrow = () => (info.tomorrow ? T.tomorrow(info.tomorrow) : "");
const later = () => (info.later?.count ? T.comingBack(info.later.count, clock(info.later.at)) : "");

function problem() {
  if (link === "offline") return [T.offline, info && T.saved(when(info.fetched_at)), outbox.length && T.unsent(outbox.length)].filter(Boolean).join(T.between);
  if (info?.sync === "waiting_for_desktop") return T.noCards;
  if (info?.sync === "error") return T.notSynced;
  return "";
}

// ── home ────────────────────────────────────────────────────────────────────

function render() {
  if (view === "review") return renderRound();
  if (view !== "home") return;
  const n = left();
  const busy = link === "loading";
  $("#refresh").disabled = busy;
  $("#refresh").textContent = busy ? T.refreshing : news || T.refresh;
  $("#problem").textContent = problem();
  $("#problem").hidden = busy || !problem();
  $("#status").textContent = info ? T.status(when(info.fetched_at), outbox.length) : "";
  $("#version").textContent = T.version + document.documentElement.dataset.version.slice(0, 7);

  $("#headline").replaceChildren(...(n.total ? T.leftToday(make("b", { textContent: n.total }), n.total)
    : [busy ? T.loading
      : !info ? T.nothingYet : link === "offline" ? T.savedDone
        : info.decks.some((d) => d.id !== info.deck && d.new + d.learn + d.review) ? T.deckDone : T.dayDone]));
  const ready = info && (n.total || (tenMore() && link === "ok"));
  $("#start").disabled = !ready;
  $("#start").replaceChildren(...(ready ? offer(n) : [T.start]));
  for (const id of ["#detail", "#days", "#more", "#deck-section"]) $(id).hidden = !info;
  if (!info) return;

  $("#detail").textContent = n.total ? [T.about(minutes(n)), ...parts(n)].join(" · ") : tomorrow();
  const today = Date.now() < info.day_ends;
  const tally = store.get("tally", NOTHING);
  const words = tally.words + (today ? info.words_today : 0);
  const fresh = tally.fresh + (today ? info.new_today : 0);
  const spent = Math.max(1, Math.round((tally.ms + (today ? info.ms_today : 0)) / 60_000));
  $("#today").hidden = !words;
  $("#today").textContent = T.doneToday(words, fresh, spent);
  $("#later").textContent = later();
  $("#later").hidden = !later();

  const week = [...info.week.slice(0, 6), info.week[6] + (today ? tally.words : 0)];
  const most = Math.max(...week, 1);
  $("#week").replaceChildren(...week.map((value, i) => {
    const day = new Date(info.day_ends - (6.5 - i) * 86400000).toLocaleDateString(locale, { weekday: "narrow" });
    const bar = make("i");
    bar.style.height = Math.round(48 * value / most) + "px";
    return make("li", { className: i === 6 ? "today" : "" }, value || "", bar, i === 6 ? T.today : day);
  }));
  $("#active").textContent = T.active(week.filter(Boolean).length);

  $("#more").hidden = !unseen();
  $("#planned").textContent = T.planned(n.new);
  $("#fewer").disabled = !n.new;
  $("#extra").disabled = n.new >= unseen();
  $("#cost").textContent = T.cost(Math.max(1, Math.round(info.pace.new / 6)));

  $("#deck-section").hidden = info.decks.length < 2;
  $("#deck").textContent = info.decks.find((d) => d.id === info.deck)?.name || "";
  $("#decks").replaceChildren(...info.decks.map((d) => {
    const row = make("button", { onclick: () => pick(d.id) }, make("b", { textContent: d.name }), make("small", { textContent: parts(d.id === info.deck ? n : d).join(" · ") || T.dayDone }));
    row.setAttribute("role", "radio");
    row.setAttribute("aria-checked", d.id === info.deck);
    return row;
  }));
}

async function refresh() {
  await load();
  if (link === "loading") return;  // a newer one is on its way
  news = link === "ok" ? T.refreshed : T.notRefreshed;
  render();
  clearTimeout(newsTimer);
  newsTimer = setTimeout(() => { news = ""; render(); }, 2000);
}

function pick(deck) {
  if (deck === info.deck || link === "loading") return;
  handInPlan();
  round = null;
  queue = [];
  waiting = [];
  rest = {};
  info.deck = deck;
  info.cards = [];
  $("#deck-section").open = false;
  load({ deck }).then(() => { if (link === "offline") { info = null; return restore().then(render); } });
}

// Today's new words, up or down. The screen follows at once, the server a moment after the last tap.
function adjust(step) {
  const now = left().new;
  plan += Math.max(0, Math.min(now + step, unseen())) - now;
  clearTimeout(planTimer);
  planTimer = setTimeout(refresh, 700);
  render();
}

function handInPlan() {
  clearTimeout(planTimer);
  if (plan) extras.push(push({ type: "more", deck: info.deck, count: plan }));
  plan = 0;
}

function goHome() {
  if (current) queue.unshift(current);
  current = null;
  hush();
  show("home");
  refresh();
}

function startReview() {
  if (!left().total) { plan = tenMore(); handInPlan(); }  // the day is done, and there is appetite for more
  if (!unfinished()) round = { size: sizeFor(left()), done: 0, forgot: 0, ms: 0, missed: {}, at: Date.now(), over: false };
  show("review");
  next();
}

// ── reviewing ───────────────────────────────────────────────────────────────

function next(loaded = false) {
  const full = round.size && round.done >= round.size;
  waiting.sort((a, b) => a.dueAt - b.dueAt);
  if (full) current = null;
  else if (waiting.length && (waiting[0].dueAt <= Date.now() || !queue.length)) current = waiting.shift().card;
  else current = queue.shift() || null;

  // More than fitted in the batch, or a new word in place of a known one?
  if (!current && !full && !loaded && (left().total || outbox.some((o) => o.refill))) {
    for (const o of outbox) if (o.refill) o.hold = 0;
    lay("wait");
    load({ quiet: true });
    return;
  }
  if (!current) return finish();
  // The same word straight away: hand in its last answer now, or its buttons stay guesses.
  const held = outbox.find((o) => o.uid === current.lastUid);
  if (held) { held.hold = 0; flushQuietly(); }
  side = "q";
  shownAt = Date.now();
  $("#known").textContent = current.kind === "new" ? T.knownNew : T.known;
  lay("card");
  draw();
  play(current.q_audio);
}

function finish() {
  round.over = true;
  lay("done");
  // Stock up for the next set, or learn what tomorrow holds. The last answer can still be undone.
  if (link !== "offline" && queue.length + waiting.length < setSize) load({ quiet: true });
}

// What fills the middle of the screen: the card, the end of a set, or a short wait.
function lay(what) {
  $("#stage").hidden = $("#controls").hidden = what !== "card";
  if (what !== "card") $("#stage").replaceChildren();
  $("#done").hidden = $("#after").hidden = what !== "done";
  $("#wait").hidden = what !== "wait";
  render();
}

function renderRound() {
  const n = left();
  const part = round.over ? 1 : round.size ? round.done / round.size : round.done / (round.done + answers(n) || 1);
  $("#bar i").style.transform = `scaleX(${part})`;
  $("#bar").setAttribute("aria-valuenow", Math.round(part * 100));
  $("#progress").replaceChildren(...(current ? [round.size ? `${round.done + 1} / ${round.size}` : T.left(n.total), " ", make("small", { textContent: T.kind[current.kind] })] : []));
  $("#notice").hidden = link !== "offline";
  $("#notice").textContent = problem();
  if (!round.over) return;

  const stored = queue.length + waiting.length;
  const cut = link === "offline" && !stored;
  $("#done-title").textContent = cut ? T.savedDone : n.total ? T.setDone : T.dayDone;
  const secs = Math.round(round.ms / 1000);
  $("#result").hidden = !round.done;
  $("#result").textContent = T.result(round.done, round.forgot, Math.floor(secs / 60), secs % 60);
  const missed = Object.values(round.missed);
  $("#missed").hidden = !missed.length;
  $("#missed").replaceChildren(T.missed, make("b", { textContent: missed.join(T.comma) }));
  $("#ahead").textContent = n.total ? T.ahead(n.total, T.about(minutes(n))) : [later(), tomorrow()].filter(Boolean).join(T.fullStop);
  // While there is something left, going on comes first. Once the day is done, stopping does.
  const more = !cut && (n.total || (tenMore() && link !== "offline"));
  $("#again").hidden = !more;
  if (more) $("#again").replaceChildren(...offer(n));
  $("#again").className = n.total ? "wide primary" : "wide secondary";
  $("#stop").textContent = n.total ? T.stopHere : T.goHome;
  $("#stop").className = more && n.total ? "wide secondary" : "wide primary";
}

// Always a new frame. Loading the next card into the same one would add a step to the browser's history,
// and going back would leaf through old cards instead of leading home.
function frame(id, card, which) {
  const el = make("iframe", { id, title: T.card, srcdoc: page(card, which) });
  el.setAttribute("sandbox", "allow-scripts");
  return el;
}

function draw() {
  const old = [...$("#stage").children];
  const card = frame("card", current, side);
  for (const el of old) el.removeAttribute("id");
  const uncover = () => { for (const el of old) el.remove(); };
  card.addEventListener("load", uncover);  // until then the old one covers it, but not for the sake of a slow picture
  setTimeout(uncover, SETTLE_MS);
  $("#stage").prepend(card);
  $("#show").hidden = side === "a";
  $("#ratings").hidden = side === "q";
  $("#play").hidden = !audioOf(current).length;
  $("#controls").inert = true;
  clearTimeout(settleTimer);
  settleTimer = setTimeout(() => { $("#controls").inert = false; }, SETTLE_MS);
  label();
}

function label() {
  document.querySelectorAll("#ratings button").forEach((b, i) => {
    b.querySelector("small").textContent = T.interval(current.buttons[i].label);
  });
}

function page(card, which) {
  const own = /night_?mode/i.test(card.css);  // this card brings its own dark look
  return `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>html{height:100%;-webkit-text-size-adjust:100%;-webkit-tap-highlight-color:transparent}
body{margin:0;padding:16px;overflow-wrap:anywhere}img{max-width:100%;height:auto}
:where(.nightMode){background:#212121;color:#ddd}
.dim{background:#212121}.dim body{filter:invert(.87) hue-rotate(180deg)}.dim :is(img,video){filter:invert(1) hue-rotate(180deg)}</style>
<style>${card.css}</style><body class="card card${card.ord}${night.matches && own ? " nightMode night_mode" : ""}"><div id="qa">${which === "q" ? card.q : card.a}</div>
<script>(${insideCard})(${night.matches && !own})<\/script>`;
}

// Runs in the card's own sandboxed frame.
function insideCard(dim) {
  // Not "click": iOS only sends that to things that look clickable, and most of a card is empty paper.
  let from = null;
  addEventListener("pointerdown", (e) => {
    from = e.isPrimary && !e.target.closest("a, button, input, select, textarea, label, summary, audio, video, [onclick]") ? e : null;
  });
  addEventListener("pointerup", (e) => {
    if (from && Math.hypot(e.clientX - from.clientX, e.clientY - from.clientY) < 10 && e.timeStamp - from.timeStamp < 500) parent.postMessage("tap", "*");
    from = null;
  });
  // Two quick taps would zoom the page. The first one may have been on the side this frame has just replaced.
  let tappedAt = 0;
  addEventListener("touchend", (e) => {
    if (e.cancelable && e.timeStamp - tappedAt < 400) e.preventDefault();
    tappedAt = e.timeStamp;
  }, { passive: false });
  // Most decks are drawn for white paper. In dark mode turn light and dark around, unless the card is dark already.
  const isLight = (el) => {
    const [r, g, b, a = 1] = getComputedStyle(el).backgroundColor.match(/[\d.]+/g).map(Number);
    return a ? r * 0.3 + g * 0.59 + b * 0.11 > 128 : null;
  };
  if (dim && (isLight(document.body) ?? isLight(document.documentElement) ?? true)) document.documentElement.classList.add("dim");
}

function reveal() {
  if (!current || side === "a") return;
  side = "a";
  draw();
  if (current.a_audio.length) play(current.a_audio);  // otherwise let the word finish
}

function rate(rating) {
  if (!current || side !== "a") return;
  const card = current;
  const before = snapshot(card);
  const took = Math.min(Date.now() - shownAt, 60_000);  // as Anki counts it
  const op = push({ type: "answer", card: card.id, kind: card.kind, rating, took, hold: Date.now() + UNDO_MS });
  const tap = { uid: op.uid, card: card.id, at: op.at, words: card.today ? 0 : 1, fresh: card.kind === "new" ? 1 : 0, ms: took };
  const { secs } = card.buttons[rating];
  const backAt = secs == null ? 0 : Date.now() + secs * 1000;
  card.today = true;
  card.lastUid = op.uid;
  if (backAt) {
    card.buttons = guess(card, rating);
    card.kind = "learn";
    waiting.push({ card, dueAt: backAt });
  }
  round.done++;
  round.ms += took;
  round.at = Date.now();
  if (rating === 0) {
    round.forgot++;
    round.missed = { ...round.missed, [card.id]: card.word };
  }
  leave(card, tap, backAt, before);
}

// Only used until the server answers with the real buttons, or all along when offline.
function guess(card, rating) {
  if (rating === 0) return card.first || card.buttons;  // back to the first step
  if (rating === 2) return card.buttons.map((b, i) => (i < 2 ? b : { label: "", secs: null }));
  return card.buttons;
}

function known() {
  if (!current) return;
  const before = snapshot(current);
  const op = push({ type: "suspend", card: current.id, refill: current.kind === "new", hold: Date.now() + UNDO_MS });
  leave(current, { uid: op.uid, card: current.id, at: op.at, ...NOTHING }, 0, before);
}

const snapshot = (card) => ({
  round: { ...round },
  card: { buttons: card.buttons, lastUid: card.lastUid, kind: card.kind, today: card.today },
});

function leave(card, tap, backAt, before) {
  const seen = store.get("seen", {});
  setUndo({ uid: tap.uid, tap, card, before, seenBefore: seen[card.id] });
  seen[card.id] = backAt;
  store.set("seen", seen);
  taps.push(tap);
  count(tap);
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
  taps = taps.filter((t) => t.uid !== move.uid);
  count(move.tap, -1);
  waiting = waiting.filter((w) => w.card.id !== move.card.id);
  if (current && current.id !== move.card.id) queue.unshift(current);
  Object.assign(move.card, move.before.card);
  round = move.before.round;
  queue.unshift(move.card);
  setUndo(null);
  const others = waiting;  // show the undone card first, whatever else is due
  waiting = [];
  next();
  waiting = others;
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

function hush() {
  playing++;
  player.pause();
}

async function play(names) {
  hush();
  const turn = playing;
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
      if (turn !== playing) return;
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
  $("#new-card button").textContent = T.addTo(info?.add_deck);
}

async function lookup(event) {
  event.preventDefault();
  resetAdd(T.looking);
  try {
    const hit = await api("lookup?w=" + encodeURIComponent($("#word").value.trim()));
    resetAdd(hit.found ? "" : T.notFound);
    if (!hit.found) { $("#new-card").hidden = false; return; }
    found = hit.card;
    $("#preview").replaceWith(frame("preview", hit.card, "a"));
    $("#promote").hidden = !(hit.is_new || hit.suspended);
    if (!hit.is_new && !hit.suspended) $("#add-status").textContent = T.learning;
  } catch (err) {
    if (err.message === "login") return $("#add").close();
    resetAdd(T.findOffline);
    $("#new-card").hidden = false;
  }
}

function promote() {
  push({ type: "promote", card: found.id });
  flushQuietly();
  $("#word").value = "";
  resetAdd(T.promoted);
}

function addCard(event) {
  event.preventDefault();
  push({ type: "add", front: $("#word").value.trim(), back: $("#back").value.trim() });
  flushQuietly();
  $("#word").value = $("#back").value = "";
  resetAdd(T.added(info?.add_deck));
}

// ── wiring ──────────────────────────────────────────────────────────────────

document.documentElement.lang = T.locale;
document.title = $("meta[name=apple-mobile-web-app-title]").content = T.app;  // the name under the home screen icon
if (T === TEXT.zh) $("link[rel=manifest]").href = "/manifest.zh.webmanifest";
for (const el of document.querySelectorAll("[data-text]")) el.textContent = T[el.dataset.text];
for (const el of document.querySelectorAll("[data-label]")) el.setAttribute("aria-label", T[el.dataset.label]);
for (const el of document.querySelectorAll("[data-hint]")) el.placeholder = T[el.dataset.hint];

function show(name) {
  view = name;
  $("#login").hidden = name !== "login";
  $("#home").hidden = name !== "home";
  $("#app").hidden = name !== "review";
  render();
}

async function pair(code) {
  $("#login-error").textContent = "";
  try {
    await api("login", { code });
    $("#code").value = "";
    if (history.state) history.replaceState(null, "");
    show("home");
  } catch (err) {
    show("login");
    $("#login-error").textContent = err.message === "wrong code" ? T.badCode
      : err.message.startsWith("too many") ? T.locked : T.unreachable;
    return;
  }
  await refresh();
}

$("#login").addEventListener("submit", (event) => { event.preventDefault(); pair($("#code").value); });
$("#show").addEventListener("click", reveal);
$("#stage").addEventListener("touchend", () => {}, { passive: false });  // iOS passes on to the card's frame only what the page itself listens for
window.addEventListener("message", (e) => {  // a tap anywhere on the card
  if (e.source === $("#card")?.contentWindow && e.data === "tap" && Date.now() - shownAt > SETTLE_MS) reveal();
});
$("#ratings").addEventListener("click", (e) => {
  const button = e.target.closest("button");
  if (button) rate(Number(button.dataset.rating));
});
$("#known").addEventListener("click", known);
$("#play").addEventListener("click", () => play(audioOf(current)));
$("#undo").addEventListener("click", undo);
$("#refresh").addEventListener("click", refresh);
$("#fewer").addEventListener("click", () => adjust(-10));
$("#extra").addEventListener("click", () => adjust(10));
$("#again").addEventListener("click", startReview);
$("#deck-section").addEventListener("toggle", (e) => { if (e.target.open) e.target.scrollIntoView({ block: "end" }); });
// Reviewing is a step in the browser's history, so that a swipe from the edge leads home too.
$("#start").addEventListener("click", () => { history.pushState("review", ""); startReview(); });
for (const id of ["#go-home", "#stop"]) $(id).addEventListener("click", () => history.back());
window.addEventListener("popstate", () => {
  if (view === "login") return;
  $("#add").close();
  if (history.state === "review") startReview(); else goHome();
});
for (const id of ["#open-add", "#home-add"]) {
  $(id).addEventListener("click", () => { resetAdd(); $("#add").showModal(); $("#word").focus(); });
}
// A home screen app has no pull-to-refresh of its own.
let pullFrom = null;
$("#scroll").addEventListener("touchstart", (e) => { pullFrom = link !== "loading" && $("#scroll").scrollTop <= 0 ? e.touches[0].clientY : null; }, { passive: true });
$("#scroll").addEventListener("touchmove", (e) => {
  if (pullFrom !== null) $("#refresh").textContent = e.touches[0].clientY - pullFrom > 80 ? T.release : T.refresh;
}, { passive: true });
$("#scroll").addEventListener("touchend", (e) => {
  if (pullFrom !== null && e.changedTouches[0].clientY - pullFrom > 80) refresh();
}, { passive: true });
$("#close-add").addEventListener("click", () => $("#add").close());
$("#add").addEventListener("click", (e) => {  // a tap beside the sheet, unless there is something to lose
  if (e.target.id === "add" && e.clientY < e.target.getBoundingClientRect().top && !$("#back").value) e.target.close();
});
$("#lookup").addEventListener("submit", lookup);
$("#promote").addEventListener("click", promote);
$("#new-card").addEventListener("submit", addCard);
document.addEventListener("keydown", (e) => {
  if ($("#add").open || view !== "review" || e.target.matches("input, textarea, select")) return;
  if (e.key === " ") { e.preventDefault(); side === "q" ? reveal() : rate(2); }
  else if (side === "a" && "1234".includes(e.key)) rate(Number(e.key) - 1);
});
night.addEventListener("change", () => { if (current) draw(); });
window.addEventListener("online", flushQuietly);
let hiddenAt = 0;
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    hiddenAt = Date.now();
    flush(true).catch(() => {});
    hush();
  } else if (view === "home") refresh();
  else if (view === "review" && (!current || Date.now() - hiddenAt > 10 * 60_000)) load();
});

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
if (history.state) history.replaceState(null, "");
const invite = location.hash.match(/^#pair=(.+)$/);
if (invite) {
  history.replaceState(null, "", "/");
  pair(invite[1]);
} else {
  restore().catch(() => {}).then(() => { show("home"); return refresh(); });
}
