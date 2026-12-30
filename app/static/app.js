"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

const state = {
  me: null, videos: [], categories: [], jobs: [],
  filter: "All", query: "", sort: "new", view: localStorage.getItem("iv:view") || "strips",
  favOnly: false, selecting: false, selected: new Set(), developing: new Set(), current: null,
};
const handled = new Set(JSON.parse(localStorage.getItem("iv:handled") || "[]"));
let pollTimer = null;

const ICONS = {
  google: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#4285F4" d="M23.5 12.3c0-.8-.1-1.6-.2-2.3H12v4.5h6.5a5.6 5.6 0 0 1-2.4 3.6v3h3.9c2.3-2.1 3.5-5.2 3.5-8.8z"/><path fill="#34A853" d="M12 24c3.2 0 6-1.1 8-2.9l-3.9-3c-1.1.7-2.5 1.2-4.1 1.2-3.1 0-5.8-2.1-6.7-5H1.3v3.1A12 12 0 0 0 12 24z"/><path fill="#FBBC05" d="M5.3 14.3a7.2 7.2 0 0 1 0-4.6V6.6h-4a12 12 0 0 0 0 10.8l4-3.1z"/><path fill="#EA4335" d="M12 4.8c1.8 0 3.3.6 4.6 1.8l3.4-3.4A12 12 0 0 0 1.3 6.6l4 3.1c.9-2.9 3.6-4.9 6.7-4.9z"/></svg>',
  facebook: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#1877F2" d="M24 12a12 12 0 1 0-13.9 11.9v-8.4H7.1V12h3V9.4c0-3 1.8-4.7 4.5-4.7 1.3 0 2.7.2 2.7.2v3h-1.5c-1.5 0-2 .9-2 1.9V12h3.4l-.5 3.5h-2.9v8.4A12 12 0 0 0 24 12z"/></svg>',
  x: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M18.2 2.3h3.4l-7.4 8.4 8.7 11.5h-6.8l-5.3-7-6.1 7H1.3l7.9-9L.9 2.3h7l4.8 6.3 5.5-6.3zm-1.2 17.9h1.9L7.1 4.2H5.1L17 20.2z"/></svg>',
  dev: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2" d="M8 7l-5 5 5 5M16 7l5 5-5 5"/></svg>',
};
const PROVIDER_NAMES = { google: "Google", facebook: "Facebook", x: "X", dev: "Dev user" };
// The server only ever sends a code; the words live here so nobody can put text on our page via a link.
const AUTH_ERRORS = {
  cancelled: "Sign-in was cancelled.",
  failed: "The sign-in provider didn't let us sign you in. Please try again.",
  expired: "That sign-in took too long and expired. Please try again.",
  other_browser: "Sign-in was started in a different browser or tab. Please start again here.",
  logged_out_linking: "You were signed out while linking an account. Sign in, then link it again.",
  already_linked: "That account is already linked to a different Insta Vault account.",
  provider_already_linked: "You already have an account from that provider linked. Remove it first to link a different one.",
};
const authErrorText = (code) => AUTH_ERRORS[code] || "Sign-in didn't work. Please try again.";

// ---------- utilities ----------
async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!res.ok) {
    let msg = `Something went wrong (${res.status}).`;
    try {
      const d = (await res.json()).detail;
      msg = Array.isArray(d) ? d.map((x) => x.msg).join("; ") : d || msg;
    } catch { /* not JSON */ }
    const err = new Error(msg);
    err.status = res.status;
    if (res.status === 401 && state.me) showSignin();
    throw err;
  }
  return res.json();
}

function toast(msg, kind = "") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $("#toasts").append(el);
  setTimeout(() => el.remove(), kind === "error" ? 7000 : 4000);
}

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat().filter((k) => k != null && k !== false));
  return el;
}

