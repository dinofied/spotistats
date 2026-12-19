"use strict";

const TITLES = { home: "Home", insights: "Insights", songs: "Songs", albums: "Albums", artists: "Artists", genres: "Genres", history: "History", settings: "Settings" };
const PAGE = 100;

const state = loadState();
const $ = (sel) => document.querySelector(sel);
const view = $("#view");

// ------------------------------------------------------------------ state
function loadState() {
  const s = { view: "home", range: "30d", from: "", to: "" };
  try { Object.assign(s, JSON.parse(localStorage.getItem("spotistats") || "{}")); } catch {}
  s.view = "home";  // the app always opens on Home; the time range and sort are remembered
  // Custom ranges used to be whole months ("2026-09"): turn them into days.
  if (/^\d{4}-\d{2}$/.test(s.from)) s.from += "-01";
  if (/^\d{4}-\d{2}$/.test(s.to)) {
    const [y, m] = s.to.split("-").map(Number);
    s.to = isoDay(new Date(y, m, 0));  // last day of that month
  }
  return s;
}
function isoDay(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
function saveState() {
  try { localStorage.setItem("spotistats", JSON.stringify(state)); } catch {}
}
function rangeQuery() {
  const p = new URLSearchParams({ range: state.range });
  if (state.range === "custom") { p.set("from", state.from); p.set("to", state.to); }
  return p.toString();
}

// ---------------------------------------------------------------- helpers
// The server only answers requests carrying this launch's secret (see server.py).
const TOKEN = document.querySelector('meta[name="spotistats-token"]').content;
const post = (path, body, headers = {}) => fetch(path, { method: "POST", body, headers: { ...headers, "X-SpotiStats-Token": TOKEN } });
async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { ...opts.headers, "X-SpotiStats-Token": TOKEN } });
  if (!res.ok) throw new Error(`${res.status} ${path}`);
  return res.json();
}
/** Show/hide with a fade (and collapse) instead of popping. Pairs with .reveal in style.css. */
function reveal(el, on) {
  if (!el) return;
  clearTimeout(el._revealTimer);
  if (on) {
    if (el.hidden) { el.hidden = false; void el.offsetWidth; }  // start from the hidden state
    el.classList.add("in");
  } else if (!el.hidden) {
    el.classList.remove("in");
    el._revealTimer = setTimeout(() => { el.hidden = true; }, 260);
  }
}

/** Sliding highlight behind the active button of a segmented control. */
function placePill(seg, animate = true) {
  if (!seg) return;
  let pill = seg.querySelector(".seg-pill");
  if (!pill) {
    pill = document.createElement("span");
    pill.className = "seg-pill";
    seg.prepend(pill);
    seg.classList.add("has-pill");
    animate = false;
  }
  const act = seg.querySelector("button.active");
  pill.style.opacity = act ? "1" : "0";
  if (!act) return;
  if (!animate) pill.style.transition = "none";
  Object.assign(pill.style, { left: `${act.offsetLeft}px`, top: `${act.offsetTop}px`,
    width: `${act.offsetWidth}px`, height: `${act.offsetHeight}px` });
  if (!animate) { void pill.offsetWidth; pill.style.transition = ""; }
}
/** Mark a button active and slide the pill to it right away (before the page re-renders). */
function activate(seg, btn) {
  seg.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
  placePill(seg);
}
// Re-place pills only when a bar's own width changed (window resizes, wrapping on small
// screens), not on every frame while the list glides aside for the song details.
const pillWidths = new WeakMap();
const replacePills = (force) => document.querySelectorAll(".seg.has-pill").forEach((s) => {
  const w = s.clientWidth;
  if (force !== true && pillWidths.get(s) === w) return;
  pillWidths.set(s, w);
  placePill(s, false);
});
new ResizeObserver(replacePills).observe(document.querySelector(".page"));
document.fonts?.ready.then(() => replacePills(true));  // widths change once the fonts are in

// Covers fade in once loaded instead of popping in.
document.addEventListener("load", (e) => { if (e.target.tagName === "IMG") e.target.classList.add("loaded"); }, true);
document.addEventListener("error", (e) => { if (e.target.tagName === "IMG") e.target.classList.add("failed"); }, true);
const markLoaded = (root) => root.querySelectorAll("img").forEach((i) => { if (i.complete && i.naturalWidth) i.classList.add("loaded"); });

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function fmtTime(ms) {
  const totalMin = Math.round(ms / 60000);
  if (totalMin < 1) return `${Math.round(ms / 1000)}s`;
  const h = Math.floor(totalMin / 60), m = totalMin % 60;
  if (h >= 100) return `${h.toLocaleString()}h`;
  return h ? `${h}h ${m}m` : `${m}m`;
}
const plural = (n, w) => `${n.toLocaleString()} ${w}${n === 1 ? "" : "s"}`;

function hue(text) {
  let h = 0;
  for (const c of String(text)) h = (h * 31 + c.charCodeAt(0)) % 360;
  return h;
}
function initials(text) {
  return String(text).replace(/[^\p{L}\p{N} ]/gu, "").split(/\s+/).filter(Boolean).slice(0, 2)
    .map((w) => w[0]).join("").toUpperCase() || "♪";
}

/** Album art for songs and albums, a 2x2 mosaic for genres, the photo (or an album
 *  cover) for artists; all square with the same corners, initials when there is no picture. */
function art(item, kind) {
  const covers = item.covers || [];
  if (kind === "genres" && covers.length > 1) {
    const four = [0, 1, 2, 3].map((i) => covers[i % covers.length]);
    return `<div class="art mosaic">${four.map((c) => `<img src="/covers/${esc(c)}" alt="" loading="lazy">`).join("")}</div>`;
  }
  // data-full: the 1000x1000 copy, shown when the picture is clicked (rows show the light one)
  const full = item.big ? ` data-full="${esc(item.big)}"` : "";
  if (covers.length) return `<div class="art"${full}><img src="/covers/${esc(covers[0])}" alt="" loading="lazy"></div>`;
  const h = hue(item.name);
  return `<div class="art placeholder" style="background:linear-gradient(135deg,hsl(${h} 32% 46%),hsl(${(h + 40) % 360} 38% 34%))">${esc(initials(item.name))}</div>`;
}

/** Makes a row open the song, album, artist or genre detail panel (click, or Enter when focused). */
const trackAttrs = (id) => ` data-track="${Number(id)}" tabindex="0" role="button"`;
const OPENS = { songs: "track", albums: "album", artists: "artist", genres: "genre" };  // list kind -> detail kind (data-*)
const itemAttrs = (kind, id) => (OPENS[kind] ? ` data-${OPENS[kind]}="${Number(id)}" tabindex="0" role="button"` : "");
const DETAIL_KINDS = Object.values(OPENS);
const OPENABLE = DETAIL_KINDS.map((k) => `[data-${k}]`).join(", ");
const kindOf = (el) => DETAIL_KINDS.find((k) => el.dataset[k] != null);

function emptyState(title, text) {
  return `<div class="empty-state"><h2>${esc(title)}</h2><div>${esc(text)}</div></div>`;
}

// ------------------------------------------------------------------- home
function summaryStrip(s) {
  return `<div class="summary">
    <div class="stat"><div class="label">Time listened</div><div class="value">${fmtTime(s.ms)}</div></div>
    <div class="stat"><div class="label">Plays</div><div class="value">${s.plays.toLocaleString()}</div></div>
    <div class="stat"><div class="label">Songs</div><div class="value">${s.tracks.toLocaleString()}</div></div>
    <div class="stat"><div class="label">Artists</div><div class="value">${s.artists.toLocaleString()}</div></div>
  </div>`;
}

