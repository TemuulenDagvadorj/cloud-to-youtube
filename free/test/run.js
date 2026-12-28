// Runs Code.gs against simulated Google services.  node free/test/run.js
const fs = require('fs'), vm = require('vm'), path = require('path'), crypto = require('crypto'), assert = require('assert');
const source = fs.readFileSync(process.env.CODE || path.join(__dirname, '../Code.gs'), 'utf8').replace('32 * 1024 * 1024', '256 * 1024');
const K = 256 * 1024, md5 = (b) => crypto.createHash('md5').update(b).digest('hex');

function world() {
  const w = { now: Date.UTC(2026, 11, 29, 3), store: {}, files: {}, uploads: [], videos: {}, faults: [], triggers: [], locked: false, cost: 1000, lock_private: false };
  const fault = (n) => { const i = w.faults.indexOf(n); if (i < 0) return false; w.faults.splice(i, 1); return true; };
  const reply = (code, body = '', headers = {}) => ({ getResponseCode: () => code, getContentText: () => (Buffer.isBuffer(body) ? body.toString('latin1') : typeof body === 'string' ? body : JSON.stringify(body)),
    getAllHeaders: () => headers, getBlob: () => ({ bytes: body }) });
  const err = (code, reason, message = 'nope') => reply(code, { error: { message, errors: [{ reason }] } });
  function fetch(url, o) {
    w.now += w.cost; w.calls = (w.calls || 0) + 1;
    if (w.cap && w.moved > w.cap) throw new Error('Bandwidth quota exceeded: https://x/y. Try reducing the rate of data transfer.');
    if (o.payload && o.payload.bytes) w.moved = (w.moved || 0) + o.payload.bytes.length;
    if (fault('blip')) throw new Error('Bandwidth quota exceeded: https://x/y. Try reducing the rate of data transfer.');
    const u = new URL(url), h = o.headers;
    for (const name of Object.keys(h)) assert(!/^content-length$/i.test(name), 'Apps Script forbids setting Content-Length');
    assert.strictEqual(h.Authorization, 'Bearer tok');
    if (u.pathname === '/drive/v3/files') {
      const parent = u.searchParams.get('q').match(/^'([^']+)'/)[1];
      return reply(200, { files: Object.entries(w.files).filter(([, f]) => f.parent === parent).map(([id, f]) => ({ id, name: f.name, size: String(f.data.length), md5Checksum: md5(f.data), createdTime: f.created, modifiedTime: f.modified })) });
    }
    if (u.pathname.startsWith('/drive/v3/files/')) {
      const f = w.files[u.pathname.split('/').pop()];
      if (!f) return err(404, 'notFound', 'File not found');
      if (u.searchParams.get('alt') !== 'media') return reply(200, { id: u.pathname.split('/').pop(), name: f.name, size: f.data ? String(f.data.length) : undefined, md5Checksum: f.data && md5(f.data), mimeType: f.mime || 'video/mp4', createdTime: '2026-07-14T00:00:00Z' });
      if (fault('drive_500')) return err(500, 'backendError');
      if (fault('drive_drop')) throw new Error('Address unavailable');
      const [a, b] = h.Range.match(/\d+/g).map(Number);
      assert(b - a + 1 <= K);
      return reply(206, f.data.subarray(a, b + 1));
    }
    if (u.pathname === '/youtube/v3/channels') return reply(200, { items: [{ snippet: { title: 'My Channel' } }] });
    if (u.pathname === '/youtube/v3/videos') return reply(200, { items: u.searchParams.get('id').split(',').filter((i) => w.videos[i]).map((id) => ({ id, status: { uploadStatus: 'processed', privacyStatus: w.lock_private ? 'private' : w.videos[id].body.status.privacyStatus } })) });
    if (u.pathname === '/upload/youtube/v3/videos') {
      if (fault('quota')) return err(403, 'quotaExceeded', 'You have exceeded your quota.');
      w.uploads.push({ data: Buffer.alloc(0), body: JSON.parse(o.payload) });
      return reply(200, '', { Location: 'https://up.example/' + (w.uploads.length - 1) });
    }
    const up = w.uploads[u.pathname.slice(1)], body = o.payload && o.payload.bytes;
    if (body && fault('gone')) up.gone = true;
    if (up.gone) return err(404, 'notFound');
    if (body && fault('put_503')) return err(503, 'backendError');
    if (up.id) return reply(200, { id: up.id });
    if (body) {
      const [a, b, total] = h['Content-Range'].match(/\d+/g).map(Number);
      if (a !== up.data.length) return err(400, 'badRange');
      assert.strictEqual(b - a + 1, body.length);
      up.data = Buffer.concat([up.data, fault('partial') ? body.subarray(0, 1000) : body]);
      if (up.data.length === total) {
        up.id = 'vid' + Object.keys(w.videos).length;
        w.videos[up.id] = up;
        if (fault('final_lost')) throw new Error('Address unavailable');
        if (fault('final_lost_gone')) { up.gone = true; throw new Error('Address unavailable'); }
        return reply(201, { id: up.id });
      }
    }
    return reply(308, '', up.data.length ? { Range: 'bytes=0-' + (up.data.length - 1) } : {});
  }
  const size = (o) => Object.entries(o).reduce((t, [k, v]) => t + Buffer.byteLength(k + v), 0);
  class FakeDate extends Date { constructor(...a) { super(...(a.length ? a : [w.now])); } static now() { return w.now; } }
  const P = { getProperty: (k) => w.store[k] ?? null, setProperty: (k, v) => { assert(v.length < 9000 && typeof v === 'string'); w.store[k] = v; w.peak = Math.max(w.peak || 0, w.measure ? size(w.store) : 0); assert(!w.measure || size(w.store) < 500 * 1024, 'storage full'); }, setProperties: (o) => Object.entries(o).forEach(([k, v]) => P.setProperty(k, v)), deleteProperty: (k) => { delete w.store[k]; }, getProperties: () => ({ ...w.store }) };
  const ctx = {
    Date: FakeDate, UrlFetchApp: { fetch: (u, o) => { try { return fetch(u, o); } catch (e) { if (!/^Address|^Bandwidth/.test(e.message)) { console.error(e); process.exit(2); } throw e; } } }, PropertiesService: { getScriptProperties: () => P },
    LockService: { getScriptLock: () => ({ tryLock: () => (w.locked ? false : (w.locked = true)), releaseLock: () => { w.locked = false; } }) },
    ScriptApp: { getOAuthToken: () => 'tok', getProjectTriggers: () => w.triggers.slice(), deleteTrigger: (t) => { w.triggers = w.triggers.filter((x) => x !== t); },
      newTrigger: (f) => ({ timeBased: () => ({ everyMinutes: (m) => { assert([1, 5, 10, 15, 30].includes(m)); return { create: () => w.triggers.push({ getHandlerFunction: () => f }) }; } }) }) },
    Utilities: { sleep: (ms) => { w.now += ms; }, newBlob: (t) => ({ getBytes: () => Buffer.from(t) }), formatDate: (d, tz, f) => { const p = Object.fromEntries(new Intl.DateTimeFormat('en-CA', { timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).formatToParts(d).map((x) => [x.type, x.value])); return f === 'HH:mm' ? `${p.hour}:${p.minute}` : `${p.year}-${p.month}-${p.day}`; } },
  };
  vm.createContext(ctx); vm.runInContext(source, ctx);
  w.gs = ctx; w.fault = fault;
  w.folder = 'folderfolder'; w.files[w.folder] = { name: 'Clips', mime: 'application/vnd.google-apps.folder', parent: 'x' };
  Object.defineProperty(w.files[w.folder], 'data', { value: undefined });
  w.add = (id, name, data) => { w.files[id] = { name, data, parent: w.folder }; };
  w.begin = (cat = '20') => { ctx.addFolder('https://drive.google.com/drive/folders/' + w.folder + '?usp=sharing', cat); ctx.setRunning(true); };
  w.runs = (n) => { for (let i = 0; i < n; i++) { ctx.work(); w.now += 600e3; } };
  w.v = (id) => JSON.parse(w.store['v:' + id]);
  return w;
}

