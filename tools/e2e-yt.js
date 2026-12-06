#!/usr/bin/env node
/*
 * The toy's YouTube tab end to end, through the real Caddy config (run by
 * tools/e2e-add.sh --yt, which starts Caddy, the add service and a fake
 * YouTube from tools/test_yt.py):
 *   sign-in on the phone page (cookies file), Home / Subscriptions / search /
 *   Watched on the toy, a tapped video playing while it still downloads more
 *   slowly than it plays (every frame checked against its number and the
 *   sound), waiting at the conversion edge, replay from the Pi's cache, the
 *   MPEG-1 path, the toy's secret Funnel link, sign-out, no outside requests.
 *
 *   node tools/e2e-yt.js BASE PIN ROOT FUNNEL_BASE KEY
 */
const { chromium } = require('playwright');
const fs = require('fs');
const { spawn } = require('child_process');
const path = require('path');

const [base, pin, root, funnel, key] = process.argv.slice(2);
const SECONDS = 24; // the fake YouTube video
let passed = 0, failed = 0;
function check(name, ok, detail) {
  if (ok) { passed++; console.log('  ok    ' + name); } else { failed++; console.log('  FAIL  ' + name + '   ' + (detail || '')); }
}
const speed = (bps) => fs.writeFileSync(path.join(root, 'speed'), String(bps));

function summarize(xs) {
  if (!xs.length) return { n: 0 };
  const s = xs.slice().sort((a, b) => a - b);
  const q = (p) => s[Math.min(s.length - 1, Math.floor(p * s.length))];
  return { n: s.length, min: +s[0].toFixed(1), p50: +q(0.5).toFixed(1), max: +s[s.length - 1].toFixed(1) };
}

// In the toy page: once the player exists, read the frame number off the
// canvas after every draw, and sample the player's state.
function installWatch() {
  const layout = { srcH: 480, bits: 12, step: 60, size: 50 };
  window.__rec = [];
  window.__wrong = 0;
  window.__states = [];
  window.__avail = [];
  window.__stops = []; // when the sound stopped by itself (ran out: a live stream cut off on the way)
  const iv = setInterval(() => {
    const p = window.TStreamApp && window.TStreamApp.player; // (the page's script may not have run yet)
    if (!p || p.__watched) {
      if (p) {
        window.__states.push({ s: p.state, edge: p.edgeWait, growing: p.growing, t: p.currentTime, end: p.availableEnd() });
        window.__avail.push(document.getElementById('scrub').style.getPropertyValue('--avail'));
      }
      return;
    }
    p.__watched = true;
    let resumedAt = performance.now();
    // the sound starting again (start, after each wait at the edge)
    p.audio.addEventListener('play', () => { resumedAt = performance.now(); });
    p.audio.addEventListener('playing', () => { resumedAt = performance.now(); });
    p.audio.addEventListener('waiting', () => window.__stops.push(performance.now()));
    p.audio.addEventListener('ended', () => window.__stops.push(performance.now()));
    const orig = p.onFrame.bind(p);
    p.onFrame = function (h) {
      const draw = h.draw;
      h.draw = function () {
        draw();
        const c = p.backend.canvas;
        const scale = c.height / layout.srcH;
        const y = Math.round((20 + layout.size / 2) * scale);
        let row;
        const gl = p.backend.kind === 'mpeg1' && p.backend.rendererName === 'WebGL' ? c.getContext('webgl') : null;
        if (gl) {
          row = new Uint8Array(c.width * 4);
          gl.readPixels(0, c.height - 1 - y, c.width, 1, gl.RGBA, gl.UNSIGNED_BYTE, row);
        } else {
          row = c.getContext('2d').getImageData(0, y, c.width, 1).data;
        }
        let n = 0;
        for (let k = 0; k < layout.bits; k++) {
          const x = Math.round((20 + k * layout.step + layout.size / 2) * scale);
          if (row[x * 4 + 1] > 128) n |= 1 << k;
        }
        const expect = Math.round(h.ts * p.track.fps / 1e6) % (1 << layout.bits);
        if (n !== expect) window.__wrong++;
        const now = performance.now(), paused = p.audio.paused;
        window.__rec.push({ ts: h.ts, n, expect, audio: (p.audio.currentTime + p.audioBase) * 1e6, paused,
          sinceResume: now - resumedAt, at: now });
      };
      orig(h);
    };
  }, 30);
}

async function playToEnd(toy, title, label, backend) {
  await toy.locator('#grid .card', { hasText: title }).first().click();
  const prep = await toy.waitForFunction(() => {
    const p = document.getElementById('prep');
    return !p.hidden && document.getElementById('preptext').textContent;
  }, null, { timeout: 10000 }).then((h) => h.jsonValue(), () => null);
  check(label + ': "Getting it ready" while the Pi starts', /ready/.test(prep || ''), prep);
  // played to the end: the app goes back to the YouTube grid by itself
  await followPlayback(toy, label, backend, () => !document.getElementById('home').hidden);
}