function podium(kind, items) {
  const order = [1, 0, 2]; // #2 left, #1 middle, #3 right
  const places = order.map((i) => {
    const it = items[i];
    const p = `p${i + 1}`;
    if (!it) {
      return `<div class="place ${p} empty"><div class="art"></div><div class="name">&nbsp;</div>
        <div class="sub">&nbsp;</div><div class="time">&nbsp;</div><div class="step"><div class="medal">${i + 1}</div></div></div>`;
    }
    return `<div class="place ${p}" title="${esc(it.name)}"${itemAttrs(kind, it.id)}>
      ${art(it, kind)}
      <div class="name">${esc(it.name)}</div>
      <div class="sub">${esc(it.sub)}</div>
      <div class="time">${fmtTime(it.ms)}${kind === "songs" ? ` <span class="dot">·</span> ${plural(it.plays, "play")}` : ""}</div>
      <div class="step"><div class="medal">${i + 1}</div></div>
    </div>`;
  });
  return `<div class="card">
    <div class="card-head"><h2>Top ${TITLES[kind].toLowerCase()}</h2>
      <button class="link" data-go="${kind}">See all</button></div>
    <div class="podium">${places.join("")}</div>
  </div>`;
}

async function renderHome(token) {
  const d = await api(`/api/home?${rangeQuery()}`);
  if (token !== renderToken) return;
  if (!d.summary.plays) {
    view.innerHTML = emptyState("No listening data for this period",
      "Play something on Spotify, or pick a different time range.");
    return;
  }
  let note = "";
  if (d.summary.pending_tracks) note = `<p class="note">${plural(d.summary.pending_tracks, "song")} still waiting for genres (looked up in the background), so genre stats may change.</p>`;
  view.innerHTML = summaryStrip(d.summary) +
    `<div class="podiums">${podium("songs", d.songs)}${podium("albums", d.albums)}${podium("artists", d.artists)}${podium("genres", d.genres)}</div>` + note;
}

// ------------------------------------------------------------------ lists
const SORTABLE = new Set(["songs", "albums", "artists"]);
const sortBy = (kind) => (SORTABLE.has(kind) && state.sort === "plays" ? "plays" : "time");
const metric = (it, sort) => (sort === "plays" ? it.plays : it.ms);

function rowHtml(it, idx, kind, max, sort = "time") {
  const pct = max ? Math.max(2, (metric(it, sort) / max) * 100) : 0;
  const r = idx + 1;
  const [main, side] = sort === "plays" ? [plural(it.plays, "play"), fmtTime(it.ms)] : [fmtTime(it.ms), plural(it.plays, "play")];
  return `<div class="row"${itemAttrs(kind, it.id)}>
    <div class="rank${r <= 3 ? " r" + r : ""}">${r}.</div>
    ${art(it, kind)}
    <div style="min-width:0"><div class="name">${esc(it.name)}</div><div class="sub">${esc(it.sub)}</div></div>
    <div class="plays">${side}</div>
    <div class="bar"><div class="time">${main}</div><div class="track"><div class="fill" style="width:${pct}%"></div></div></div>
  </div>`;
}

async function renderList(kind, token) {
  const sort = sortBy(kind);
  const q = `${rangeQuery()}&sort=${sort}`;
  const d = await api(`/api/top/${kind}?${q}&limit=${PAGE}&offset=0`);
  if (token !== renderToken) return;
  if (!d.items.length) {
    const extra = kind === "genres" && d.summary.plays
      ? "Your songs in this period have no tags yet. Genres are looked up in the background, a few seconds per song."
      : "Play something on Spotify, or pick a different time range.";
    view.innerHTML = emptyState("No listening data for this period", extra);
    return;
  }
  const items = d.items.slice();
  const max = metric(items[0], sort);
  const footer = [];
  if (kind === "genres") {
    footer.push("Each song's full listening time counts toward every genre it's tagged with, so genre totals add up to more than your total time.");
    if (d.summary.untagged_ms) footer.push(`${fmtTime(d.summary.untagged_ms)} of listening is on songs with no tags found anywhere.`);
  }
  const sortSeg = SORTABLE.has(kind) ? `<div class="list-head"><span>Ranked by</span><div class="seg small" id="sort">
      <button data-sort="time" class="${sort === "time" ? "active" : ""}">Time listened</button>
      <button data-sort="plays" class="${sort === "plays" ? "active" : ""}">Plays</button></div></div>` : "";
  view.innerHTML = `${sortSeg}<div class="list" id="list">${items.map((it, i) => rowHtml(it, i, kind, max, sort)).join("")}</div>
    ${items.length === PAGE ? `<button class="btn more" id="more">Show more</button>` : ""}
    ${footer.map((f) => `<p class="note">${esc(f)}</p>`).join("")}`;

  const more = $("#more");
  if (more) more.onclick = async () => {
    more.disabled = true;
    const next = await api(`/api/top/${kind}?${q}&limit=${PAGE}&offset=${items.length}`);
    const firstNew = $("#list").children.length;
    $("#list").insertAdjacentHTML("beforeend",
      next.items.map((it, i) => rowHtml(it, items.length + i, kind, max, sort)).join(""));
    [...$("#list").children].slice(firstNew).forEach((r, i) => {
      r.classList.add("row-in"); r.style.animationDelay = `${Math.min(i * 12, 240)}ms`;
    });
    items.push(...next.items);
    if (next.items.length < PAGE) more.remove(); else more.disabled = false;
  };
  $("#sort")?.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-sort]");
    if (!b || b.dataset.sort === sort) return;
    activate($("#sort"), b);
    state.sort = b.dataset.sort; saveState(); render();
  });
}

// ---------------------------------------------------------------- history
// Every listen in the range, newest first, under a heading per day.
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

function dayLabel(ts) {
  const d = new Date(ts * 1000), today = new Date();
  const days = Math.round((new Date(today.toDateString()) - new Date(d.toDateString())) / 86400000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  return d.toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric",
    ...(d.getFullYear() !== today.getFullYear() ? { year: "numeric" } : {}) });
}

function historyHtml(items) {
  const groups = [];
  for (const it of items) {
    const label = dayLabel(it.started_at);
    if (!groups.length || groups[groups.length - 1].label !== label) groups.push({ label, rows: [] });
    groups[groups.length - 1].rows.push(`<div class="hrow"${trackAttrs(it.track_id)}>
      <div class="when">${clock(it.started_at)}</div>
      ${art(it, "songs")}
      <div style="min-width:0"><div class="name">${esc(it.name)}</div><div class="sub">${esc(it.sub)}</div></div>
      <div class="dur">${fmtTime(it.ms)}</div>
    </div>`);
  }
  return groups.map((g) => `<h3 class="day-head">${esc(g.label)}</h3><div class="list">${g.rows.join("")}</div>`).join("");
}

async function renderHistory(token) {
  const q = rangeQuery();
  const d = await api(`/api/history?${q}&limit=${PAGE}&offset=0`);
  if (token !== renderToken) return;
  if (!d.items.length) {
    view.innerHTML = emptyState("No listens in this period", "Play something on Spotify, or pick a different time range.");
    return;
  }
  const items = d.items.slice();
  view.innerHTML = `<div id="history">${historyHtml(items)}</div>
    ${items.length === PAGE ? `<button class="btn more" id="more">Show more</button>` : ""}`;
  const more = $("#more");
  if (more) more.onclick = async () => {
    more.disabled = true;
    const next = await api(`/api/history?${q}&limit=${PAGE}&offset=${items.length}`);
    items.push(...next.items);
    $("#history").innerHTML = historyHtml(items);  // only grows below, so the scroll position holds
    markLoaded($("#history"));
    if (next.items.length < PAGE) more.remove(); else more.disabled = false;
  };
}

// --------------------------------------------------------------- insights
const RANGE_WORDS = { "24h": "in the last 24 hours", "7d": "in the last 7 days", "30d": "in the last 30 days", "3m": "in the last 3 months", "6m": "in the last 6 months",
  "12m": "in the last 12 months", all: "since you started tracking" };
const WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const BUCKET_NAMES = { hour: "Hour", day: "Day", week: "Week", month: "Month" };

