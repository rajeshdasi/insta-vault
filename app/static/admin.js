// Insta Vault admin dashboard — vanilla JS, hand-rolled SVG charts (CSP: script-src 'self').
"use strict";

const $ = (s, root = document) => root.querySelector(s);
const SVG_NS = "http://www.w3.org/2000/svg";
// Chart colours live in admin.css (per colour scheme); read them so SVG fills follow the theme.
const COLORS = { s1: "", s2: "" };
function readColors() {
  const cs = getComputedStyle(document.documentElement);
  COLORS.s1 = cs.getPropertyValue("--series-1").trim() || "#257de0";
  COLORS.s2 = cs.getPropertyValue("--series-2").trim() || "#f47230";
}
readColors();
const PROVIDER_LABELS = { google: "Google", facebook: "Facebook", x: "X", dev: "Dev" };
const REFRESH_MS = 60_000;
const USERS_PAGE = 50;

const state = {
  days: 30,
  stats: null,
  users: [],
  usersTotal: 0,
  usersOffset: 0,
  loadedAt: 0,
  sort: { key: "created_at", dir: "desc" },
  query: "",
  charts: [], // [{el, render}] re-rendered on resize
};

// ---------------- formatting ----------------
const nf = new Intl.NumberFormat();
const num = (n) => nf.format(Number.isFinite(n) ? n : 0);
const pct = (r, digits = 0) => (r == null || !Number.isFinite(r) ? "—" : `${(r * 100).toFixed(digits)}%`);
const provLabel = (p) => PROVIDER_LABELS[p] || (p ? p[0].toUpperCase() + p.slice(1) : "Unknown");