// From the tap to the end (ended(), in the page): starts while converting,
// every frame right, in sync, waits at the conversion edge.
// live: the testing page on a recording still being written (its sound a
// live stream; the length grows with it, so nothing to show as not converted)
// from: where it started (a page opened late on a recording starts near its end)
async function followPlayback(toy, label, backend, ended, live, from) {
  const t0 = Date.now();
  await toy.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null,
    { timeout: 60000, polling: 100 });
  const startMs = Date.now() - t0;
  const first = await toy.evaluate(() => {
    const p = window.TStreamApp.player, s = p.stats();
    return { growing: p.growing, backend: s.backend, avail: p.availableEnd(), dur: p.duration, live: s.live };
  });
  if (live) {
    check(label + ': playing after ' + (startMs / 1000).toFixed(1) + ' s, while still converting (' +
      first.avail.toFixed(0) + ' s ready), the sound a live stream', first.growing && first.live, JSON.stringify(first));
  } else {
    check(label + ': playing after ' + (startMs / 1000).toFixed(1) + ' s, while still converting (' +
      first.avail.toFixed(0) + ' of ' + first.dur.toFixed(0) + ' s ready)', first.growing && first.avail < first.dur, JSON.stringify(first));
  }
  check(label + ': decoded with ' + backend, first.backend === backend, first.backend);
  await toy.waitForFunction(ended, null, { timeout: 120000, polling: 250 });
  const r = await toy.evaluate(() => ({ rec: window.__rec.splice(0), wrong: window.__wrong, states: window.__states.splice(0),
    avail: window.__avail.splice(0), stops: window.__stops.splice(0) }));
  // as in tools/e2e.js: steady playback strictly; the audio clock's start-up
  // right after the sound resumes (after each wait at the edge) more loosely,
  // and so its last moment as it runs out (its clock stops before it says so)
  const loose = (x) => x.sinceResume <= 300 || r.stops.some((s) => s >= x.at && s - x.at < 300);
  const steady = r.rec.filter((x) => !x.paused && !loose(x));
  const startup = r.rec.filter((x) => !x.paused && loose(x));
  const sync = summarize(steady.map((x) => (x.audio - x.ts) / 1000));
  const sync0 = summarize(startup.map((x) => (x.audio - x.ts) / 1000));
  const edges = r.states.filter((s) => s.edge).length;
  const lastTs = r.rec.length ? r.rec[r.rec.length - 1].ts / 1e6 : 0;
  check(label + ': every frame drawn is the right one (' + r.rec.length + ' frames, last at ' + lastTs.toFixed(1) + ' s)',
    r.wrong === 0 && r.rec.length > (SECONDS - (from || 0)) * 30 * 0.8 && lastTs > SECONDS - 0.5, r.wrong + ' wrong');
  const syncOk = sync.min > -15 && sync.max < 80 && sync0.min > -60 && sync0.max < 80;
  check(label + ': picture in sync with the sound ' + JSON.stringify(sync), sync.min > -15 && sync.max < 80);
  check(label + ': and in the 0.3 s after each resume (or before the sound ran out) ' + JSON.stringify(sync0),
    sync0.n > 0 && sync0.min > -60 && sync0.max < 80);
  if (!syncOk || process.env.E2E_DEBUG) {
    const out = [];
    r.rec.forEach((x, i) => {
      const d = (x.audio - x.ts) / 1000;
      if (!x.paused && (d < (loose(x) ? -60 : -15) || d > 80)) {
        out.push({ i, ts: +(x.ts / 1e6).toFixed(3), d: +d.toFixed(1),
          around: r.rec.slice(Math.max(0, i - 3), i + 2).map((y) => [+(y.ts / 1e6).toFixed(3), +((y.audio - y.ts) / 1000).toFixed(1), y.paused ? 'P' : '']) });
      }
    });
    console.log('    outliers:', JSON.stringify(out.slice(0, 6)));
    console.log('    edge samples:', JSON.stringify(r.states.filter((x, i) => x.edge || (i > 0 && r.states[i - 1].edge)).slice(0, 8)));
  }
  if (!live) {
    check(label + ': waited at the conversion edge (download slower than playback), then went on',
      edges > 0 && r.states.some((s, i) => i > 0 && r.states[i - 1].edge && !s.edge && s.s === 'playing'), edges + ' samples');
    check(label + ': seek bar shows the part not converted yet', r.avail.some((a) => a && parseFloat(a) < 100), r.avail.slice(0, 3).join(' '));
  }
  check(label + ': finished converting before the end', r.states.some((s) => !s.growing));
  await toy.evaluate(() => { window.__wrong = 0; });
}