function rangeWords() {
  if (state.range !== "custom") return RANGE_WORDS[state.range];
  const [a, b] = [state.from, state.to].sort();
  const f = (day) => new Date(day + "T00:00").toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  return a === b ? `on ${f(a)}` : `from ${f(a)} to ${f(b)}`;
}
const hourLabel = (h) => `${String(h).padStart(2, "0")}:00`;

function bucketLabel(t, bucket, short) {
  const d = new Date(t * 1000);
  if (bucket === "hour") return short ? hourLabel(d.getHours())
    : `${d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" })}, ${hourLabel(d.getHours())}`;
  if (bucket === "day") return d.toLocaleDateString(undefined, short ? { month: "short", day: "numeric" }
    : { weekday: "short", month: "short", day: "numeric", year: "numeric" });
  if (bucket === "week") return short ? d.toLocaleDateString(undefined, { month: "short", day: "numeric" })
    : `Week of ${d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" })}`;
  return d.toLocaleDateString(undefined, short ? { month: "short", year: "2-digit" } : { month: "long", year: "numeric" });
}

/** Nice y-axis ticks for a duration in ms: returns {step, unit, fmt}. */
function durationTicks(max) {
  const hourMode = max >= 2 * 3600000;
  const unit = hourMode ? 3600000 : 60000;
  const raw = Math.max(max / unit / 4, 1e-9);
  let step;
  if (hourMode) {
    const pow = 10 ** Math.floor(Math.log10(raw));
    step = ([1, 2, 5, 10].find((m) => m * pow >= raw) || 10) * pow;
  } else {
    step = [1, 2, 5, 10, 15, 30, 60].find((m) => m >= raw) || 60;
  }
  return { step: step * unit, fmt: (v) => `${Math.round(v / unit)}${hourMode ? "h" : "m"}` };
}

/** Single-series bar chart (SVG): thin bars, 4px rounded data ends, 2px gaps, hover tooltip. */
function barChart(host, points, { height = 190, labelEvery = 1, xLabel, tip }) {
  let first = true;
  const draw = () => {
    const W = Math.max(host.clientWidth, 280), H = height;
    const pad = { l: 44, r: 8, t: 10, b: 26 };
    const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
    const max = Math.max(...points.map((p) => p.ms), 1);
    const { step, fmt } = durationTicks(max);
    const top = Math.ceil(max / step) * step;
    const slot = iw / points.length;
    const gap = slot > 4 ? 2 : slot > 2 ? 1 : 0;
    const bw = Math.max(slot - gap, 0.6);
    const y = (v) => pad.t + ih - (v / top) * ih;
    let grid = "";
    for (let v = 0; v <= top + 1; v += step) {
      grid += `<line class="grid" x1="${pad.l}" x2="${W - pad.r}" y1="${y(v)}" y2="${y(v)}"/>
        <text class="tick" x="${pad.l - 8}" y="${y(v) + 4}" text-anchor="end">${fmt(v)}</text>`;
    }
    let bars = "", hits = "", labels = "";
    points.forEach((p, i) => {
      const x = pad.l + i * slot + gap / 2;
      const h = (p.ms / top) * ih;
      if (h > 0) {
        const r = Math.min(4, bw / 2, h);
        const yb = pad.t + ih, yt = yb - h;
        bars += `<path class="bar" data-i="${i}" style="animation-delay:${Math.round((i / points.length) * 220)}ms" d="M${x} ${yb}V${yt + r}Q${x} ${yt} ${x + r} ${yt}H${x + bw - r}Q${x + bw} ${yt} ${x + bw} ${yt + r}V${yb}Z"/>`;
      }
      hits += `<rect class="hit" data-i="${i}" x="${pad.l + i * slot}" y="${pad.t}" width="${slot}" height="${ih}"/>`;
      if (i % labelEvery === 0) labels += `<text class="tick" x="${x + bw / 2}" y="${H - 8}" text-anchor="middle">${esc(xLabel(p, i))}</text>`;
    });
    const intro = first; first = false;
    host.innerHTML = `<svg width="${W}" height="${H}" role="img"${intro ? ' class="intro"' : ""}>${grid}<line class="axis" x1="${pad.l}" x2="${W - pad.r}" y1="${pad.t + ih}" y2="${pad.t + ih}"/>${bars}${labels}${hits}</svg><div class="tooltip" hidden></div>`;
    const tipEl = host.querySelector(".tooltip");
    const svg = host.querySelector("svg");
    svg.addEventListener("mousemove", (e) => {
      const hit = e.target.closest(".hit");
      svg.querySelectorAll(".bar.on").forEach((b) => b.classList.remove("on"));
      if (!hit) { tipEl.hidden = true; return; }
      const i = +hit.dataset.i;
      svg.querySelector(`.bar[data-i="${i}"]`)?.classList.add("on");
      tipEl.innerHTML = tip(points[i], i);
      tipEl.hidden = false;
      const box = host.getBoundingClientRect();
      let left = e.clientX - box.left + 12;
      if (left + tipEl.offsetWidth > box.width) left = e.clientX - box.left - tipEl.offsetWidth - 12;
      tipEl.style.left = `${left}px`;
      tipEl.style.top = `${Math.max(0, e.clientY - box.top - tipEl.offsetHeight - 8)}px`;
    });
    svg.addEventListener("mouseleave", () => { tipEl.hidden = true; svg.querySelectorAll(".bar.on").forEach((b) => b.classList.remove("on")); });
  };
  draw();
  const ro = new ResizeObserver(() => (host.isConnected ? draw() : ro.disconnect()));
  ro.observe(host);
}

function chartCard(id, title, sub, controls) {
  return `<div class="card chart-card">
    <div class="card-head"><div><h2>${esc(title)}</h2>${sub ? `<div class="chart-sub">${esc(sub)}</div>` : ""}</div>${controls || ""}</div>
    <div class="chart" id="${id}"></div>
  </div>`;
}

