const $ = (id) => document.getElementById(id);
const h = (tag, props = {}, ...kids) => {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...kids.filter((k) => k !== null && k !== undefined));
  return el;
};

let state = null, group = "active", view = "", formDirty = false, playlistsFor = null, timer = null;
const rows = new Map(), speed = new Map();

// --- talking to the server -------------------------------------------------------
async function api(path, method = "GET", body) {
  let resp;
  try {
    resp = await fetch(`/api/${path}`, {
      method, headers: { "X-Requested-With": "panel", ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch { throw new Error("Can’t reach the server. Uploads carry on without this page."); }
  const data = await resp.json().catch(() => ({}));
  if (resp.status === 401 && path !== "login") { showLogin(); throw new Error("Sign in again."); }
  if (!resp.ok) throw new Error(typeof data.detail === "string" ? data.detail : "That didn’t work. Check the values and try again.");
  return data;
}
let toastTimer;
function toast(text) { $("toast").textContent = text; clearTimeout(toastTimer); toastTimer = setTimeout(() => ($("toast").textContent = ""), 5000); }
async function act(button, work) {
  if (button) button.disabled = true;
  try { await work(); } catch (e) { toast(e.message); } finally { if (button) button.disabled = false; }
}

// --- wording ---------------------------------------------------------------------
const size = (n) => n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${Math.round(n / 1e6)} MB` : `${Math.max(1, Math.round(n / 1e3))} KB`;
const count = (n, word = "video") => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
const clock = (t) => new Date(t * 1000).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });
const duration = (s) => s < 90 ? `${Math.max(1, Math.round(s))} sec` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} hr`;
const addedText = (r) => {
  const parts = [r.added ? `${count(r.added)} added` : "Nothing new to add"];
  if (r.already) parts.push(`${r.already} already recorded`);
  if (r.duplicate) parts.push(`${r.duplicate} skipped as duplicates`);
  return parts.join(", ") + ".";
};

// --- queue -------------------------------------------------------------------------
function track(job) {
  const now = Date.now(), log = (speed.get(job.id) || []).filter((p) => now - p[0] < 45000);
  if (log.length && job.bytes_done < log.at(-1)[1]) log.length = 0;
  log.push([now, job.bytes_done]);
  speed.set(job.id, log);
  const [t0, b0] = log[0], rate = (job.bytes_done - b0) / ((now - t0) / 1000);
  return now - t0 > 3000 && rate > 0 ? rate : 0;
}

function stateText(job) {
  const where = job.source === "drive" ? "Google Drive" : "Google Photos";
  switch (job.status) {
    case "queued": {
      const wait = job.next_at - Date.now() / 1000;
      const parts = [job.attempts || job.error ? (wait > 1 ? `Retrying in ${duration(wait)}` : "Retrying now") : "Queued"];
      if (job.bytes_done && job.size) parts.push(`${Math.floor(100 * job.bytes_done / job.size)}% already sent`);
      return `${parts.join(", ")}. From ${where}${job.size ? `, ${size(job.size)}` : ""}.`;
    }
    case "processing": return "Processing on YouTube";
    case "completed": return `Completed ${clock(job.finished_at)}`;
    case "failed": return "Failed";
    case "skipped": return "Skipped";
  }
  const rate = track(job), sent = job.size ? `${size(job.bytes_done)} of ${size(job.size)}` : size(job.bytes_done);
  if (job.status === "streaming") return `Streaming from ${where}`;
  return `Uploading, ${sent}` + (rate ? `, ${size(rate)}/s` + (job.size ? `, ${duration((job.size - job.bytes_done) / rate)} left` : "") : "");
}

function film(job) {
  const total = job.size || 1;
  const cells = Math.max(6, Math.min(innerWidth < 600 ? 24 : 48, Math.ceil(total / state.chunk_bytes)));
  const at = (job.bytes_done / total) * cells;
  const strip = h("div", { className: "frames" });
  for (let i = 0; i < cells; i++) strip.append(h("i", { className: i + 1 <= at + 1e-6 ? "on" : i < at + 1 ? "now" : "" }));
  const el = h("div", { className: "film" }, strip);
  el.setAttribute("role", "progressbar");
  el.setAttribute("aria-label", `Upload progress for ${job.name}`);
  el.setAttribute("aria-valuenow", job.size ? Math.floor(100 * job.bytes_done / job.size) : 0);
  return el;
}

function actions(job) {
  if (["queued", "streaming", "uploading"].includes(job.status)) {
    return button("Cancel", "Cancel " + job.name, async () => {
      if (!confirm(`Cancel “${job.name}”? The original file isn’t touched.`)) return;
      await api(`jobs/${job.id}/cancel`, "POST"); await refresh();
    });
  }
  if (["failed", "skipped"].includes(job.status)) {
    return button("Retry", "Retry " + job.name, async () => {
      if ((job.final_sent || job.video_id) && !confirm("This video may already be on your channel. Upload it again anyway?")) return;
      await api(`jobs/${job.id}/retry`, "POST"); toast("Back in the queue."); await refresh();
    });
  }
  if (job.video_id) {
    return h("a", { href: `https://studio.youtube.com/video/${encodeURIComponent(job.video_id)}/edit`, target: "_blank", rel: "noopener", textContent: "Open in Studio" });
  }
  return null;
}
function button(text, label, run) {
  const b = h("button", { className: "link", type: "button", textContent: text });
  b.setAttribute("aria-label", label);
  b.onclick = () => act(b, run);
  return b;
}

function row(job) {
  const live = ["streaming", "uploading"].includes(job.status);
  const name = h("div", { className: "name", textContent: job.title || job.name });
  const status = h("div", { className: "state", textContent: stateText(job) });
  const why = job.error || job.note ? h("div", { className: `why${job.status === "failed" ? " bad" : ""}`, textContent: job.error || job.note }) : null;
  if (live) return h("li", { className: "job live" }, name, film(job), h("div", { className: "foot" }, status, actions(job)), why);
  return h("li", { className: `job ${job.status}` }, h("div", {}, name, status, why), actions(job));
}

function renderJobs() {
  const list = $("jobs"), keep = new Set();
  state.jobs.forEach((job, i) => {
    keep.add(job.id);
    const key = JSON.stringify(job) + (["uploading", "queued"].includes(job.status) ? Date.now() : "");
    let entry = rows.get(job.id);
    if (!entry || entry.key !== key) {
      const el = row(job);
      if (entry) {
        // Keep keyboard focus when a row is redrawn under the user.
        const focused = entry.el.contains(document.activeElement);
        entry.el.replaceWith(el);
        if (focused) el.querySelector("button, a")?.focus();
      }
      rows.set(job.id, entry = { key, el });
    }
    if (list.children[i] !== entry.el) list.insertBefore(entry.el, list.children[i] || null);
  });
  for (const [id, entry] of rows) if (!keep.has(id)) { entry.el.remove(); rows.delete(id); speed.delete(id); }

  const empty = $("empty");
  empty.hidden = state.jobs.length > 0;
  if (!empty.hidden) empty.replaceChildren(...emptyText());
}

function emptyText() {
  if (group === "done") return [h("p", { textContent: "Finished videos show up here." })];
  if (group === "problems") return [h("p", { textContent: "No failed or skipped videos." })];
  const { source, youtube } = state.accounts;
  const step = (done, text, href, link) => h("li", { className: done ? "done" : "" }, done ? `${text}: done` : h("a", { href, textContent: link }));
  return [
    h("p", { textContent: source.connected && youtube.connected ? "Nothing waiting. Add videos and the server takes it from there." : "Three steps, then you can close this page." }),
    ...(source.connected && youtube.connected ? [h("a", { href: "#add", textContent: "Add videos" })] : [h("ol", {},
      step(source.connected, "Drive and Photos", "#settings", "Connect Drive and Photos"),
      step(youtube.connected, "YouTube", "#settings", "Connect your YouTube channel"),
      step(false, "", "#add", "Add videos"))]),
  ];
}

// --- header, alerts --------------------------------------------------------------------
function renderHeader() {
  const c = state.counts, live = (c.streaming || 0) + (c.uploading || 0), waiting = c.queued || 0, { accounts, pause, settings } = state;
  const ready = accounts.source.connected && accounts.youtube.connected;
  const line = !ready ? "Connect your accounts to start"
    : live ? `Uploading ${count(live)}`
    : settings.paused && waiting ? "Paused"
    : pause && waiting ? `Waiting until ${clock(pause.until)}`
    : waiting ? `${count(waiting)} queued`
    : c.processing ? `YouTube is processing ${count(c.processing)}`
    : c.completed ? "All caught up" : "Ready for your first video";
  if ($("headline").textContent !== line) $("headline").textContent = line;
  document.title = live ? `${line} (${waiting} queued)` : "Cloud to YouTube";
  const bits = [];
  if (live && waiting) bits.push(`${waiting.toLocaleString()} more queued.`);
  if (ready && !live && waiting && !pause && !settings.paused && state.run_mode === "tick") bits.push("The next run starts within a few minutes.");
  if (ready) bits.push(`${state.uploads_today} of ${settings.daily_limit} uploads used today.`);
  $("subline").textContent = bits.join(" ");
}

let alertKey = "";
function renderAlerts() {
  const out = [], { accounts, pause, scan, settings } = state;
  const add = (text, bad, extra) => out.push({ text, bad, extra });
  if (accounts.source.broken) add("Google signed this app out of Drive and Photos. Connect again to carry on.", true, "settings");
  if (accounts.youtube.broken) add("Google signed this app out of YouTube. Connect again to carry on.", true, "settings");
  if (pause) add(`${pause.reason} The queue restarts by itself ${clock(pause.until)}.`, false, pause.own ? null : "resume");
  if (settings.paused) add("The queue is paused. Uploads already running will finish.");
  if (settings.watch && scan?.error) add(`Couldn’t check the watched folder: ${scan.error}`, true);
  if (JSON.stringify(out) === alertKey) return;
  alertKey = JSON.stringify(out);
  $("alerts").replaceChildren(...out.map(({ text, bad, extra }) => h("div", { className: `alert${bad ? " bad" : ""}` }, h("span", { textContent: text }),
    extra === "settings" ? h("a", { href: "#settings", textContent: "Go to accounts" })
      : extra === "resume" ? button("Try now", "Try uploading now", async () => { await api("resume", "POST"); await refresh(); }) : null)));
}

function renderControls() {
  const c = state.counts, s = state.settings, sum = (...k) => k.reduce((n, key) => n + (c[key] || 0), 0);
  const totals = { active: sum("queued", "streaming", "uploading", "processing"), done: sum("completed"), problems: sum("failed", "skipped") };
  document.querySelectorAll("[data-group]").forEach((b) => {
    b.setAttribute("aria-pressed", b.dataset.group === group);
    b.querySelector("span").textContent = totals[b.dataset.group] || "";
  });
  $("pause").textContent = s.paused ? "Resume queue" : "Pause queue";
  $("pause").hidden = group !== "active" || !(totals.active || s.paused);
  $("retry-all").hidden = group !== "problems" || !c.failed;

  const drive = state.accounts.source;
  $("watch-status").textContent = !drive.connected ? "Connect Drive in Settings first."
    : s.folder ? (s.watch ? `Watching “${s.folder.name}”. New videos are queued automatically.` + (state.scan ? ` Last checked ${clock(state.scan.at)}.` : "") : `“${s.folder.name}” is chosen but not being watched.`)
    : "Choose videos to upload, or a folder to watch.";
  $("browse").disabled = !drive.connected; $("photos").disabled = !drive.connected;
  $("scan-now").hidden = !s.folder; $("watch-toggle").hidden = !s.folder;
  $("watch-toggle").textContent = s.watch ? "Stop watching" : "Start watching";
}

// --- settings ----------------------------------------------------------------------------
let accountKey = "";
function renderSettings() {
  const { accounts, settings } = state;
  if (JSON.stringify(accounts) !== accountKey) {
    accountKey = JSON.stringify(accounts);
    const line = (kind, title, purpose) => {
      const a = accounts[kind];
      const missing = kind === "source" && a.connected ? [!a.drive && "Drive", !a.photos && "Photos"].filter(Boolean) : [];
      const text = a.broken ? "Signed out by Google. Connect again." : a.connected ? a.label + (missing.length ? `. No access to ${missing.join(" or ")}: connect again to allow it.` : "") : purpose;
      const go = h("button", { type: "button", className: a.connected ? "" : "primary", textContent: a.connected ? "Change" : "Connect" });
      go.setAttribute("aria-label", `${go.textContent} ${title}`);
      go.onclick = () => (location.href = `/oauth/start/${kind}`);
      return h("div", { className: "account" }, h("p", {}, h("strong", { textContent: title }), h("span", { textContent: text })),
        h("div", {}, a.connected ? button("Disconnect", `Disconnect ${title}`, async () => {
          if (confirm(`Disconnect ${title}? The queue stops until you connect again.`)) { await api(`disconnect/${kind}`, "POST"); await refresh(); }
        }) : null, " ", go));
    };
    $("accounts").replaceChildren(line("source", "Drive and Photos", "Where your videos are now."), line("youtube", "YouTube", "The channel to upload to."));
    $("move-hint").textContent = accounts.source.move ? "" : "Moving files needs DRIVE_MOVE_COMPLETED=true on the server, then connecting Drive again.";
    $("settings-form").elements.move_done.disabled = !accounts.source.move;
  }
  if (!formDirty) {
    for (const el of $("settings-form").elements) {
      if (!el.name) continue;
      if (el.type === "checkbox") el.checked = settings[el.name];
      else if (el.value !== String(settings[el.name])) el.value = settings[el.name];
    }
    preview();
  }
}
function preview() {
  const values = { name: "Beach day", filename: "Beach day.mp4", date: "2026-07-14", year: "2026" };
  $("title-preview").textContent = "Example: " + $("settings-form").elements.title.value.replace(/\{(name|filename|date|year)\}/g, (_, k) => values[k]).slice(0, 100);
}
async function loadPlaylists() {
  if (!state?.accounts.youtube.connected || playlistsFor === state.accounts.youtube.label) return;
  playlistsFor = state.accounts.youtube.label;
  const select = $("settings-form").elements.playlist, chosen = formDirty ? select.value : state.settings.playlist;
  try {
    const lists = await api("playlists");
    select.replaceChildren(new Option("None", ""), ...lists.map((p) => new Option(p.title, p.id)));
  } catch (e) { toast(`Couldn’t load playlists. ${e.message}`); playlistsFor = null; }
  if (chosen && ![...select.options].some((o) => o.value === chosen)) select.append(new Option("Current playlist", chosen));
  select.value = chosen;
}
$("settings-form").oninput = () => { formDirty = true; preview(); };
$("settings-form").onsubmit = (e) => {
  e.preventDefault();
  const body = {};
  for (const el of e.target.elements) if (el.name) body[el.name] = el.type === "checkbox" ? el.checked : ["concurrency", "daily_limit"].includes(el.name) ? Number(el.value) : el.value;
  act(e.submitter, async () => { await api("settings", "PUT", body); formDirty = false; toast("Settings saved."); await refresh(); });
};

// --- Drive browser ---------------------------------------------------------------------------
let trail = [], picked = new Set(), browseSeq = 0;
async function openFolder(next) {
  trail = next; picked = new Set();
  const here = trail.at(-1), seq = ++browseSeq, real = !["root", "shared"].includes(here.id);
  $("drive-title").textContent = here.name;
  const crumb = (text, go) => { const b = h("button", { className: "link", type: "button", textContent: text }); b.onclick = () => openFolder(go); return b; };
  $("crumbs").replaceChildren(...(trail.length > 1 ? [crumb(`Back to ${trail.at(-2).name}`, trail.slice(0, -1))]
    : [here.id === "root" ? crumb("Shared with me", [{ id: "shared", name: "Shared with me" }]) : crumb("My Drive", [{ id: "root", name: "My Drive" }])]));
  $("drive-list").replaceChildren(); $("drive-note").textContent = "Loading"; updatePicked();
  $("add-folder").hidden = $("watch-folder").hidden = !real;
  try {
    const page = await api(`drive?parent=${encodeURIComponent(here.id)}`);
    if (seq !== browseSeq) return;
    $("drive-list").replaceChildren(
      ...page.folders.map((f) => { const b = h("button", { type: "button", textContent: `📁 ${f.name}` }); b.onclick = () => openFolder([...trail, f]); return h("li", {}, b); }),
      ...page.videos.map((v) => {
        const box = h("input", { type: "checkbox" });
        box.onchange = () => { box.checked ? picked.add(v.id) : picked.delete(v.id); updatePicked(); };
        return h("li", {}, h("label", { className: "check" }, box, h("span", { textContent: v.name }), h("small", { textContent: v.size ? size(v.size) : "" })));
      }));
    $("drive-note").textContent = !page.folders.length && !page.videos.length ? "No videos or folders here."
      : real ? "Watching a folder also queues the videos already in it." : "";
  } catch (e) { if (seq === browseSeq) $("drive-note").textContent = e.message; }
}
function updatePicked() { $("add-files").hidden = !picked.size; $("add-files").textContent = `Add ${count(picked.size)}`; }
const driveDone = async (message) => { $("drive").close(); toast(message); await refresh(); };
$("browse").onclick = () => { $("drive").showModal(); openFolder([{ id: "root", name: "My Drive" }]); };
$("drive-close").onclick = () => $("drive").close();
$("add-files").onclick = (e) => act(e.target, async () => driveDone(addedText(await api("drive", "POST", { files: [...picked] }))));
$("add-folder").onclick = (e) => act(e.target, async () => driveDone(addedText(await api("drive", "POST", { folder: trail.at(-1).id, recursive: state.settings.recursive }))));
$("watch-folder").onclick = (e) => act(e.target, async () => {
  const folder = { id: trail.at(-1).id, name: trail.at(-1).name };
  await api("settings", "PUT", { folder, watch: true });
  const result = await api("drive", "POST", { folder: folder.id, recursive: state.settings.recursive });
  await driveDone(`Watching “${folder.name}”. ${addedText(result)}`);
});
$("scan-now").onclick = (e) => act(e.target, async () => { toast(addedText(await api("drive", "POST", { folder: state.settings.folder.id, recursive: state.settings.recursive }))); await refresh(); });
$("watch-toggle").onclick = (e) => act(e.target, async () => { await api("settings", "PUT", { watch: !state.settings.watch }); await refresh(); });

// --- Photos picker -------------------------------------------------------------------------------
let pickId = null;
$("photos").onclick = (e) => {
  const tab = window.open("", "_blank"); // opened inside the click, or phones block it
  act(e.target, async () => {
    try {
      const pick = await api("photos", "POST");
      pickId = pick.id;
      if (tab) { tab.opener = null; tab.location = pick.uri; $("photos-status").textContent = "Waiting for you to finish choosing in the other tab."; }
      else $("photos-status").replaceChildren("Your browser blocked the new tab. ", h("a", { href: pick.uri, target: "_blank", rel: "noopener", textContent: "Open Google Photos" }));
      watchPick(pick.id);
    } catch (err) { tab?.close(); throw err; }
  });
};
async function watchPick(id) {
  if (id !== pickId || !state) return;
  try {
    const { status, found } = await api(`photos?id=${encodeURIComponent(id)}`);
    if (status !== "waiting") {
      pickId = null;
      $("photos-status").textContent = status === "expired" ? "That pick timed out. Start a new one." : found ? `${count(found)} added.` : "No new videos in that pick.";
      return refresh();
    }
  } catch { /* keep waiting: the server is also watching */ }
  setTimeout(() => watchPick(id), 4000);
}

// --- queue controls ---------------------------------------------------------------------------------
document.querySelectorAll("[data-group]").forEach((b) => (b.onclick = () => { group = b.dataset.group; refresh(); }));
$("pause").onclick = (e) => act(e.target, async () => { await api("settings", "PUT", { paused: !state.settings.paused }); await refresh(); });
$("retry-all").onclick = (e) => act(e.target, async () => {
  const { count: n } = await api("jobs/retry", "POST");
  toast(n ? `${count(n)} back in the queue.` : "These need checking one at a time."); await refresh();
});
$("logout").onclick = () => act(null, async () => { await api("logout", "POST"); showLogin(); });

// --- page ----------------------------------------------------------------------------------------------
function route() {
  view = ["queue", "add", "settings"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "queue";
  for (const v of ["queue", "add", "settings"]) $(`view-${v}`).hidden = v !== view;
  document.querySelectorAll("nav a").forEach((a) => a.hash === `#${view}` ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  if (view === "settings") loadPlaylists();
}
function showLogin() { clearTimeout(timer); state = null; $("panel").hidden = true; $("login").hidden = false; $("password").focus(); }
$("login-form").onsubmit = (e) => {
  e.preventDefault(); $("login-error").textContent = "";
  e.submitter.disabled = true;
  api("login", "POST", { password: $("password").value }).then(() => { $("password").value = ""; return refresh(); })
    .catch((err) => ($("login-error").textContent = err.message)).finally(() => (e.submitter.disabled = false));
};

async function refresh() {
  clearTimeout(timer);
  const wanted = group;
  try {
    const next = await api(`state?group=${wanted}`);
    if (wanted !== group) return;
    state = next;
    $("login").hidden = true; $("panel").hidden = false;
    renderHeader(); renderAlerts(); renderControls(); renderJobs(); renderSettings(); route();
  } catch (e) {
    if (!state) { if ($("login").hidden) { $("panel").hidden = false; $("headline").textContent = e.message; } } else $("subline").textContent = e.message;
  }
  if ($("login").hidden) {
    clearTimeout(timer);
    const busy = state && ((state.counts.streaming || 0) + (state.counts.uploading || 0) + (state.counts.queued || 0));
    if (!document.hidden) timer = setTimeout(refresh, busy ? 2500 : 10000); // no polling, and no data used, in a hidden tab
  }
}
document.addEventListener("visibilitychange", () => { if (!document.hidden && state) refresh(); });
addEventListener("hashchange", route);

const oauth = new URLSearchParams(location.search).get("oauth");
if (oauth) history.replaceState(null, "", location.pathname + location.hash);
await refresh();
if (oauth && state) toast({ connected: "Account connected.", cancelled: "Google sign-in was cancelled.", expired: "That sign-in took too long. Try again.", failed: state.oauth_error }[oauth] || "");