(async () => {
  const outside = [];
  const browser = await chromium.launch({ args: ['--autoplay-policy=no-user-gesture-required'] });

  console.log('sign-in on the phone page');
  const phoneCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  phoneCtx.on('request', (r) => { if (!/^(blob:)?http:\/\/127\.0\.0\.1[:/]|^data:/.test(r.url())) outside.push(r.url()); });
  const phone = await phoneCtx.newPage();
  const errors = [];
  phone.on('pageerror', (e) => errors.push('phone: ' + e));
  phone.on('dialog', (d) => d.accept());
  await phone.goto(base + 'add/');
  await phone.fill('#pin', pin);
  await phone.click('#loginform button');
  await phone.waitForSelector('#app:not([hidden])');
  await phone.click('#ytbox summary');
  check('phone: not signed in yet', /Not signed in/.test(await phone.textContent('#ytstatus')));
  const jar = path.join(root, 'youtube.com_cookies.txt');
  fs.writeFileSync(jar, '# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1893456000\tSAPISID\tabc\n' +
    '.youtube.com\tTRUE\t/\tTRUE\t1893456000\tLOGIN_INFO\txyz\n');
  await phone.setInputFiles('#cookiefile', jar);
  await phone.waitForFunction(() => /Signed in\./.test(document.getElementById('ytmsg').textContent));
  await phone.waitForFunction(() => /^Signed in/.test(document.getElementById('ytstatus').textContent));
  check('phone: cookies file sent, signed in', true);
  check('phone: sign-out button shown', await phone.isVisible('#ytsignout'));
  await phone.screenshot({ path: path.join(root, 'shot-yt-signin.png'), fullPage: true });

  console.log('the toy\'s YouTube tab');
  const thumbs = path.join(root, 'state', 'yt-thumbs');
  fs.mkdirSync(thumbs, { recursive: true });
  const jpg = fs.readFileSync(path.join(root, 'fake-media', 'thumb.jpg'));
  for (const id of ['countvideo1', 'countvideo2']) fs.writeFileSync(path.join(thumbs, id + '.jpg'), jpg);
  const toyCtx = await browser.newContext({ viewport: { width: 1024, height: 600 }, hasTouch: true });
  toyCtx.on('request', (r) => { if (!/^(blob:)?http:\/\/127\.0\.0\.1[:/]|^data:/.test(r.url())) outside.push(r.url()); });
  await toyCtx.addInitScript(installWatch);
  const toy = await toyCtx.newPage();
  toy.on('pageerror', (e) => errors.push('toy: ' + e));
  toy.on('console', (m) => { if (m.type() === 'error' && !/404|502|403/.test(m.text())) errors.push('toy console: ' + m.text()); });
  await toy.goto(base);
  await toy.waitForFunction(() => [...document.getElementById('category').options].some((o) => o.text === 'YouTube'));
  check('YouTube in the category menu', true);
  // no library videos on this test Pi: YouTube is the only entry, so it shows without a menu
  check('only YouTube: no menu, its tab shown', !(await toy.isVisible('#category')) && await toy.isVisible('#ytbar'));
  await toy.waitForSelector('#grid .card');
  const names = await toy.$$eval('#grid .card .name', (n) => n.map((x) => x.textContent));
  check('Home feed on the toy (live stream left out)', JSON.stringify(names) === '["Counting Song","Counting Song 2"]', JSON.stringify(names));
  check('Home tab marked, Subscriptions offered', await toy.$eval('#yt-home', (b) => b.classList.contains('on')) &&
    await toy.isVisible('#yt-subs'));
  check('thumbnails from the Pi', await toy.$eval('#grid img', (i) => i.complete && i.naturalWidth > 0));
  check('channel shown', (await toy.textContent('#grid .card .channel')) === 'Fake Kids');
  await toy.screenshot({ path: path.join(root, 'shot-yt-home.png') });

  console.log('tap a video: plays while the Pi converts the rest (H.264, WebCodecs)');
  speed(100000); // 100 KB/s: slower than the video plays, so the player must wait now and then
  await playToEnd(toy, 'Counting Song 2', 'H.264', 'webcodecs');
  check('back on the YouTube grid after the end', await toy.isVisible('#ytbar') && (await toy.$$('#grid .card')).length === 2);

  console.log('tap it again: from the Pi\'s cache');
  speed(4000000);
  const t1 = Date.now();
  await toy.locator('#grid .card', { hasText: 'Counting Song 2' }).first().click();
  await toy.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null, { timeout: 15000 });
  const again = await toy.evaluate(() => window.TStreamApp.player.growing);
  check('cached copy plays at once (' + ((Date.now() - t1) / 1000).toFixed(1) + ' s), complete', !again && Date.now() - t1 < 6000);
  await toy.waitForTimeout(1500);
  await toy.mouse.click(500, 300);
  await toy.click('#back');
  await toy.waitForSelector('#home:not([hidden])');
  await toy.evaluate(() => { window.__rec.length = 0; window.__states.length = 0; window.__wrong = 0; });

  console.log('search');
  await toy.fill('#ytq', 'bus song');
  await toy.press('#ytq', 'Enter');
  await toy.waitForFunction(() => [...document.querySelectorAll('#grid .card .name')].some((n) => n.textContent === 'Result for bus song'));
  check('search results on the toy (live one left out)', (await toy.$$('#grid .card')).length === 1);
  check('no tab marked while searching', !(await toy.$$eval('.yttabs .tab.on', (t) => t.length)));

  console.log('Watched');
  await toy.click('#yt-watched');
  await toy.waitForFunction(() => /Counting/.test(document.getElementById('grid').textContent));
  const watched = await toy.$$eval('#grid .card .name', (n) => n.map((x) => x.textContent));
  check('Watched lists the converted video', watched.length === 1 && watched[0] === 'Counting: Song 2', JSON.stringify(watched));

  console.log('no internet (the car hotspot)');
  fs.writeFileSync(path.join(root, 'offline'), '1');
  await toy.click('#yt-subs');
  await toy.waitForSelector('#ytnote:not([hidden])');
  const note = await toy.textContent('#ytnote');
  check('says there is no internet and opens Watched by itself', /internet/.test(note) &&
    await toy.$eval('#yt-watched', (b) => b.classList.contains('on')), note);
  await toy.waitForSelector('#grid .card');
  check('the video already on the Pi is there to tap', (await toy.$$('#grid .card')).length === 1);
  await toy.screenshot({ path: path.join(root, 'shot-yt-offline.png') });
  fs.writeFileSync(path.join(root, 'offline'), '0');
  await toy.close();

  console.log('MPEG-1 toy (?backend=mpeg1)');
  speed(100000);
  const toy2 = await toyCtx.newPage();
  toy2.on('pageerror', (e) => errors.push('toy2: ' + e));
  await toy2.goto(base + '?backend=mpeg1');
  await toy2.waitForSelector('#ytbar:not([hidden])'); // the menu remembers YouTube
  await toy2.click('#yt-home');
  await toy2.waitForSelector('#grid .card');
  await playToEnd(toy2, 'Counting Song', 'MPEG-1', 'mpeg1');
  const kinds = fs.readdirSync(path.join(root, 'site', 'media', 'yt'));
  check('both kinds converted on the Pi', kinds.includes('h264') && kinds.includes('mpeg1'), kinds.join(' '));
  await toy2.close();

  console.log('the testing page (?test): ROOT/test/video.mp4 (H.264, AAC) fed like a slow download');
  const size = fs.statSync(path.join(root, 'test', 'video.mp4')).size;
  const kbs = Math.max(1, Math.floor(size / 1024 / SECONDS * 0.7)); // slower than it plays: waits at the edge
  // no file named: the one written last (but not in the last few seconds: still being written)
  const ago = Date.now() / 1000 - 30;
  fs.utimesSync(path.join(root, 'test', 'video.mp4'), ago, ago);
  const toy5 = await toyCtx.newPage();
  toy5.on('pageerror', (e) => errors.push('toy5: ' + e));
  // a kid browser loads the page again for any change of its address (even #...): the page must make none
  const navs = [];
  toy5.on('framenavigated', (f) => { if (f === toy5.mainFrame()) navs.push(f.url()); });
  await toy5.goto(base + '?test&title=Test%20clip&thumb=cover.png&speed=' + kbs);
  const prepText = await toy5.waitForFunction(() => {
    const p = document.getElementById('prep'), t = document.getElementById('preptext').textContent;
    return !p.hidden && /video\.mp4/.test(t) && t;
  }, null, { timeout: 10000 }).then((h) => h.jsonValue(), () => null);
  check('test page: starts converting the newest video by itself (' + prepText + ')', !!prepText, prepText);
  check('test page: the title given', (await toy5.textContent('#title')) === 'Test clip');
  const poster = await toy5.waitForFunction(() => {
    const i = document.getElementById('poster');
    return /\/thumb\.png$/.test(i.src) && i.complete && i.naturalWidth > 0 && i.src;
  }, null, { timeout: 10000 }).then((h) => h.jsonValue(), () => null);
  check('test page: its picture (thumb=cover.png)', !!poster, poster);
  check('test page: debug box open', await toy5.isVisible('#debug'));
  check('test page: never changes its own address (a kid browser would load it again and again)',
    navs.length === 1, navs.join(' '));
  await toy5.mouse.click(500, 300);
  check('test page: the first tap goes full screen', await toy5.waitForFunction(() => !!document.fullscreenElement,
    null, { timeout: 5000 }).then(() => true, () => false));
  await followPlayback(toy5, 'test page', 'webcodecs',
    () => window.TStreamApp.player && window.TStreamApp.player.state === 'ended');
  await toy5.waitForFunction(() => /convert {2}finished/.test(document.getElementById('debugtext').textContent),
    null, { timeout: 5000 }).catch(() => null);
  const dbg = await toy5.textContent('#debugtext');
  check('test page: debug box shows the source and the conversion',
    /source {3}video\.mp4: h264 854x480 30 fps, aac/.test(dbg) && /convert {2}finished +\d+ segments/.test(dbg) &&
    /playable after \d/.test(dbg), dbg);
  check('test page: stays on the player at the end', await toy5.isVisible('#player') && !(await toy5.isVisible('#home')));
  await toy5.screenshot({ path: path.join(root, 'shot-yt-testpage.png') });

  // a copy or download into the test folder, over `secs` seconds
  const slowCopy = (from, to, secs) => spawn('python3', ['-c', [
    'import sys, time',
    'data = open(sys.argv[1], "rb").read(); n = int(float(sys.argv[3]) * 10); step = max(1, len(data) // n)',
    'o = open(sys.argv[2], "wb")',
    'for i in range(0, len(data), step): o.write(data[i:i + step]); o.flush(); time.sleep(0.1)'].join('\n'),
    from, to, String(secs)]);

  console.log('the testing page on an MP4 (sound inside) still being copied: waits, then plays live');
  const copier = slowCopy(path.join(root, 'test', 'video.mp4'), path.join(root, 'test', 'copying.mp4'), 6);
  await toy5.waitForTimeout(1000);
  await toy5.goto(base + '?test=copying.mp4&speed=' + kbs);
  const waitText = await toy5.waitForFunction(() => {
    const t = document.getElementById('preptext').textContent;
    return !document.getElementById('prep').hidden && /Waiting for copying\.mp4 to be complete.*index at the end/.test(t) && t;
  }, null, { timeout: 10000 }).then((h) => h.jsonValue(), () => null);
  check('being copied: waits for it (' + waitText + ')', !!waitText, waitText);
  await toy5.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null,
    { timeout: 90000, polling: 100 });
  check('being copied: starts once the copy is complete', copier.exitCode !== null);
  await followPlayback(toy5, 'being copied', 'webcodecs',
    () => window.TStreamApp.player && window.TStreamApp.player.state === 'ended');

  console.log('the testing page on a file still being written (YouTube-like picture, sound from a finished file)');
  const live = path.join(root, 'test', 'live.mp4');
  const writer = slowCopy(path.join(root, 'fake-media', 'video.mp4'), live, SECONDS / 0.7); // slower than it plays
  await toy5.waitForTimeout(1000);
  await toy5.goto(base + '?test=live.mp4&audio=beeps.webm');
  const livePrep = await toy5.waitForFunction(() => {
    const p = document.getElementById('prep');
    return !p.hidden && /while it is written/.test(document.getElementById('preptext').textContent) &&
      document.getElementById('preptext').textContent;
  }, null, { timeout: 10000 }).then((h) => h.jsonValue(), () => null);
  check('being written: says it follows the file (' + livePrep + ')', !!livePrep, livePrep);
  await toy5.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null,
    { timeout: 60000, polling: 100 });
  check('being written: plays before the file is complete', writer.exitCode === null);
  await followPlayback(toy5, 'being written', 'webcodecs',
    () => window.TStreamApp.player && window.TStreamApp.player.state === 'ended');
  writer.kill();

  console.log('the testing page on a file that is not there; then reloaded again and again');
  const ctx6 = await browser.newContext({ viewport: { width: 1024, height: 600 }, hasTouch: true });
  const toy6 = await ctx6.newPage();
  toy6.on('pageerror', (e) => errors.push('toy6: ' + e));
  await toy6.goto(base + '?test=nothing.mkv');
  await toy6.waitForSelector('#errorfiles:not([hidden])');
  const listed = await toy6.$$eval('#errorfiles button', (bs) => bs.map((b) => b.textContent));
  check('a name not there: the videos there to tap (' + listed.join(', ') + ')',
    listed.indexOf('video.mp4') >= 0 && listed.indexOf('nothing.mkv') < 0, listed.join(', '));
  await toy6.tap('#errorfiles button:text-is("video.mp4")'); // one tap (the controls are hidden)
  await toy6.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null,
    { timeout: 60000, polling: 100 });
  check('one tap on it plays it', /[?&]test=video\.mp4/.test(await toy6.evaluate(() => location.search)));
  let posts = 0;
  toy6.on('request', (r) => { if (r.method() === 'POST') posts++; });
  for (let i = 0; i < 2; i++) await toy6.goto(base + '?test=video.mp4');
  posts = 0;
  await toy6.goto(base + '?test=video.mp4');
  await toy6.waitForTimeout(1500);
  const guard = await toy6.evaluate(() => document.getElementById('prep').hidden ? '' : document.getElementById('preptext').textContent);
  check('loaded again and again: no new test until a tap (' + guard + ')', /loaded \d+ times.*Tap to start/.test(guard) &&
    posts === 0, posts + ' ' + guard);
  await toy6.tap('#player');
  await toy6.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null,
    { timeout: 60000, polling: 100 });
  check('the tap starts it', true);
  await ctx6.close();

  // a recording: picture and sound together, written as it plays
  const record = (name, args) => spawn('ffmpeg', ['-v', 'error', '-y', '-re', '-i', path.join(root, 'test', 'video.mp4')]
    .concat(args, [path.join(root, 'test', name)]));
  const ended = () => window.TStreamApp.player && window.TStreamApp.player.state === 'ended';
  for (const [name, args, mp3] of [['rec.mkv', ['-c:v', 'copy', '-c:a', 'pcm_s16le', '-f', 'matroska'], false],
                                   ['rec.ts', ['-c', 'copy', '-f', 'mpegts'], true]]) {
    const label = name + (mp3 ? ' (a toy without Opus: MP3)' : '');
    console.log('the testing page on a recording still being written, its own sound inside: ' + label);
    const recorder = record(name, args);
    await new Promise((resolve) => setTimeout(resolve, 1500));
    const page = await toyCtx.newPage();
    page.on('pageerror', (e) => errors.push(name + ': ' + e));
    if (mp3) {
      await page.addInitScript(() => {
        const can = HTMLMediaElement.prototype.canPlayType;
        HTMLMediaElement.prototype.canPlayType = function (t) { return /opus|mp4a/.test(t) ? '' : can.call(this, t); };
      });
    }
    await page.goto(base + '?test=' + name);
    const recPrep = await page.waitForFunction((n) => {
      const t = document.getElementById('preptext').textContent;
      return !document.getElementById('prep').hidden && t.indexOf('Following ' + n + ' while it is written') === 0 && t;
    }, name, { timeout: 15000 }).then((h) => h.jsonValue(), () => null);
    check(label + ': follows it while it is written (' + recPrep + ')', !!recPrep, recPrep);
    await page.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null,
      { timeout: 60000, polling: 100 });
    const a = await page.evaluate(() => {
      const p = window.TStreamApp.player;
      return { src: p.audio.currentSrc, mime: p.audioInfo.mime, t: p.currentTime };
    });
    check(label + ': plays before the recording is complete, its sound streamed live (' + a.mime + ')',
      recorder.exitCode === null && /\/yt\/api\/test\/live\/[0-9a-f]{8}\.(opus|mp3)\?v=/.test(a.src) &&
      a.mime === (mp3 ? 'audio/mpeg' : 'audio/ogg; codecs=opus'), JSON.stringify(a));
    const liveNow = () => page.evaluate(() => {
      const p = window.TStreamApp.player;
      return fetch('yt/api/test').then((r) => r.json()).then((j) => ({ src: p.audio.currentSrc, base: p.audioBase,
        t: p.currentTime, state: p.state, live: p.live, recorded: j.recorded, behind: j.recorded - p.currentTime }));
    });
    let from = 0;
    if (!mp3) {
      // skipping back while it is recorded: the sound from that place, the picture with it
      await page.waitForFunction(() => window.TStreamApp.player.currentTime > 13, null, { timeout: 30000 });
      await page.mouse.click(500, 300); // the controls
      await page.click('#back10');
      await page.waitForFunction(() => {
        const p = window.TStreamApp.player;
        return p.state === 'playing' && /[?&]cut=\d+/.test(p.audio.currentSrc);
      }, null, { timeout: 15000 }).catch(() => null);
      const k = await liveNow();
      check(label + ': -10 s while it is recorded plays from there, its sound from that place (from ' +
        k.base.toFixed(2) + ' s)', k.live && k.state === 'playing' && k.base > 1.5 && k.base < 5 && k.t < 7,
        JSON.stringify(k));
    } else {
      // a page opened (or reloaded) once it has been recording a while: starts near where it has got to
      await page.waitForFunction(() => window.TStreamApp.player.currentTime > 9, null, { timeout: 30000 });
      await page.goto(base + '?test=' + name);
      await page.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null,
        { timeout: 30000, polling: 100 });
      const k = await liveNow();
      from = k.base;
      check(label + ': reloaded once it has recorded ' + k.recorded.toFixed(1) + ' s: joins it, and plays ' +
        k.behind.toFixed(1) + ' s behind the recording, not from the start', k.live && k.base > 5 && k.behind < 8 &&
        /[?&]cut=\d+/.test(k.src), JSON.stringify(k));
    }
    await followPlayback(page, label, 'webcodecs', ended, true, from);
    const fin = await page.evaluate(() => ({ dur: window.TStreamApp.player.duration }));
    check(label + ': at the end, all of it (' + fin.dur.toFixed(1) + ' s)', Math.abs(fin.dur - SECONDS) < 0.5,
      JSON.stringify(fin));
    await page.evaluate(() => window.TStreamApp.player.seek(10));
    await page.evaluate(() => window.TStreamApp.player.play());
    await page.waitForFunction(() => {
      const p = window.TStreamApp.player;
      return p.state === 'playing' && p.currentTime > 11;
    }, null, { timeout: 15000 }).catch(() => null);
    const b = await page.evaluate(() => {
      const p = window.TStreamApp.player;
      return { src: p.audio.currentSrc, t: p.currentTime, state: p.state, live: p.live, wrong: window.__wrong };
    });
    check(label + ': then plays from 10 s with the finished file, picture right', !b.live && b.state === 'playing' &&
      b.t > 11 && b.t < 16 && /\/media\/yt\/_test\/[0-9a-f]{8}\/audio\.(opus|mp3)\?v=/.test(b.src) && b.wrong === 0, JSON.stringify(b));
    recorder.kill();
    await page.close();
  }

  console.log('the test folder watched: the page waits for a video, a recording starts by itself, ' +
    'the next replaces it');
  const tdir = path.join(root, 'test');
  fs.copyFileSync(path.join(tdir, 'video.mp4'), path.join(root, 'rec-src.mp4'));
  for (const n of fs.readdirSync(tdir)) if (/\.(mp4|mkv|ts)$/.test(n)) fs.unlinkSync(path.join(tdir, n));
  const cfgPath = path.join(root, 'config.json');
  const setWatch = (on) => {
    const c = JSON.parse(fs.readFileSync(cfgPath));
    c.testFolder = { autoStart: on, keepNewest: on };
    fs.writeFileSync(cfgPath + '.tmp', JSON.stringify(c));
    fs.renameSync(cfgPath + '.tmp', cfgPath);
  };
  setWatch(true);
  const toy7 = await toyCtx.newPage();
  toy7.on('pageerror', (e) => errors.push('toy7: ' + e));
  await toy7.goto(base + '?test');
  const waiting = await toy7.waitForFunction(() => {
    const t = document.getElementById('preptext').textContent;
    return !document.getElementById('prep').hidden && /Waiting for a video in the test folder/.test(t) && t;
  }, null, { timeout: 10000 }).then((h) => h.jsonValue(), () => null);
  check('plain ?test, no video there: waits for one (' + waiting + ')', !!waiting, waiting);
  const recordTo = (name) => spawn('ffmpeg', ['-v', 'error', '-y', '-re', '-i', path.join(root, 'rec-src.mp4'),
    '-c:v', 'copy', '-c:a', 'pcm_s16le', '-f', 'matroska', path.join(tdir, name)]);
  const cam1 = recordTo('cam1.mkv');
  const tCam = Date.now();
  await toy7.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null,
    { timeout: 30000, polling: 100 });
  check('a recording arriving plays on the waiting page by itself (' + ((Date.now() - tCam) / 1000).toFixed(1) +
    ' s after it started)', true);
  await toy7.waitForFunction(() => window.TStreamApp.player.currentTime > 8, null, { timeout: 30000 });
  const lag = await toy7.evaluate(() => fetch('yt/api/test').then((r) => r.json()).then((j) => ({
    auto: j.auto, file: j.file, recorded: j.recorded, t: window.TStreamApp.player.currentTime,
    dbg: document.getElementById('debugtext').textContent })));
  // (the waiting page asks every 2 s, the Pi's watcher once it can read the file: either may start it first;
  // tools/test_yt.py checks the watcher alone)
  check('... started as the file arrived (by ' + (lag.auto ? 'the Pi' : 'the waiting page, just before the Pi') +
    '); ' + (lag.recorded - lag.t).toFixed(1) + ' s behind the recording',
    lag.file === 'cam1.mkv' && lag.recorded - lag.t < 8 && /s behind the recording/.test(lag.dbg) &&
    (!lag.auto || /started by the Pi/.test(lag.dbg)) && /level {4}its sound: max/.test(lag.dbg) &&
    /clock steps/.test(lag.dbg), JSON.stringify(lag));
  const cam2 = recordTo('cam2.mkv');
  const switched = await toy7.waitForFunction(() => {
    const p = window.TStreamApp.player;
    return p && p.state === 'playing' && /source {3}cam2\.mkv/.test(document.getElementById('debugtext').textContent);
  }, null, { timeout: 30000, polling: 100 }).then(() => true, () => false);
  const from2 = await toy7.evaluate(() => {
    window.__rec = [];
    window.__wrong = 0;
    return window.TStreamApp.player.currentTime;
  });
  check('the next recording replaces it on the page by itself, and the first file is removed',
    switched && !fs.existsSync(path.join(tdir, 'cam1.mkv')) && fs.existsSync(path.join(tdir, 'cam2.mkv')),
    fs.readdirSync(tdir).join(' '));
  await followPlayback(toy7, 'watched folder, cam2.mkv', 'webcodecs', ended, true, from2 + 1);
  cam1.kill();
  cam2.kill();

  // (the toy waited 20 s for sound that never came, then said it couldn't play it)
  console.log('a recording whose sound track has nothing in it: plays live, silence as its sound');
  const wav = Buffer.alloc(44); // a WAV of no length: a sound track with nothing in it
  wav.write('RIFF', 0); wav.writeUInt32LE(36, 4); wav.write('WAVEfmt ', 8); wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20); wav.writeUInt16LE(2, 22); wav.writeUInt32LE(48000, 24); wav.writeUInt32LE(192000, 28);
  wav.writeUInt16LE(4, 32); wav.writeUInt16LE(16, 34); wav.write('data', 36); wav.writeUInt32LE(0, 40);
  fs.writeFileSync(path.join(root, 'empty.wav'), wav);
  const cam3 = spawn('ffmpeg', ['-v', 'error', '-y', '-re', '-i', path.join(root, 'rec-src.mp4'), '-i',
    path.join(root, 'empty.wav'), '-map', '0:v', '-map', '1:a', '-c', 'copy', '-max_interleave_delta', '200000',
    '-f', 'matroska', path.join(tdir, 'cam3.mkv')]);
  const on3 = await toy7.waitForFunction(() => {
    const p = window.TStreamApp.player;
    return p && p.state === 'playing' && /source {3}cam3\.mkv/.test(document.getElementById('debugtext').textContent);
  }, null, { timeout: 40000, polling: 100 }).then(() => true, () => false);
  const from3 = await toy7.evaluate(() => {
    window.__rec = [];
    window.__wrong = 0;
    return window.TStreamApp.player.currentTime;
  });
  await toy7.waitForFunction(() => window.TStreamApp.player.currentTime > 10, null, { timeout: 30000 }).catch(() => null);
  const dbg3 = await toy7.textContent('#debugtext');
  check('... it plays on the toy, the Pi putting in silence where it has none',
    on3 && /s of silence put in where its sound track had no sound/.test(dbg3) && /SILENT/.test(dbg3) &&
    /behind the converted picture/.test(dbg3) && !(await toy7.isVisible('#errorcard')), dbg3);
  await followPlayback(toy7, 'empty sound track, cam3.mkv', 'webcodecs', ended, true, from3 + 1);
  cam3.kill();

  // (the two started it over for each other again and again, never playing)
  console.log('two screens on the testing page, one without Opus (a phone): one conversion, both play');
  const ctx8 = await browser.newContext({ viewport: { width: 1024, height: 600 }, hasTouch: true });
  const phone8 = await ctx8.newPage();
  await phone8.addInitScript(() => {
    const can = HTMLMediaElement.prototype.canPlayType;
    HTMLMediaElement.prototype.canPlayType = function (t) { return /opus/.test(t) ? '' : can.call(this, t); };
  });
  phone8.on('pageerror', (e) => errors.push('phone8: ' + e));
  await phone8.goto(base + '?test');
  await phone8.waitForTimeout(3000);
  const cam4 = recordTo('cam4.mkv');
  const builds = new Set(), t8 = Date.now();
  let both = false;
  while (!both && Date.now() - t8 < 30000) {
    const st = await toy7.evaluate(() => fetch('yt/api/test').then((r) => r.json()));
    if (st.file === 'cam4.mkv') builds.add(st.stamp);
    const on = await Promise.all([toy7, phone8].map((p) => p.evaluate(() => {
      const pl = window.TStreamApp && window.TStreamApp.player;
      return !!pl && pl.state === 'playing' && pl.currentTime > 4 &&
        /source {3}cam4\.mkv/.test(document.getElementById('debugtext').textContent);
    })));
    both = on[0] && on[1];
    await toy7.waitForTimeout(300);
  }
  check('... ' + builds.size + ' conversion(s) of the new recording, and both screens play it', both && builds.size <= 2,
    [...builds].join(' '));
  cam4.kill();
  await ctx8.close();

  // (the toy played the first few seconds, the sound that was there when it asked, then waited forever)
  console.log('the live sound cut off on its way to the toy: a new stream from where the sound got to');
  const fault = path.join(root, 'live-fault'); // (add/ytplay.py live_fault)
  fs.writeFileSync(fault, 'end=1');
  const cam5 = recordTo('cam5.mkv');
  const on5 = await toy7.waitForFunction(() => {
    const p = window.TStreamApp.player;
    return p && p.state === 'playing' && /source {3}cam5\.mkv/.test(document.getElementById('debugtext').textContent);
  }, null, { timeout: 30000, polling: 100 }).then(() => true, () => false);
  const from5 = await toy7.evaluate(() => {
    window.__rec = [];
    window.__wrong = 0;
    return window.TStreamApp.player.currentTime;
  });
  const restarted = (why, n) => toy7.waitForFunction(([w, k]) => {
    const s = window.TStreamApp.player.stats();
    return s.liveRestarts > k && new RegExp(w).test(s.liveWhy) &&
      { n: s.liveRestarts, why: s.liveWhy, t: window.TStreamApp.player.currentTime };
  }, [why, n], { timeout: 20000, polling: 100 }).then((h) => h.jsonValue(), () => null);
  const ended5 = await restarted('ended early', 0);
  fs.writeFileSync(fault, 'stall=1');
  const stalled5 = ended5 && await restarted('no sound came', ended5.n);
  fs.unlinkSync(fault);
  const dbg5 = await toy7.textContent('#debugtext');
  check('... its stream ending early (at ' + (ended5 ? ended5.t.toFixed(1) : '-') + ' s): a new one at once',
    on5 && !!ended5 && /restart  the live sound started again/.test(dbg5) && /streams  \d+ started/.test(dbg5),
    JSON.stringify(ended5));
  check('... its stream sending nothing more (at ' + (stalled5 ? stalled5.t.toFixed(1) : '-') + ' s): a new one ' +
    'after 3 s', !!stalled5, dbg5);
  await followPlayback(toy7, 'live sound cut off, cam5.mkv', 'webcodecs', ended, true, from5 + 1);
  cam5.kill();
  setWatch(false);
  await toy7.close();
  await toy5.close();

  console.log('the toy\'s secret Funnel link');
  speed(4000000);
  const toy3 = await toyCtx.newPage();
  toy3.on('pageerror', (e) => errors.push('toy3: ' + e));
  await toy3.goto(funnel + 'k/' + key + '/');
  await toy3.waitForSelector('#ytbar:not([hidden])');
  await toy3.click('#yt-home');
  await toy3.waitForSelector('#grid .card');
  check('YouTube tab works through the secret link', (await toy3.$$('#grid .card')).length === 2);
  await toy3.locator('#grid .card', { hasText: 'Counting Song 2' }).first().click();
  await toy3.waitForFunction(() => window.TStreamApp.player && window.TStreamApp.player.state === 'playing', null, { timeout: 20000 });
  check('and plays there', true);
  const r1 = await toyCtx.request.get(funnel + 'yt/api/info', { failOnStatusCode: false });
  check('Funnel port without the secret: /yt/ is 404', r1.status() === 404, r1.status());
  await toy3.close();

  console.log('signed out');
  await phone.click('#ytsignout');
  await phone.waitForFunction(() => /Not signed in/.test(document.getElementById('ytstatus').textContent));
  const toy4 = await toyCtx.newPage();
  await toy4.goto(base);
  await toy4.waitForSelector('#ytbar:not([hidden])');
  await toy4.click('#yt-home');
  await toy4.waitForFunction(() => /sign in on the/.test(document.getElementById('message').textContent));
  check('Home asks for the sign-in, Subscriptions hidden', !(await toy4.isVisible('#yt-subs')));
  await toy4.screenshot({ path: path.join(root, 'shot-yt-signedout.png') });

  check('no requests outside the Pi', outside.length === 0, outside.join(' '));
  check('no page errors', errors.length === 0, errors.join(' | '));
  await browser.close();
  console.log('\n' + passed + ' passed, ' + failed + ' failed');
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(2); });