async function renderInsights(token) {
  const d = await api(`/api/insights?${rangeQuery()}&bucket=${state.bucket || "auto"}`);
  if (token !== renderToken) return;
  if (!d.plays) {
    view.innerHTML = emptyState("No listening data for this period", "Play something on Spotify, or pick a different time range.");
    return;
  }
  // "7 days 20 hours 32 minutes": whole units only, empty ones left out.
  const totalMin = Math.round(d.total_ms / 60000);  // rounded, like every other time shown
  const parts = [[Math.floor(totalMin / 1440), "day"], [Math.floor(totalMin / 60) % 24, "hour"], [totalMin % 60, "minute"]]
    .filter(([n]) => n > 0)
    .map(([n, unit]) => `<span class="hero-part">${n.toLocaleString()}<span class="hero-unit">${n === 1 ? unit : unit + "s"}</span></span>`);
  const headline = parts.length ? parts.join(" ") : `<span class="hero-part">0<span class="hero-unit">minutes</span></span>`;
  const tiles = [
    ["Per day on average", fmtTime(d.avg_ms_per_day)],
    ["Days you listened", `${d.active_days} <span class="of">of ${d.range_days}</span>`],
    ["Longest streak", plural(d.longest_streak, "day")],
    ["Favorite hour", d.peak_hour == null ? "–" : hourLabel(d.peak_hour)],
    ["Favorite day", d.peak_weekday == null ? "–" : WEEKDAYS[d.peak_weekday]],
    ["New songs found", d.new_songs.toLocaleString()],
  ];
  const facts = [];
  if (d.busiest_day) facts.push(`Your biggest day was <b>${new Date(d.busiest_day.date + "T00:00").toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric", year: "numeric" })}</b>, with <b>${fmtTime(d.busiest_day.ms)}</b> of listening.`);
  if (d.top_genre) facts.push(`<b>${esc(d.top_genre.name)}</b> was part of ${Math.round(d.top_genre.share * 100)}% of your listening time.`);
  if (d.current_streak > 1) facts.push(`You're on a <b>${d.current_streak}-day</b> listening streak.`);
  facts.push(`${plural(d.plays, "play")} across ${plural(d.songs, "different song")}.`);

  const seg = `<div class="seg small" id="bucket">${["hour", "day", "week", "month"].map((b) =>
    `<button data-bucket="${b}" class="${d.bucket === b ? "active" : ""}" ${d.buckets_allowed.includes(b) ? "" : "disabled title=\"Too many bars for this range\""}>${BUCKET_NAMES[b]}</button>`).join("")}</div>`;

  view.innerHTML = `
    <div class="hero">
      <div class="hero-kicker">You listened to</div>
      <div class="hero-number">${headline}</div>
      <div class="hero-sub">of music ${esc(rangeWords())}.</div>
    </div>
    <div class="tiles">${tiles.map(([l, v]) => `<div class="stat"><div class="label">${l}</div><div class="value">${v}</div></div>`).join("")}</div>
    <ul class="facts">${facts.map((f) => `<li>${f}</li>`).join("")}</ul>
    <div class="charts">
      ${chartCard("c-time", "Time listened", `Per ${d.bucket}`, seg)}
      ${chartCard("c-hour", "When you listen", "By hour of day")}
      ${chartCard("c-week", "Days of the week", "By day")}
    </div>`;

  const n = d.series.length;
  barChart($("#c-time"), d.series, {
    labelEvery: Math.max(1, Math.ceil(n / 7)),
    xLabel: (p) => bucketLabel(p.t, d.bucket, true),
    tip: (p) => `<b>${esc(bucketLabel(p.t, d.bucket, false))}</b><br>${fmtTime(p.ms)}`,
  });
  barChart($("#c-hour"), d.by_hour.map((ms) => ({ ms })), {
    labelEvery: 3, height: 170,
    xLabel: (p, i) => hourLabel(i),
    tip: (p, i) => `<b>${hourLabel(i)}–${hourLabel((i + 1) % 24)}</b><br>${fmtTime(p.ms)}`,
  });
  barChart($("#c-week"), d.by_weekday.map((ms) => ({ ms })), {
    height: 170,
    xLabel: (p, i) => WEEKDAYS[i].slice(0, 3),
    tip: (p, i) => `<b>${WEEKDAYS[i]}s</b><br>${fmtTime(p.ms)}`,
  });
  $("#bucket").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-bucket]");
    if (!b || b.disabled) return;
    activate($("#bucket"), b);
    state.bucket = b.dataset.bucket; saveState(); render();
  });
}

