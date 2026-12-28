/**
 * Drive to YouTube, free edition. Runs on Google's computers as an Apps Script: no server, no card.
 *
 * A timer calls work() every 10 minutes. Each run moves 32 MB pieces from Drive to YouTube for a few
 * minutes, saving its place after every piece, and the next run carries on from there.
 */
const PIECE = 32 * 1024 * 1024;        // a multiple of 256 KB, under Apps Script's 50 MB per request
const RUN_MS = 4.5 * 60 * 1000;        // Google stops a run at 6 minutes
const DAY_MS = 80 * 60 * 1000;         // Google allows about 90 minutes of timer runs a day
const SCAN_MS = 30 * 60 * 1000;
const MAX_TRIES = 8;
const FILES = 'https://www.googleapis.com/drive/v3/files';
const YT = 'https://www.googleapis.com/youtube/v3';
const YT_UPLOAD = 'https://www.googleapis.com/upload/youtube/v3/videos';
const DEFAULTS = { title: '{name}', description: '', privacy: 'private', order: 'new', folders: [], on: false };

// --- storage: one small record per video, so nothing is ever uploaded twice ---------------------
const props = () => PropertiesService.getScriptProperties();
const load = (key, fallback) => { const raw = props().getProperty(key); return raw ? JSON.parse(raw) : fallback; };
const save = (key, value) => props().setProperty(key, JSON.stringify(value));
const settings = () => Object.assign({}, DEFAULTS, load('settings', {}));
function videos() {
  const all = props().getProperties();
  return Object.keys(all).filter((k) => k.indexOf('v:') === 0).map((k) => Object.assign({ id: k.slice(2) }, JSON.parse(all[k])));
}
function keep(v) { save('v:' + v.id, slim(v)); }
function slim(v) {
  // Google gives a script 500 KB in all, so empty fields, and ones a finished video no longer needs, are left out.
  const copy = {};
  Object.keys(v).forEach((k) => { if (k !== 'id' && v[k] && !(v.st === 'done' && 'up p at d'.split(' ').indexOf(k) >= 0)) copy[k] = v[k]; });
  copy.n = String(v.n).slice(0, 100);
  return copy;
}
const ROOM = 420 * 1024;   // stop adding videos here, leaving space for the ones already listed to finish
function bytesUsed() {
  const all = props().getProperties();
  return Utilities.newBlob(JSON.stringify(all)).getBytes().length;
}

// --- talking to Google -----------------------------------------------------------------------------
class Later extends Error {}          // try again with a growing delay
class Stop extends Error {}           // needs a person
class Quota extends Error {           // hold every new upload until a known time
  constructor(message, until) { super(message); this.until = until; }
}

class Hold extends Error {}           // Google is slowing this script down: touch nothing for a while

/** Waits 10, 20, 40... minutes, up to 2 hours. The first piece that gets through resets it. */
function hold(message) {
  const level = load('hold', { n: 0 }).n, daily = /for one day/i.test(message);
  save('hold', { n: level + 1, until: Date.now() + (daily ? 6 * 3600e3 : Math.min(120, 10 * Math.pow(2, level)) * 60e3), at: Date.now(),
    why: String(message).replace(/https?:\S+/g, '').slice(0, 160) });
  return new Hold('Google is limiting this script for now. It carries on by itself.');
}
const holding = () => load('hold', { until: 0 }).until > Date.now();

function fetchRaw(url, options) {
  const o = Object.assign({ muteHttpExceptions: true, followRedirects: false }, options);
  o.headers = Object.assign({ Authorization: 'Bearer ' + ScriptApp.getOAuthToken() }, o.headers);
  for (let again = false; ; again = true) {
    try {
      return UrlFetchApp.fetch(url, o);
    } catch (e) {
      if (!/too many times|bandwidth|rate of data/i.test(e.message)) throw new Later('The connection dropped');
      if (again || /for one day/i.test(e.message)) throw hold(e.message);
      Utilities.sleep(15000);        // often a passing hiccup, so try once more before backing off
    }
  }
}
function header(resp, name) {
  const all = resp.getAllHeaders();
  const key = Object.keys(all).find((k) => k.toLowerCase() === name);
  return key ? String(all[key]) : '';
}
function problem(resp) {
  const code = resp.getResponseCode();
  let reason = '', message = 'Google returned an error';
  try {
    const err = JSON.parse(resp.getContentText()).error;
    message = err.message || message;
    reason = (err.errors && err.errors[0] && err.errors[0].reason) || '';
  } catch (e) { /* not JSON */ }
  if (reason === 'quotaExceeded' || reason === 'dailyLimitExceeded' || (/quota/i.test(message) && /per day/i.test(message))) {
    return new Quota('Today’s YouTube upload allowance is used up.', nextReset());
  }
  if (reason === 'uploadLimitExceeded') return new Quota('This channel has reached YouTube’s own upload limit for now.', Date.now() + 6 * 3600e3);
  if (reason === 'accessNotConfigured') return new Quota('YouTube or Drive isn’t switched on under Services in the script editor.', Date.now() + 3600e3);
  if (code === 401 || code === 408 || code === 429 || code >= 500 || /rateLimitExceeded|backendError/i.test(reason)) return new Later(message + ' (' + code + ')');
  return new Stop(message + ' (' + code + ')');
}
function api(url, options) {
  const resp = fetchRaw(url, options);
  if (resp.getResponseCode() >= 400) throw problem(resp);
  return JSON.parse(resp.getContentText() || '{}');
}
const query = (o) => '?' + Object.keys(o).filter((k) => o[k] !== undefined).map((k) => k + '=' + encodeURIComponent(o[k])).join('&');