const LINK_RE = /(?:https?:\/\/)?(?:www\.|m\.)?(?:instagram\.com|instagr\.am)\/[^\s"'<>]+/gi;
const extractLinks = (text) => [...new Set((text || "").match(LINK_RE) || [])];

function fmtDur(s) {
  if (!s) return "";
  s = Math.round(s);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}
function fmtTotal(s) {
  const m = Math.round(s / 60);
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
}
function parseUtc(s) { return s ? new Date(s.replace(" ", "T") + (s.length > 10 ? "Z" : "T00:00:00Z")) : null; }
function fmtDate(s) {
  const d = parseUtc(s);
  return d && !isNaN(d) ? d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" }) : "";
}
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
function markHandled(id) {
  // Re-read first so two open tabs don't both auto-download the same file.
  JSON.parse(localStorage.getItem("iv:handled") || "[]").forEach((x) => handled.add(x));
  handled.add(id);
  localStorage.setItem("iv:handled", JSON.stringify([...handled].slice(-200)));
}
function isHandled(id) {
  if (handled.has(id)) return true;
  return JSON.parse(localStorage.getItem("iv:handled") || "[]").includes(id);
}

// ---------- sign in ----------
async function showSignin() {
  state.me = null;
  stopPolling();
  $("#app").classList.add("hidden");
  $("#signin").classList.remove("hidden");
  let providers = [];
  try { providers = await api("/api/auth/providers"); } catch { /* shown below */ }
  const box = $("#providers");
  box.replaceChildren();
  for (const p of providers) {
    const a = h("a", { class: `provider${p.id === "dev" ? " provider-dev" : ""}`, href: `/auth/${p.id}/start` });
    a.innerHTML = ICONS[p.id] || "";
    a.append(p.id === "dev" ? "Continue as dev user (local only)" : `Continue with ${p.label}`);
    box.append(a);
  }
  if (!providers.length) {
    box.append(h("p", { class: "signin-note", text:
      "No sign-in methods are set up yet. Add Google, Facebook or X keys to the .env file (see README), or set DEV_LOGIN=1 to try it locally." }));
  }
}

// ---------- app ----------
async function showApp(me) {
  state.me = me;
  $("#signin").classList.add("hidden");
  $("#app").classList.remove("hidden");
  const btn = $("#avatar");
  btn.replaceChildren(me.avatar_url ? h("img", { src: me.avatar_url, alt: "" }) : (me.name || "?").slice(0, 1).toUpperCase());
  $("#menu-name").textContent = me.name;
  $("#menu-sub").textContent = me.identities.map((i) => PROVIDER_NAMES[i.provider] || i.provider).join(" · ");
  $("#menu-admin").classList.toggle("hidden", !me.is_admin);
  applyView();
  await Promise.all([refreshLibrary(), refreshJobs()]);
  const pending = sessionStorage.getItem("iv:pending");
  if (pending) {
    sessionStorage.removeItem("iv:pending");
    prefillLinks(JSON.parse(pending));
  }
}

async function refreshLibrary() {
  [state.videos, state.categories] = await Promise.all([api("/api/videos"), api("/api/categories")]);
  const ids = new Set(state.videos.map((v) => v.id));
  state.selected.forEach((id) => ids.has(id) || state.selected.delete(id));
  const keep = (sel) => (sel.value && sel.value !== "__new" ? sel.value : "");
  const intake = $("#intake-category"), bulkSel = $("#bulk-category");
  const iv = keep(intake), bv = keep(bulkSel);
  fillCategorySelect(intake, iv, "Auto category", iv || undefined);
  fillCategorySelect(bulkSel, bv, "Move to…", bv || undefined);
  renderLibrary();
}

function fillCategorySelect(sel, value, placeholder, extra) {
  const cats = extra && !state.categories.includes(extra) ? [...state.categories, extra] : state.categories;
  sel.replaceChildren(
    ...(placeholder ? [new Option(placeholder, "")] : []),
    ...cats.map((c) => new Option(c, c, false, c === value)),
    new Option("+ New category…", "__new"),
  );
  sel.value = value || "";
}

function askNewCategory(sel, fallback) {
  const name = (prompt("Name the new category") || "").trim().slice(0, 40);
  if (!name) { sel.value = fallback || ""; return null; }
  if (!state.categories.includes(name)) state.categories.splice(state.categories.length - 1, 0, name);
  fillCategorySelect(sel, name, sel.options[0]?.value === "" ? sel.options[0].text : null);
  return name;
}

// ---------- downloads ----------
async function submitLinks(urls, category) {
  if (!urls.length) { toast("That doesn't contain an Instagram link.", "error"); return; }
  const btn = $("#intake-btn");
  btn.disabled = true;
  try {
    const jobs = await api("/api/jobs", { method: "POST", body: { urls, category: category || null } });
    const now = Date.now() / 1000;
    const byId = new Map(state.jobs.map((j) => [j.id, j]));
    jobs.forEach((j) => byId.set(j.id, j.status === "error" ? { ...j, local: true, created: j.created || now } : j));
    state.jobs = [...byId.values()].sort((a, b) => b.created - a.created);
    renderQueue();
    startPolling();
    return true;
  } catch (err) {
    toast(err.message, "error");
    return false;
  } finally {
    btn.disabled = false;
  }
}

$("#intake").addEventListener("submit", async (e) => {
  e.preventDefault();
  const links = extractLinks($("#links").value);
  if (await submitLinks(links, $("#intake-category").value)) {
    $("#links").value = "";
    autoGrow();
  }
});
const autoGrow = () => {
  const t = $("#links");
  t.style.height = "auto";
  t.style.height = `${Math.min(t.scrollHeight + 2, 200)}px`;
};
$("#links").addEventListener("input", autoGrow);
$("#links").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#intake").requestSubmit(); }
});
$("#intake-category").addEventListener("change", (e) => {
  if (e.target.value === "__new") askNewCategory(e.target, "");
});