// --------------------------------------------------------------- settings
async function renderSettings(token) {
  const s = await api("/api/settings");
  if (token !== renderToken) return;
  view.innerHTML = `<div class="settings">
    <div class="card">
      <div class="toggle-row">
        <div><h2>Recording</h2>
          <p id="record-hint"></p></div>
        <button class="switch" id="record" role="switch" aria-checked="${s.record}" aria-label="Record what Spotify plays"></button>
      </div>
    </div>
    <div class="card">
    <h2>Genre lookups</h2>
    <p class="hint sources">Genres come from <b>MusicBrainz</b>: the song, then its album, then the artist.
      No accounts or keys needed, but without a ListenBrainz token songs are looked up one at a time,
      which can take weeks for a large import.</p>
    <div class="field">
      <label for="lb-token">ListenBrainz token</label>
      <div class="token-row">
        <input id="lb-token" type="password" autocomplete="off" spellcheck="false"
          placeholder="${s.listenbrainz ? "Saved. Paste a new one to replace it" : "Paste your token"}">
        <button class="btn" id="lb-save">${s.listenbrainz ? "Replace" : "Connect"}</button>
        ${s.listenbrainz ? `<button class="btn" id="lb-remove">Remove</button>` : ""}
      </div>
      <div class="hint">Optional and free: sign up at listenbrainz.org, then copy the token from listenbrainz.org/settings.
        The same MusicBrainz genres then arrive in batches: thousands of songs in minutes.
        The token stays on this PC and is only sent to ListenBrainz.</div>
      <div class="result" id="lb-result"></div>
    </div>
    <div class="grid3">
      <div class="field"><label for="minlisten">Min listen (seconds)</label>
        <input id="minlisten" type="number" min="0" value="${s.min_listen_seconds}">
        <div class="hint">Shorter plays aren't recorded.</div></div>
      <div class="field"><label for="maxtags">Tags per song</label>
        <input id="maxtags" type="number" min="1" max="20" value="${s.max_tags_per_track}">
        <div class="hint">Strongest tags kept.</div></div>
      <div class="field"><label for="minscore">Min tag score</label>
        <input id="minscore" type="number" min="0" step="0.05" value="${s.min_tag_score}">
        <div class="hint">Higher keeps fewer, surer tags.</div></div>
    </div>
    <div class="field">
      <label for="skip">Tags to ignore</label>
      <textarea id="skip" spellcheck="false">${esc(s.skip_tags.join("\n"))}</textarea>
      <div class="hint">One per line. Applies to songs looked up from now on.</div>
    </div>
    <div class="actions">
      <button class="btn primary" id="save">Save</button>
      ${s.untagged ? `<button class="btn" id="retry">Retry ${plural(s.untagged, "song")} without genres</button>` : ""}
      <span class="saved" id="saved"></span>
    </div>
    </div>
    <div class="card data-card">
      <h2>Your data</h2>
      <p>Export saves every listen, song, tag and cover to one .zip file. Import it on another PC running SpotiStats
        to get the same stats there. Importing merges: listens already present are skipped, so importing twice is safe.
        Settings are not included.</p>
      <p>Import also takes your listening history from Spotify, from every device and as far back as your
        account goes: on spotify.com open <b>Account → Privacy → Download your data</b>, request
        <b>Extended streaming history</b>, and import the .zip Spotify emails you. Listens already here are skipped.</p>
      <div class="actions">
        <button class="btn" id="export">Export data…</button>
        <button class="btn" id="import">Import data…</button>
        <input type="file" id="import-file" accept=".zip,.json" hidden>
      </div>
      <div class="result" id="data-result"></div>
    </div>
  </div>`;

  const recordHint = (on) => {
    $("#record-hint").textContent = on
      ? "songCollector records what the Spotify desktop app plays on this PC."
      : "Off: nothing new is recorded. Your stats, imports and genre lookups still work.";
  };
  recordHint(s.record);
  $("#record").onclick = async (e) => {
    const sw = e.currentTarget, on = sw.getAttribute("aria-checked") !== "true";
    sw.setAttribute("aria-checked", on); recordHint(on);
    try {
      await api("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ record: on }) });
    } catch { sw.setAttribute("aria-checked", !on); recordHint(!on); }
  };
  $("#save").onclick = async () => {
    const body = {
      min_listen_seconds: Number($("#minlisten").value),
      max_tags_per_track: Number($("#maxtags").value),
      min_tag_score: Number($("#minscore").value),
      skip_tags: $("#skip").value.split("\n").map((t) => t.trim()).filter(Boolean),
    };
    try {
      await api("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      $("#saved").textContent = "Saved";
    } catch { $("#saved").textContent = "Couldn't save"; }
    setTimeout(() => { const el = $("#saved"); if (el) el.textContent = ""; }, 2500);
  };
  const lbSet = async (token) => {
    const out = $("#lb-result");
    out.className = "result"; out.textContent = token ? "Checking with ListenBrainz…" : "";
    const res = await post("/api/listenbrainz-token", JSON.stringify({ token }), { "Content-Type": "application/json" });
    const r = await res.json().catch(() => ({}));
    if (!res.ok) { out.className = "result error"; out.textContent = r.error || `Failed (${res.status})`; return; }
    await renderSettings(renderToken);
    const now = $("#lb-result");
    if (now) {
      now.className = "result ok";
      now.textContent = token ? `Connected as ${r.user}. Queued songs get their genres from ListenBrainz now.`
                              : "Token removed. Songs are looked up one at a time again.";
    }
    if (token) pollStatus();
  };
  $("#lb-save").onclick = () => {
    const token = $("#lb-token").value.trim();
    if (token) lbSet(token);
    else { $("#lb-result").className = "result error"; $("#lb-result").textContent = "Paste the token first."; }
  };
  $("#lb-token").onkeydown = (e) => { if (e.key === "Enter") $("#lb-save").click(); };
  const lbRemove = $("#lb-remove");
  if (lbRemove) lbRemove.onclick = () => lbSet("");
  const retry = $("#retry");
  if (retry) retry.onclick = async () => {
    retry.disabled = true;
    const r = await api("/api/retry-untagged", { method: "POST" });
    $("#saved").textContent = `Retrying ${plural(r.queued, "song")}`;
    retry.remove();
    pollStatus();
  };

  // Native file dialogs inside the app window; plain download/upload in a browser.
  const native = window.pywebview?.api;
  // `start` resolves to {ok} or {error}, or null if the user cancelled the dialog.
  const startJob = async (start) => {
    $("#data-result").className = "result"; $("#data-result").textContent = "";
    const out = await start();
    if (!out) return;
    if (!out.ok) { showResult(null, out.error || "Failed"); return; }
    jobRan = true; jobSince = Date.now() / 1000 - 2;
    pollStatus();
  };
  $("#export").onclick = () => {
    if (!native) { location.href = `/api/export/download?token=${encodeURIComponent(TOKEN)}`; return; }
    startJob(() => native.export_data());
  };
  $("#import").onclick = () => {
    if (!native) { $("#import-file").click(); return; }
    startJob(() => native.import_data());
  };
  $("#import-file").onchange = (e) => {
    const f = e.target.files[0];
    if (f) startJob(async () => {
      const res = await post("/api/import/upload", f, { "Content-Type": "application/octet-stream" });
      const out = await res.json().catch(() => ({}));
      return res.ok ? out : { error: out.error || `Failed (${res.status})` };
    });
    e.target.value = "";
  };
}

function showResult(job, error) {
  const el = $("#data-result");
  if (!el) return;
  if (error) { el.className = "result error"; el.textContent = error; return; }
  const r = job.result || {};
  if (job.kind === "export") {
    el.className = "result ok";
    el.textContent = `Exported ${plural(r.listens || 0, "listen")}, ${plural(r.tracks || 0, "song")} and ${plural(r.covers || 0, "cover")}.`;
  } else if (r.spotify) {
    el.className = "result ok";
    el.textContent = `Imported ${plural(r.listens_added, "listen")} from your Spotify history` +
      (r.listens_skipped ? ` (${plural(r.listens_skipped, "listen")} already here)` : "") +
      `, ${plural(r.tracks_added, "new song")}.` +
      (r.too_short ? ` ${plural(r.too_short, "play")} shorter than the minimum listen left out.` : "");
  } else {
    el.className = "result ok";
    el.textContent = `Imported ${plural(r.listens_added || 0, "new listen")}` +
      (r.listens_skipped ? ` (${plural(r.listens_skipped, "duplicate")} skipped)` : "") +
      `, ${plural(r.tracks_added || 0, "new song")}, ${plural(r.covers_added || 0, "cover")}.`;
  }
}

// ---------------------------------------------------------------- routing
let renderToken = 0;
// Page switches: the old page fades out, the new one fades in (style.css: .fading, .animate).
const FADE_MS = matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 140;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function render({ quiet = false, resetScroll = false, tabSwitch = false } = {}) {
  const token = ++renderToken;
  const title = $("#title"), range = $("#range");
  document.querySelectorAll("#nav button").forEach((b) => b.classList.toggle("active", b.dataset.view === state.view));
  if (!quiet && view.childElementCount && FADE_MS) {
    view.style.minHeight = `${view.offsetHeight}px`;  // no collapse/jump while the page is swapped
    view.classList.add("fading");
    if (title.textContent !== TITLES[state.view]) title.classList.add("fading");
    if (tabSwitch) range.classList.add("fading");  // the date selector goes out and comes back with the page
    await sleep(FADE_MS);
    if (token !== renderToken) return;  // another switch started meanwhile
  }
  if (resetScroll) $("main").scrollTop = 0;
  title.textContent = TITLES[state.view];
  title.classList.remove("fading");
  view.classList.toggle("animate", !quiet);  // automatic reloads swap in place without animating
  view.classList.remove("fading");
  range.classList.toggle("off", state.view === "settings");
  range.classList.remove("fading");
  const rangeSeg = $("#range .seg");
  rangeSeg.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.range === state.range));
  $("#custom").classList.toggle("open", state.range === "custom");
  placePill(rangeSeg);
  $("#from").value = state.from; $("#to").value = state.to;
  $("#from").max = $("#to").max = isoDay(new Date());

  if (state.view !== "settings" && state.range === "custom" && !(state.from && state.to)) {
    view.innerHTML = emptyState("Pick a custom range", "Choose a start and end day above.");
    settle();
    return;
  }
  if (!quiet) view.innerHTML = `<div class="loading-inline"><span class="spinner"></span>Loading…</div>`;
  try {
    if (state.view === "home") await renderHome(token);
    else if (state.view === "insights") await renderInsights(token);
    else if (state.view === "settings") await renderSettings(token);
    else if (state.view === "history") await renderHistory(token);
    else await renderList(state.view, token);
  } catch (e) {
    if (token === renderToken) view.innerHTML = emptyState("Couldn't load stats", e.message);
  }
  if (token === renderToken) {
    settle();
    if (detail.id != null) showDetail(detail.kind, detail.id, { refresh: true });  // new range: its plays and time
  }
}

/** After a page is painted: release the height lock, fade in cached covers, place pills. */
function settle() {
  markSelected();
  view.style.minHeight = "";
  markLoaded(view);
  view.querySelectorAll(".seg").forEach((s) => placePill(s, false));
}

// ----------------------------------------------------------- song details
// Clicking a song slides a panel in on the right (the page glides left to make
// room): big cover, name, artist - album, length, and plays - time in the range.
// What the details show: kind "track" | "album" | "artist" | "genre", and for the last
// three which list is open.
const detail = { kind: null, id: null, token: 0, key: "", data: null, tab: null };
const appEl = $(".app"), detailEl = $("#detail"), detailBody = $("#detail-body");

const songLength = (ms) => {
  if (!ms) return "Length unknown";
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};

/** Size and place everything for the details, so the three gaps are equal:
 *  sidebar | gap | list | gap | details | gap | screen edge.
 *  The list keeps its usual width (it shrinks only on small screens), and it stays
 *  centered in the page column, so only that column's width (in px, so it animates)
 *  decides where the list ends up. */
const VIEW_W = 880, VIEW_PAD = 36, COMPACT_PAD = 16;  // .view: max-width, padding (border-box)
const COMPACT_W = 600;   // style.css: @container page (max-width: 600px)
const LIST_W = VIEW_W - 2 * VIEW_PAD, LIST_MIN = 660, CARD_W = 500, CARD_MIN = 230;  // CARD_W: room for song titles
const mainEl = $("main"), topbarEl = $(".topbar");
let lastMainW = 0;
const detailVars = {};

function planDetail(total, gutter, pad) {
  // total: main's full width (the sidebar's edge to the screen's); gutter: scrollbar space per side
  let g = (total - LIST_W - CARD_W) / 3;
  if (g >= gutter + pad) {  // room for everything at full size
    return { g, list: LIST_W, card: CARD_W, page: VIEW_W + 2 * (g - gutter - pad) };
  }
  g = gutter + pad;  // tight: smallest gaps the page margin allows; list and card share the rest
  const room = total - 3 * g;
  const card = Math.max(CARD_MIN, Math.min(CARD_W, room - LIST_MIN));  // the list keeps room for names first
  return { g, list: room - card, card, page: room - card + 2 * pad };
}