/** YouTube's allowance resets at midnight in California. */
function nextReset() {
  for (let t = Math.ceil(Date.now() / 900e3) * 900e3; ; t += 900e3) {
    if (Utilities.formatDate(new Date(t), 'America/Los_Angeles', 'HH:mm') === '00:00') return t + 5 * 60e3;
  }
}

let movedNow = 0;          // bytes sent in this run
let tally = () => {};      // records the minutes used so far

/** Average speed over roughly the last half hour of uploading. */
function clockSpeed(bytes, ms) {
  movedNow += bytes;
  if (load('hold', null)) save('hold', Object.assign(load('hold'), { n: 0, until: 0 }));
  const r = load('rate', { b: 0, ms: 0 }), fade = r.ms > 30 * 60e3 ? 0.5 : 1;
  save('rate', { b: Math.round(r.b * fade + bytes), ms: Math.round(r.ms * fade + ms) });
}

// --- the timer ----------------------------------------------------------------------------------------
function work() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(0)) return;      // another run is still going
  const started = Date.now();
  try {
    const s = settings();
    if (!s.on) return;
    const day = Utilities.formatDate(new Date(), 'America/Los_Angeles', 'yyyy-MM-dd');
    const spent = load('spent', {});
    const used = spent.day === day ? spent.ms : 0;
    if (used >= DAY_MS || holding()) return;
    if (/free scripts/.test(load('pause', { why: '' }).why)) props().deleteProperty('pause');   // left by an earlier version
    const before = (spent.day === day && spent.b) || 0;
    movedNow = 0;
    const deadline = started + Math.min(RUN_MS, DAY_MS - used);
    tally = () => save('spent', { day: day, ms: used + (Date.now() - started), b: before + movedNow });
    try {
      if (Date.now() - load('scanned', 0) > SCAN_MS || !load('dated', false)) scan(s);
    } catch (e) { if (!(e instanceof Hold)) save('trouble', String(e.message)); }
    checkProcessing();
    let next;
    while (Date.now() < deadline && !holding() && (next = pick())) attempt(next, s, deadline);
    if (!holding()) checkProcessing();
    tally();
  } finally {
    lock.releaseLock();
  }
}

/** Newest or oldest first. Videos listed by an earlier version have no date until the next folder check. */
function inOrder(order) {
  const way = order === 'old' ? 1 : -1;
  return (a, b) => (a.r && b.r ? way * (a.r - b.r) : (b.r ? 1 : 0) - (a.r ? 1 : 0)) || a.q - b.q;
}

/** Unfinished uploads first, so that one video completes before the next one starts. */
function pick() {
  const byDate = inOrder(settings().order);
  const pause = load('pause', null);
  const paused = pause && pause.until > Date.now();
  if (pause && !paused) props().deleteProperty('pause');
  return videos().filter((v) => v.st === 'wait' && (v.at || 0) <= Date.now() && (!paused || v.u))
    .sort((a, b) => (b.u ? 1 : 0) - (a.u ? 1 : 0) || byDate(a, b))[0];
}

function attempt(v, s, deadline) {
  try {
    send(v, s, deadline);
  } catch (e) {
    if (e instanceof Hold) {
      // not the video's fault: it resumes when the hold ends
    } else if (e instanceof Quota) {
      save('pause', { why: e.message, until: e.until });
    } else if (e instanceof Stop) {
      v.st = 'fail'; v.e = e.message; keep(v);
    } else {
      v.t = (v.t || 0) + 1;
      v.e = e.message;
      if (v.t >= MAX_TRIES) v.st = 'fail';
      else v.at = Date.now() + Math.min(3600e3, Math.pow(2, v.t) * 1000);
      keep(v);
    }
  }
}