document.addEventListener("paste", (e) => {
  if (!state.me || e.target.closest("input, textarea, [contenteditable]")) return;
  const links = extractLinks(e.clipboardData?.getData("text"));
  if (links.length) { e.preventDefault(); submitLinks(links, $("#intake-category").value); }
});

function triggerFileDownload(url) {
  const a = h("a", { href: url, download: "" });
  document.body.append(a);
  a.click();
  // The browser fetches the file in the background; re-check so the status flips to "Saved".
  [2500, 8000, 20000].forEach((ms) => setTimeout(refreshJobs, ms));
  a.remove();
}

const ACTIVE = new Set(["queued", "downloading", "processing"]);
function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(refreshJobs, 900);
}
function stopPolling() { clearInterval(pollTimer); pollTimer = null; }

async function refreshJobs() {
  let jobs;
  try { jobs = await api("/api/jobs"); } catch { return; }
  let finished = false;
  for (const j of jobs) {
    if (j.status === "done" && j.file_url && !isHandled(j.id)) {
      markHandled(j.id);
      triggerFileDownload(j.file_url);
      if (j.video) state.developing.add(j.video.id);
      finished = true;
    } else if (j.status === "error" && !isHandled(j.id)) {
      markHandled(j.id);
    }
  }
  // Errors for links that never became jobs exist only in this tab; keep them until dismissed.
  const serverIds = new Set(jobs.map((j) => j.id));
  const localOnly = state.jobs.filter((j) => j.local && !serverIds.has(j.id));
  state.jobs = [...jobs, ...localOnly].sort((a, b) => b.created - a.created);
  renderQueue();
  if (!jobs.some((j) => ACTIVE.has(j.status))) stopPolling();
  else startPolling();
  if (finished) await refreshLibrary();
}

function jobLabel(j) {
  if (j.video) return j.video.title || "Instagram video";
  return j.url.replace(/^https?:\/\/(www\.)?/, "");
}