function layoutDetail() {
  const total = mainEl.offsetWidth, inner = mainEl.clientWidth;
  const gutter = (total - inner) / 2;  // scrollbar-gutter: both edges
  let p = planDetail(total, gutter, VIEW_PAD);
  if (p.page <= COMPACT_W) {  // the page compacts (smaller margins) at this width
    const q = planDetail(total, gutter, COMPACT_PAD);
    if (q.page <= COMPACT_W) p = q;
  }
  const set = (k, v) => {  // write only real changes: each write restyles the whole page
    const s = `${Math.round(v * 10) / 10}px`;
    if (detailVars[k] !== s) { detailVars[k] = s; appEl.style.setProperty(k, s); }
  };
  const resized = total !== lastMainW;
  if (resized) mainEl.classList.add("no-anim");  // follow window resizes at once; only open/close glide
  set("--page-closed", inner);
  set("--page-open", p.page);
  set("--detail-w", inner - p.page);
  set("--card-w", p.card);
  set("--card-x", 2 * p.g + p.list - (gutter + p.page));  // card's left edge, inside the details column
  set("--x-off", Math.min(34, p.g - 6));  // the x sits in the gap right of the card, never past the screen edge
  set("--topbar-h", topbarEl.offsetHeight);
  if (resized) { lastMainW = total; void mainEl.offsetWidth; mainEl.classList.remove("no-anim"); }
}
layoutDetail();
new ResizeObserver(layoutDetail).observe(mainEl);
new ResizeObserver(layoutDetail).observe(topbarEl);

function markSelected() {
  view.querySelectorAll(OPENABLE).forEach((r) => {
    const kind = kindOf(r);
    r.classList.toggle("selected", detail.id != null && detail.kind === kind && Number(r.dataset[kind]) === detail.id);
  });
}

const trackDetailHtml = (d) => `<h2 class="detail-title">${esc(d.name)}</h2>
  ${art(d, "songs").replace('class="art', 'class="art pic')}
  <div class="detail-sub">${esc(d.artist)}${d.album ? ` - ${esc(d.album)}` : ""}</div>
  <div class="detail-len">${songLength(d.duration_ms)}</div>
  <div class="detail-stats">${plural(d.plays, "play")} - ${fmtTime(d.ms)}</div>`;

// Album, artist or genre: name, picture (a genre's is a mosaic of its top album covers),
// an album's artist, time and plays, then Albums / Songs (an album: Songs only; Songs only
// too when none of the songs has album info). The list opens only once one is picked, and
// scrolls; when it's longer than the room below, the picture shrinks and everything moves
// up to give it more.
const LISTS = new Set(["album", "artist", "genre"]);
const hasAlbums = (d) => d.albums.some((a) => a.id != null);
const listDetailHtml = (d, kind) => `<h2 class="detail-title">${esc(d.name)}</h2>
  ${art(d, kind + "s").replace('class="art', 'class="art pic')}
  ${kind === "album" ? `<div class="detail-sub">${esc(d.artist)}</div>` : ""}
  <div class="detail-stats">${fmtTime(d.ms)} - ${plural(d.plays, "play")}</div>
  <div class="seg small detail-tabs" role="group" aria-label="Show the ${kind}'s">
    ${hasAlbums(d) ? `<button data-tab="albums">Albums</button>` : ""}<button data-tab="songs">Songs</button></div>
  <div class="detail-list" id="detail-list"></div>`;

const detailRow = (i, name, it, cover) => `<div class="drow">
    <span class="drank">${i + 1}.</span>${cover || ""}
    <div class="dmain"><div class="dname" title="${esc(name)}">${esc(name)}</div>
      <div class="dnums">${fmtTime(it.ms)} - ${plural(it.plays, "play")}</div></div>
  </div>`;

// An artist's rows show the album with each song; a genre's, whose songs are by many
// artists, show the artist with each song and album. An album's songs show its cover, like
// every other song row, and their artists only when those differ from the album's.
function detailListHtml(d, tab, kind) {
  const by = (name, artist) => (kind === "genre" && artist ? `${name} - ${artist}` : name);
  const songName = (s) => kind === "genre" ? by(s.name, s.artist)
    : kind === "album" ? (s.artist && s.artist.toLowerCase() !== d.artist.toLowerCase() ? `${s.name} - ${s.artist}` : s.name)
    : s.album ? `${s.name} - ${s.album}` : s.name;
  const rows = tab === "albums"
    ? d.albums.map((a, i) => detailRow(i, a.name ? by(a.name, a.artist) : "No album", a, art({ ...a, name: a.name || "?" }, "songs")))
    : d.songs.map((s, i) => detailRow(i, songName(s), s, kind === "album"
        ? art({ name: d.name, covers: d.row_cover ? [d.row_cover] : [] }, "albums")  // the album's own cover
        : art(s, "songs")));  // the song's album cover, as album rows have
  return `<div class="detail-list-inner">${rows.join("") || `<div class="dempty">Nothing in this period</div>`}</div>`;
}

// The picture's smallest size (artist/genre, for a long list), and how many list rows it
// makes room for (shrinking only as much as needed for those, never more). Its full size
// is set per picture by sizePicture().
const PIC_SMALL = 130, LIST_ROWS = 5, PIC_NO_IMAGE = 300;
// Every details picture (song, album, artist, genre) is shown at one size. The details use the
// 1000x1000 copies from Deezer, so 360 px is sharp; a picture that only has a smaller
// copy (an album Deezer doesn't have: Windows' 300x300) is never stretched past it.
const PIC_SIZE = 360;

/** A picture's own resolution in px: a cover's or photo's width, a genre mosaic's two
 *  tiles side by side; null while still loading, PIC_NO_IMAGE for initials. */
function nativeSize(art) {
  const imgs = [...art.querySelectorAll("img")];
  if (!imgs.length) return PIC_NO_IMAGE;
  const ws = imgs.map((i) => i.naturalWidth || 0);
  if (ws.some((w) => !w)) return null;
  return art.classList.contains("mosaic") ? 2 * Math.min(...ws) : Math.min(...ws);
}
/** The largest a picture may be shown without stretching past its own pixels (Windows
 *  display scaling counted), and never past `room`. */
const sharpMax = (art, room) => Math.round(Math.min(room, (nativeSize(art) ?? 260) / devicePixelRatio));

/** The details picture at PIC_SIZE (smaller if the card is narrower, or if this one
 *  picture has fewer pixels than that, so it is never stretched). */
function sizePicture() {
  const pic = detailBody.querySelector(".art.pic");
  if (!pic) return;
  if (nativeSize(pic) == null)  // not loaded yet: size it again once it is
    pic.querySelectorAll("img").forEach((i) => i.addEventListener("load", sizePicture, { once: true }));
  detail.picFull = sharpMax(pic, Math.min(detailCard.clientWidth, PIC_SIZE / devicePixelRatio));
  detailCard.classList.add("no-anim");
  detailCard.style.setProperty("--pic-full", `${detail.picFull}px`);
  void detailCard.offsetHeight;
  detailCard.classList.remove("no-anim");
  if (LISTS.has(detail.kind) && detail.tab) fitDetailList(false);
}
const detailCard = $(".detail-card"), detailInner = $(".detail-inner");

/** Show (or re-fit) the album's, artist's or genre's album or song list: as tall as its rows, up
 *  to the room left. If the rows don't fit, the picture shrinks so more of them show. */
function showDetailList(tab, { animate = true } = {}) {
  const seg = detailBody.querySelector(".detail-tabs"), list = $("#detail-list");
  if (!seg || !list) return;
  const btn = seg.querySelector(`[data-tab="${tab}"]`);
  if (animate) activate(seg, btn);
  else { seg.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn)); placePill(seg, false); }
  const from = list.offsetHeight;
  if (list.dataset.tab !== tab || !animate) {
    list.innerHTML = detailListHtml(detail.data, tab, detail.kind);
    list.dataset.tab = tab;
    if (animate) list.firstElementChild.classList.add("fade-in");
  }
  fitDetailList(animate, from);
}