const DATA = crypto.randomBytes(5 * K + 77);
const same = (w, ...want) => assert.deepStrictEqual(Object.values(w.videos).map((v) => md5(v.data)), want.map(md5));
const tests = {
  'uploads exactly once, whatever goes wrong'() {
    for (const faults of [[], ['drive_500'], ['drive_drop'], ['put_503', 'put_503'], ['partial'], ['gone'], ['final_lost'], ['drive_drop', 'partial', 'put_503', 'final_lost']]) {
      const w = world(); w.add('a', 'Ace.mp4', DATA); w.faults = [...faults]; w.begin(); w.runs(8);
      same(w, DATA); assert.strictEqual(w.v('a').st, 'done'); assert.strictEqual(w.faults.length, 0);
    }
  },
  'piece boundaries'() { for (const n of [1, K - 1, K, K + 1, 3 * K]) { const w = world(), d = DATA.subarray(0, n); w.add('a', 'a.mp4', d); w.begin(); w.runs(3); same(w, d); } },
  'a slow upload spans several runs in one session'() {
    const w = world(); w.cost = 50e3; w.add('a', 'Concert.mp4', DATA); w.begin('10'); w.gs.work();
    assert.strictEqual(w.v('a').st, 'wait'); assert(w.v('a').o > 0); w.now += 600e3; w.runs(8);
    same(w, DATA); assert.strictEqual(w.uploads.length, 1); assert.strictEqual(w.uploads[0].body.snippet.categoryId, '10');
  },
  'a run killed without warning resumes'() {
    const w = world(); w.add('a', 'a.mp4', DATA); w.begin();
    const real = w.gs.UrlFetchApp.fetch; let n = 0;
    class Killed { } w.gs.UrlFetchApp.fetch = (u, o) => real(u, o);
    const put = w.gs.PropertiesService.getScriptProperties().setProperty; const P = w.gs.PropertiesService.getScriptProperties();
    let dead = false; P.setProperty = (k, v) => { if (dead) throw new Killed(); put(k, v); if (k === 'v:a' && ++n === 3) dead = true; };
    try { w.gs.work(); } catch (e) { assert(e instanceof Killed); } P.setProperty = put; w.locked = false; w.now += 600e3; w.runs(4);
    same(w, DATA); assert.strictEqual(w.uploads.length, 1);
  },
  'stops for a person when it cannot know'() {
    const w = world(); w.add('a', 'a.mp4', DATA); w.faults = ['final_lost_gone']; w.begin(); w.runs(5);
    assert.strictEqual(w.v('a').st, 'fail'); assert(/may already be/.test(w.v('a').e)); assert.strictEqual(Object.keys(w.videos).length, 1);
    w.gs.retry('a'); w.runs(3); assert.strictEqual(w.v('a').st, 'done');
  },
  'quota holds the queue until midnight in California'() {
    const w = world(); w.add('a', 'a.mp4', DATA); w.faults = ['quota']; w.begin(); w.runs(1);
    const until = JSON.parse(w.store.pause).until; assert.strictEqual(new Date(until).toISOString(), '2026-12-29T08:05:00.000Z');
    w.runs(3); assert.strictEqual(w.uploads.length, 0); w.now = until + 1; w.runs(2); same(w, DATA);
  },
  'daily minutes are respected'() {
    const w = world(); w.cost = 60e3; for (let i = 0; i < 20; i++) w.add('f' + i, i + '.mp4', crypto.randomBytes(3 * K)); w.begin(); w.now = Date.UTC(2026, 11, 29, 9);
    w.runs(60); const ms = JSON.parse(w.store.spent).ms; assert(ms >= 80 * 60e3 && ms < 88 * 60e3, ms / 60e3);
  },
  'copies, rescans and edits'() {
    const w = world(), B = crypto.randomBytes(K); w.add('a', 'a.mp4', DATA); w.add('b', 'a copy.mp4', DATA); w.begin(); w.runs(6); same(w, DATA);
    assert.strictEqual(w.v('b').st, 'skip'); w.add('c', 'new.mp4', B); w.runs(5); same(w, DATA, B);
  },
  '1,381 videos fit in storage from start to finish'() {
    const w = world(); w.cost = 1;
    for (let i = 0; i < 1381; i++) w.add('1AbCdEfGhIjKlMnOpQrStUvWxYz' + String(i).padStart(6, '0'), 'insane 4k with rgx classic, ranked game ' + i + '.mp4', Buffer.from('video ' + i));
    w.measure = true; w.begin(); w.runs(5);
    console.log('     peak storage', Math.round(w.peak / 1024), 'KB of 500');
    assert.strictEqual(Object.keys(w.videos).length, 1381);
  },
  'a list too big for storage is capped, not broken'() {
    const w = world(); w.cost = 1; for (let i = 0; i < 2500; i++) w.add('1AbCdEfGhIjKlMnOpQrStUvWxYz' + String(i).padStart(6, '0'), 'x'.repeat(90) + i, Buffer.from('v' + i));
    w.measure = true; w.begin(); assert(/list is full/.test(w.store.trouble)); w.runs(2); assert(Object.keys(w.videos).length > 1000);
  },
  'speed and minutes show while a run is going'() {
    const w = world(); w.cost = 10e3; w.add('a', 'a.mp4', crypto.randomBytes(9 * K)); w.begin(); w.gs.work();
    const s = w.gs.getState(); assert.strictEqual(Math.round(s.rate.b / s.rate.ms), Math.round(K / 20e3)); assert(s.minutes >= 1);
  },
  'newest first, oldest first, and lists made by the last version'() {
    const day = (n) => `2026-0${n}-01T00:00:00Z`;
    const fill = (w) => { for (const [id, n] of [['a', 2], ['b', 5], ['c', 1], ['d', 4]]) { w.add(id, id + '.mp4', crypto.randomBytes(3 * K)); Object.assign(w.files[id], { modified: day(n), created: '2026-09-01T00:00:00Z' }); } w.files.d.modified = '2026-12-01T00:00:00Z'; w.files.d.created = day(4); };
    const went = (w) => w.uploads.map((u) => u.body.snippet.title).join('');
    let w = world(); fill(w); w.begin(); w.runs(3); assert.strictEqual(went(w), 'bdac');
    w = world(); fill(w); w.begin(); w.gs.setOrder('old'); w.runs(3); assert.strictEqual(went(w), 'cadb');
    // An older list has no dates, one finished video and one half-sent. The half-sent one completes first.
    w = world(); fill(w); w.begin(); w.cost = 60e3; w.gs.setOrder('old'); w.gs.work(); w.cost = 10;
    for (const id of 'abcd') { const v = w.v(id); delete v.r; w.store['v:' + id] = JSON.stringify(v); } delete w.store.dated; const s = JSON.parse(w.store.settings); delete s.order; w.store.settings = JSON.stringify(s);
    assert(w.v('c').u && w.v('c').o > 0); w.now += 600e3; w.runs(3); assert.strictEqual(went(w), 'cbda'); assert.strictEqual(w.gs.getState().videos.every((v) => v.st === 'done'), true);
  },
  'a throttling hiccup is retried at once'() {
    const w = world(); w.add('a', 'a.mp4', DATA); w.faults = ['blip']; w.begin(); w.runs(3); same(w, DATA); assert(!w.store.hold || JSON.parse(w.store.hold).n === 0);
  },
  'lasting throttling backs off quietly, then resumes the same upload'() {
    const w = world(); w.add('a', 'a.mp4', DATA); w.begin(); w.cap = 2 * K; w.runs(1);
    const h = JSON.parse(w.store.hold); assert(/^Bandwidth quota exceeded/.test(h.why) && !/https/.test(h.why)); assert.strictEqual(w.v('a').t || 0, 0);
    const calls = w.calls; w.runs(30); assert(w.calls - calls < 25, 'hammered ' + (w.calls - calls));
    w.cap = 0; w.runs(14); same(w, DATA); assert.strictEqual(w.uploads.length, 1);
  },
  'the wrong 6-hour stop from the last version is cleared'() {
    const w = world(); w.add('a', 'a.mp4', DATA); w.begin(); w.store.pause = JSON.stringify({ why: 'Google’s daily limit for free scripts is used up.', until: w.now + 6 * 3600e3 }); w.runs(2); same(w, DATA);
  },
  'pause, skip and overlapping runs'() {
    const w = world(); w.add('a', 'a.mp4', DATA); w.begin(); w.locked = true; w.gs.work(); assert.strictEqual(w.uploads.length, 0); w.locked = false;
    w.gs.setRunning(false); assert.strictEqual(w.triggers.length, 0); w.runs(2); assert.strictEqual(w.uploads.length, 0);
    w.gs.setRunning(true); w.gs.setRunning(true); assert.strictEqual(w.triggers.length, 1); w.gs.skip('a'); w.runs(2); assert.strictEqual(w.uploads.length, 0);
  },
  'bad links are explained and locks reported'() {
    const w = world(); w.add('aaaaaaaaaaaa', 'a.mp4', DATA);
    assert.throws(() => w.gs.addFolder('hello', '20'), /folder link/); assert.throws(() => w.gs.addFolder('https://x/folders/aaaaaaaaaaaa', '20'), /to a file/);
    w.lock_private = true; w.gs.saveDetails({ title: '{name} <{year}>', privacy: 'unlisted' }); w.begin(); w.runs(3);
    assert(/audit/.test(w.v('aaaaaaaaaaaa').w)); assert.strictEqual(w.uploads[0].body.snippet.title, 'a ‹2026›');
  },
};
if (require.main === module) {
  let bad = 0;
  const only = process.argv[2] ? new RegExp(process.argv[2]) : /./;
  for (const [name, t] of Object.entries(tests).filter(([n]) => only.test(n))) { try { t(); console.log('ok   ' + name); } catch (e) { bad++; console.log('FAIL ' + name + '\n', e.stack.split('\n').slice(0, 6).join('\n')); } }
  process.exit(bad ? 1 : 0);
}
module.exports = { world };