function fmtBytes(b) {
  if (!b) return { v: "0", u: "B" };
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (b >= 1024 && i < units.length - 1) { b /= 1024; i++; }
  return { v: b >= 100 || i === 0 ? Math.round(b).toString() : b.toFixed(1), u: units[i] };
}
function fmtMs(ms) {
  if (ms == null || !Number.isFinite(ms)) return "—";
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)} s`;
}
function parseDay(iso) { // "YYYY-MM-DD" as UTC midnight
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d));
}
const dayLabel = (iso) => parseDay(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
function fmtDateTime(s) {
  if (!s) return "—";
  const d = new Date(s.replace(" ", "T") + (s.length > 10 ? "Z" : "T00:00:00Z"));
  return isNaN(d) ? "—" : d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}
function relDay(iso) {
  if (!iso) return "never";
  const today = new Date();
  const t = Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate());
  const diff = Math.round((t - parseDay(iso).getTime()) / 86_400_000);
  if (diff <= 0) return "today";
  if (diff === 1) return "yesterday";
  if (diff < 30) return `${diff}d ago`;
  return fmtDateTime(iso);
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else node.setAttribute(k, v);
  }
  node.append(...children.filter((c) => c != null));
  return node;
}
function svg(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  return node;
}

// ---------------- API ----------------
async function api(path) {
  const res = await fetch(path, { credentials: "same-origin" });
  if (res.status === 401) { location.href = "/"; throw new Error("unauthorized"); }
  if (res.status === 403) { const e = new Error("forbidden"); e.forbidden = true; throw e; }
  if (!res.ok) throw new Error(`Request failed (${res.status})`);
  return res.json();
}

// ---------------- tooltip ----------------
const tip = $("#tooltip");
function showTip(evt, title, rows) {
  tip.replaceChildren(el("div", { class: "tt-title", text: title }),
    ...rows.map(([color, label, value]) => {
      const left = el("span");
      if (color) {
        const sw = el("i", { class: "sw" });
        sw.style.background = color;
        left.append(sw);
      }
      left.append(label);
      return el("div", { class: "tt-row" }, left, el("b", { text: value }));
    }));
  tip.classList.remove("hidden");
  moveTip(evt);
}
function moveTip(evt) {
  const pad = 14, r = tip.getBoundingClientRect();
  let x = evt.clientX + pad, y = evt.clientY + pad;
  if (x + r.width > innerWidth - 8) x = evt.clientX - r.width - pad;
  if (y + r.height > innerHeight - 8) y = evt.clientY - r.height - pad;
  tip.style.left = `${Math.max(8, x)}px`;
  tip.style.top = `${Math.max(8, y)}px`;
}
const hideTip = () => tip.classList.add("hidden");

// ---------------- chart helpers ----------------
function niceScale(max) {
  if (!(max > 0)) return { max: 4, step: 1 };
  const raw = max / 4;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = Math.max(1, [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) || 10 * mag);
  return { max: Math.ceil(max / step) * step, step };
}
function tickIndices(n, target = 6) {
  if (n <= 0) return [];
  const every = Math.max(1, Math.ceil(n / target));
  const out = [];
  for (let i = n - 1; i >= 0; i -= every) out.unshift(i); // anchor on the latest day
  return out;
}
// Bar with 4px rounded data-end (top), square at the baseline.
function topRoundedPath(x, y, w, h, r = 4) {
  r = Math.max(0, Math.min(r, w / 2, h));
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}

function frame(container, data, yMax) {
  container.replaceChildren();
  const W = Math.max(280, container.clientWidth || 600);
  const H = Math.max(160, container.clientHeight || 220);
  const m = { l: 38, r: 10, t: 10, b: 26 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img" });
  const { max, step } = niceScale(yMax);
  const y = (v) => m.t + ph - (v / max) * ph;

  for (let v = 0; v <= max + 1e-9; v += step) {
    if (v > 0) root.append(svg("line", { class: "grid", x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }));
    const t = svg("text", { class: "tick", x: m.l - 8, y: y(v) + 4, "text-anchor": "end" });
    t.textContent = num(v);
    root.append(t);
  }
  const band = pw / Math.max(1, data.length);
  const cx = (i) => m.l + band * i + band / 2;
  for (const i of tickIndices(data.length)) {
    const t = svg("text", { class: "tick", x: cx(i), y: H - 8, "text-anchor": "middle" });
    t.textContent = dayLabel(data[i].day);
    root.append(t);
  }
  container.append(root);
  return { root, W, H, m, pw, ph, y, band, cx, baseY: m.t + ph };
}

function emptyOverlay(container, msg = "No data in this range yet") {
  container.append(el("div", { class: "empty-chart", text: msg }));
}

// Keyboard access: each chart is focusable; ←/→ (Home/End) step through days and show the same tooltip.
function setKeyboard(container, n, show, hide) {
  container._kb = { n, show, hide, i: container._kb?.i ?? -1 };
  if (container._kbBound) return;
  container._kbBound = true;
  container.tabIndex = 0;
  container.addEventListener("keydown", (e) => {
    const kb = container._kb;
    if (!kb || !kb.n) return;
    const map = { ArrowRight: 1, ArrowLeft: -1 };
    let i = kb.i;
    if (e.key in map) i = i < 0 ? (map[e.key] > 0 ? 0 : kb.n - 1) : Math.max(0, Math.min(kb.n - 1, i + map[e.key]));
    else if (e.key === "Home") i = 0;
    else if (e.key === "End") i = kb.n - 1;
    else if (e.key === "Escape") { kb.i = -1; kb.hide(); return; }
    else return;
    e.preventDefault();
    kb.i = i;
    kb.show(i);
  });
  container.addEventListener("blur", () => { container._kb.i = -1; container._kb.hide(); });
}
function tipAt(node) { // synthetic pointer position at the top-centre of a mark
  const r = node.getBoundingClientRect();
  return { clientX: r.left + r.width / 2, clientY: r.top + 12 };
}

function registerChart(container, render) {
  state.charts = state.charts.filter((c) => c.el !== container);
  state.charts.push({ el: container, render });
  render();
}

// Bars: series = [{key,label,color}], stacked bottom-up in series order.
function barChart(container, data, series) {
  registerChart(container, () => {
    const totals = data.map((d) => series.reduce((s, sr) => s + (d[sr.key] || 0), 0));
    const f = frame(container, data, Math.max(0, ...totals));
    const bw = Math.max(2, Math.min(28, f.band - 2)); // 2px surface gap between adjacent bars
    const gap = 2; // between stacked segments
    const hits = [];
    const showBar = (i, evt) => {
      hits.forEach((hr, k) => hr.setAttribute("class", k === i ? "hit bar-hover" : "hit"));
      const d = data[i];
      const rows = series.map((s) => [s.color, s.label, num(d[s.key] || 0)]);
      if (series.length > 1) rows.push([null, "Total", num(totals[i])]);
      showTip(evt || tipAt(hits[i]), dayLabel(d.day), rows);
    };
    const hideBars = () => { hits.forEach((hr) => hr.setAttribute("class", "hit")); hideTip(); };
    data.forEach((d, i) => {
      const x = f.cx(i) - bw / 2;
      let top = f.baseY;
      const nonzero = series.filter((s) => (d[s.key] || 0) > 0);
      series.forEach((s) => {
        const v = d[s.key] || 0;
        if (v <= 0) return;
        const isTop = s === nonzero[nonzero.length - 1];
        const h = Math.max(1, f.baseY - f.y(v));
        if (top !== f.baseY) top -= gap;
        const yTop = top - h;
        const attrs = { fill: s.color };
        const shape = isTop
          ? svg("path", { ...attrs, d: topRoundedPath(x, yTop, bw, h) })
          : svg("rect", { ...attrs, x, y: yTop, width: bw, height: h });
        f.root.append(shape);
        top = yTop;
      });
      // hit target: full band height, wider than the mark
      const hover = svg("rect", { class: "hit", x: f.m.l + f.band * i, y: f.m.t, width: f.band, height: f.ph });
      hover.addEventListener("mouseenter", (e) => showBar(i, e));
      hover.addEventListener("mousemove", moveTip);
      hover.addEventListener("mouseleave", hideBars);
      hits.push(hover);
      f.root.append(hover);
    });
    setKeyboard(container, data.length, (i) => showBar(i), hideBars);
    f.root.append(svg("line", { class: "base", x1: f.m.l, x2: f.W - f.m.r, y1: f.baseY, y2: f.baseY }));
    if (totals.every((t) => t === 0)) emptyOverlay(container);
  });
}

function lineChart(container, data, key, label, color) {
  registerChart(container, () => {
    const vals = data.map((d) => d[key] || 0);
    const f = frame(container, data, Math.max(0, ...vals));
    f.root.append(svg("line", { class: "base", x1: f.m.l, x2: f.W - f.m.r, y1: f.baseY, y2: f.baseY }));
    if (data.length) {
      const d = vals.map((v, i) => `${i ? "L" : "M"}${f.cx(i)},${f.y(v)}`).join("");
      f.root.append(svg("path", { d, fill: "none", stroke: color, "stroke-width": 2,
        "stroke-linejoin": "round", "stroke-linecap": "round" }));
      if (data.length === 1) f.root.append(svg("circle", { class: "dot", cx: f.cx(0), cy: f.y(vals[0]), r: 4, fill: color }));
    }
    const xhair = svg("line", { class: "xhair hidden", y1: f.m.t, y2: f.baseY });
    const dot = svg("circle", { class: "dot hidden", r: 5, fill: color });
    f.root.append(xhair, dot);
    const overlay = svg("rect", { class: "hit", x: f.m.l, y: f.m.t, width: f.pw, height: f.ph });
    const showPoint = (i, e) => {
      const x = f.cx(i);
      xhair.setAttribute("x1", x); xhair.setAttribute("x2", x);
      dot.setAttribute("cx", x); dot.setAttribute("cy", f.y(vals[i]));
      xhair.classList.remove("hidden"); dot.classList.remove("hidden");
      showTip(e || tipAt(dot), dayLabel(data[i].day), [[color, label, num(vals[i])]]);
    };
    const hidePoint = () => { xhair.classList.add("hidden"); dot.classList.add("hidden"); hideTip(); };
    const onMove = (e) => {
      if (!data.length) return;
      const r = f.root.getBoundingClientRect();
      const sx = ((e.clientX - r.left) / r.width) * f.W;
      showPoint(Math.max(0, Math.min(data.length - 1, Math.floor((sx - f.m.l) / f.band))), e);
    };
    overlay.addEventListener("mousemove", onMove);
    overlay.addEventListener("mouseenter", onMove);
    overlay.addEventListener("mouseleave", hidePoint);
    setKeyboard(container, data.length, (i) => showPoint(i), hidePoint);
    f.root.append(overlay);
    if (vals.every((v) => v === 0)) emptyOverlay(container);
  });
}

function seriesTable(container, data, cols) {
  const head = el("tr", {}, el("th", { text: "Day" }), ...cols.map((c) => el("th", { class: "num", text: c.label })));
  const rows = [...data].reverse().map((d) =>
    el("tr", {}, el("td", { text: dayLabel(d.day) }), ...cols.map((c) => el("td", { class: "num", text: num(d[c.key] || 0) }))));
  container.replaceChildren(el("table", { class: "tbl" }, el("thead", {}, head), el("tbody", {}, ...rows)));
}

function hbars(container, items, { labeler = (x) => x, empty = "Nothing yet" } = {}) {
  container.replaceChildren();
  const list = (items || []).filter((x) => x && x.n > 0);
  if (!list.length) { container.append(el("p", { class: "empty-note muted", text: empty })); return; }
  const max = Math.max(...list.map((x) => x.n));
  const total = list.reduce((s, x) => s + x.n, 0);
  const wrap = el("div", { class: "hbars" });
  for (const it of list) {
    const name = labeler(it.label || "—");
    const fill = el("div", { class: "fill" });
    fill.style.width = `${(it.n / max) * 100}%`;
    const row = el("div", { class: "hbar" },
      el("span", { class: "name", title: name, text: name }),
      el("div", { class: "track" }, fill),
      el("span", { class: "val", text: num(it.n) }));
    row.addEventListener("mouseenter", (e) => showTip(e, name, [[COLORS.s1, "Count", num(it.n)], [null, "Share", pct(it.n / total)]]));
    row.addEventListener("mousemove", moveTip);
    row.addEventListener("mouseleave", hideTip);
    wrap.append(row);
  }
  container.append(wrap);
}

// ---------------- tiles ----------------
function delta(cur, prev) {
  if (!prev && !cur) return el("span", { class: "muted", text: "no change" });
  if (!prev) return el("span", { class: "delta up", text: "▲ new" });
  const d = (cur - prev) / prev;
  if (Math.abs(d) < 0.005) return el("span", { class: "muted", text: "▬ flat" });
  return el("span", { class: `delta ${d > 0 ? "up" : "down"}`, text: `${d > 0 ? "▲" : "▼"} ${Math.abs(d * 100).toFixed(0)}%` });
}

function tile(label, value, unit, ...foot) {
  const v = el("p", { class: "value", text: value });
  if (unit) v.append(el("span", { class: "unit", text: unit }));
  return el("div", { class: "tile" }, el("p", { class: "label", text: label }), v,
    foot.length ? el("p", { class: "foot" }, ...foot) : null);
}

function renderTiles(s) {
  const u = s.users, d = s.downloads, lib = s.library, q = s.queue;
  const range = `${s.days}d`;
  const vsPrev = ` vs previous ${s.days} days`;
  const bytes = fmtBytes(d.bytes_served);
  $("#tiles").replaceChildren(
    tile("Total users", num(u.total), null, `+${num(u.new)} in ${range} · `, delta(u.new, u.new_prev), vsPrev),
    tile("Active users", num(u.dau), "today", `WAU ${num(u.wau)} · MAU ${num(u.mau)} · stickiness ${pct(u.stickiness)}`),
    tile(`Downloads (${range})`, num(d.succeeded), null, `${num(d.failed)} failed · `, delta(d.succeeded, d.succeeded_prev), vsPrev),
    tile("Success rate", pct(d.success_rate, 1), null, `${num(d.succeeded + d.failed)} attempts in ${range}`),
    tile("Download time", fmtMs(d.median_ms), "median", `p95 ${fmtMs(d.p95_ms)}`),
    tile("Data served", bytes.v, bytes.u, `in ${range}`),
    tile("Videos in libraries", num(lib.videos), null, `${num(lib.libraries)} libraries · avg ${lib.avg_per_library || 0}`),
    tile("Queue now", num(q.active), "active", `${num(q.queued)} queued`),
    tile("Rate-limited hits", num(d.rate_limited), null, `returning users ${num(u.returning)} of ${num(u.active)} active`),
  );
}

// ---------------- users table (server-paged & searched; sorting applies to the current page) ----------------
function renderUsers() {
  const { key, dir } = state.sort;
  const rows = [...state.users].sort((a, b) => {
    let x = a[key], y = b[key];
    if (key === "providers") { x = x.join(","); y = y.join(","); }
    if (x == null) x = typeof y === "number" ? -1 : "";
    if (y == null) y = typeof x === "number" ? -1 : "";
    const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
    return dir === "asc" ? c : -c;
  });
  const total = state.usersTotal;
  const from = total ? state.usersOffset + 1 : 0;
  const to = state.usersOffset + state.users.length;
  $("#users-count").textContent = total ? `(${num(total)}${state.query ? " matching" : ""})` : "";
  $("#users-range").textContent = total ? `Showing ${num(from)}–${num(to)} of ${num(total)}` : "";
  $("#users-prev").disabled = state.usersOffset <= 0;
  $("#users-next").disabled = to >= total;
  $("#users-pager").classList.toggle("hidden", total <= USERS_PAGE && state.usersOffset === 0);
  $("#users-table tbody").replaceChildren(...rows.map((u) =>
    el("tr", {},
      el("td", { text: u.name || "—" }),
      el("td", {}, ...u.providers.filter(Boolean).map((p) => el("span", { class: "badge", text: provLabel(p) }))),
      el("td", { text: fmtDateTime(u.created_at) }),
      el("td", { text: relDay(u.last_active) }),
      el("td", { class: "num", text: num(u.videos) }),
      el("td", { class: "num", text: num(u.downloads) }))));
  $("#users-empty").classList.toggle("hidden", rows.length > 0);
  $("#users-empty").textContent = state.query ? "No users match your search." : "No users yet.";
  document.querySelectorAll("#users-table th").forEach((th) => {
    const on = th.dataset.key === key;
    th.classList.toggle("sorted", on);
    th.classList.toggle("asc", on && dir === "asc");
    th.classList.toggle("desc", on && dir === "desc");
    th.setAttribute("aria-sort", on ? (dir === "asc" ? "ascending" : "descending") : "none");
  });
}

async function loadUsers() {
  const q = encodeURIComponent(state.query);
  const res = await api(`/api/admin/users?limit=${USERS_PAGE}&offset=${state.usersOffset}&q=${q}`);
  state.users = res.users || [];
  state.usersTotal = res.total || 0;
  if (!state.users.length && state.usersOffset > 0 && state.usersTotal > 0) { // page vanished (e.g. deletions)
    state.usersOffset = Math.max(0, Math.floor((state.usersTotal - 1) / USERS_PAGE) * USERS_PAGE);
    return loadUsers();
  }
  renderUsers();
}

// ---------------- render all ----------------
function render() {
  const s = state.stats;
  const days = s.series.downloads;
  $("#range-label").textContent = days.length ? `${dayLabel(days[0].day)} – ${dayLabel(days[days.length - 1].day)} (UTC)` : "";
  renderTiles(s);

  barChart($("#chart-downloads"), s.series.downloads, [
    { key: "ok", label: "Succeeded", color: COLORS.s1 },
    { key: "failed", label: "Failed", color: COLORS.s2 },
  ]);
  seriesTable($("#table-downloads"), s.series.downloads, [{ key: "ok", label: "Succeeded" }, { key: "failed", label: "Failed" }]);
  barChart($("#chart-signups"), s.series.signups, [{ key: "n", label: "Sign-ups", color: COLORS.s1 }]);
  seriesTable($("#table-signups"), s.series.signups, [{ key: "n", label: "Sign-ups" }]);
  lineChart($("#chart-active"), s.series.active, "n", "Active users", COLORS.s1);
  seriesTable($("#table-active"), s.series.active, [{ key: "n", label: "Active users" }]);

  const b = s.breakdowns;
  hbars($("#bd-providers"), b.providers, { labeler: provLabel, empty: "No sign-ins yet" });
  hbars($("#bd-logins"), b.logins, { labeler: provLabel, empty: "No logins in this range" });
  hbars($("#bd-errors"), b.errors, { empty: "No failures in this range 🎉" });
  hbars($("#bd-categories"), b.categories, { empty: "No saved videos yet" });
  hbars($("#bd-creators"), b.creators, { labeler: (x) => `@${x}`, empty: "No saved videos yet" });
}

function updateAgo() {
  if (!state.loadedAt) return;
  const s = Math.round((Date.now() - state.loadedAt) / 1000);
  $("#updated").textContent = s < 5 ? "updated just now" : s < 60 ? `updated ${s}s ago` : `updated ${Math.floor(s / 60)}m ago`;
}

function showDenied(me) {
  const ids = (me && me.admin_ids) || [];
  const box = $("#denied-ids");
  if (ids.length) {
    box.textContent = `ADMIN_ACCOUNTS=${ids.join(",")}`;
    $("#denied-help").textContent = "Your account isn't an admin. To make it one, add one of these IDs to ADMIN_ACCOUNTS in the server's environment (or .env), then restart:";
  } else {
    box.textContent = "ADMIN_ACCOUNTS=google:<your Google ID>";
  }
  $("#dash").classList.add("hidden");
  $("#denied").classList.remove("hidden");
  $("#refresh").classList.add("hidden");
}

async function load() {
  const btn = $("#refresh");
  btn.disabled = true;
  try {
    const [stats] = await Promise.all([api(`/api/admin/stats?days=${state.days}`), loadUsers()]);
    state.stats = stats;
    state.loadedAt = Date.now();
    $("#load-error").classList.add("hidden");
    $("#dash").classList.remove("hidden");
    render();
    updateAgo();
  } catch (e) {
    if (e.forbidden) return showDenied(state.me);
    if (e.message === "unauthorized") return;
    const err = $("#load-error");
    err.textContent = `Couldn't load analytics: ${e.message}`;
    err.classList.remove("hidden");
  } finally {
    btn.disabled = false;
  }
}