// --- one video ------------------------------------------------------------------------------------------
function send(v, s, deadline) {
  let offset = 0;
  if (v.u) {
    // Resuming: ask YouTube how much it has. This is also how a lost final reply is recovered.
    const state = put(v, null, 0);
    if (state.video) return uploaded(v, state.video);
    offset = state.offset;
    v.f = 0;
  } else if (v.f) {
    throw new Stop(UNSURE);
  }

  const file = api(FILES + '/' + v.id + query({ fields: 'name,size,md5Checksum,mimeType,createdTime,trashed', supportsAllDrives: true }));
  if (file.trashed) throw new Stop('This file is in the Drive trash.');
  if (!Number(file.size)) throw new Stop('This file is empty.');
  if (v.u && file.md5Checksum !== v.m) { v.u = ''; offset = 0; }   // edited since we started
  v.n = file.name; v.s = Number(file.size); v.m = file.md5Checksum;

  if (!v.u) {
    v.p = s.privacy;
    v.u = begin(v, file, s);
    v.o = 0;
    keep(v);
  }
  while (offset < v.s) {
    if (Date.now() >= deadline) { v.o = offset; keep(v); return; }
    const end = Math.min(offset + PIECE, v.s) - 1, began = Date.now();
    const part = fetchRaw(FILES + '/' + v.id + query({ alt: 'media', supportsAllDrives: true }), { headers: { Range: 'bytes=' + offset + '-' + end } });
    const whole = offset === 0 && end === v.s - 1 && part.getResponseCode() === 200;
    if (part.getResponseCode() !== 206 && !whole) throw part.getResponseCode() >= 400 ? problem(part) : new Later('Drive sent the wrong part of the file');
    if (end === v.s - 1) { v.f = 1; keep(v); }   // saved first: if the reply is lost we ask, never upload again
    const state = put(v, part.getBlob(), offset, end);
    if (state.video) {
      uploaded(v, state.video);      // the result is saved before anything else
      clockSpeed(end + 1 - offset, Date.now() - began);
      return tally();
    }
    if (state.offset <= offset) throw new Later('YouTube didn’t accept the last piece');
    const moved = state.offset - offset;
    offset = state.offset;
    v.o = offset; v.t = 0; v.e = '';
    keep(v);
    clockSpeed(moved, Date.now() - began);
    tally();
  }
  throw new Later('YouTube hasn’t confirmed the upload yet');
}

const UNSURE = 'The connection dropped at the very last step, so this video may already be on your channel. Check YouTube Studio before retrying.';