function fitDetailList(animate, from) {
  const list = $("#detail-list"), pic = detailBody.querySelector(".art.pic");
  if (!list?.firstElementChild) return;
  if (!animate) detailCard.classList.add("no-anim");
  const cs = getComputedStyle(detailInner);
  const room = detailInner.clientHeight - parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom);
  const natural = list.firstElementChild.offsetHeight;
  const picNow = pic ? pic.offsetHeight : 0, picFull = Math.min(detail.picFull || 260, detailCard.clientWidth);
  const others = detailCard.offsetHeight - list.offsetHeight - picNow;  // everything but list and picture
  const rowH = list.querySelector(".drow")?.offsetHeight || 48;
  const want = Math.min(natural, rowH * LIST_ROWS);  // the list shows at least this much
  const size = Math.round(Math.max(Math.min(PIC_SMALL, picFull), Math.min(picFull, room - others - want)));
  const target = Math.max(0, Math.min(natural, room - others - size));
  detailCard.style.setProperty("--pic", `${size}px`);
  list.classList.toggle("scrolls", natural > target + 1);
  const start = animate ? (from ?? list.offsetHeight) : target;
  if (Math.abs(start - target) > 1) {  // no scrollbar while the height changes
    list.classList.add("sizing");
    clearTimeout(list.sizingDone);
    list.sizingDone = setTimeout(() => list.classList.remove("sizing"), animate ? 480 : 0);
  }
  if (animate) { list.style.height = `${start}px`; void list.offsetHeight; }
  list.style.height = `${target}px`;
  if (!animate) { void detailCard.offsetHeight; detailCard.classList.remove("no-anim"); }
}
// The window's height changed: re-fit the open list (no animation).
let lastRoom = 0;
new ResizeObserver(() => {
  if (detailInner.clientHeight === lastRoom) return;
  lastRoom = detailInner.clientHeight;
  if (LISTS.has(detail.kind) && detail.tab) fitDetailList(false);
}).observe(detailInner);

detailBody.addEventListener("click", (e) => {
  const b = e.target.closest("button[data-tab]");
  if (!b || !LISTS.has(detail.kind) || b.dataset.tab === detail.tab) return;
  detail.tab = b.dataset.tab;
  showDetailList(detail.tab);
});

async function showDetail(kind, id, { refresh = false } = {}) {
  const token = ++detail.token;
  let d;
  try { d = await api(`/api/${kind}/${id}?${rangeQuery()}`); } catch { return; }
  if (token !== detail.token) return;  // something else was clicked meanwhile
  await readyCover(d);  // load and decode the picture first, so it doesn't pop in mid-slide
  if (token !== detail.token) return;
  const same = detail.kind === kind && detail.id === id;
  const swap = !refresh && detail.id != null && !same;
  const opening = detail.id == null;
  const key = JSON.stringify(d);
  if (same && key === detail.key) return;  // nothing new: leave the picture in place
  if (!same) detail.tab = null;  // a newly picked album, artist or genre starts without a list
  if (detail.tab === "albums" && !hasAlbums(d)) detail.tab = null;  // new range: no albums any more
  Object.assign(detail, { kind, id, key, data: d });
  if (!detail.tab) detailCard.style.removeProperty("--pic");
  const html = LISTS.has(kind) ? listDetailHtml(d, kind) : trackDetailHtml(d);
  detailBody.innerHTML = html.replace(' loading="lazy"', "");  // already loaded; lazy would wait for the slide
  markLoaded(detailBody);
  sizePicture();
  if (LISTS.has(kind) && detail.tab) showDetailList(detail.tab, { animate: false });  // new range: same list
  if (swap) { detailBody.classList.remove("swap"); void detailBody.offsetWidth; detailBody.classList.add("swap"); }
  if (opening) {
    layoutDetail();
    appEl.classList.add("detail-open");
    detailEl.setAttribute("aria-hidden", "false");
  }
  markSelected();
}

/** Load and decode the picture (a genre's: up to 4 covers) before it is shown (at most
 *  400ms, then go anyway). */
function readyCover(d) {
  if (!d.covers?.length) return;
  const all = d.covers.slice(0, 4).map((c) => {
    const img = new Image();
    img.src = `/covers/${c}`;  // same URL as art() renders, so the page reuses it
    return img.decode().catch(() => {});
  });
  return Promise.race([Promise.all(all), new Promise((r) => setTimeout(r, 400))]);
}

function closeDetail() {
  if (detail.id == null) return;
  detail.id = null; detail.tab = null; detail.token++;
  appEl.classList.remove("detail-open");
  detailEl.setAttribute("aria-hidden", "true");
  markSelected();
}
$("#detail-close").addEventListener("click", closeDetail);
addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (lightbox.classList.contains("open")) closeLightbox(); else closeDetail();
});

// A cover or picture in the details (the big one, or an album in the list): click it to
// see it large over a blurred, see-through page. A click anywhere (or Esc) goes back.
const lightbox = document.createElement("div");
lightbox.className = "lightbox";
lightbox.hidden = true;
lightbox.setAttribute("role", "dialog");
lightbox.setAttribute("aria-label", "Cover");
document.body.append(lightbox);
/** Shows the picture at its full resolution (the 1000x1000 copy where there is one),
 *  only made smaller if the window can't fit it. */
async function openLightbox(art) {
  const big = art.cloneNode(true);
  big.className = art.className.replace(/\bpic\b/, "").trim();
  big.removeAttribute("style");
  if (art.dataset.full) big.querySelector("img").src = `/covers/${art.dataset.full}`;
  const imgs = [...big.querySelectorAll("img")];
  imgs.forEach((i) => { i.removeAttribute("loading"); i.classList.add("loaded"); });
  await Promise.race([Promise.all(imgs.map((i) => i.decode().catch(() => {}))), new Promise((r) => setTimeout(r, 600))]);
  big.style.width = `min(90vmin, ${sharpMax(big, 4000)}px)`;  // its own pixels, at most 90% of the window
  lightbox.replaceChildren(big);
  lightbox.hidden = false;
  void lightbox.offsetWidth;
  lightbox.classList.add("open");
}
function closeLightbox() {
  lightbox.classList.remove("open");
  clearTimeout(lightbox.hideLater);
  lightbox.hideLater = setTimeout(() => { if (!lightbox.classList.contains("open")) { lightbox.hidden = true; lightbox.replaceChildren(); } }, 260);
}
lightbox.addEventListener("click", closeLightbox);
detailBody.addEventListener("click", (e) => {
  const a = e.target.closest(".art");
  if (a && a.querySelector("img")) openLightbox(a);
});

function go(v) { closeDetail(); state.view = v; saveState(); render({ resetScroll: true, tabSwitch: true }); }

$("#nav").addEventListener("click", (e) => { const b = e.target.closest("button[data-view]"); if (b) go(b.dataset.view); });
view.addEventListener("click", (e) => {
  const b = e.target.closest("[data-go]");
  if (b) return go(b.dataset.go);
  const t = e.target.closest(OPENABLE);
  if (t) openDetailFor(t);
});
const openDetailFor = (el) => {
  const kind = kindOf(el);
  showDetail(kind, Number(el.dataset[kind]));
};
view.addEventListener("keydown", (e) => {
  const t = e.target.closest?.(OPENABLE);
  if (t && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openDetailFor(t); }
});
document.querySelector(".seg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-range]");
  if (!b) return;
  state.range = b.dataset.range;
  if (state.range === "custom" && !state.from) {  // start with the last 7 days
    const now = new Date();
    state.to = isoDay(now); state.from = isoDay(new Date(now.getFullYear(), now.getMonth(), now.getDate() - 6));
  }
  saveState(); render();
});
["#from", "#to"].forEach((sel) => $(sel).addEventListener("change", () => {
  state.from = $("#from").value; state.to = $("#to").value; saveState(); render();
}));

