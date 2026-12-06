/*
 * T-Stream library UI: category dropdown + thumbnail grid, and the player
 * screen (controls, resume, debug overlay). ES5 like player.js.
 */
(function () {
  'use strict';
  if (window.TSTREAM_TOO_OLD) return;

  function $(id) { return document.getElementById(id); }
  function noop() {}

  var store = {
    get: function (k, d) {
      try { var v = localStorage.getItem('tstream.' + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; }
    },
    set: function (k, v) { try { localStorage.setItem('tstream.' + k, JSON.stringify(v)); } catch (e) { /* no storage */ } },
    del: function (k) { try { localStorage.removeItem('tstream.' + k); } catch (e) { /* no storage */ } }
  };

  var params = {};
  location.search.replace(/[?&]([^=&]+)=?([^&]*)/g, function (_, k, v) { params[k] = decodeURIComponent(v); });

  var catalog = null;
  var itemsById = {};
  var player = null;
  var current = null;
  var audio = $('audio');
  var timers = { hide: 0, ui: 0, save: 0, toast: 0, catalog: 0 };
  var wakeLock = null;
  var openedFromHome = false;
  var dragging = false;
  var homeScroll = 0;
  var audioUnlocked = false;
  var lastTouch = 0;
  var YT = '\u0001youtube'; // the category select's YouTube entry
  var yt = { info: null, view: store.get('ytview', 'home'), query: '', items: null, shown: '', token: 0,
             prepToken: 0, prepTimer: 0, byId: {}, kind: null };
  var testMode = Object.prototype.hasOwnProperty.call(params, 'test'); // the testing page, see startTest

  function fmt(t) {
    t = Math.max(0, Math.floor(t || 0));
    var h = Math.floor(t / 3600), m = Math.floor(t / 60) % 60, s = t % 60;
    return (h ? h + ':' + (m < 10 ? '0' : '') : '') + m + ':' + (s < 10 ? '0' : '') + s;
  }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  // ------------------------------------------------------------- home ---

  function showMessage(html) {
    var m = $('message');
    m.innerHTML = html;
    m.hidden = false;
  }

  // Keep trying while there is nothing to show: the Pi or its hotspot may
  // still be starting, or the first videos may still be converting. A toy's
  // kid browser often has no reload button.
  function retryCatalog(ms) {
    clearTimeout(timers.catalog);
    timers.catalog = setTimeout(function () { loadCatalog().then(route); }, ms);
  }

  function hasItems(c) {
    var cats = (c && c.categories) || [];
    for (var i = 0; i < cats.length; i++) if (cats[i].items.length) return true;
    return false;
  }

  function loadCatalog() {
    return TStream.getJSON('media/catalog.json?t=' + Date.now()).then(function (c) {
      // compare the contents: two rebuilds within a second share "generated"
      var changed = !catalog || JSON.stringify(catalog.categories) !== JSON.stringify(c.categories);
      catalog = c;
      if (changed) buildHome();
      if (!hasItems(c)) retryCatalog(10000);
    }, function (err) {
      if (catalog) return; // keep showing the library we already have
      if (ytEnabled()) { // YouTube still works
        catalog = { categories: [] };
        buildHome();
        return;
      }
      showMessage(/HTTP 404/.test(err && err.message)
        ? 'No video library found yet.<br>Put videos in the <b>source</b> folder on the Pi and run <b>prep</b>.'
        : 'Can\'t reach the video box right now.<br>Trying again...');
      retryCatalog(5000);
    });
  }

  function buildHome() {
    var sel = $('category');
    itemsById = {};
    sel.innerHTML = '';
    var cats = catalog.categories || [];
    for (var i = 0; i < cats.length; i++) {
      var o = el('option', '', cats[i].name);
      o.value = cats[i].name;
      sel.appendChild(o);
      for (var j = 0; j < cats[i].items.length; j++) itemsById[cats[i].items[j].id] = cats[i].items[j];
    }
    if (ytEnabled()) {
      var y = el('option', '', 'YouTube');
      y.value = YT;
      sel.appendChild(y);
    }
    sel.hidden = sel.options.length < 2;
    if (!sel.options.length) {
      $('grid').innerHTML = '';
      $('ytbar').hidden = true;
      showMessage('No videos yet.<br>Put videos in the <b>source</b> folder on the Pi and run <b>prep</b>.');
      return;
    }
    var saved = store.get('cat', null);
    for (var k = 0; k < sel.options.length; k++) if (sel.options[k].value === saved) sel.selectedIndex = k;
    renderGrid();
  }

  function card(item, onTap) {
    var c = el('button', 'card');
    c.type = 'button';
    var th = el('div', 'thumb');
    var img = el('img');
    img.src = item.thumb;
    img.alt = '';
    img.draggable = false;
    img.setAttribute('loading', 'lazy');
    img.onerror = function () { img.style.visibility = 'hidden'; };
    th.appendChild(img);
    if (item.duration) th.appendChild(el('span', 'dur', fmt(item.duration)));
    var pos = store.get('pos.' + item.id, 0);
    if (pos > 10 && item.duration) {
      var bar = el('span', 'bar');
      bar.style.width = Math.min(100, pos / item.duration * 100) + '%';
      th.appendChild(bar);
    }
    c.appendChild(th);
    c.appendChild(el('span', 'name', item.title));
    if (item.channel) c.appendChild(el('span', 'channel', item.channel));
    c.addEventListener('click', onTap);
    return c;
  }

  function renderGrid() {
    var sel = $('category'), grid = $('grid');
    if (sel.value === YT) return showYouTube();
    $('ytbar').hidden = true;
    $('ytnote').hidden = true;
    $('message').hidden = true;
    var cats = catalog ? catalog.categories : [], cat = null;
    for (var i = 0; i < cats.length; i++) if (cats[i].name === sel.value) cat = cats[i];
    grid.innerHTML = '';
    if (!cat) return;
    cat.items.forEach(function (item) {
      grid.appendChild(card(item, function () { openItem(item.id); }));
    });
  }

  $('category').addEventListener('change', function () {
    store.set('cat', $('category').value);
    yt.shown = '';
    renderGrid();
    window.scrollTo(0, 0);
  });

  // ---------------------------------------------------------- YouTube ---
  // Home feed, Subscriptions and search come from the Pi (yt/api/, the
  // parent's YouTube sign-in); a tapped video is converted by the Pi and
  // starts playing while the rest is still converting.

  function ytEnabled() { return !!(yt.info && yt.info.enabled); }

  function loadYtInfo() {
    return TStream.getJSON('yt/api/info?t=' + Date.now()).then(function (i) { yt.info = i; }, noop);
  }

  // The toy's own formats: the Pi converts the picture for this decoder and
  // keeps YouTube's sound as it is when the toy plays it.
  var ytKind = TStream.CanvasPlayer.preferredKind(params.backend).then(function (k) { yt.kind = k; return k; },
    function () { yt.kind = 'mpeg1'; return 'mpeg1'; });

  function ytAudio() {
    var out = [];
    try {
      if (audio.canPlayType('audio/ogg; codecs=opus')) out.push('opus');
      if (audio.canPlayType('audio/mp4; codecs="mp4a.40.2"')) out.push('mp4');
    } catch (e) { /* none */ }
    out.push('mp3');
    return out;
  }

  // XHR with the Pi's own error text ({error: ...}) when it has one.
  function ytApi(method, path, body) {
    return new Promise(function (resolve, reject) {
      var x = new XMLHttpRequest();
      x.open(method, path, true);
      x.timeout = 150000; // a search can take a while on a slow Pi
      if (body) {
        x.setRequestHeader('Content-Type', 'application/json');
        x.setRequestHeader('X-TStream', '1');
      }
      x.onload = function () {
        var j = null;
        try { j = JSON.parse(x.responseText); } catch (e) { /* not JSON */ }
        if (x.status >= 200 && x.status < 300 && j) return resolve(j);
        var err = new Error((j && j.error) || 'The video box answered ' + x.status);
        err.status = x.status;
        err.data = j;
        reject(err);
      };
      x.onerror = x.ontimeout = function () {
        var err = new Error('Can\'t reach the video box. Is the Wi-Fi on?');
        err.status = 0;
        reject(err);
      };
      x.send(body ? JSON.stringify(body) : null);
    });
  }

  function showYouTube() {
    $('ytbar').hidden = false;
    var key = yt.view + '\u0001' + yt.query;
    if (yt.items && yt.shown === key && yt.view !== 'watched') return renderYt();
    loadYt(yt.view);
  }

  function setTabs() {
    var tabs = document.querySelectorAll('.yttabs .tab');
    for (var i = 0; i < tabs.length; i++) {
      if (tabs[i].getAttribute('data-view') === yt.view) tabs[i].classList.add('on');
      else tabs[i].classList.remove('on');
    }
    $('yt-subs').hidden = !(yt.info && yt.info.signedIn);
  }

  // note: shown above the videos (why Watched opened by itself)
  function loadYt(view, note) {
    yt.view = view;
    if (view !== 'search' && !note) store.set('ytview', view);
    setTabs();
    var token = ++yt.token;
    yt.items = null;
    $('grid').innerHTML = '';
    $('ytnote').hidden = !note;
    $('ytnote').textContent = note || '';
    showMessage('Loading...');
    loadYtInfo().then(function () {
      setTabs();
      return ytKind;
    }).then(function (kind) {
      if (token !== yt.token) return null;
      var url = view === 'search' ? 'yt/api/search?q=' + encodeURIComponent(yt.query)
        : view === 'watched' ? 'yt/api/watched?kind=' + kind + '&audio=' + ytAudio().join(',')
          : 'yt/api/feed/' + view;
      return ytApi('GET', url);
    }).then(function (j) {
      if (!j || token !== yt.token) return;
      yt.items = j.items || [];
      yt.shown = view + '\u0001' + yt.query;
      renderYt();
    }, function (err) {
      if (token !== yt.token) return;
      var why = err.message;
      if (err.status === 403 && view !== 'search') {
        why = 'To see your YouTube ' + (view === 'subs' ? 'subscriptions' : 'Home') +
          ' here, sign in on the <b>Add videos</b> page (on your phone), under <b>YouTube on the toy</b>.<br>' +
          'Searching works without it.';
        showMessage(why);
        return;
      }
      if (view !== 'watched') { // no internet (the car): what is already on the Pi still plays
        loadYt('watched', why + ' These are already on the video box:');
        return;
      }
      showMessage('');
      $('message').appendChild(el('p', '', why));
    });
  }

  function renderYt() {
    var grid = $('grid');
    grid.innerHTML = '';
    setTabs();
    if (!yt.items.length) {
      showMessage(yt.view === 'watched' ? 'Nothing watched yet. Videos you watch from YouTube stay here for a while,' +
        ' and play without internet.' : yt.view === 'search' ? 'Nothing found.' : 'Nothing here.');
      return;
    }
    $('message').hidden = true;
    yt.items.forEach(function (item) {
      yt.byId[item.id] = item;
      var view = { id: 'yt-' + item.id, title: item.title, channel: item.channel, duration: item.duration,
                   thumb: item.thumb };
      grid.appendChild(card(view, function () { openYouTube(item); }));
    });
  }

  var tabs = document.querySelectorAll('.yttabs .tab');
  for (var ti = 0; ti < tabs.length; ti++) {
    tabs[ti].addEventListener('click', function (e) {
      yt.query = '';
      $('ytq').value = '';
      loadYt(e.currentTarget.getAttribute('data-view'));
    });
  }
  $('ytsearch').addEventListener('submit', function (e) {
    e.preventDefault();
    var q = $('ytq').value.replace(/^\s+|\s+$/g, '');
    if (!q) return;
    $('ytq').blur(); // hide the keyboard
    yt.query = q;
    loadYt('search');
  });

  function openYouTube(item) {
    unlockAudio();
    goFullscreen();
    openedFromHome = true;
    yt.byId[item.id] = item;
    location.hash = '#/yt/' + item.id;
  }

  // The player screen at once (picture of the video, "Getting it ready"),
  // then playback as soon as the Pi has the first seconds converted.
  function startYouTube(vid) {
    var info = yt.byId[vid] || {};
    var item = { id: 'yt-' + vid, yt: vid, title: info.title || '', duration: info.duration || 0,
                 thumb: 'yt/api/thumb/' + vid + '.jpg', manifest: null };
    showPlayerScreen(item);
    showPrep(0, 'Getting it ready...');
    var token = ++yt.prepToken, kind = null, misses = 0, restarted = false;
    function alive() { return token === yt.prepToken && current === item; }
    function follow(s) {
      if (!alive()) return;
      misses = 0;
      if (s.title && !item.title) {
        item.title = s.title;
        $('title').textContent = s.title;
      }
      if (s.state === 'ready') {
        $('prep').hidden = true;
        item.manifest = s.manifest;
        createPlayer(item);
        return;
      }
      if (s.state === 'failed') return prepFailed(s.error || 'It could not be converted.');
      if (s.state === 'none') { // the Pi started another video meanwhile: ask again, once
        if (restarted) return prepFailed('Another video was started on the video box.');
        restarted = true;
        return post();
      }
      showPrep(s.pct || 0, s.state === 'downloading' ? 'Getting it ready...' : 'Almost ready...');
      yt.prepTimer = setTimeout(poll, 700);
    }
    function retry(err) {
      if (!alive()) return;
      if (err.status === 0 && ++misses < 8) { yt.prepTimer = setTimeout(poll, 1500); return; }
      prepFailed(err.message);
    }
    function poll() {
      if (alive()) ytApi('GET', 'yt/api/play/' + kind + '/' + vid).then(follow, retry);
    }
    function post() {
      return ytApi('POST', 'yt/api/play', { id: vid, kind: kind, audio: ytAudio() }).then(follow, function (err) {
        if (alive()) prepFailed(err.message);
      });
    }
    ytKind.then(function (k) {
      kind = k;
      if (alive()) post();
    });
  }

  // ----------------------------------------------------- testing page ---
  // The toy page with ?test plays the newest video in ROOT/test/ on the Pi
  // (or ?test=<file there>) through the same convert-while-playing path as
  // a YouTube video. Also: title=..., yt=<YouTube video or link> (its title
  // and picture), thumb=<picture file there, or a YouTube video>,
  // audio=<sound file there>, speed=<KB/s the picture arrives at, like a
  // download>, restart=1, backend=mpeg1, debug=0.
  // The Pi starts converting a video as soon as it arrives in that folder:
  // the page joins that conversion (a reload too) rather than starting
  // over, and plain ?test waits for a video and moves on to the next one.
  // joinOnly: join the test another screen started, never start it (see follow)
  function startTest(joinOnly) {
    var file = params.test || ''; // none: the Pi takes the video that arrived last
    var watch = !file; // ... and the page moves on to a newer one when it arrives
    var item = { id: 'yt-test', test: true, title: params.title || file || 'Testing page', duration: 0, thumb: '',
                 manifest: null };
    showPlayerScreen(item);
    $('poster').removeAttribute('src');
    $('poster').hidden = true;
    if (params.debug !== '0') $('debug').hidden = false;
    showPrep(0, file ? 'Converting ' + file + '...' : 'Looking for the newest video in the test folder...');
    var token = ++yt.prepToken, misses = 0, stamp = null, followed = null, parked = false;
    function alive() { return token === yt.prepToken && current === item; }
    // Says why it can't play; plain ?test still looks out for the next video meanwhile.
    function park(msg) {
      prepFailed(msg);
      parked = true;
      if (watch) yt.prepTimer = setTimeout(poll, 2000);
    }
    function follow(s) {
      if (!alive()) return;
      misses = 0;
      if (stamp === null) stamp = s.stamp;
      if (s.stamp && s.stamp !== stamp) {
        // A newer video arrived (the Pi started it, or another file): join it, or start it for this
        // screen. The same video started again by another screen: only join it. (Two screens that
        // play different sounds would otherwise start it over for each other again and again.)
        if (watch && s.state !== 'none') return startTest(!s.auto && s.file === followed);
        return prepFailed('Another test was started (on another screen?). Reload to start this one again.');
      }
      followed = s.file;
      if (parked) {
        yt.prepTimer = setTimeout(poll, 2000);
        return;
      }
      s.rate = convRate(item, s);
      item.testStatus = s;
      if (s.title && s.title !== item.title) {
        item.title = s.title;
        $('title').textContent = s.title;
      }
      if (s.thumb && s.thumb !== item.thumb) {
        item.thumb = s.thumb;
        $('poster').src = s.thumb;
        if (!player || !player.stats().drawn) $('poster').hidden = false;
      }
      if (s.duration) item.duration = s.duration;
      if (s.state === 'failed') return park(s.error || 'It could not be converted.');
      if (s.state === 'none') return park('Another video was started on the video box.');
      if (s.state !== 'ready') {
        var f = s.file || file, mb = s.size ? ' (' + (s.size / 1e6).toFixed(1) + ' MB so far)' : '';
        showPrep(s.pct || 0, s.state === 'waiting' ? 'Waiting for ' + f + ' to be complete' + mb +
            (s.wait ? ': ' + s.wait : '') + '...'
          : s.writing ? 'Following ' + f + ' while it is written' + mb + '...'
          : (s.state === 'downloading' ? 'Feeding ' : 'Converting ') + f + '...');
      } else if (!player) {
        $('prep').hidden = true;
        item.manifest = s.manifest;
        createPlayer(item);
      }
      // (the numbers in the debug box; plain ?test also looks out for the next video)
      if (!s.finished || watch) yt.prepTimer = setTimeout(poll, player ? 2000 : 500);
    }
    function poll() {
      if (alive()) ytApi('GET', 'yt/api/test').then(follow, function (err) {
        if (!alive()) return;
        if (err.status === 0 && ++misses < 8) { yt.prepTimer = setTimeout(poll, 1500); return; }
        prepFailed(err.message);
      });
    }
    function post(kind) {
      if (!alive()) return;
      ytApi('POST', 'yt/api/test', {
        file: file, sound: params.audio || '', kind: kind, audio: ytAudio(), speed: +params.speed || 0,
        title: params.title || '', yt: params.yt || '', thumb: params.thumb || '',
        restart: !joinOnly && params.restart === '1', join: !!joinOnly
      }).then(follow, function (err) {
        if (!alive()) return;
        if (err.status === 409) return park(err.message); // (another screen's, for a sound this one can't play)
        var files = err.data && err.data.files;
        if (watch && err.data && err.data.novideo) { // the folder is there, with no video yet
          showPrep(0, 'Waiting for a video in the test folder: it starts by itself as soon as one arrives.');
          yt.prepTimer = setTimeout(function () { post(kind); }, 2000);
          return;
        }
        prepFailed(err.message);
        if (files) showTestFiles(files);
      });
    }
    ytKind.then(post);
  }

  // How fast the picture converts compared with how fast the recording
  // grows, over the last 30 s (below 1: the toy falls further behind).
  function convRate(item, s) {
    if (!s.writing || s.recorded == null || s.nosound || s.quiet) return null; // (silence keeps up with the picture)
    var now = Date.now(), h = item.rateHist = (item.rateHist || []).filter(function (x) { return now - x[0] < 30000; });
    h.push([now, s.converted || 0, s.recorded]);
    var dr = s.recorded - h[0][2];
    return dr > 5 ? ((s.converted || 0) - h[0][1]) / dr : null;
  }

  // The test file isn't there: the videos that are, to tap one (typing a
  // file name on a toy is hard).
  function showTestFiles(files) {
    var box = $('errorfiles');
    box.innerHTML = '';
    files.slice(0, 30).forEach(function (name) {
      var b = el('button', 'btn subtle', name);
      b.addEventListener('click', function () { location.href = testUrl(name); });
      box.appendChild(b);
    });
    box.hidden = !files.length;
  }

  function testUrl(name) {
    var q = ['test=' + encodeURIComponent(name)];
    for (var k in params) if (k !== 'test') q.push(encodeURIComponent(k) + '=' + encodeURIComponent(params[k]));
    return location.pathname + '?' + q.join('&');
  }

  // A browser that reloads the page by itself (a crash, a kid browser's own
  // rules) would restart the test each time: the screen flashes and nothing
  // ever plays. Several loads in a short time wait for a tap instead.
  var testLoads = [];
  function countTestLoad() {
    var now = Date.now(), nav = '';
    try { nav = performance.getEntriesByType('navigation')[0].type; } catch (e) { /* old browser */ }
    testLoads = store.get('testLoads', []).filter(function (t) { return now - t < 30000; });
    testLoads.push(now);
    store.set('testLoads', testLoads);
    testLoads.nav = nav;
  }

  function waitForTapToTest() {
    var item = { id: 'yt-test', test: true, title: params.title || params.test || 'Testing page', duration: 0,
                 thumb: '', manifest: null };
    showPlayerScreen(item);
    $('poster').removeAttribute('src');
    $('poster').hidden = true;
    if (params.debug !== '0') $('debug').hidden = false;
    showPrep(0, 'This page was loaded ' + testLoads.length + ' times in the last 30 seconds (' +
      (testLoads.nav || 'how: unknown') + '): is the browser reloading it by itself? Tap to start the test.');
    $('spinner').hidden = true;
    $('prepfill').parentNode.hidden = true;
    var go = function () {
      ['click', 'touchend', 'keydown'].forEach(function (t) { document.removeEventListener(t, go, true); });
      store.set('testLoads', []);
      $('prepfill').parentNode.hidden = false;
      startTest(); // (replaces this screen)
    };
    ['click', 'touchend', 'keydown'].forEach(function (t) { document.addEventListener(t, go, true); });
  }

  function testLines(t) {
    var out = [], src = t.source || [];
    for (var i = 0; i < src.length; i++) out.push((i ? '         ' : 'source   ') + src[i]);
    var conv = t.converted || 0, took = Math.max(0.1, t.elapsed || 0);
    out.push('convert  ' + (t.finished ? 'finished' : t.state) + '   ' + (t.segments || 0) + ' segments, ' +
      conv.toFixed(1) + ' of ' + (t.duration || 0).toFixed(1) + ' s in ' + took.toFixed(1) + ' s (' +
      (conv / took).toFixed(2) + 'x realtime' + (t.writing ? ', as fast as it is written' : '') + ')');
    out.push('         playable after ' + (t.readyAfter == null ? '-' : t.readyAfter.toFixed(1) + ' s') +
      '   picture fed ' + (t.speed ? 'at ' + t.speed + ' KB/s' : t.writing ? 'as it is written' : 'all at once'));
    var mb = ((t.size || 0) / 1e6).toFixed(1) + ' MB so far';
    if (testLoads.length > 1) out.push('page     loaded ' + testLoads.length + ' times in 30 s (last: ' + (testLoads.nav || '?') + ')');
    if (t.state === 'waiting') {
      out.push('waiting  ' + t.file + ' is still being written (' + mb + ') and can only play once it is complete:');
      out.push('         ' + (t.wait || '?'));
    }
    if (t.writing) {
      out.push('writing  ' + mb + '; plays while it is written, sound ' +
        (t.sound ? 'from ' + t.sound : t.live ? 'its own, streamed live' : 'its own'));
    }
    if (t.writing && t.recorded != null && !t.finished) {
      // (with no sound coming, how far the recording has got is not known: the picture then)
      var at = player ? player.currentTime : 0, rec = t.nosound || t.quiet ? null : t.recorded;
      out.push('live     ' + (rec != null ? 'recorded ' + rec.toFixed(1) + ' s, ' : '') + 'converted ' +
        conv.toFixed(1) + ' s, playing ' + at.toFixed(1) + ' s: ' + Math.max(0, (rec != null ? rec : conv) - at)
        .toFixed(1) + ' s behind the ' + (rec != null ? 'recording' : 'converted picture'));
      if (t.rate != null) {
        out.push('         converting at ' + t.rate.toFixed(2) + 'x the speed it is recorded' + (t.rate < 0.97
          ? ': TOO SLOW, the toy falls behind (record smaller or at a lower frame rate)' : ''));
      }
    }
    if (t.writing && t.nosound) {
      out.push('level    the recording has no sound track: silence instead (the sound is the clock)');
    } else if (t.level) {
      out.push('level    its sound: max ' + t.level.max.toFixed(0) + ' dB, mean ' + t.level.mean.toFixed(0) +
        ' dB over the last 3 s' + (t.level.max < -60 ? ': SILENT (the recording has no sound in it)' : ''));
    }
    if (t.writing && !t.nosound && t.filled >= 1) {
      out.push('         ' + t.filled.toFixed(0) + ' s of silence put in where its sound track had no sound' +
        (t.quiet ? ' (none now)' : ''));
    }
    // the live sound the Pi has sent (to every screen): a stream still sending while this one's
    // sound stands still ("loaded to" above) is held back somewhere on the way
    var ss = t.streams;
    if (ss && ss.started) {
      var open = ss.open.map(function (o) { return o.kb + ' KB in ' + o.seconds.toFixed(0) + ' s'; });
      out.push('streams  ' + ss.started + ' started, ' + (open.length ? open.length + ' sending now (' +
        open.join(', ') + ')' : 'none sending now'));
      if (ss.last) {
        out.push('         the last to end: ' + ss.last.kb + ' KB in ' + ss.last.seconds.toFixed(0) + ' s, then ' +
          ss.last.how);
      }
    }
    if (t.auto) out.push('         (started by the Pi when the file arrived)');
    return out;
  }

  function showPrep(pct, text) {
    $('prep').hidden = false;
    $('spinner').hidden = false;
    $('preptext').textContent = text;
    $('prepfill').style.width = Math.max(4, Math.min(100, pct)) + '%';
  }

  function prepFailed(msg) {
    $('prep').hidden = true;
    onError(new Error(msg));
  }

  // ------------------------------------------------- start from a tap ---

  function silentWav() {
    var n = 800, b = [];
    function str(s) { for (var i = 0; i < s.length; i++) b.push(s.charCodeAt(i)); }
    function u32(v) { b.push(v & 255, (v >> 8) & 255, (v >> 16) & 255, (v >>> 24) & 255); }
    function u16(v) { b.push(v & 255, (v >> 8) & 255); }
    str('RIFF'); u32(36 + n); str('WAVE'); str('fmt '); u32(16); u16(1); u16(1);
    u32(8000); u32(8000); u16(1); u16(8); str('data'); u32(n);
    for (var i = 0; i < n; i++) b.push(128);
    return 'data:audio/wav;base64,' + btoa(String.fromCharCode.apply(null, b));
  }

  // Older Chromium only lets an element play sound after it was started by
  // a tap, so "touch" the shared <audio> element during the first tap.
  function unlockAudio() {
    if (audioUnlocked) return;
    audioUnlocked = true;
    try {
      audio.src = silentWav();
      var p = audio.play();
      audio.pause();
      if (p && p.catch) p.catch(noop);
    } catch (e) { /* ignore */ }
  }

  function goFullscreen() {
    var d = document, e = d.documentElement;
    if (d.fullscreenElement || d.webkitFullscreenElement) return;
    var fn = e.requestFullscreen || e.webkitRequestFullscreen;
    if (!fn) return;
    try {
      var p = fn.call(e);
      if (p && p.catch) p.catch(noop);
    } catch (err) { /* blocked: fine */ }
  }

  function openItem(id) {
    unlockAudio();
    goFullscreen();
    openedFromHome = true;
    location.hash = '#/play/' + id;
  }

  function goHome() {
    if (openedFromHome && /^#\/(play|yt)\//.test(location.hash)) history.back();
    else location.replace('#/');
  }

  function route() {
    // the testing page has no address of its own (see the start below)
    if (testMode && (location.hash === '' || location.hash === '#' || location.hash === '#/test')) {
      if (!current || current.id !== 'yt-test') {
        if (testLoads.length >= 4) waitForTapToTest();
        else startTest();
      }
      return;
    }
    var y = /^#\/yt\/([\w-]{11})$/.exec(location.hash);
    if (y) {
      if (!current || current.id !== 'yt-' + y[1]) startYouTube(y[1]);
      return;
    }
    if (!catalog) return;
    var m = /^#\/play\/([\w-]+)/.exec(location.hash);
    var item = m && itemsById[m[1]];
    if (item) {
      if (!current || current.id !== item.id) startPlayer(item);
    } else if (current) {
      stopPlayer();
    }
  }

  window.addEventListener('hashchange', route);

  // ----------------------------------------------------------- player ---

  function setPlayingClass(on) {
    var p = $('player');
    if (on) p.classList.add('is-playing'); else p.classList.remove('is-playing');
  }

  function showControls() {
    $('controls').classList.remove('hide');
    clearTimeout(timers.hide);
    if (player && player.state === 'playing' && !dragging) {
      timers.hide = setTimeout(function () { $('controls').classList.add('hide'); }, 3000);
    }
  }

  function toast(text) {
    var t = $('toast');
    t.textContent = text;
    t.hidden = false;
    clearTimeout(timers.toast);
    timers.toast = setTimeout(function () { t.hidden = true; }, 1600);
  }

  function savePos() {
    if (!player || !current || current.test || player.state === 'error' || player.state === 'loading') return;
    var t = player.currentTime;
    if (t > 0) store.set('pos.' + current.id, Math.round(t));
  }

  function acquireWakeLock() {
    if (!navigator.wakeLock || wakeLock) return;
    navigator.wakeLock.request('screen').then(function (l) {
      wakeLock = l;
      l.addEventListener('release', function () { wakeLock = null; });
    }, noop);
  }

  function releaseWakeLock() {
    if (wakeLock) { try { wakeLock.release(); } catch (e) { /* ignore */ } }
    wakeLock = null;
  }

  function onState(s) {
    $('spinner').hidden = !(s === 'loading' || s === 'buffering' || s === 'seeking');
    if (s === 'buffering' && player && player.edgeWait) {
      showPrep(100, 'Still getting the next part ready...');
      $('prepfill').parentNode.hidden = true;
    } else if (!$('prep').hidden && player) {
      $('prep').hidden = true;
      $('prepfill').parentNode.hidden = false;
    }
    if (s === 'playing') {
      setPlayingClass(true);
      acquireWakeLock();
      showControls();
    } else if (s === 'paused' || s === 'blocked' || s === 'ended') {
      setPlayingClass(false);
      releaseWakeLock();
      savePos();
      showControls();
    }
  }

  function onError(err) {
    $('spinner').hidden = true;
    $('prep').hidden = true;
    $('errordetail').textContent = err && err.message ? err.message : String(err);
    $('errorcard').hidden = false;
    $('controls').classList.add('hide');
  }

  function onEnded() {
    if (current && current.test) return; // the testing page stays (controls on, scrub back)
    if (current) store.del('pos.' + current.id);
    goHome();
  }

  function startPlayer(item) {
    showPlayerScreen(item);
    createPlayer(item);
  }

  function showPlayerScreen(item) {
    if (current) stopPlayer(true);
    if ($('player').hidden) homeScroll = window.pageYOffset || 0;
    current = item;
    $('home').hidden = true;
    $('player').hidden = false;
    $('poster').src = item.thumb;
    $('poster').hidden = false;
    $('title').textContent = item.title;
    $('errorcard').hidden = true;
    $('errorfiles').hidden = true;
    $('prep').hidden = true;
    setPlayingClass(false);
    showControls();
    timers.ui = setInterval(updateUI, 250);
    updateUI();
  }

  function createPlayer(item) {
    var cfg = {};
    var base = (catalog && catalog.player) || {};
    for (var k in base) cfg[k] = base[k];
    var off = store.get('avOffsetMs', null);
    if (off !== null) cfg.avOffsetMs = off;

    var p = new TStream.CanvasPlayer({
      stage: $('stage'),
      audio: audio,
      config: cfg,
      backend: params.backend || null,
      onState: onState,
      onError: onError,
      onEnded: onEnded
    });
    player = p;
    var pos = item.test ? 0 : store.get('pos.' + item.id, 0);
    var start = pos > 10 && pos < item.duration - 30 ? pos : 0;
    // a recording still being written: from just behind where it has got to
    if (item.test && item.testStatus && item.testStatus.writing) start = Infinity;
    p.load(item.manifest, start).then(function () {
      // not if the screen went off or Home was pressed while loading
      if (player === p && !document.hidden) p.play();
    }, noop);

    timers.save = setInterval(function () { if (player && player.state === 'playing') savePos(); }, 5000);
    if (params.debug === '1' || (item.test && params.debug !== '0')) $('debug').hidden = false;
    updateUI();
  }

  function stopPlayer(switching) {
    savePos();
    clearTimeout(yt.prepTimer);
    yt.prepToken++;
    clearInterval(timers.ui);
    clearInterval(timers.save);
    clearTimeout(timers.hide);
    releaseWakeLock();
    if (player) player.destroy();
    player = null;
    current = null;
    dragging = false;
    $('prep').hidden = true;
    if (switching) return;
    $('player').hidden = true;
    $('home').hidden = false;
    renderGrid();
    window.scrollTo(0, homeScroll);
    loadCatalog(); // pick up videos that finished converting meanwhile
  }

  function updateUI() {
    var t = player ? player.currentTime : 0, d = (player && player.duration) || (current && current.duration) || 0;
    var scrub = $('scrub');
    if (!dragging) {
      if (+scrub.max !== d && d > 0) scrub.max = d;
      scrub.value = t;
      $('elapsed').textContent = fmt(t);
    }
    $('total').textContent = fmt(d);
    if (!player) {
      if (current && current.test && !$('debug').hidden) renderDebug(null);
      return;
    }
    // still converting (YouTube): the part that can play is the lighter one
    var avail = player.growing && d ? Math.min(100, player.availableEnd() / d * 100) : 100;
    scrub.style.setProperty('--avail', avail.toFixed(1) + '%');
    var s = player.stats();
    if (s.drawn > 0) $('poster').hidden = true;
    if (!$('debug').hidden) renderDebug(s);
  }

  function renderDebug(s) {
    var lines = !s ? [] : [
      'backend  ' + s.backend + '  (' + s.detail + ')',
      'codec    ' + s.codec,
      'audio    ' + s.audio +
        (s.live ? '  (live stream' + (s.audioBase ? ' from ' + s.audioBase.toFixed(1) + ' s' : '') + ')' : ''),
      'sound    ' + (s.audioEl.paused ? 'paused' : 'playing') + ', ready ' + s.audioEl.ready + ', network ' +
        s.audioEl.net + ', volume ' + s.audioEl.volume.toFixed(2) + (s.audioEl.muted ? ' MUTED' : '') +
        (s.audioEl.error ? ' ERROR ' + s.audioEl.error : '') + ', loaded to ' + s.audioEl.bufferedTo.toFixed(1) +
        ' s, clock steps ' + s.clockStepMs.toFixed(0) + ' ms',
      'state    ' + s.state + '   clock ' + s.clock.toFixed(3) + '   audio ' + s.audioTime.toFixed(3),
      'drift    ' + s.driftMs.toFixed(0) + ' ms   behind ' + s.behindMs.toFixed(0) + ' ms   draw late ' +
        s.lastLateMs.toFixed(0) + ' ms (max ' + s.maxLateMs.toFixed(0) + ')',
      'fps      ' + s.fps.toFixed(1) + '   drawn ' + s.drawn + '   dropped ' + s.dropped + '   preroll ' + s.preroll,
      'buffer   ' + s.bufferedSec.toFixed(1) + ' s ahead, ' + s.segmentsCached + ' segments, ' + s.queued + ' frames queued',
      'resync   manual ' + s.resyncs + '   auto ' + s.autoResyncs + '   decoder errors ' + s.errors + '   stalls ' + s.stalls,
      'offset   video ' + (s.avOffsetMs >= 0 ? '+' : '') + s.avOffsetMs + ' ms',
      'page     ' + location.protocol + ' secure=' + !!window.isSecureContext + '  ' + window.innerWidth + 'x' +
        window.innerHeight + ' @' + (window.devicePixelRatio || 1)
    ];
    if (s && s.switchedFrom) lines.push('fallback switched from ' + s.switchedFrom);
    if (s && s.lastError) lines.push('error    ' + s.lastError);
    if (s && s.growing) {
      lines.push('growing  ' + s.availableEnd.toFixed(1) + ' s playable' +
        (player && player.edgeWait ? ', waiting at the edge until ' + player.edgeNeed() + ' s ahead are ready' : '') +
        (player && player.edgeWaits ? '   (waited ' + player.edgeWaits + 'x)' : '') +
        (s.liveSkips ? '   (skipped forward ' + s.liveSkips + 'x to catch up)' : ''));
    }
    if (s && s.liveRestarts) {
      lines.push('restart  the live sound started again ' + s.liveRestarts + 'x (the last time: ' + s.liveWhy + ')');
    }
    if (current && current.testStatus) lines = lines.concat(testLines(current.testStatus));
    $('debugtext').textContent = lines.join('\n');
  }

  function togglePlay() {
    if (!player) return;
    if (player.state === 'playing' || player.state === 'buffering') player.pause();
    else player.play();
  }

  function seekTo(t) {
    player.seek(t);
  }

  function seekBy(dt) {
    if (!player) return;
    var d = player.duration || 0;
    seekTo(Math.max(0, Math.min(d, player.currentTime + dt)));
    showControls();
  }

  // A tap on hidden controls only reveals them. Without this, the button
  // that appears under the finger (Back, pause, the scrub bar...) would get
  // the same tap, because Chrome hit-tests the click after the reveal.
  var revealing = false;
  function onPress(e) {
    if (!$('errorcard').hidden && $('errorcard').contains(e.target)) { // its buttons work at the first tap
      revealing = false;
      return;
    }
    if (e.type === 'pointerdown' || !revealing) revealing = $('controls').classList.contains('hide');
    if (e.type === 'touchstart' && revealing && e.cancelable) e.preventDefault(); // no click, no slider jump
    showControls();
  }
  $('player').addEventListener('pointerdown', onPress, true);
  $('player').addEventListener('touchstart', onPress, { capture: true, passive: false });
  $('player').addEventListener('click', function (e) {
    if (!revealing) return;
    revealing = false;
    e.stopPropagation();
    e.preventDefault();
  }, true);
  $('back').addEventListener('click', goHome);
  $('errorback').addEventListener('click', goHome);
  $('bigplay').addEventListener('click', togglePlay);
  $('playpause').addEventListener('click', togglePlay);
  $('back10').addEventListener('click', function () { seekBy(-10); });
  $('fwd10').addEventListener('click', function () { seekBy(10); });
  $('resync').addEventListener('click', function () {
    if (!player) return;
    player.resync();
    toast('Picture re-synced to sound');
  });

  var scrub = $('scrub');
  scrub.addEventListener('input', function () {
    dragging = true;
    clearTimeout(timers.hide);
    $('elapsed').textContent = fmt(+scrub.value);
  });
  // 'change' does not come if the thumb ends where it started or the touch
  // is cancelled, so end the drag on any of these.
  function endDrag() {
    if (!dragging) return;
    dragging = false;
    if (player && Math.abs(+scrub.value - player.currentTime) > 0.3) seekTo(+scrub.value);
    showControls();
  }
  ['change', 'pointerup', 'pointercancel', 'touchend', 'touchcancel', 'blur'].forEach(function (t) {
    scrub.addEventListener(t, endDrag);
  });

  // Debug overlay: tap the top-right corner 5 times.
  var cornerTaps = [];
  $('corner').addEventListener('click', function () {
    var n = Date.now();
    cornerTaps.push(n);
    cornerTaps = cornerTaps.filter(function (t) { return n - t < 3000; });
    if (cornerTaps.length >= 5) {
      cornerTaps = [];
      $('debug').hidden = !$('debug').hidden;
      if (player) renderDebug(player.stats());
    }
  });
  $('debugclose').addEventListener('click', function () { $('debug').hidden = true; });
  function nudge(ms) {
    if (!player) return;
    var v = player.stats().avOffsetMs + ms;
    player.setAvOffsetMs(v);
    store.set('avOffsetMs', v);
  }
  $('avminus').addEventListener('click', function () { nudge(-20); });
  $('avplus').addEventListener('click', function () { nudge(20); });

  document.addEventListener('visibilitychange', function () {
    if (!player) return;
    if (document.hidden) {
      savePos();
      player.pause();
    } else if (player.state === 'playing') {
      acquireWakeLock();
    }
  });
  window.addEventListener('pagehide', savePos);

  document.addEventListener('keydown', function (e) {
    if (!player) return;
    if (e.key === ' ' || e.key === 'k') { togglePlay(); e.preventDefault(); }
    else if (e.key === 'ArrowLeft') seekBy(-10);
    else if (e.key === 'ArrowRight') seekBy(10);
    else if (e.key === 'Escape') goHome();
  });

  // Block the long-press menu and pinch zoom that toddlers trigger.
  document.addEventListener('contextmenu', function (e) { e.preventDefault(); });
  document.addEventListener('gesturestart', function (e) { e.preventDefault(); });

  // Videos added from the phone appear on the home screen by themselves,
  // but never while a finger is on the grid (cards would move under it).
  document.addEventListener('touchstart', function () { lastTouch = Date.now(); }, true);
  document.addEventListener('pointerdown', function () { lastTouch = Date.now(); }, true);
  setInterval(function () {
    if (!current && catalog && !document.hidden && Date.now() - lastTouch > 30000) loadCatalog();
  }, 60000);

  if (testMode) {
    countTestLoad();
    // Never change the address on load: a kid browser that checks every
    // address against its allowed sites loads the page again for each
    // change, even to #..., and that load changed it again: about 8 loads
    // a second, the screen flashing, the test never playing.
    route();
    // A page can't go full screen (or always start sound) by itself: the
    // first tap or key does.
    var firstTap = function () {
      ['click', 'touchend', 'keydown'].forEach(function (t) { document.removeEventListener(t, firstTap, true); });
      if (!player) unlockAudio();
      goFullscreen();
    };
    ['click', 'touchend', 'keydown'].forEach(function (t) { document.addEventListener(t, firstTap, true); });
  }
  loadYtInfo().then(loadCatalog).then(route);

  window.TStreamApp = { get player() { return player; }, store: store };
})();