function begin(v, file, s) {
  const date = (file.createdTime || '').slice(0, 10);
  const words = { '{name}': file.name.replace(/\.[A-Za-z0-9]{2,4}$/, ''), '{date}': date, '{year}': date.slice(0, 4) };
  const fill = (text) => text.replace(/\{(name|date|year)\}/g, (m) => words[m]).replace(/</g, '‹').replace(/>/g, '›');
  const body = {
    snippet: { title: fill(s.title).replace(/\s+/g, ' ').trim().slice(0, 100) || 'Untitled video', description: fill(s.description).slice(0, 1600), categoryId: v.c || '22' },
    status: { privacyStatus: s.privacy, selfDeclaredMadeForKids: false },
  };
  const resp = fetchRaw(YT_UPLOAD + '?uploadType=resumable&part=snippet,status&notifySubscribers=false', {
    method: 'post', contentType: 'application/json; charset=UTF-8', payload: JSON.stringify(body),
    headers: { 'X-Upload-Content-Length': String(v.s), 'X-Upload-Content-Type': /^video\//.test(file.mimeType) ? file.mimeType : 'application/octet-stream' },
  });
  if (resp.getResponseCode() >= 400) throw problem(resp);
  const url = header(resp, 'location');
  if (!url) throw new Later('YouTube didn’t return an upload address');
  return url;
}

/** Sends one piece, or with no piece asks how much has arrived. */
function put(v, blob, start, end) {
  const options = { method: 'put', headers: { 'Content-Range': blob ? 'bytes ' + start + '-' + end + '/' + v.s : 'bytes */' + v.s } };
  if (blob) { options.payload = blob; options.contentType = 'application/octet-stream'; }
  const resp = fetchRaw(v.u, options), code = resp.getResponseCode();
  if (code === 200 || code === 201) {
    const video = JSON.parse(resp.getContentText());
    if (!video.id) throw new Later('YouTube’s reply was unreadable');
    return { video: video };
  }
  if (code === 308) {
    const range = header(resp, 'range');
    return { offset: range ? Number(range.split('-')[1]) + 1 : 0 };
  }
  const e = problem(resp);
  if (e instanceof Stop && (code === 404 || code === 410 || !blob)) {   // YouTube has forgotten this upload
    v.u = '';
    if (v.f) throw new Stop(UNSURE);
    v.o = 0;
    throw new Later('YouTube dropped the upload. Starting this video again.');
  }
  if (e instanceof Stop) {
    if ((v.t || 0) >= 2 && !v.f) { v.u = ''; v.o = 0; }
    throw new Later(e.message);
  }
  throw e;
}

function uploaded(v, video) {
  Object.assign(v, { st: 'proc', y: video.id, u: '', o: v.s, e: '', t: 0, at: 0, up: Date.now() });
  keep(v);
}

function checkProcessing() {
  const due = videos().filter((v) => v.st === 'proc' && (v.at || 0) <= Date.now()).slice(0, 50);
  if (!due.length) return;
  let seen;
  try {
    seen = api(YT + '/videos' + query({ part: 'status', id: due.map((v) => v.y).join(',') })).items || [];
  } catch (e) { return; }              // looked at again on the next run
  due.forEach((v) => {
    const item = seen.find((i) => i.id === v.y), status = item ? item.status : {}, age = Date.now() - v.up;
    if (status.privacyStatus === 'private' && v.p !== 'private') v.w = 'YouTube locked this to private because this project hasn’t passed its audit.';
    if (/failed|rejected|deleted/.test(status.uploadStatus || '')) { v.st = 'fail'; v.e = 'YouTube couldn’t use this video (' + (status.failureReason || status.rejectionReason || status.uploadStatus) + ').'; }
    else if (status.uploadStatus === 'processed' || (item && age > 48 * 3600e3)) { v.st = 'done'; v.d = Date.now(); }
    else if (!item && age > 3600e3) { v.st = 'fail'; v.e = 'The video is no longer on YouTube.'; }
    else v.at = Date.now() + 9 * 60e3;
    keep(v);
  });
}

/** Minutes since 1970. Drive keeps a file's own date when it can; if it was changed later, the upload date is closer. */
function madeAt(f) {
  const times = [f.createdTime, f.modifiedTime].filter(Boolean).map((t) => new Date(t).getTime());
  return times.length ? Math.round(Math.min.apply(null, times) / 60e3) : 0;
}

// --- finding videos ------------------------------------------------------------------------------------------
function scan(s) {
  const known = videos(), ids = {}, sums = {}, dated = {};
  let order = 0, added = 0, room = ROOM - bytesUsed();
  known.forEach((v) => { ids[v.id] = v; if (v.m && v.st !== 'fail' && v.st !== 'skip') sums[v.m] = v.n; order = Math.max(order, v.q || 0); });
  let full = false;
  s.folders.forEach((folder) => {
    let page;
    do {
      const list = api(FILES + query({
        q: "'" + folder.id + "' in parents and trashed = false and mimeType contains 'video/'", orderBy: 'name_natural', pageSize: 200, pageToken: page,
        fields: 'nextPageToken,files(id,name,size,md5Checksum,createdTime,modifiedTime)', supportsAllDrives: true, includeItemsFromAllDrives: true }));
      (list.files || []).forEach((f) => {
        const old = ids[f.id], when = madeAt(f);
        if (old) {
          if (old.st === 'wait' && !old.r && when) { old.r = when; dated['v:' + f.id] = JSON.stringify(slim(old)); }
          return;
        }
        const twin = f.md5Checksum && sums[f.md5Checksum];
        const v = { id: f.id, n: f.name, s: Number(f.size), m: f.md5Checksum, c: folder.cat, r: when, q: ++order, st: twin ? 'skip' : 'wait' };
        room -= 300;
        if (room < 0) { full = true; return; }
        if (twin) v.e = 'Same file as “' + twin + '”.'; else added++;
        ids[f.id] = v; if (f.md5Checksum && !twin) sums[f.md5Checksum] = f.name;
        keep(v);
      });
      page = list.nextPageToken;
    } while (page);
  });
  if (Object.keys(dated).length) props().setProperties(dated);      // one call: fast even for a long list
  save('scanned', Date.now());
  save('dated', true);
  if (full) save('trouble', 'the list is full, so some videos are still waiting to be added. The ones listed will finish.');
  else props().deleteProperty('trouble');
  return added;
}

// --- the page --------------------------------------------------------------------------------------------------
function doGet() {
  return HtmlService.createHtmlOutputFromFile('Page').setTitle('Drive to YouTube').addMetaTag('viewport', 'width=device-width, initial-scale=1');
}

function getState() {
  const s = settings(), pause = load('pause', null), spent = load('spent', {});
  const day = Utilities.formatDate(new Date(), 'America/Los_Angeles', 'yyyy-MM-dd');
  const list = videos().sort(inOrder(s.order));
  return {
    settings: s, pause: pause && pause.until > Date.now() ? pause : null, trouble: load('trouble', ''), channel: load('channel', ''),
    hold: load('hold', null), today: spent.day === day ? spent.b || 0 : 0, rate: load('rate', null), minutes: Math.round((spent.day === day ? spent.ms : 0) / 60000), minutesMax: DAY_MS / 60000,
    videos: list.map((v) => ({ id: v.id, n: v.n, s: v.s, o: v.o || 0, st: v.st, e: v.e || '', w: v.w || '', y: v.y || '', at: v.at || 0, going: !!v.u, f: v.f && v.st === 'fail' ? 1 : 0 })),
  };
}

/** While a run is saving records, wait for it rather than overwrite its work. */
function withLock(action) {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(15000)) throw new Error('An upload is running. Press Pause, wait a few minutes, then try again.');
  try { return action(); } finally { lock.releaseLock(); }
}