function renderQueue() {
  const box = $("#queue");
  box.replaceChildren(...state.jobs.map((j) => {
    let stateText = "Waiting…";
    let stateClass = "job-state";
    if (j.status === "downloading") stateText = `Downloading · ${Math.round((j.progress || 0) * 100)}%`;
    else if (j.status === "processing") stateText = "Preparing file…";
    else if (j.status === "error") { stateText = j.error || "Download failed."; stateClass += " error"; }
    else if (j.status === "done") {
      stateText = j.file_url ? `Sending to your downloads · filed under ${j.video?.category}` : `Saved to your downloads · filed under ${j.video?.category}`;
      stateClass += " done";
    }
    const actions = h("div", { class: "job-actions" });
    if (j.status === "done" && j.file_url) {
      actions.append(h("button", { class: "btn btn-small", text: "Save again", onclick: () => triggerFileDownload(j.file_url) }));
    }
    if (j.status === "error" && !/doesn't look like|paste an instagram/i.test(j.error || "")) {
      actions.append(h("button", { class: "btn btn-small", text: "Try again", onclick: () => submitLinks([j.url]) }));
    }
    if (!ACTIVE.has(j.status)) {
      actions.append(h("button", { class: "btn btn-small", text: "Dismiss", "aria-label": `Dismiss ${jobLabel(j)}`,
        onclick: async () => {
          if (!j.local) await api(`/api/jobs/${j.id}`, { method: "DELETE" }).catch(() => {});
          state.jobs = state.jobs.filter((x) => x.id !== j.id);
          renderQueue();
        } }));
    }
    const meter = h("div", { class: "meter" }, h("i"));
    meter.firstChild.style.width = `${j.status === "done" ? 100 : Math.round((j.progress || 0) * 100)}%`;
    return h("div", { class: "job" },
      h("div", { class: "job-title", text: jobLabel(j), title: j.url }),
      actions,
      ACTIVE.has(j.status) ? meter : h("div", { class: stateClass, text: stateText }),
      ACTIVE.has(j.status) ? h("div", { class: stateClass, text: stateText }) : null);
  }));
}