// ---------------- wiring ----------------
document.querySelectorAll(".seg button").forEach((b) => {
  b.addEventListener("click", () => {
    document.querySelectorAll(".seg button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    state.days = Number(b.dataset.days);
    load();
  });
});
$("#refresh").addEventListener("click", load);
let searchTimer;
$("#user-search").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.query = e.target.value.trim();
    state.usersOffset = 0;
    loadUsers().catch((err) => { if (err.forbidden) showDenied(); });
  }, 300);
});
$("#users-prev").addEventListener("click", () => {
  state.usersOffset = Math.max(0, state.usersOffset - USERS_PAGE);
  loadUsers().catch(() => {});
});
$("#users-next").addEventListener("click", () => {
  state.usersOffset += USERS_PAGE;
  loadUsers().catch(() => {});
});
document.querySelectorAll("#users-table th").forEach((th) => th.addEventListener("click", () => {
  const key = th.dataset.key;
  state.sort = { key, dir: state.sort.key === key && state.sort.dir === "desc" ? "asc" : "desc" };
  renderUsers();
}));

let resizeTimer;
const ro = new ResizeObserver(() => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => state.charts.forEach((c) => c.render()), 120);
});
document.querySelectorAll(".chart").forEach((c) => ro.observe(c));

// Re-read palette and redraw when the OS colour scheme flips.
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
  readColors();
  if (state.stats) render();
});

setInterval(updateAgo, 5000);
setInterval(() => { if (!document.hidden && state.stats) load(); }, REFRESH_MS);

(async function boot() {
  try {
    const me = await api("/api/me");
    state.me = me;
    if (!me.is_admin) return showDenied(me);
    await load();
  } catch (e) {
    if (e.forbidden) showDenied();
  }
})();