function addFolder(link, cat) {
  const match = String(link).match(/folders\/([\w-]{10,})/) || String(link).match(/^\s*([\w-]{20,})\s*$/);
  if (!match) throw new Error('That isn’t a Drive folder link. In Drive, open the folder’s menu and choose Copy link.');
  const folder = api(FILES + '/' + match[1] + query({ fields: 'id,name,mimeType', supportsAllDrives: true }));
  if (folder.mimeType !== 'application/vnd.google-apps.folder') throw new Error('That link is to a file. Copy the link of the folder it’s in.');
  const s = settings();
  s.folders = s.folders.filter((f) => f.id !== folder.id).concat({ id: folder.id, name: folder.name, cat: /^\d{1,2}$/.test(cat) ? cat : '22' });
  save('settings', s);
  props().deleteProperty('scanned');
  try { withLock(() => scan(settings())); } catch (e) { /* the next run looks instead */ }
  return getState();
}
function removeFolder(id) {
  const s = settings();
  s.folders = s.folders.filter((f) => f.id !== id);
  save('settings', s);
  return getState();
}
function saveDetails(d) {
  const s = settings();
  s.title = String(d.title || '{name}').slice(0, 300);
  s.description = String(d.description || '').slice(0, 1600);
  s.privacy = ['private', 'unlisted', 'public'].indexOf(d.privacy) >= 0 ? d.privacy : 'private';
  save('settings', s);
  return getState();
}

function setOrder(order) {
  const s = settings();
  s.order = order === 'old' ? 'old' : 'new';
  save('settings', s);
  return getState();
}

/** Start and pause. Starting also checks the channel, so a wrong account shows before anything uploads. */
function setRunning(on) {
  if (on) {
    const mine = api(YT + '/channels' + query({ part: 'snippet', mine: true })).items || [];
    if (!mine.length) throw new Error('This Google account has no YouTube channel. Create one at youtube.com first.');
    save('channel', mine[0].snippet.title);
    props().deleteProperty('pause');
    props().deleteProperty('hold');
  }
  ScriptApp.getProjectTriggers().filter((t) => t.getHandlerFunction() === 'work').forEach((t) => ScriptApp.deleteTrigger(t));
  if (on) ScriptApp.newTrigger('work').timeBased().everyMinutes(10).create();
  const s = settings();
  s.on = !!on;
  save('settings', s);
  return getState();
}
function retry(id) {
  withLock(() => {
    const v = videos().find((x) => x.id === id);
    if (!v || ['fail', 'skip'].indexOf(v.st) < 0) return;
    if (v.y || v.f) v.u = '';
    Object.assign(v, { st: 'wait', f: 0, t: 0, at: 0, e: '', w: '', y: '', o: v.u ? v.o : 0 });
    keep(v);
  });
  return getState();
}
function skip(id) {
  withLock(() => {
    const v = videos().find((x) => x.id === id);
    if (v && v.st === 'wait' && !v.f) { Object.assign(v, { st: 'skip', u: '', o: 0, e: 'You skipped this one.' }); keep(v); }
  });
  return getState();
}