// ---------- library ----------
function visibleVideos() {
  const q = state.query.toLowerCase().replace(/^#/, "");
  let list = state.videos.filter((v) => {
    if (state.favOnly && !v.favorite) return false;
    if (!q) return true;
    return [v.title, v.uploader, v.uploader_name, v.caption, v.note, v.hashtags.join(" ")].join(" ").toLowerCase().includes(q);
  });
  const by = {
    new: (a, b) => (b.downloaded_at || "").localeCompare(a.downloaded_at || "") || b.id - a.id,
    old: (a, b) => (a.downloaded_at || "").localeCompare(b.downloaded_at || "") || a.id - b.id,
    posted: (a, b) => (b.posted_at || "").localeCompare(a.posted_at || ""),
    long: (a, b) => (b.duration || 0) - (a.duration || 0),
    creator: (a, b) => (a.uploader || "~").localeCompare(b.uploader || "~") || (b.downloaded_at || "").localeCompare(a.downloaded_at || ""),
  }[state.sort];
  return list.sort(by);
}

function buildFrame(v, index) {
  const img = h("div", { class: `frame-img${v.thumb_url ? "" : " noimg"}` },
    v.thumb_url ? h("img", { src: v.thumb_url, alt: "", loading: "lazy" }) : null,
    v.favorite ? h("span", { class: "fav-mark", "aria-hidden": "true", text: "★" }) : null,
    h("span", { class: "check", "aria-hidden": "true" }));
  const frame = h("button", {
    class: `frame${state.developing.has(v.id) ? " developing" : ""}${state.selected.has(v.id) ? " selected" : ""}`,
    "aria-label": `${v.title || "Untitled"}${v.uploader ? ` by @${v.uploader}` : v.uploader_name ? ` by ${v.uploader_name}` : ""}`,
    "aria-pressed": state.selecting ? String(state.selected.has(v.id)) : null,
    onclick: () => (state.selecting ? toggleSelect(v.id) : openDetail(v.id)),
  },
  img,
  h("span", { class: "edge" }, h("span", { text: `${String(index + 1).padStart(2, "0")} ▸` }), h("span", { text: fmtDur(v.duration) })),
  h("span", { class: "frame-title", text: v.title || "Untitled" }),
  h("span", { class: "frame-by", text: v.uploader ? `@${v.uploader}` : v.uploader_name || " ", title: v.uploader_name || null }));
  if (state.developing.has(v.id)) {
    frame.addEventListener("animationend", () => { state.developing.delete(v.id); frame.classList.remove("developing"); }, { once: true });
  }
  return frame;
}

function renderLibrary() {
  const vids = visibleVideos();
  const counts = {};
  vids.forEach((v) => (counts[v.category] = (counts[v.category] || 0) + 1));
  const cats = Object.keys(counts).sort((a, b) => (a === "Other") - (b === "Other") || counts[b] - counts[a] || a.localeCompare(b));
  if (state.filter !== "All" && !counts[state.filter]) state.filter = "All";

  // summary line describes what's on screen
  const shown = state.filter === "All" ? vids : vids.filter((v) => v.category === state.filter);
  const creators = new Set(shown.map((v) => v.uploader).filter(Boolean)).size;
  const total = shown.reduce((s, v) => s + (v.duration || 0), 0);
  $("#summary").textContent = state.videos.length
    ? [plural(shown.length, "video"), total ? fmtTotal(total) : null, creators ? plural(creators, "creator") : null].filter(Boolean).join(" · ")
    : "";

  const chip = (name, n) => h("button", { class: "chip", "aria-pressed": String(state.filter === name),
    onclick: () => { state.filter = name; renderLibrary(); } }, name, h("b", { text: n }));
  $("#chips").replaceChildren(...(state.videos.length ? [chip("All", vids.length), ...cats.map((c) => chip(c, counts[c]))] : []));

  const lib = $("#library");
  lib.classList.toggle("sheet", state.view === "sheet" || state.filter !== "All");
  lib.classList.toggle("selecting", state.selecting);
  const sections = state.filter === "All" ? cats : [state.filter];
  lib.replaceChildren(...sections.map((c) => {
    const items = vids.filter((v) => v.category === c);
    const asStrip = state.view === "strips" && state.filter === "All";
    return h("section", { class: "strip-section", "aria-label": c },
      h("div", { class: "strip-head" },
        h("h2", { text: c }), h("span", { class: "count", text: plural(items.length, "video") }),
        asStrip && items.length > 4
          ? h("button", { class: "btn-link see-all", text: `See all ${items.length}`, onclick: () => { state.filter = c; renderLibrary(); window.scrollTo({ top: 0 }); } })
          : state.filter !== "All" ? h("button", { class: "btn-link see-all", text: "Back to all", onclick: () => { state.filter = "All"; renderLibrary(); } }) : null),
      h("div", { class: "film" }, h("div", { class: "frames" }, items.map(buildFrame))));
  }));

  const empty = $("#empty");
  empty.classList.toggle("hidden", vids.length > 0);
  if (!state.videos.length) {
    $("#empty-title").textContent = "Nothing saved yet";
    $("#empty-text").textContent = "Paste an Instagram reel link above to save your first video.";
  } else if (!vids.length) {
    $("#empty-title").textContent = "No matches";
    $("#empty-text").textContent = state.favOnly ? "No favorites match. Turn off ★ Favorites to see everything." : "Nothing matches that search. Try a creator name or a #tag.";
  }
  renderBulkbar();
}

$("#search").addEventListener("input", (e) => { state.query = e.target.value.trim(); renderLibrary(); });
$("#sort").addEventListener("change", (e) => { state.sort = e.target.value; renderLibrary(); });
$("#fav-toggle").addEventListener("click", (e) => {
  state.favOnly = !state.favOnly;
  e.currentTarget.setAttribute("aria-pressed", String(state.favOnly));
  renderLibrary();
});
function applyView() {
  $$("[data-view]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === state.view)));
}
$$("[data-view]").forEach((b) => b.addEventListener("click", () => {
  state.view = b.dataset.view;
  localStorage.setItem("iv:view", state.view);
  applyView();
  renderLibrary();
}));

// ---------- selection ----------
function setSelecting(on) {
  state.selecting = on;
  if (!on) state.selected.clear();
  $("#select-toggle").setAttribute("aria-pressed", String(on));
  renderLibrary();
}
function toggleSelect(id) {
  state.selected.has(id) ? state.selected.delete(id) : state.selected.add(id);
  renderLibrary();
}
function renderBulkbar() {
  $("#bulkbar").classList.toggle("hidden", !state.selecting);
  $("#bulk-count").textContent = state.selected.size ? `${state.selected.size} selected` : "Tap videos to select";
  $$("#bulkbar [data-bulk]").forEach((b) => { if (b.dataset.bulk !== "cancel") b.disabled = !state.selected.size; });
}
$("#select-toggle").addEventListener("click", () => setSelecting(!state.selecting));
$("#bulk-category").addEventListener("change", (e) => { if (e.target.value === "__new") askNewCategory(e.target, ""); });
$$("#bulkbar [data-bulk]").forEach((b) => b.addEventListener("click", async () => {
  const action = b.dataset.bulk;
  if (action === "cancel") return setSelecting(false);
  const ids = [...state.selected];
  const body = { ids, action };
  if (action === "move") {
    body.category = $("#bulk-category").value;
    if (!body.category) return toast("Pick a category to move them to.", "error");
  }
  if (action === "delete" && !confirm(`Remove ${plural(ids.length, "video")} from your library? Files already on your device stay there.`)) return;
  try {
    const r = await api("/api/videos/bulk", { method: "POST", body });
    toast({ move: `Moved ${plural(r.count, "video")} to ${body.category}`, favorite: `Added ${plural(r.count, "video")} to favorites`, delete: `Removed ${plural(r.count, "video")}` }[action]);
    state.selected.clear();
    await refreshLibrary();
  } catch (err) { toast(err.message, "error"); }
}));

// ---------- detail ----------
function creatorText(v) {
  const name = (v.uploader_name || "").trim();
  if (name && v.uploader && name.toLowerCase() !== v.uploader.toLowerCase()) return `${name} (@${v.uploader})`;
  return v.uploader ? `@${v.uploader}` : name || null;
}
function openDetail(id) {
  const v = state.videos.find((x) => x.id === id);
  if (!v) return;
  state.current = v;
  const img = $("#detail-img");
  img.className = `frame-img${v.thumb_url ? "" : " noimg"}`;
  img.replaceChildren(v.thumb_url ? h("img", { src: v.thumb_url, alt: "" }) : "");
  $("#detail-title").textContent = v.title || "Untitled";
  $("#detail-facts").replaceChildren(...[
    creatorText(v), v.duration && fmtDur(v.duration),
    v.posted_at && `Posted ${fmtDate(v.posted_at)}`, `Saved ${fmtDate(v.downloaded_at)}`,
  ].filter(Boolean).map((t) => h("span", { text: t })));
  $("#detail-tags").replaceChildren(...v.hashtags.map((t) => h("button", { class: "tag", text: `#${t}`,
    onclick: () => { $("#search").value = `#${t}`; state.query = `#${t}`; $("#detail").close(); renderLibrary(); } })));
  $("#detail-caption").textContent = v.caption || "";
  fillCategorySelect($("#detail-category"), v.category, null, v.category);
  $("#detail-note").value = v.note || "";
  $("#detail-fav").textContent = v.favorite ? "★ In favorites" : "☆ Add to favorites";
  $("#detail-open").href = v.source_url;
  $("#detail").showModal();
}

async function patchCurrent(body, msg) {
  const v = state.current;
  try {
    const updated = await api(`/api/videos/${v.id}`, { method: "PATCH", body });
    Object.assign(v, updated);
    state.current = v;
    if (msg) toast(msg);
    renderLibrary();
  } catch (err) { toast(err.message, "error"); }
}
$("#detail-category").addEventListener("change", (e) => {
  let value = e.target.value;
  if (value === "__new") value = askNewCategory(e.target, state.current.category);
  if (value && value !== state.current.category) patchCurrent({ category: value }, `Moved to ${value}`);
});
$("#detail-note").addEventListener("change", (e) => patchCurrent({ note: e.target.value }, "Note saved"));
$("#detail-fav").addEventListener("click", async () => {
  await patchCurrent({ favorite: !state.current.favorite });
  $("#detail-fav").textContent = state.current.favorite ? "★ In favorites" : "☆ Add to favorites";
});
$("#detail-redl").addEventListener("click", () => {
  submitLinks([state.current.source_url], state.current.category);
  $("#detail").close();
});
$("#detail-del").addEventListener("click", async () => {
  if (!confirm("Remove this video from your library? The file on your device stays.")) return;
  try {
    await api(`/api/videos/${state.current.id}`, { method: "DELETE" });
  } catch (err) {
    toast(`Couldn't remove it: ${err.message}`, "error");
    return;
  }
  $("#detail").close();
  toast("Removed from your library");
  refreshLibrary();
});

// ---------- settings ----------
async function openSettings() {
  const me = (state.me = await api("/api/me"));
  const linkedProviders = new Set(me.identities.map((i) => i.provider));
  const only = me.identities.length < 2;
  const iconSpan = (id) => {
    const icon = h("span", { "aria-hidden": "true", class: "provider-icon" });
    icon.innerHTML = ICONS[id] || ""; // constant SVG markup only
    return icon;
  };
  const rows = me.identities.map((i) => {
    const label = PROVIDER_NAMES[i.provider] || i.provider;
    const who = i.handle ? `@${i.handle}` : i.email || i.display_name || "Linked";
    return h("div", { class: "list-row" }, iconSpan(i.provider),
      h("span", { class: "grow" }, h("strong", { text: label }), " ", h("span", { class: "muted", text: who })),
      h("button", { class: "btn btn-small", text: "Remove", disabled: only,
        "aria-label": `Remove ${label} sign-in ${who}`,
        title: only ? "Link another sign-in method first" : null,
        onclick: async () => {
          try { await api(`/api/identities/${i.id}`, { method: "DELETE" }); toast(`Removed ${label} sign-in`); openSettings(); }
          catch (err) { toast(err.message, "error"); }
        } }));
  });
  for (const p of me.providers) {
    if (p.id === "dev" || linkedProviders.has(p.id)) continue;
    rows.push(h("div", { class: "list-row" }, iconSpan(p.id),
      h("span", { class: "grow" }, h("strong", { text: p.label }), " ", h("span", { class: "muted", text: "Not linked" })),
      h("a", { class: "btn btn-small", href: `/auth/${p.id}/start?link=1`, text: "Link", "aria-label": `Link ${p.label}` })));
  }
  $("#identities").replaceChildren(...rows);


  $("#legacy-section").classList.toggle("hidden", !me.legacy_import_available);

  const counts = {};
  state.videos.forEach((v) => (counts[v.category] = (counts[v.category] || 0) + 1));
  const used = Object.keys(counts).sort((a, b) => a.localeCompare(b));
  $("#cat-list").replaceChildren(...(used.length ? used.map((c) => {
    const input = h("input", { value: c, "aria-label": `Rename ${c}`, maxlength: "40" });
    return h("form", { class: "list-row", onsubmit: async (e) => {
      e.preventDefault();
      const name = input.value.trim();
      if (!name || name === c) return;
      try {
        await api("/api/categories/rename", { method: "POST", body: { old: c, new: name } });
      } catch (err) { toast(err.message, "error"); return; }
      toast(`Renamed ${c} to ${name}`);
      await refreshLibrary();
      openSettings();
    } },
    input, h("span", { class: "mono muted", text: counts[c] }),
    h("button", { class: "btn btn-small", type: "submit", text: "Rename" }),
    c === "Other" ? null : h("button", { class: "btn btn-small", type: "button", text: "Delete", onclick: async () => {
      if (!confirm(`Delete ${c}? Its ${plural(counts[c], "video")} move to Other.`)) return;
      try {
        await api("/api/categories/delete", { method: "POST", body: { name: c } });
      } catch (err) { toast(err.message, "error"); return; }
      toast(`Deleted ${c}`);
      await refreshLibrary();
      openSettings();
    } }));
  }) : [h("p", { text: "Categories appear here once you save videos." })]));

  $("#bookmarklet").href =
    `javascript:(()=>{location.href=${JSON.stringify(location.origin + "/?url=")}+encodeURIComponent(location.href)})()`;
  if (!$("#settings").open) $("#settings").showModal();
}

$("#bookmarklet").addEventListener("click", (e) => { e.preventDefault(); toast("Drag this button to your bookmarks bar."); });

$("#legacy-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const r = await api("/api/legacy/claim", { method: "POST", body: { username: $("#legacy-user").value.trim(), password: $("#legacy-pass").value } });
    $("#legacy-pass").value = "";
    toast(`Moved ${plural(r.moved, "video")} into this account`);
    await refreshLibrary();
    openSettings();
  } catch (err) { toast(err.message, "error"); }
});