// ------------------------------------- progress banner, status pill
// songCollector asks the genre services in the background and saves the answers;
// the app turns them into genres (milliseconds) as they arrive. Nothing waits on the
// network: the stats show at once and refresh quietly as genres come in.
const JOB_WORDS = { export: "Exporting", import: "Importing" };
let polling = false;
let jobRan = false, jobSince = 0;  // an export/import was started (and when); small ones finish at once
let wakePoll = null;  // cuts the polling loop's wait short
let pendingSongs = 0;
// Genre lookups run silently. The sidebar note only shows for a while after
// "Update now", so the user knows why some songs have no genres yet.
const NOTE_MS = 20 * 1000;
let noteUntil = 0, lastStatus = null;

/** Under a 99%-opaque loading screen (still plain grey to the eye) the page is drawn
 *  for real, and the window's first-time GPU setup (100-230 ms frames on a 2560px
 *  screen) happens there. Resolves once frames have run smoothly for a moment, or
 *  after 1.5 s at most. */
function settleUnderCover() {
  $("#cover").classList.add("peek");
  return new Promise((done) => {
    const start = performance.now();
    let last = start, calm = start;
    const tick = (t) => {
      if (t - last > 24) calm = t;
      last = t;
      if (t - calm > 250 || t - start > 1500) done(); else requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  });
}

/** Fade the loading screen into the app; resolves once it's gone. */
function fadeStartCover() {
  const cover = $("#cover");
  cover.classList.remove("show");
  return new Promise((done) => setTimeout(() => { cover.hidden = true; done(); }, 470));
}

function showProgress(label, done, total) {
  const box = $("#progress");
  reveal(box, true);
  const known = total > 0;
  box.classList.toggle("indeterminate", !known);
  const pct = known ? Math.min(100, Math.round((done / total) * 100)) : null;
  $("#progress-label").textContent = label;
  $("#progress-pct").textContent = known ? `${pct}%` : "";
  $("#progress-fill").style.width = known ? `${Math.max(pct, 2)}%` : "";
}

function showStatus(s) {
  const pill = $("#status");
  lastStatus = s;
  if (!s.pending || Date.now() >= noteUntil) {
    reveal(pill, false);
    return;
  }
  if (s.paused_min) {
    pill.classList.add("error");
    pill.textContent = `${s.paused_service || "MusicBrainz"} is busy. Finding genres for ${plural(s.pending, "song")} again in ${s.paused_min} min.`;
  } else {
    pill.classList.remove("error");
    pill.innerHTML = `<span class="spinner"></span><span>Finding genres for ${plural(s.pending, "new song")}</span>`;
  }
  reveal(pill, true);
}

async function pollStatus() {
  if (polling) { wakePoll?.(); return; }
  polling = true;
  try {
    for (;;) {
      let s = await api("/api/status");
      const job = s.job;
      if (s.fetched && !job.running) {  // the collector saved answers: turn them into genres
        const r = await api("/api/refresh", { method: "POST" });
        s = await api("/api/status");
        if (r.processed && state.view !== "settings") render({ quiet: true });
      }
      pendingSongs = s.pending;
      showStatus(s);

      if (job.running) {
        jobRan = true;
        showProgress(`${JOB_WORDS[job.kind] || "Working"}: ${job.phase}${job.total ? ` ${job.done.toLocaleString()}/${job.total.toLocaleString()}` : ""}`,
          job.done, job.total);
      } else {
        reveal($("#progress"), false);
      }

      if (jobRan && !job.running && (job.finished_at || 0) >= jobSince) {
        jobRan = false;
        const imported = job.kind === "import" && !job.error;
        if (imported) await render({ quiet: true });  // show the new listens (before the result, which a re-render would clear)
        showResult(job, job.error);
        if (imported) continue;  // imported songs without genres are queued for the collector
      }
      if (!job.running && !pendingSongs && !jobRan) break;
      // Jobs are watched closely; lookups take seconds per song, and a paused service minutes.
      await new Promise((r) => { wakePoll = r; setTimeout(r, job.running || jobRan ? 700 : s.paused_min ? 60000 : 5000); });
      wakePoll = null;
    }
  } catch { reveal($("#progress"), false); }
  polling = false;
}

// ------------------------------------------------------------- updating
// Every 5 minutes: if the collector wrote anything new (listens or genres), reload
// the stats in place. "Update now" does the same immediately.
const AUTO_MS = 5 * 60 * 1000;
let dataVersion = null, lastUpdate = Date.now();

function updateWhen() {
  const min = Math.floor((Date.now() - lastUpdate) / 60000);
  $("#update-when").textContent = min < 1 ? "Updated just now" : `Updated ${min} min ago`;
}

/** The Update button's icon: eases into a steady spin, and when the reload is done
 *  coasts to rest on the next full turn instead of snapping back. */
const spinner = (() => {
  const icon = $("#update svg");
  const TURN_MS = 900, SPEED = 360 / TURN_MS;  // steady speed, degrees per ms
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  let anim = null, spinning = false;
  const angle = () => {  // where the icon is pointing right now
    const m = new DOMMatrix(getComputedStyle(icon).transform);
    return (((Math.atan2(m.b, m.a) * 180) / Math.PI) % 360 + 360) % 360;
  };
  const turn = (from, to, opts) => {
    anim?.cancel();
    anim = icon.animate([{ transform: `rotate(${from}deg)` }, { transform: `rotate(${to}deg)` }], opts);
    return anim;
  };
  return {
    start() {
      if (spinning || still.matches) return;
      spinning = true;
      const a = anim ? angle() : 0;
      // Speed up over one turn (the curve ends at the steady speed), then loop.
      const ramp = turn(a, a + 360, { duration: TURN_MS * 1.5, easing: "cubic-bezier(.4, 0, .6, .4)", fill: "forwards" });
      ramp.onfinish = () => { if (spinning) turn(a, a + 360, { duration: TURN_MS, iterations: Infinity }); };
    },
    stop() {
      if (!spinning) return;
      spinning = false;
      const a = angle();
      let rest = 360 - a;
      if (rest < 70) rest += 360;  // too close to stop smoothly: one more turn
      const ms = Math.min(TURN_MS, Math.max(500, rest * 2.5));
      // Start at the steady speed (the curve's start slope) and slow to a stop.
      const slope = (SPEED * ms) / rest;
      turn(a, a + rest, { duration: ms, easing: `cubic-bezier(.3, ${Math.min(1, 0.3 * slope).toFixed(3)}, .5, 1)` })
        .onfinish = () => { anim = null; };
    },
  };
})();

async function update({ manual = false } = {}) {
  const btn = $("#update");
  btn.disabled = true; spinner.start();
  try {
    const ch = await api("/api/changes");
    const changed = ch.version !== dataVersion;
    dataVersion = ch.version;
    if (ch.fetched) await api("/api/refresh", { method: "POST" });  // new genres from the collector
    if (ch.pending) pollStatus();
    if ((manual || changed) && state.view !== "settings") render({ quiet: !manual });
    lastUpdate = Date.now();
    if (manual) {
      noteUntil = Date.now() + NOTE_MS;
      showStatus(await api("/api/status"));
      setTimeout(() => lastStatus && showStatus(lastStatus), NOTE_MS + 50);
    }
  } catch {}
  updateWhen();
  setTimeout(() => { btn.disabled = false; spinner.stop(); }, manual ? 600 : 0);
}

$("#update").addEventListener("click", () => update({ manual: true }));
setInterval(() => update(), AUTO_MS);
setInterval(updateWhen, 30 * 1000);

// Behind the loading screen: turn the genre answers the collector saved into genres
// (no network, milliseconds), draw the stats, then fade in. Lookups never hold this up.
(async () => {
  try {
    const ch = await api("/api/changes");
    if (ch.fetched) await api("/api/refresh", { method: "POST" });
    dataVersion = ch.fetched ? (await api("/api/changes")).version : ch.version;
  } catch {}
  updateWhen();
  await render();
  await settleUnderCover();
  await fadeStartCover();
  pollStatus();
})();