$("#delete-account").addEventListener("click", async () => {
  const typed = prompt('This permanently deletes your library, thumbnails and sign-in links. Type "delete" to confirm.');
  if ((typed || "").trim().toLowerCase() !== "delete") return;
  try { await api("/api/me", { method: "DELETE" }); }
  catch (err) { toast(err.message, "error"); return; }
  $("#settings").close();
  showSignin();
  toast("Your account and library were deleted.");
});

// ---------- menu, dialogs, keyboard ----------
const menu = $("#menu");
const menuItems = () => $$("#menu [role=menuitem]").filter((x) => !x.classList.contains("hidden"));
function setMenu(open, { focus = false, restore = false } = {}) {
  const wasOpen = !menu.classList.contains("hidden");
  menu.classList.toggle("hidden", !open);
  $("#avatar").setAttribute("aria-expanded", String(open));
  if (open && focus) menuItems()[0]?.focus();
  if (!open && wasOpen && restore) $("#avatar").focus();
}
$("#avatar").addEventListener("click", (e) => {
  e.stopPropagation();
  setMenu(menu.classList.contains("hidden"), { focus: true });
});
$("#avatar").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") { e.preventDefault(); setMenu(true, { focus: true }); }
});
menu.addEventListener("keydown", (e) => {
  const items = menuItems();
  const i = items.indexOf(document.activeElement);
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    const n = items.length;
    items[(i + (e.key === "ArrowDown" ? 1 : -1) + n) % n]?.focus();
  } else if (e.key === "Home") { e.preventDefault(); items[0]?.focus(); }
  else if (e.key === "End") { e.preventDefault(); items[items.length - 1]?.focus(); }
  else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); setMenu(false, { restore: true }); }
  else if (e.key === "Tab") setMenu(false);
});
menu.addEventListener("focusout", (e) => { if (!menu.contains(e.relatedTarget) && e.relatedTarget !== $("#avatar")) setMenu(false); });
document.addEventListener("click", (e) => { if (!e.target.closest("#menu")) setMenu(false); });
$('[data-open="settings"]').addEventListener("click", () => { setMenu(false); openSettings().catch((e) => toast(e.message, "error")); });
$("#logout").addEventListener("click", async () => { await api("/api/logout", { method: "POST" }).catch(() => {}); showSignin(); });
$$("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));
$$("dialog").forEach((d) => d.addEventListener("click", (e) => { if (e.target === d) d.close(); }));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { if (state.selecting && !$("dialog[open]")) setSelecting(false); }
  if (e.key === "/" && state.me && !e.target.closest("input, textarea, select, dialog")) {
    e.preventDefault();
    $(".bar").classList.add("searching");
    $("#search").focus();
  }
});
$("#search").addEventListener("blur", () => { if (!$("#search").value) $(".bar").classList.remove("searching"); });
$("#search-btn").addEventListener("click", () => {
  $(".bar").classList.add("searching");
  $("#search").focus();
});
(function pasteHint() {
  const apple = /Mac|iPhone|iPad|iPod/i.test(navigator.userAgentData?.platform || navigator.platform || navigator.userAgent);
  $("#paste-mod").textContent = apple ? "⌘" : "Ctrl";
  const touchOnly = matchMedia("(hover: none)").matches;
  $("#paste-hint").classList.toggle("hidden", touchOnly);
})();

// ---------- boot ----------
function prefillLinks(links) {
  const box = $("#links");
  const existing = extractLinks(box.value);
  box.value = [...new Set([...existing, ...links])].join("\n");
  autoGrow();
  box.focus();
  toast("Links ready — press Download to save them.");
}

(async function boot() {
  const params = new URLSearchParams(location.search);
  const shared = extractLinks([params.get("url"), params.get("text"), params.get("title")].filter(Boolean).join(" "));
  const authError = params.get("auth_error");
  const linked = params.get("linked");
  if (authError) {
    const el = $("#signin-error");
    el.textContent = authErrorText(authError);
    el.classList.remove("hidden");
  }
  if ([...params.keys()].length) history.replaceState(null, "", "/");
  // Links shared into the app are only pre-filled; the user confirms with the Download button.
  if (shared.length) sessionStorage.setItem("iv:pending", JSON.stringify(shared));

  try {
    const me = await api("/api/me");
    await showApp(me);
    if (linked) toast(`${PROVIDER_NAMES[linked] || "Your account"} is now linked to your account.`);
    if (authError) toast(authErrorText(authError), "error");
  } catch {
    showSignin();
  }
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
})();
