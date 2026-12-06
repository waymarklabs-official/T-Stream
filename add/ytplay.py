"""YouTube on the toy: the signed-in Home feed, Subscriptions and search, and
videos that start playing while they are still being converted.

Used by addserver.py, which serves it under /yt/api/ to the toy (home network,
hotspot - where YouTube needs internet it doesn't have - and the toy's secret
Funnel link).

A tapped video:
  1. yt-dlp reads its formats once (-J). Two downloads then run side by side
     from that: the picture (480 on the short side, H.264 when YouTube has
     it) and the sound (Opus or AAC), which the toy plays as it is, so
     nothing waits for sound to be converted.
  2. ffmpeg converts the picture while it is still downloading (it reads the
     growing file) into the one video format this toy plays (H.264 or
     MPEG-1). Every 4-second segment goes into the manifest as soon as it
     exists, marked "growing".
  3. The toy starts once the sound is complete and the first segments are
     there; its player waits at the conversion edge if it ever catches up.
Converted videos stay in site/media/yt/<kind>/<id>/ as a cache; the least
recently watched go first when it grows past its size limit.

The testing page (the toy page with ?test, see TestBuild) puts a file from
ROOT/test/ through the same conversion, into site/media/yt/_test/.
"""

import bisect
import json
import os
import queue
import re
import secrets
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager, nullcontext
from fractions import Fraction

YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
FEEDS = {"home": ":ytrec", "subs": ":ytsubs"}
FEED_MINUTES = 10
SEARCH_MINUTES = 30
LIST_MAX = 48                     # videos per feed or search
CACHE_BYTES = int(os.environ.get("TSTREAM_YT_CACHE_BYTES") or 3 * 10 ** 9)  # kept for replay
THUMBS_MAX = 3000
READY_SEGMENTS = 2                # 8 s converted ahead before the toy starts (4 s for a recording)
LIVE_SEGMENT_SECONDS = 2.0        # a recording followed as it is written: shorter segments, less delay
MAX_SECONDS = 4 * 3600
KINDS = ("h264", "mpeg1")
AUDIO = {  # what the toy can play -> how YouTube's sound is kept (no re-encoding)
    # Opus from YouTube's WebM, copied into Ogg: the format the library's videos use
    "opus": {"ext": ".opus", "mime": "audio/ogg; codecs=opus", "sort": "opus", "src_ext": ("webm",),
             "copy": ["-f", "ogg"]},
    "mp4": {"ext": ".m4a", "mime": 'audio/mp4; codecs="mp4a.40.2"', "sort": "aac", "src_ext": ("m4a", "mp4")},
}
AUDIO_NAMES = ("opus", "mp4", "mp3")
TEST_NAME = re.compile(r"^[^/\\\x00-\x1f.][^/\\\x00-\x1f]{0,200}$")  # a file right in ROOT/test/
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXTS = (".mp4", ".m4v", ".mov", ".mkv", ".webm", ".ts", ".m2ts", ".mts", ".avi", ".flv", ".mpg", ".mpeg",
              ".3gp", ".ogv", ".wmv")  # the testing page's choice when no file is named
WRITING_SECONDS = float(os.environ.get("TSTREAM_TEST_SETTLE") or 10)  # a test file changed this recently is still being written
QUIET_SECONDS = 2.0               # a recording's sound track this long without sound: silence instead, up to the picture
LIVE_FAULT = os.environ.get("TSTREAM_TEST_LIVE_FAULT")  # tests only: a file, see live_fault


class RWLock:
    """Many yt-dlp runs at once (a download, a search...), but an update of
    yt-dlp itself runs alone."""

    def __init__(self):
        self.cond = threading.Condition()
        self.readers = 0
        self.writer = False

    @contextmanager
    def shared(self):
        with self.cond:
            while self.writer:
                self.cond.wait()
            self.readers += 1
        try:
            yield
        finally:
            with self.cond:
                self.readers -= 1
                self.cond.notify_all()

    @contextmanager
    def exclusive(self):
        with self.cond:
            while self.writer or self.readers:
                self.cond.wait()
            self.writer = True
        try:
            yield
        finally:
            with self.cond:
                self.writer = False
                self.cond.notify_all()


def clean_query(q):
    q = re.sub(r"[\x00-\x1f\x7f]+", " ", str(q or "")).strip()
    return q[:100]


class YouTube:
    def __init__(self, app, Http, friendly_error, ytdlp_broken):
        self.app = app
        self.Http = Http
        self.friendly_error = friendly_error
        self.ytdlp_broken = ytdlp_broken
        self.dir = os.path.join(app.media, "yt")
        self.work = os.path.join(app.incoming, ".yt")
        self.thumbs = os.path.join(app.state, "yt-thumbs")
        self.cookies = os.path.join(app.state, "youtube-cookies.txt")
        self.index_path = os.path.join(app.state, "yt-cache.json")
        self.test_dir = os.path.join(app.root, "test")
        for d in (self.dir, self.thumbs):
            os.makedirs(d, exist_ok=True)
        shutil.rmtree(self.work, ignore_errors=True)  # a restart interrupted these
        shutil.rmtree(os.path.join(self.dir, "_test"), ignore_errors=True)
        os.makedirs(self.work, exist_ok=True)
        self.lock = threading.Lock()
        self.cache = self.app_read(self.index_path, {})
        self.lists = {}   # url -> (time, items)
        self.build = None
        self._drop_unfinished()
        self.toy_path = os.path.join(app.state, "test-toy.json")
        self.test_toy = self.app_read(self.toy_path, {})  # the formats the toy asked for last, see watch_tests
        self.test_seen = {}    # the test folder's videos: name -> what the watcher knows
        self.test_newest = None

    def app_read(self, path, default):
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def save_cache(self):
        with self.lock:
            tmp = "%s.%d.tmp" % (self.index_path, os.getpid())
            with open(tmp, "w") as f:
                json.dump(self.cache, f, indent=1)
            os.replace(tmp, self.index_path)

    def _drop_unfinished(self):
        """Builds a restart cut off: their files go (the next tap starts over)."""
        for key in [k for k, v in self.cache.items() if not v.get("complete")]:
            shutil.rmtree(os.path.join(self.dir, key), ignore_errors=True)
            del self.cache[key]
        for kind in KINDS:
            d = os.path.join(self.dir, kind)
            if os.path.isdir(d):
                for vid in os.listdir(d):
                    if "%s/%s" % (kind, vid) not in self.cache:
                        shutil.rmtree(os.path.join(d, vid), ignore_errors=True)
        self.save_cache()

    # --------------------------------------------------------------- info ---
    def info(self):
        return {"enabled": bool(self.app.ytdlp_cmd()), "signedIn": os.path.exists(self.cookies)}

    def signed_in_since(self):
        try:
            return int(os.stat(self.cookies).st_mtime)
        except OSError:
            return None

    def set_cookies(self, text):
        """The cookies.txt a parent exported from a signed-in browser."""
        text = text.lstrip("\ufeff").replace("\r\n", "\n")
        lines = []
        for l in text.split("\n"):
            if l.startswith("#HttpOnly_"):  # how exporters mark the sign-in cookies, not a comment
                l = l[len("#HttpOnly_"):]
            if l.strip() and not l.startswith("#"):
                lines.append(l)
        names = {l.split("\t")[5] for l in lines if l.count("\t") >= 6 and "youtube.com" in l.split("\t")[0]}
        if not lines or not names:
            raise self.Http(400, "That isn't a cookies.txt with YouTube cookies. Export it from youtube.com "
                            "(signed in) with a cookies.txt browser extension.")
        if not names & {"SAPISID", "__Secure-3PAPISID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO"}:
            raise self.Http(400, "These YouTube cookies are from a browser that isn't signed in. Sign in to YouTube "
                            "first, then export them again.")
        fd = os.open(self.cookies + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text if text.startswith("# Netscape") else "# Netscape HTTP Cookie File\n" + text)
        os.replace(self.cookies + ".tmp", self.cookies)
        with self.lock:
            self.lists = {}
        return {"ok": True}

    def sign_out(self):
        try:
            os.remove(self.cookies)
        except OSError:
            pass
        with self.lock:
            self.lists = {}
        return {"ok": True}

    # ------------------------------------------------------------ browsing ---
    def feed(self, name):
        if name not in FEEDS:
            raise self.Http(404, "not found")
        if not os.path.exists(self.cookies):
            raise self.Http(403, "Sign in to YouTube first: on the Add videos page (phone), Help and settings.")
        return self._list(FEEDS[name], FEED_MINUTES, use_cookies=True)

    def search(self, q):
        q = clean_query(q)
        if not q:
            return {"items": []}
        # without the sign-in: the account is used for its Home and Subscriptions lists only
        return self._list("ytsearch%d:%s" % (LIST_MAX, q), SEARCH_MINUTES, use_cookies=False)

    def _list(self, url, minutes, use_cookies):
        with self.lock:
            hit = self.lists.get(url)
        if hit and time.time() - hit[0] < minutes * 60:
            return {"items": hit[1]}
        if not self.app.ytdlp_cmd():
            raise self.Http(503, "The YouTube downloader is not installed on the Pi yet (tstream update).")
        args = ["--ignore-config", "--flat-playlist", "-J", "-I", ":%d" % LIST_MAX,
                "--cache-dir", os.path.join(self.app.state, "yt-dlp-cache")]
        with self._cookie_copy(use_cookies) as jar:
            if jar:
                args += ["--cookies", jar]
            try:
                p = self.app.run_ytdlp(args + ["--", url], timeout=120)
            except subprocess.TimeoutExpired:
                raise self.Http(504, "YouTube took too long to answer. Try again.")
        low = p.stderr.lower()
        if url in FEEDS.values() and ("no longer valid" in low or (p.returncode != 0 and any(
                w in low for w in ("sign in", "log in", "login", "--cookies")))):
            raise self.Http(403, "YouTube signed the toy out. Sign in again on the Add videos page (phone), "
                            "under YouTube on the toy.")
        if p.returncode != 0:
            raise self.Http(502, self.friendly_error(p.stderr))
        try:
            info = json.loads(p.stdout)
        except ValueError:
            raise self.Http(502, "YouTube's answer could not be read.")
        items = []
        for e in info.get("entries") or []:
            vid = e.get("id")
            if not vid or not YT_ID.match(str(vid)):
                continue
            if e.get("live_status") in ("is_live", "is_upcoming", "post_live") or e.get("is_live"):
                continue  # live streams: not yet
            items.append({"id": vid, "title": str(e.get("title") or "")[:200],
                          "channel": str(e.get("channel") or e.get("uploader") or "")[:100],
                          "duration": e.get("duration"),
                          "thumb": "yt/api/thumb/%s.jpg" % vid})
        with self.lock:
            self.lists[url] = (time.time(), items)
            for old in sorted(self.lists, key=lambda u: self.lists[u][0])[:-30]:
                del self.lists[old]
        return {"items": items}

    @contextmanager
    def _cookie_copy(self, use):
        """yt-dlp writes its cookie jar back when it exits; several at once
        would garble the parent's file, so each run gets its own copy."""
        if not use or not os.path.exists(self.cookies):
            yield None
            return
        fd, path = tempfile.mkstemp(prefix="yt-cookies-")
        try:
            with os.fdopen(fd, "wb") as f, open(self.cookies, "rb") as src:
                shutil.copyfileobj(src, f)
            yield path
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def thumb(self, vid):
        if not YT_ID.match(vid):
            raise self.Http(404, "not found")
        path = os.path.join(self.thumbs, vid + ".jpg")
        old = None
        try:
            with open(path, "rb") as f:
                old = f.read()
            if time.time() - os.stat(path).st_mtime < 7 * 86400:
                return old
        except OSError:
            pass
        url = "https://i.ytimg.com/vi/%s/mqdefault.jpg" % vid
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "T-Stream"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read(300 * 1024)
        except Exception:
            if old:
                return old  # no internet (the car): the old picture will do
            raise self.Http(502, "no picture")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        if secrets.randbelow(50) == 0:  # now and then: keep the newest pictures only
            names = sorted(os.listdir(self.thumbs), key=lambda n: os.stat(os.path.join(self.thumbs, n)).st_mtime)
            for n in names[:-THUMBS_MAX]:
                try:
                    os.remove(os.path.join(self.thumbs, n))
                except OSError:
                    pass
        return data

    # ------------------------------------------------------------ playing ---
    def play(self, vid, kind, audio_ok):
        """Starts converting this video for the toy, or joins the build that
        is already doing it; returns its status."""
        if not YT_ID.match(str(vid)) or kind not in KINDS:
            raise self.Http(400, "bad video")
        audio_ok = [a for a in (audio_ok or []) if a in AUDIO_NAMES] or ["mp3"]
        key = "%s/%s" % (kind, vid)
        with self.lock:
            b = self.build
            if b and b.key == key and b.state != "failed":
                return b.status()
            have = self._cached(vid, kind, audio_ok)
            if have:
                self.cache[have]["last"] = int(time.time())
                ready = {"state": "ready", "pct": 100, "manifest": self.manifest_url(have)}
            else:
                ready = None
                if b and b.state not in ("done", "failed"):
                    b.cancel()  # one at a time: a new tap means the child chose something else
                self.build = b = Build(self, vid, kind, audio_ok)
        if ready:
            self.save_cache()
            return ready
        b.start()
        return b.status()

    def _cached(self, vid, kind, audio_ok):
        """A finished copy this toy can play (under self.lock): its own kind,
        or MPEG-1, which plays everywhere."""
        for k in (kind, "mpeg1") if kind != "mpeg1" else (kind,):
            key = "%s/%s" % (k, vid)
            entry = self.cache.get(key)
            if entry and entry.get("complete") and entry.get("audio", "mp3") in audio_ok and \
                    os.path.exists(os.path.join(self.dir, key, "manifest.json")):
                return key
        return None

    def status(self, vid, kind):
        key = "%s/%s" % (kind, vid)
        with self.lock:
            b = self.build
            entry = self.cache.get(key)
        if b and b.key == key:
            return b.status()
        if entry and entry.get("complete"):
            return {"state": "ready", "pct": 100, "manifest": self.manifest_url(key)}
        return {"state": "none"}

    def watched(self, kind, audio_ok):
        """The videos already converted for this toy, last watched first: they
        play without internet (the car hotspot)."""
        audio_ok = [a for a in (audio_ok or []) if a in AUDIO_NAMES] or ["mp3"]
        items, seen = [], set()
        with self.lock:
            entries = sorted(self.cache.items(), key=lambda kv: -kv[1].get("last", 0))
            for key, e in entries:
                vid = key.split("/", 1)[1]
                if vid in seen or not self._cached(vid, kind if kind in KINDS else "mpeg1", audio_ok):
                    continue
                seen.add(vid)
                items.append({"id": vid, "title": e.get("title", ""), "channel": e.get("channel", ""),
                              "duration": e.get("duration"), "thumb": "yt/api/thumb/%s.jpg" % vid})
        return {"items": items}

    def manifest_url(self, key):
        m = self.app_read(os.path.join(self.dir, key, "manifest.json"), {})
        return "media/yt/%s/manifest.json?v=%s" % (key, m.get("v", ""))

    def make_room(self, need):
        """Drops the least recently watched videos until the cache is under its
        limit and `need` more bytes fit on the card."""
        with self.lock:
            keys = sorted((k for k, v in self.cache.items() if v.get("complete")),
                          key=lambda k: self.cache[k].get("last", 0))
            total = sum(v.get("bytes", 0) for v in self.cache.values())
        for k in keys:
            free = shutil.disk_usage(self.dir).free
            if total <= CACHE_BYTES and free >= need:
                break
            entry = self.cache.get(k, {})
            if time.time() - entry.get("last", 0) < 600:
                continue  # may be playing right now
            total -= entry.get("bytes", 0)
            shutil.rmtree(os.path.join(self.dir, k), ignore_errors=True)
            with self.lock:
                self.cache.pop(k, None)
        self.save_cache()
        free = shutil.disk_usage(self.dir).free
        if free < need:
            raise self.Http(507, "The Pi's memory card is too full for this video. Remove some videos from the "
                            "toy (Add videos page, On the toy).")

    # ------------------------------------------------------------ testing ---
    def test(self, name, sound, kind, audio_ok, speed=0, title="", yt_id=None, thumb_file=None, thumb_id=None,
             restart=False, join_only=False):
        """The testing page: converts ROOT/test/<name> exactly like a tapped
        YouTube video (it takes the one conversion slot) and returns its
        status. sound: another file there to use as the sound; speed: KB/s to
        feed the picture at, like a download (0: all of it at once); yt_id: a
        YouTube video whose title and picture to show. The same test asked
        for again (a reload, or the watcher started it already) is joined,
        not started over, unless restart. join_only: only join (a page
        following a test another screen started), never start one (409)."""
        if kind not in KINDS:
            raise self.Http(400, "bad kind")
        audio_ok = [a for a in (audio_ok or []) if a in AUDIO_NAMES] or ["mp3"]
        path = self._test_file(name) if name else self._newest_test_file(sound)
        sound_path = self._test_file(sound) if sound else None
        if thumb_file:
            if os.path.splitext(thumb_file)[1].lower() not in IMAGE_EXTS:
                raise self.Http(400, "The picture must be a .jpg, .png or .webp file.")
            self._test_file(thumb_file)
        try:
            speed = float(speed or 0)
        except (TypeError, ValueError):
            raise self.Http(400, "speed is KB per second, e.g. 300")
        return self._start_test(path, kind, audio_ok, (sound_path, max(0.0, speed), clean_query(title), yt_id,
                                                       thumb_file, thumb_id), join=not restart, join_only=join_only)

    def _start_test(self, path, kind, audio_ok, ask, join=True, auto=False, join_only=False):
        """Joins the running test when it is this one and this screen can
        play it, else starts it. Two screens on the testing page (the toy
        and a phone) that play different sounds would otherwise start it
        over for each other again and again: the same test for a screen that
        can't play its sound starts over in a sound both can play (MP3 at
        least), and a page that follows a test another screen started only
        joins (join_only: 409 if it can't play it)."""
        with self.lock:
            old = self.build
            same = join and isinstance(old, TestBuild) and old.same_test(path, kind, ask)
            if same and (old.plays_on(audio_ok) or join_only and old.state == "failed"):
                return old.status()
            if join_only:
                raise self.Http(409, "Another screen started this test again, for a picture or sound this screen "
                                     "can't play. Reload to play it here (it then starts over).")
            if same and old.state != "failed":  # (both screens can play this)
                audio_ok = [a for a in audio_ok if a in old.audio_ok] or ["mp3"]
            b = TestBuild(self, kind, audio_ok, path, *ask, auto=auto)
            if old and old.state not in ("done", "failed"):
                old.cancel()
            self.build = b
            b.start()
        if not auto:
            self._remember_toy(kind, audio_ok)  # what the watcher starts the next arrival in
        return b.status()

    def _remember_toy(self, kind, audio_ok):
        toy = {"kind": kind, "audio": audio_ok}
        if toy != self.test_toy:
            self.test_toy = toy
            try:
                tmp = "%s.%d.tmp" % (self.toy_path, os.getpid())
                with open(tmp, "w") as f:
                    json.dump(toy, f)
                os.replace(tmp, self.toy_path)
            except OSError:
                pass

    def watch_tests(self):
        """Every second (addserver runs this): a video that arrives in the
        test folder starts converting at once, before any page asks for it
        (the page then joins it), and only the newest video stays there:
        older ones are deleted, so an older file is never converted again.
        config.json "testFolder": "autoStart", "keepNewest" turn these off.
        Files that were there when the Pi started don't start by themselves."""
        first = True
        while True:
            try:
                self._watch_tests(first)
                first = False
            except Exception as e:
                self.app.log("test folder: %s" % e)
            time.sleep(1)

    def _watch_tests(self, first):
        opts = self.app.config().get("testFolder") or {}
        auto, keep = opts.get("autoStart", True) is not False, opts.get("keepNewest", True) is not False
        try:
            names = os.listdir(self.test_dir)
        except OSError:
            return
        now, seen = time.time(), {}
        for n in names:
            if n.startswith(".") or os.path.splitext(n)[1].lower() not in VIDEO_EXTS or not TEST_NAME.match(n):
                continue
            try:
                st = os.stat(os.path.join(self.test_dir, n))
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            ident, old = (st.st_dev, st.st_ino), self.test_seen.get(n)
            if old and old["ident"] == ident and st.st_size >= old["size"]:
                seen[n] = dict(old, size=st.st_size)
            else:  # new, or copied over (another file, or the same one written again from the start)
                seen[n] = {"ident": ident, "size": st.st_size, "at": st.st_mtime if first else now,
                           "new": not first, "what": None}
        self.test_seen = seen
        order = sorted(seen, key=lambda n: seen[n]["at"], reverse=True)  # the last to arrive first
        newest = None
        for n in order:
            e = seen[n]
            if e["what"] is None:
                e["what"] = self._test_what(os.path.join(self.test_dir, n))
            if e["what"] != "sound":  # a picture, or not readable yet (it may be arriving)
                newest = n
                break
        self.test_newest = newest if auto or keep else None
        if newest is None:
            return
        e, path = seen[newest], os.path.join(self.test_dir, newest)
        with self.lock:
            b = self.build
        if keep and e["what"] == "video":  # (only once the newest is surely a video)
            using = b.sound_path if isinstance(b, TestBuild) and b.state not in ("done", "failed") else None
            for n in order:
                p = os.path.join(self.test_dir, n)
                if n == newest or seen[n]["at"] > e["at"] or p == using:
                    continue
                if seen[n]["what"] is None:
                    seen[n]["what"] = self._test_what(p)
                if seen[n]["what"] == "sound":
                    continue  # (a sound for audio=)
                try:
                    os.remove(p)
                    self.app.log("test folder: removed %s (%s is newer)" % (n, newest))
                except OSError as err:
                    self.app.log("test folder: could not remove %s: %s" % (n, err))
                seen.pop(n, None)
        if e["new"] and not e.get("started") and e["what"] == "video":  # (a sound arriving doesn't stop a test)
            e["started"] = True
            if not auto or isinstance(b, TestBuild) and b.same_file(path) and b.state != "failed":
                return  # (or a page asked for it first)
            toy = self.test_toy
            kind = toy.get("kind") if toy.get("kind") in KINDS else "h264"
            audio_ok = [a for a in toy.get("audio") or [] if a in AUDIO_NAMES] or ["opus", "mp3"]
            self.app.log("test folder: %s arrived, converting it" % newest)
            self._start_test(path, kind, audio_ok, (None, 0.0, "", None, None, None), auto=True)

    def _test_what(self, path):
        """"video", "sound" (no picture: a sound for audio=), or None: can't
        tell yet (being written, too little of it)."""
        try:
            info = self.app.prep.probe(path)
        except Exception:
            return None
        if video_stream(info):
            return "video"
        return None if still_written(path) else "sound"

    def test_live(self, stamp):
        """The test whose live sound (see TestBuild._live_sound) is <stamp>."""
        with self.lock:
            b = self.build
        return b if isinstance(b, TestBuild) and b.stamp == stamp and b.live_path else None

    def test_status(self):
        with self.lock:
            b = self.build
        return b.status() if isinstance(b, TestBuild) else {"state": "none"}

    def _test_file(self, name):
        name = str(name)
        if not TEST_NAME.match(name):
            raise self.Http(400, "%r is not the name of a file in %s." % (name[:100], self.test_dir))
        path = os.path.join(self.test_dir, name)
        if os.path.isfile(path):
            return path
        there = self._test_listing()
        raise self.Http(404, "There is no %s in %s on the Pi. %s" % (
            name, self.test_dir, "It has: %s." % ", ".join(sorted(there)[:30]) if there else "It is empty."),
                        files=self._test_videos())

    def _test_listing(self):
        try:
            return [n for n in os.listdir(self.test_dir) if not n.startswith(".")]
        except OSError:
            raise self.Http(404, "%s doesn't exist on the Pi yet (tstream update makes it)." % self.test_dir)

    def _test_videos(self):
        """The videos in the test folder, the last one written first."""
        out = []
        for n in self._test_listing():
            p = os.path.join(self.test_dir, n)
            if os.path.splitext(n)[1].lower() in VIDEO_EXTS and TEST_NAME.match(n) and os.path.isfile(p):
                try:
                    out.append((os.stat(p).st_mtime, n))
                except OSError:
                    pass
        return [n for _, n in sorted(out, reverse=True)]

    def _newest_test_file(self, sound):
        """?test without a name: the video copied or recorded last (one that
        can't be read yet counts: it may be still arriving; sound alone,
        like a .webm of music, doesn't)."""
        w = self.test_newest
        if w and w != sound and os.path.isfile(os.path.join(self.test_dir, w)):
            return os.path.join(self.test_dir, w)  # the one that arrived last
        for n in [n for n in self._test_videos() if n != sound][:10]:
            path = os.path.join(self.test_dir, n)
            try:
                if not video_stream(self.app.prep.probe(path)):
                    continue
            except RuntimeError:
                pass
            return path
        there = self._test_listing()
        raise self.Http(404, "There is no video in %s on the Pi yet. %s" % (
            self.test_dir, "It has: %s." % ", ".join(sorted(there)[:30]) if there else "It is empty."),
                        files=self._test_videos(), novideo=True)

    def oembed(self, vid):
        """A YouTube video's title and channel, quickly (no yt-dlp)."""
        base = os.environ.get("TSTREAM_YT_OEMBED") or "https://www.youtube.com/oembed"
        url = base + "?" + urllib.parse.urlencode({"format": "json", "url": "https://www.youtube.com/watch?v=" + vid})
        req = urllib.request.Request(url, headers={"User-Agent": "T-Stream"})
        with urllib.request.urlopen(req, timeout=15) as r:
            j = json.loads(r.read(256 * 1024).decode("utf-8", "replace"))
        return str(j.get("title") or "")[:200], str(j.get("author_name") or "")[:100]


def dir_bytes(path):
    total = 0
    for d, _, files in os.walk(path):
        for n in files:
            try:
                total += os.lstat(os.path.join(d, n)).st_size
            except OSError:
                pass
    return total


class Build:
    """One YouTube video converted for one toy while it plays."""

    uses_ytdlp = True

    def __init__(self, yt, vid, kind, audio_ok):
        self.yt = yt
        self.app = yt.app
        self.vid = vid
        self.kind = kind
        self.audio_ok = audio_ok
        self.key = "%s/%s" % (kind, vid)
        self.out = os.path.join(yt.dir, kind, vid)
        self.stamp = secrets.token_hex(4)
        self.work = os.path.join(yt.work, "%s-%s-%s" % (kind, vid, self.stamp))
        self.state = "starting"
        self.pct = 0
        self.error = None
        self.title = ""
        self.channel = ""
        self.duration = None
        self.audio = None
        self.track = None
        self.cancelled = False
        self.procs = []
        self.plock = threading.Lock()
        self.mlock = threading.Lock()   # manifest writes (picture and sound threads)
        self.first_error = None
        self.yt_id = vid
        self.t0 = time.time()
        self.t_ready = None
        self.picture_end = None          # the converted picture's length, once it is complete
        self.picture_done = threading.Event()

    def status(self):
        s = {"state": self.state, "pct": self.pct, "title": self.title}
        if self.state in ("ready", "done"):
            s["manifest"] = "media/yt/%s/manifest.json?v=%s" % (self.key, self.stamp)
            s["state"] = "ready"
        if self.error:
            s["error"] = self.error
        return s

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def cancel(self):
        self.cancelled = True
        self._kill()

    def _fail(self, e):
        """The first thing that went wrong is what the toy is told; the rest stops."""
        with self.plock:
            if self.first_error is None:
                self.first_error = e
        self._kill()

    def _kill(self):
        with self.plock:
            for p in self.procs:
                if p.poll() is None:
                    try:
                        p.kill()
                    except OSError:
                        pass

    def _spawn(self, cmd, **kw):
        with self.plock:
            if self.cancelled:
                raise RuntimeError("cancelled")
            p = subprocess.Popen(cmd, **kw)
            self.procs.append(p)
            return p

    def run(self):
        error = None
        try:
            for attempt in (1, 2):
                self._clear()
                os.makedirs(self.work)
                try:
                    # no yt-dlp update in the middle
                    with self.app.ytdlp_lock.shared() if self.uses_ytdlp else nullcontext():
                        self._run()
                    return
                except YtdlpError as e:
                    self._kill()
                    if attempt == 1 and self.yt.ytdlp_broken(str(e)) and not self.cancelled:
                        self.app.ytdlp_update(force=True)  # YouTube changed something: newest yt-dlp, once more
                        continue
                    raise RuntimeError(self.yt.friendly_error(str(e)))
        except Exception as e:
            error = e
        finally:
            self.picture_done.set()  # (nothing waits for a picture that will not come)
            self._kill()
            shutil.rmtree(self.work, ignore_errors=True)
            if error is not None:
                self._clear()
                if not self.cancelled:
                    self.app.log("youtube %s failed: %s" % (self.vid, error))
                    self.error = str(error)[:300]
                    self.state = "failed"  # last: a new tap of this video may start over now

    def _clear(self):
        """Removes what this build wrote, and nothing of another build of the
        same video that may have started since (taps A, B, A quickly)."""
        shutil.rmtree(os.path.join(self.out, self.stamp), ignore_errors=True)
        path = os.path.join(self.out, "manifest.json")
        if self.yt.app_read(path, {}).get("v") in (self.stamp, None):
            try:
                os.remove(path)
            except OSError:
                pass
        with self.yt.lock:
            if self.yt.cache.get(self.key, {}).get("v") == self.stamp:
                del self.yt.cache[self.key]
        try:
            os.rmdir(self.out)  # only when empty
        except OSError:
            pass

    def _run(self):
        prep = self.app.prep
        cfg = self.app.config()
        # 1. formats (once): a small picture the Pi decodes fast, and sound the toy plays as it is
        acodecs = [AUDIO[a]["sort"] for a in self.audio_ok if a in AUDIO] or ["opus"]
        h = int(cfg["height"])
        args = ["--ignore-config", "-J", "--no-playlist", "--no-warnings",
                "--cache-dir", os.path.join(self.app.state, "yt-dlp-cache"),
                "-f", "bv*+ba/b", "-S", "res:%d,vcodec:h264,acodec:%s" % (h, acodecs[0]),
                "--", "https://www.youtube.com/watch?v=" + self.vid]
        p = self.app.run_ytdlp(args, timeout=180)
        if p.returncode != 0:
            raise YtdlpError(p.stderr)
        info = json.loads(p.stdout)
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise RuntimeError("Live streams can't be played yet.")
        self.title = str(info.get("title") or "")[:200]
        self.channel = str(info.get("channel") or info.get("uploader") or "")[:100]
        self.duration = float(info.get("duration") or 0) or None
        if not self.duration or self.duration > MAX_SECONDS:
            raise RuntimeError("This video is too long (over 4 hours) or has no length.")
        formats = info.get("requested_formats") or [info]
        video = next((f for f in formats if f.get("vcodec") not in (None, "none")), None)
        sound = next((f for f in formats if f.get("acodec") not in (None, "none") and f is not video), None)
        if video is None:
            raise RuntimeError("This video has no picture.")
        info_path = os.path.join(self.work, "info.json")
        with open(info_path, "w") as f:
            json.dump(info, f)

        tcfg = dict(cfg, videoTracks=[self.kind])
        size = sum(int(f.get("filesize") or f.get("filesize_approx") or 0) for f in formats)
        self.yt.make_room(size + prep.space_needed(tcfg, self.duration, 0))
        self.state, self.pct = "downloading", 0

        # 2. both downloads at once, from the formats read above
        def download(fmt, name):
            log = open(os.path.join(self.work, name + ".log"), "w+")
            cmd = self.app.ytdlp_cmd() + [
                "--ignore-config", "--load-info-json", info_path, "-f", fmt["format_id"], "--no-part",
                "--no-mtime", "--no-warnings", "--retries", "10", "--socket-timeout", "30",
                "--cache-dir", os.path.join(self.app.state, "yt-dlp-cache"),
                "-o", os.path.join(self.work, name + ".%(ext)s")]
            proc = self._spawn(cmd, stdout=subprocess.DEVNULL, stderr=log, stdin=subprocess.DEVNULL,
                               env=self.app.ytdlp_env())
            return proc, log

        vproc, vlog = download(video, "video")
        aproc = alog = None
        if sound is not None:
            aproc, alog = download(sound, "audio")
        vpath = os.path.join(self.work, "video.%s" % video.get("ext", "mp4"))

        def dl_error():
            vlog.seek(0)
            return YtdlpError(vlog.read())

        # 3. convert the picture while it downloads, and the sound once it is here
        self._convert(vpath, vproc, dl_error, video.get("filesize") or video.get("filesize_approx") or 0,
                      Fraction(str(video.get("fps") or 30)).limit_denominator(1001),
                      lambda: self._sound(aproc, alog, sound, vproc, vpath))
        with self.yt.lock:
            self.yt.cache[self.key] = {"title": self.title, "channel": self.channel,
                                       "duration": round(self.track["duration"], 3), "audio": self.audio["format"],
                                       "bytes": dir_bytes(self.out), "complete": True,
                                       "last": int(time.time()), "v": self.stamp}
        self.yt.save_cache()
        self.state, self.pct = "done", 100

    def _convert(self, vpath, dl, dl_error, expected, src_fps, sound):
        """Converts the picture into segments, each published as soon as it
        exists, while `dl` (a process; None for a complete file) may still be
        writing vpath; sound() puts the sound next to it on its own thread
        meanwhile. Sets self.track to the finished track."""
        prep = self.app.prep
        cfg = self.app.config()
        vdir = os.path.join(self.out, self.stamp, self.kind)
        os.makedirs(vdir, exist_ok=True)
        sounder = threading.Thread(target=self._sound_worker, args=(sound,), daemon=True)
        sounder.start()
        fps = prep.choose_fps(src_fps, cfg["maxFps"])
        gop = prep.keyframe_interval(cfg, fps)
        # "PTS": no shift; YouTube's picture and sound both start at 0, and
        # the fps filter starts the picture at exactly 0
        chain = prep.video_chain("0:v:0", "PTS", cfg, fps)
        errf = tempfile.TemporaryFile()
        ff = self._spawn(prep.FF_HEAD + ["-i", "pipe:0" if dl else vpath, "-filter_complex", chain + "[v]",
                                         "-map", "[v]", "-an", "-sn", "-dn"] + prep.NO_META
                         + prep.video_codec_args(self.kind, cfg, gop) + ["-f", "matroska", "pipe:1"],
                         stdin=subprocess.PIPE if dl else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errf)
        feeder = None
        if dl is not None:
            feeder = threading.Thread(target=self._feed, args=(vpath, dl, ff, expected), daemon=True)
            feeder.start()
        seg_seconds = self._segment_seconds(cfg)
        total_segments = max(1, int(self.duration // seg_seconds))

        def segment_done(track):
            track["dir"] = "%s/%s" % (self.stamp, self.kind)
            self.track = track
            if self.state != "downloading":
                self.pct = min(99, int(len(track["segments"]) * 100 / total_segments))
            self._publish(growing=True)

        track = None
        try:
            track = prep.cvs.packetize(ff.stdout, vdir, self.kind, fps, seg_seconds,
                                       log=self.app.log, fmt="matroska", on_segment=segment_done)
        except Exception as e:
            if dl is not None and dl.poll() is not None and dl.returncode != 0:  # the download failed first
                e = dl_error()
            elif not isinstance(e, YtdlpError):
                try:  # ffmpeg stopping is what usually ends the frames early: its words say why
                    ff.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                errf.seek(0)
                err = errf.read().decode("utf-8", "replace").strip()
                e = RuntimeError("Converting failed: %s" % ((err if ff.returncode and err else str(e))[-300:]))
            self._fail(e)
        self.picture_end = track["duration"] if track else None
        self.picture_done.set()
        ff.wait()
        if feeder is not None:
            feeder.join()
        sounder.join()  # the sound may still be downloading
        if self.cancelled:
            raise RuntimeError("cancelled")
        if self.first_error is not None:
            raise self.first_error
        if dl is not None and dl.wait() != 0:
            raise dl_error()
        if ff.returncode != 0:
            errf.seek(0)
            raise RuntimeError("Converting failed: %s" % errf.read().decode("utf-8", "replace")[-300:])
        if self.audio is None:
            raise RuntimeError("This video has no sound the Pi can use.")
        track["dir"] = "%s/%s" % (self.stamp, self.kind)
        self.track = track
        self._publish(growing=False)

    def _segment_seconds(self, cfg):
        return float(cfg["segmentSeconds"])

    def _feed(self, path, dl, ff, expected):
        """Hands ffmpeg the picture as it downloads (yt-dlp writes it in order)."""
        got = 0
        try:
            f = None
            while f is None:
                if os.path.exists(path):
                    f = open(path, "rb")
                elif dl.poll() is not None or self.cancelled:
                    return
                else:
                    time.sleep(0.1)
            with f:
                while not self.cancelled:
                    block = f.read(1 << 20)
                    if block:
                        ff.stdin.write(block)
                        got += len(block)
                        if self.state == "downloading" and expected:
                            self.pct = min(99, int(got * 100 / expected))
                        continue
                    if dl.poll() is not None:
                        rest = f.read()
                        if rest:
                            ff.stdin.write(rest)
                        break
                    time.sleep(0.1)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                ff.stdin.close()
            except OSError:
                pass

    def _sound_worker(self, sound):
        try:
            sound()
            self._publish(growing=True)
        except Exception as e:
            self._fail(e)

    def _sound(self, aproc, alog, fmt, vproc, vpath):
        """Once the sound has downloaded, puts it next to the picture: as it
        is when the toy plays that format, else as MP3 (its own thread, so
        the picture keeps converting meanwhile)."""
        if aproc is not None:
            if aproc.wait() != 0:
                alog.seek(0)
                raise YtdlpError(alog.read())
            src = os.path.join(self.work, "audio.%s" % fmt.get("ext", "webm"))
            ext = os.path.splitext(src)[1][1:]
            for name in self.audio_ok:
                a = AUDIO.get(name)
                if a and ext in a["src_ext"] and fmt.get("acodec", "").split(".")[0] in ("opus", "mp4a"):
                    dest = os.path.join(self.out, self.stamp, "audio" + a["ext"])
                    if a.get("copy"):  # a new box for the same sound: a second for a whole film
                        self._ffmpeg(["-i", src, "-vn", "-sn", "-dn", "-c:a", "copy"] + a["copy"] + [dest])
                    else:
                        shutil.move(src, dest)
                    self.audio = {"format": name, "src": "%s/audio%s" % (self.stamp, a["ext"]),
                                  "mime": a["mime"], "duration": self.duration}
                    return
        else:  # one file with both: its sound once it is all here
            if vproc.wait() != 0:
                return  # the picture's thread reports this
            src = vpath
        self._sound_file(src, mp3_only=aproc is not None)

    def _sound_file(self, src, mp3_only=False):
        """The sound of a complete file next to the picture: copied when the
        toy plays its codec (Opus into Ogg, AAC into .m4a), else as MP3;
        silence for a file without sound (the sound is the player's clock)."""
        prep = self.app.prep
        info = prep.probe(src)
        a = next((st for st in info.get("streams", []) if st.get("codec_type") == "audio"), None)
        base = os.path.join(self.out, self.stamp, "audio")
        duration = (prep.source_duration(info, src) if a else None) or self.duration
        codec = (a or {}).get("codec_name")
        for name, c in (() if mp3_only else (("opus", "opus"), ("mp4", "aac"))):
            if codec == c and name in self.audio_ok:
                fmt = AUDIO[name]
                self._ffmpeg(["-i", src, "-map", "0:a:0", "-vn", "-sn", "-dn", "-c:a", "copy"]
                             + (fmt.get("copy") or ["-movflags", "+faststart"]) + [base + fmt["ext"]])
                self.audio = {"format": name, "src": "%s/audio%s" % (self.stamp, fmt["ext"]), "mime": fmt["mime"],
                              "duration": duration}
                return
        if a is None:
            duration = prep.source_duration(info, src) or self.duration
            inp = ["-f", "lavfi", "-t", "%.3f" % duration, "-i", "anullsrc=r=44100:cl=stereo"]
        else:
            inp = ["-i", src, "-map", "0:a:0"]
        self._ffmpeg(inp + ["-vn", "-sn", "-dn", "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame",
                            "-b:a", self.app.config()["mp3Bitrate"], base + ".mp3"])
        self.audio = {"format": "mp3", "src": "%s/audio.mp3" % self.stamp, "mime": "audio/mpeg", "duration": duration}

    def _ffmpeg(self, args, what="the sound"):
        p = self._spawn(self.app.prep.FF_HEAD + args[:-1] + self.app.prep.NO_META + args[-1:],
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        _, err = p.communicate()
        if p.returncode != 0:
            raise RuntimeError("Converting %s failed: %s" % (what, err.decode("utf-8", "replace")[-300:]))

    def _publish(self, growing):
        """Writes manifest.json; the toy may start once sound and the first
        segments are in it."""
        with self.mlock:
            self._write_manifest(growing)

    def _write_manifest(self, growing):
        if self.audio is None or self.track is None or self.cancelled:
            return
        m = {
            "format": 1,
            "id": "yt-%s" % self.vid,
            "title": self.title,
            "category": "YouTube",
            "duration": round(max(self.duration, self.track["duration"]) if growing else self.track["duration"], 6),
            "v": self.stamp,
            "audio": [self.audio],
            "tracks": [self.track],
            "thumb": None,
            "live": False,
            "growing": growing,
            "youtube": self.yt_id,
        }
        path = os.path.join(self.out, "manifest.json")
        tmp = "%s.%s.tmp" % (path, self.stamp)
        with open(tmp, "w") as f:
            json.dump(m, f)
        os.replace(tmp, path)
        if self.state in ("starting", "downloading", "converting") and \
                (len(self.track["segments"]) >= READY_SEGMENTS or not growing):
            self.state = "ready"
            self.t_ready = time.time() - self.t0
        elif self.state == "downloading":
            self.state = "converting"


# Copies a file at a set speed (KB/s, "inf": as fast as it can), like a
# download: the testing page's picture then arrives the way YouTube's does.
# With `settle`, a file still being written is followed until it hasn't
# changed for that many seconds.
COPIER = r"""
import os, sys, time
src, dst, rate, settle = sys.argv[1], sys.argv[2], float(sys.argv[3]) * 1024, float(sys.argv[4])
t0, n = time.monotonic(), 0
with open(src, "rb") as f, open(dst, "wb") as o:
    while True:
        b = f.read(16384)
        if not b:
            if -1 < time.time() - os.fstat(f.fileno()).st_mtime < settle:
                time.sleep(0.2)
                continue
            break
        o.write(b)
        o.flush()
        n += len(b)
        ahead = n / rate - (time.monotonic() - t0)
        if ahead > 0:
            time.sleep(ahead)
"""


def still_written(path):
    """A test file that changed in the last few seconds: something (a copy, a
    download, a recording) is still writing it."""
    try:
        return -1 < time.time() - os.stat(path).st_mtime < WRITING_SECONDS
    except OSError:
        return False


def live_fault():
    """Tests only, when TSTREAM_TEST_LIVE_FAULT names a file: "end=3" in it
    ends every live sound stream after 3 s; "stall=3" makes it stop sending
    then, for a while (as if something on the way to the toy held it back)."""
    try:
        with open(LIVE_FAULT) as f:
            return re.match(r"^(end|stall)=([0-9.]+)$", f.read().strip())
    except OSError:
        return None


def is_empty(path):
    """A test file with nothing in it yet: a recorder may hold its first
    seconds back (ffmpeg does, up to 10 s, while one of its streams has
    nothing yet), so it is waited for however long it is unchanged."""
    try:
        return os.path.getsize(path) == 0
    except OSError:
        return False


def file_ident(path):
    """Which file this is: another one copied in under the same name is
    another file."""
    try:
        st = os.stat(path)
        return st.st_dev, st.st_ino
    except OSError:
        return None


def video_stream(info):
    return next((st for st in info.get("streams", []) if st.get("codec_type") == "video"
                 and not (st.get("disposition") or {}).get("attached_pic")), None)


def audio_stream(info):
    return next((st for st in info.get("streams", []) if st.get("codec_type") == "audio"), None)


def moov_last(path):
    """True for an MP4/MOV with its index after the picture: nothing can
    read it while it is still arriving."""
    try:
        with open(path, "rb") as f:
            while True:
                head = f.read(8)
                if len(head) < 8:
                    return False
                size, typ = struct.unpack(">I4s", head)
                if typ in (b"moov", b"moof"):
                    return False
                if typ == b"mdat":
                    return True
                if size == 1:
                    size = struct.unpack(">Q", f.read(8))[0] - 8
                elif size < 8:
                    return False
                f.seek(size - 8, 1)
    except (OSError, struct.error):
        return False


def describe(name, info):
    """"clip.mp4: h264 1920x1080 29.97 fps, aac 2 ch 48000 Hz" for the testing page."""
    parts = []
    for st in info.get("streams", []):
        t = st.get("codec_type")
        if t == "video" and not (st.get("disposition") or {}).get("attached_pic"):
            r = None
            for k in ("avg_frame_rate", "r_frame_rate"):
                try:
                    r = r or Fraction(st.get(k) or "0")
                except (ValueError, ZeroDivisionError):
                    pass
            parts.append("%s %sx%s %s fps" % (st.get("codec_name"), st.get("width"), st.get("height"),
                                              "%.4g" % float(r) if r else "?"))
        elif t == "audio":
            parts.append("%s %s ch %s Hz" % (st.get("codec_name"), st.get("channels"), st.get("sample_rate")))
    return "%s: %s" % (name, ", ".join(parts) or "nothing playable")


def _crc_table():
    out = []
    for i in range(256):
        r = i << 24
        for _ in range(8):
            r = ((r << 1) ^ 0x04C11DB7) if r & 0x80000000 else r << 1
        out.append(r & 0xFFFFFFFF)
    return out


OGG_CRC = _crc_table()


def ogg_page(page, granule_shift=0, seq_shift=0, preskip=None):
    """An Ogg page with its granule position and page number moved back
    (and the Opus pre-skip changed, in the OpusHead page), checksum redone."""
    p = bytearray(page)
    g = struct.unpack_from("<q", p, 6)[0]
    if g != -1:  # -1: no packet ends on this page
        struct.pack_into("<q", p, 6, g - granule_shift)
    struct.pack_into("<I", p, 18, struct.unpack_from("<I", p, 18)[0] - seq_shift)
    if preskip is not None:
        struct.pack_into("<H", p, 27 + p[26] + 10, preskip)
    struct.pack_into("<I", p, 22, 0)
    crc = 0
    for b in p:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ OGG_CRC[(crc >> 24) ^ b]
    struct.pack_into("<I", p, 22, crc)
    return bytes(p)


def mp3_frame(h):
    """(bytes, samples, sample rate) of the MPEG audio layer III frame with
    this 4-byte header, or None."""
    if len(h) < 4 or h[0] != 0xFF or h[1] & 0xE0 != 0xE0:
        return None
    ver, layer, bi, si, pad = (h[1] >> 3) & 3, (h[1] >> 1) & 3, h[2] >> 4, (h[2] >> 2) & 3, (h[2] >> 1) & 1
    if ver == 1 or layer != 1 or bi in (0, 15) or si == 3:
        return None
    if ver == 3:  # MPEG-1
        rate = (44100, 48000, 32000)[si]
        return 144000 * (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)[bi] // rate + pad, 1152, rate
    rate = (22050, 24000, 16000)[si] // (2 if ver == 0 else 1)
    return 72000 * (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)[bi] // rate + pad, 576, rate


class LiveSound:
    """The sound of a file still being written, as ffmpeg encodes it into one
    growing file (Opus in Ogg, or MP3), and the places in it where a stream
    can start: every Ogg page (0.2 s), every 8th MP3 frame (0.2 s). A
    stream from one of them (chunks) starts at 0 like any sound file, so
    the toy can start near where the recording has got to, or skip, while
    it is still being written; it is told where that place is in the
    video (at)."""

    def __init__(self, path, fmt):
        self.path, self.fmt = path, fmt
        self.lock = threading.Lock()
        self.pos = 0              # bytes indexed so far (whole pages or frames)
        self.cuts = [(0.0, 0, 0, 0)]  # (seconds, byte offset, granule before, page number); 0: the whole file
        self.end = 0.0            # seconds encoded so far
        self.broken = False       # not what was expected: only the whole file then
        self.heads = []           # Ogg: the header pages (OpusHead, OpusTags)
        self.head = None          # ... as a stream from a later place starts: no pre-skip
        self.preskip = 0
        self.granule = 0          # Ogg: where the last page ends
        self.audio0 = None        # MP3: where the first frame of sound is (after the ID3 tag and Info frame)
        self.rate, self.spf, self.delay, self.frames = 44100, 1152, 576 + 529, 0

    def update(self):
        """Indexes what has been written since the last call."""
        with self.lock:
            if self.broken:
                return
            try:
                with open(self.path, "rb") as f:
                    f.seek(self.pos)
                    data = f.read(64 << 20)
            except OSError:
                return
            used = self._ogg(data) if self.fmt == "opus" else self._mp3(data)
            self.pos += used

    def _ogg(self, data):
        i = 0
        while len(data) - i >= 27:
            if data[i:i + 4] != b"OggS":
                self.broken = True
                break
            n = data[i + 26]
            if len(data) - i < 27 + n:
                break
            size = 27 + n + sum(data[i + 27:i + 27 + n])
            if len(data) - i < size:
                break
            page = data[i:i + size]
            g = struct.unpack_from("<q", page, 6)[0]
            if self.head is None and g == 0:  # OpusHead, OpusTags
                if not self.heads:
                    if page[27 + n:27 + n + 8] != b"OpusHead":
                        self.broken = True
                        break
                    self.preskip = struct.unpack_from("<H", page, 27 + n + 10)[0]
                self.heads.append(page)
            else:
                if self.head is None:
                    self.head = ogg_page(self.heads[0], preskip=0) + b"".join(self.heads[1:])
                start = (self.granule - self.preskip) / 48000.0
                if not page[5] & 1 and start > 0.05:  # a page that starts a packet
                    self.cuts.append((start, self.pos + i, self.granule, struct.unpack_from("<I", page, 18)[0]))
                if g != -1:
                    self.granule = g
                self.end = max(0.0, (self.granule - self.preskip) / 48000.0)
            i += size
        return i

    def _mp3(self, data):
        i = 0
        if self.audio0 is None:  # the start: an ID3 tag, then an Info frame that says how long the encoder delay is
            if len(data) < 10:
                return 0
            if data[:3] == b"ID3":
                i = 10 + ((data[6] & 127) << 21 | (data[7] & 127) << 14 | (data[8] & 127) << 7 | data[9] & 127)
                i += 10 if data[5] & 0x10 else 0
            fr = mp3_frame(data[i:i + 4])
            if fr is None:
                if len(data) >= i + 4:
                    self.broken = True
                return 0
            if len(data) < i + fr[0]:
                return 0
            self.spf, self.rate = fr[1], fr[2]
            frame = data[i:i + fr[0]]
            tag = 4 + ((32 if frame[3] >> 6 != 3 else 17) if fr[1] == 1152 else (17 if frame[3] >> 6 != 3 else 9))
            if frame[tag:tag + 4] in (b"Xing", b"Info"):
                flags, off = struct.unpack_from(">I", frame, tag + 4)[0], tag + 8
                for bit, n in ((1, 4), (2, 4), (4, 100), (8, 4)):
                    off += n if flags & bit else 0
                if len(frame) >= off + 24:  # (0 until the file is finished: LAME's usual 576 then)
                    self.delay = ((frame[off + 21] << 4 | frame[off + 22] >> 4) or 576) + 529
                i += fr[0]
            self.audio0 = i
        while len(data) - i >= 4:
            fr = mp3_frame(data[i:i + 4])
            if fr is None:
                self.broken = True
                break
            if len(data) - i < fr[0]:
                break
            start = (self.frames * self.spf - self.delay) / float(self.rate)
            if self.frames % 8 == 0 and start > 0.05:
                self.cuts.append((start, self.pos + i, 0, 0))
            self.frames += 1
            i += fr[0]
        self.end = max(0.0, (self.frames * self.spf - self.delay) / float(self.rate))
        return i

    def at(self, t):
        """The place to start a stream for video time t: (its number, its time)."""
        self.update()
        with self.lock:
            k = max(0, bisect.bisect_right([c[0] for c in self.cuts], t + 1e-6) - 1)
            return k, self.cuts[k][0]

    def chunks(self, k, finished):
        """The stream from place k as it is written, until finished() and
        all of it has been sent (IndexError now, for a place there isn't)."""
        with self.lock:
            if not 0 <= k < len(self.cuts):
                raise IndexError(k)
            _, off, base, seq = self.cuts[k]
            head = self.head if k else None
            shift = seq - len(self.heads)
        return self._chunks(k > 0 and self.fmt == "opus", off, base, shift, head, finished)

    def _chunks(self, ogg, off, base, shift, head, finished):
        if head:
            yield head
        buf = b""
        with open(self.path, "rb") as f:
            f.seek(off)
            while True:
                last = finished()  # (before reading: what is there now is all of it)
                b = f.read(1 << 16)
                if not ogg:
                    if b:
                        yield b
                    elif last:
                        return
                    else:
                        time.sleep(0.1)
                    continue
                buf += b
                out, i = [], 0
                while len(buf) - i >= 27 and len(buf) - i >= 27 + buf[i + 26]:
                    n = buf[i + 26]
                    size = 27 + n + sum(buf[i + 27:i + 27 + n])
                    if len(buf) - i < size:
                        break
                    out.append(ogg_page(buf[i:i + size], base, shift))
                    i += size
                buf = buf[i:]
                if out:
                    yield b"".join(out)
                elif not b:
                    if last:
                        return
                    time.sleep(0.1)

    def excerpt(self, seconds):
        """The last `seconds` of sound written, as a little sound file."""
        k, _ = self.at(self.end - seconds)
        return b"".join(self.chunks(k, lambda: True))


class TestBuild(Build):
    """The testing page (the toy page with ?test): a file from ROOT/test/
    through exactly the conversion a tapped YouTube video gets, into
    site/media/yt/_test/ (the last test only; not in Watched)."""

    uses_ytdlp = False

    def __init__(self, yt, kind, audio_ok, path, sound_path, speed, title, yt_id, thumb_file, thumb_id, auto=False):
        Build.__init__(self, yt, "test", kind, audio_ok)
        self.ask = (sound_path, speed, title, yt_id, thumb_file, thumb_id)  # what the page asked for
        self.ident = file_ident(path)
        self.auto = auto       # started by the test folder's watcher (see YouTube.watch_tests)
        self.key = "_test"
        self.out = os.path.join(yt.dir, "_test")
        self.path = path
        self.file = os.path.basename(path)
        self.sound_path = sound_path
        self.speed = speed
        self.title = title
        self.given_title = bool(title)
        self.yt_id = yt_id
        self.thumb_file = thumb_file
        self.thumb_id = thumb_id
        self.thumb_url = None
        self.source = []
        self.t_done = None
        self.writing = False   # the file was still being written: followed as it grows
        self.live_path = None  # its own sound, encoded as the file grows (see _live_sound)
        self.live_mime = None
        self.live = None       # ... its places to start from (LiveSound)
        self.live_done = False
        self.level = None      # how loud that sound is: {"max", "mean"} dB over its last 3 s
        self.nosound = False   # a file still being written without a sound track: silence as it grows
        self.filled = 0.0      # seconds of silence put in where its sound track had no sound
        self.quiet = False     # ... and it has none now: how far the recording has got is not known
        self.wait_reason = ""  # why a file still being written can't play yet
        self.streams = {"now": [], "started": 0, "last": None}  # the live sound sent to players (see _counted)
        self.slock = threading.Lock()

    def status(self):
        s = Build.status(self)
        tr = self.track
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = None
        recorded = None
        if self.live is not None:
            self.live.update()
            recorded = round(self.live.end, 2)
        s.update(file=self.file, sound=os.path.basename(self.sound_path) if self.sound_path else None,
                 writing=self.writing, size=size, live=bool(self.live_path) and not self.live_done,
                 recorded=recorded, level=self.level, auto=self.auto, nosound=self.nosound,
                 filled=round(self.filled, 1), quiet=self.quiet, streams=self._stream_status(),
                 stamp=self.stamp, wait=self.wait_reason if self.state == "waiting" else "",
                 channel=self.channel, thumb=self.thumb_url, source=self.source,
                 duration=max(self.duration or 0, tr["duration"] if tr and self.writing else 0) or self.duration,
                 speed=self.speed, finished=self.state == "done",
                 elapsed=round(self.t_done if self.t_done is not None else time.time() - self.t0, 2),
                 readyAfter=None if self.t_ready is None else round(self.t_ready, 2),
                 segments=len(tr["segments"]) if tr else 0, converted=round(tr["duration"], 2) if tr else 0)
        return s

    def same_file(self, path):
        return self.path == path and self.ident is not None and self.ident == file_ident(path)

    def same_test(self, path, kind, ask):
        """A page asking for this test again (a reload, the toy after the
        watcher started it, another screen): it joins this one, if it can
        play it (plays_on), instead of starting over."""
        return not self.cancelled and self.same_file(path) and self.kind == kind and self.ask == ask

    def plays_on(self, audio_ok):
        """A screen that plays these sounds can play this test: its sound is
        one of them (or, until that is decided, all it may be are)."""
        if self.state == "failed":
            return False
        fmt = (self.audio or {}).get("format")
        return fmt in audio_ok if fmt else set(self.audio_ok) <= set(audio_ok)

    def _segment_seconds(self, cfg):
        base = float(cfg["segmentSeconds"])
        return min(base, LIVE_SEGMENT_SECONDS) if self.writing else base

    def _run(self):
        prep = self.app.prep
        cfg = self.app.config()
        if os.path.isdir(self.out):  # the last test's files
            for n in os.listdir(self.out):
                if n != self.stamp:
                    p = os.path.join(self.out, n)
                    if os.path.isdir(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        try:
                            os.remove(p)
                        except OSError:
                            pass
        info = self._wait_readable() if still_written(self.path) or is_empty(self.path) else None
        self.writing = info is not None
        if info is None:
            info = prep.probe(self.path)
        video = video_stream(info)
        if video is None:
            raise RuntimeError("%s has no picture." % self.file)
        sinfo = prep.probe(self.sound_path) if self.sound_path else None
        self.duration = prep.source_duration(info, self.path)
        if self.writing:  # its length so far, or its sound file's
            self.duration = max(self.duration or 0, (sinfo and prep.source_duration(sinfo, self.sound_path)) or 0) or 1.0
        elif not self.duration or self.duration > MAX_SECONDS:
            raise RuntimeError("This video is too long (over 4 hours) or has no length.")
        if not self.title:
            self.title = prep.clean_title(os.path.splitext(self.file)[0])
        self.source = [describe(self.file, info) + (" (still being written: followed as it grows)"
                                                    if self.writing else "")]
        if self.sound_path:
            self.source.append("sound from " + describe(os.path.basename(self.sound_path), sinfo))
        for target in (self._title_worker, self._thumb_worker):
            threading.Thread(target=target, daemon=True).start()

        size = os.path.getsize(self.path)
        self.yt.make_room(prep.space_needed(dict(cfg, videoTracks=[self.kind]), self.duration, 0)
                          + (2 * size if self.speed or self.writing else 0))
        src_fps = prep.parse_rate(video.get("avg_frame_rate") or "") or prep.parse_rate(video.get("r_frame_rate") or "")
        if not self.speed and not self.writing:
            self.state = "converting"
            self._convert(self.path, None, None, 0, src_fps, lambda: self._sound_file(self.sound_path or self.path))
        else:
            src = self.path
            if not self.writing and moov_last(src):  # as YouTube sends it: the index first
                self.source[0] += " (index at the end: rewritten to stream it)"
                src = os.path.join(self.work, "remux.mp4")
                self._ffmpeg(["-i", self.path, "-map", "0:v:0", "-c", "copy", "-movflags",
                              "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", src], what="the picture")
            dest = os.path.join(self.work, "video" + os.path.splitext(src)[1])
            cerr = tempfile.TemporaryFile()
            self.state = "downloading"
            copier = self._spawn([sys.executable, "-c", COPIER, src, dest, "%g" % (self.speed or float("inf")),
                                  "%g" % (WRITING_SECONDS if self.writing else 0)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=cerr)

            def copy_error():
                cerr.seek(0)
                return RuntimeError("Copying %s failed: %s" % (self.file, cerr.read().decode("utf-8", "replace")[-300:]))

            if self.writing and not self.sound_path:  # its own sound, live: it is not all there yet
                self.nosound = audio_stream(info) is None
                sound = lambda: self._live_sound(dest, copier)
            else:
                sound = lambda: self._sound_file(self.sound_path or self.path)
            self._convert(dest, copier, copy_error, 0 if self.writing else os.path.getsize(src), src_fps, sound)
        self.t_done = time.time() - self.t0
        self.state, self.pct = "done", 100

    def _wait_readable(self):
        """For a file still being written: its streams, once they can be read
        while it grows (then it is followed as it grows, its own sound
        streamed live, see _live_sound; silence for a picture without a sound
        track), or None once it is complete. An MP4 has its index at the end
        until it is complete: that is waited for, then converted like a
        finished file."""
        alone = None  # when the picture was first readable without a sound track
        while still_written(self.path) or is_empty(self.path):
            if self.cancelled:
                raise RuntimeError("cancelled")
            if is_empty(self.path):
                self.wait_reason = "nothing written to it yet"
            elif moov_last(self.path):
                self.wait_reason = "it is an MP4 with its index at the end, which comes last"
            else:
                self.wait_reason = "too little of it to read yet"
                try:
                    info = self.app.prep.probe(self.path)
                    if video_stream(info) and (self.sound_path or audio_stream(info)):
                        return info
                    if video_stream(info):  # a sound track may still show up a moment later
                        alone = alone or time.time()
                        self.wait_reason = "no sound track in it so far (then silence instead)"
                        if time.time() - alone >= 1:  # (two looks)
                            return info
                except RuntimeError:
                    pass
            self.state = "waiting"
            time.sleep(1)
        return None

    def _live_sound(self, src, dl):
        """The sound of a file still being written, encoded as the file grows
        (Opus in Ogg, else MP3) into one file that the toy plays as an endless
        stream (yt/api/test/live/..., see live_chunks) while the picture
        converts. Once the file is complete, that file is the sound in the
        manifest: a page opened then can seek in it.

        The sound is the toy's clock, so it keeps up with the picture even
        where the recording has no sound: no sound track at all, a track
        with nothing in it, or sound that stops. One ffmpeg decodes the
        recording's sound as it comes, another encodes what _pump_sound hands
        it: that sound, or silence up to the converted picture."""
        prep = self.app.prep
        cfg = self.app.config()
        name = "opus" if "opus" in self.audio_ok else "mp3"
        rate = 48000 if name == "opus" else 44100
        ext, mime = (".opus", AUDIO["opus"]["mime"]) if name == "opus" else (".mp3", "audio/mpeg")
        path = os.path.join(self.out, self.stamp, "audio" + ext)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "wb").close()
        # A constant bitrate (MP3's already is): silence in Opus's usual
        # variable bitrate is a few hundred bytes a second, and a browser's
        # audio player waits for far more than that before it starts.
        codec = (["-c:a", "libopus", "-b:a", cfg["opusBitrate"], "-vbr", "off", "-f", "ogg", "-page_duration", "200000"]
                 if name == "opus" else ["-c:a", "libmp3lame", "-b:a", cfg["mp3Bitrate"], "-f", "mp3"])
        pcm = ["-f", "s16le", "-ar", str(rate), "-ac", "2"]  # between the two: 16-bit stereo
        errf, derrf = tempfile.TemporaryFile(), tempfile.TemporaryFile()
        dec = None
        try:
            enc = self._spawn(prep.FF_HEAD + pcm + ["-i", "pipe:0"] + codec + ["-flush_packets", "1"]
                              + prep.NO_META + [path], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errf)
            if not self.nosound:
                # first_pts=0: the sound starts at 0 like the picture (silence
                # first if the sound starts late), and gaps are filled
                dec = self._spawn(prep.FF_HEAD + ["-i", "pipe:0", "-map", "0:a:0", "-vn", "-sn", "-dn",
                                                  "-af", "aresample=async=1:first_pts=0"] + pcm
                                  + ["-flush_packets", "1", "pipe:1"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=derrf)
                threading.Thread(target=self._feed, args=(src, dl, dec, 0), daemon=True).start()
            self.live = LiveSound(path, name)
            self.live_mime, self.live_path = mime, path
            threading.Thread(target=self._level_worker, daemon=True).start()
            self.audio = {"format": name, "src": "../../../yt/api/test/live/%s%s" % (self.stamp, ext), "mime": mime,
                          "duration": self.duration, "live": True}
            self._publish(growing=True)
            try:
                self._pump_sound(dec, enc, rate)
            except (BrokenPipeError, OSError):  # the encoder stopped: its words below
                pass
            try:
                enc.stdin.close()
            except OSError:
                pass
            enc.wait()
            if dec is not None:
                dec.wait()
        finally:
            self.live_done = True
        if self.cancelled:
            return
        if dec is not None and dec.returncode != 0:  # (silence took its place)
            derrf.seek(0)
            self.app.log("test: the sound track of %s: %s" % (self.file, derrf.read().decode("utf-8", "replace")[-300:]))
        if enc.returncode != 0:
            errf.seek(0)
            raise RuntimeError("Converting the sound failed: %s" % errf.read().decode("utf-8", "replace")[-300:])
        self.audio = {"format": name, "src": "%s/audio%s" % (self.stamp, ext), "mime": mime,
                      "duration": prep.source_duration(prep.probe(path), path) or self.duration}

    def _pump_sound(self, dec, enc, rate):
        """Hands the encoder the recording's sound as `dec` decodes it, and
        silence up to the converted picture once that sound has been quiet
        for QUIET_SECONDS (or there is none: dec None, or it has ended).
        Sound that comes later for a time already filled is left out, so it
        stays in step with the picture. Ends once the picture is complete and
        the sound is as long."""
        got = queue.Queue()
        if dec is not None:
            def read():
                try:
                    while True:
                        b = os.read(dec.stdout.fileno(), 1 << 16)
                        if not b:
                            break
                        got.put(b)
                except OSError:
                    pass
                got.put(None)
            threading.Thread(target=read, daemon=True).start()
        out = heard = 0        # sample frames written; ... the recording's sound has given (its time from 0)
        rest = b""
        quiet_since = time.time()
        ended = dec is None    # all of the recording's sound has been decoded
        zeros = bytes(4 * rate // 5)  # 0.2 s of silence

        def silence(upto):
            nonlocal out
            while out < upto and not self.cancelled:
                n = min(upto - out, len(zeros) // 4)
                enc.stdin.write(zeros[:4 * n])
                out += n
                self.filled += n / rate

        while not self.cancelled and self.first_error is None:
            b = None
            if ended:
                self.picture_done.wait(0.2)
            else:
                try:
                    b = got.get(timeout=0.2)
                except queue.Empty:
                    pass
                else:
                    ended = b is None
            if b:
                b, n = rest + b, (len(rest) + len(b)) // 4
                rest = b[4 * n:]
                if heard + n > out:
                    enc.stdin.write(b[4 * (out - heard):4 * n])
                    out = heard + n
                heard += n
                quiet_since = time.time()
                self.quiet = False
                continue
            if ended and self.picture_done.is_set():
                silence(int(round((self.picture_end or 0) * rate)))
                return
            if ended or time.time() - quiet_since >= QUIET_SECONDS:
                self.quiet = True
                tr = self.track
                silence(int((tr["duration"] if tr else 0) * rate))

    def live_chunks(self, k=0):
        """The live sound as it is encoded, from place k (0: the start; see
        live_at): all there is, then the rest as it comes, until the encoder
        has finished (or this test was replaced)."""
        return self._counted(k, self.live.chunks(k, lambda: self.live_done or self.cancelled))

    def _counted(self, k, chunks):
        """chunks as they are sent, counted for the debug box (status
        "streams") and logged as the stream ends: how much a player got, and
        how its stream ended (a player whose sound stops while its stream is
        still sending: something on the way holds it back)."""
        me = {"from": round(self.live.cuts[k][0], 1), "t0": time.time(), "kb": 0.0}
        how = None
        with self.slock:
            self.streams["started"] += 1
            self.streams["now"].append(me)
        try:
            for b in chunks:
                fault = live_fault() if LIVE_FAULT else None
                if fault and time.time() - me["t0"] > float(fault.group(2)):
                    if fault.group(1) == "stall":  # (for a while: it can't tell when the player goes away)
                        time.sleep(8)
                    how = "TSTREAM_TEST_LIVE_FAULT ended it"
                    break
                yield b
                me["kb"] += len(b) / 1000.0
        except GeneratorExit:
            how = "the player closed it (or something on the way to it did)"
            raise
        finally:
            chunks.close()
            if how is None:
                how = "another test replaced this one" if self.cancelled else "all of the sound was sent"
            took = time.time() - me["t0"]
            with self.slock:
                self.streams["now"].remove(me)
                self.streams["last"] = {"from": me["from"], "seconds": round(took, 1), "kb": round(me["kb"]),
                                        "how": how}
            self.app.log("test: the live sound from %.1f s: %.0f KB in %.0f s, then %s" % (me["from"], me["kb"],
                                                                                         took, how))

    def _stream_status(self):
        now = time.time()
        with self.slock:
            return {"open": [{"from": m["from"], "seconds": round(now - m["t0"], 1), "kb": round(m["kb"])}
                             for m in self.streams["now"]],
                    "started": self.streams["started"], "last": self.streams["last"]}

    def live_at(self, t):
        """Where a stream of the live sound can start for video time t."""
        k, start = self.live.at(t)
        return {"cut": k, "from": round(start, 6), "recorded": round(self.live.end, 3)}

    def _level_worker(self):
        """How loud the live sound is, every few seconds (the debug box shows
        it: a silent recording explains a toy without sound)."""
        while not (self.live_done or self.cancelled):
            time.sleep(4)
            try:
                if self.live.end < 1:
                    continue
                p = subprocess.run(self.app.prep.FF_HEAD[:-2] + ["-loglevel", "info", "-i", "pipe:0", "-vn",
                                   "-af", "volumedetect", "-f", "null", "-"], input=self.live.excerpt(3),
                                   capture_output=True, timeout=20)
                err = p.stderr.decode("utf-8", "replace")
                v = {k: float(m) for k, m in re.findall(r"(max|mean)_volume: (-?[0-9.]+|-inf) dB", err)
                     if m != "-inf"}
                self.level = {"max": v.get("max", -91.0), "mean": v.get("mean", -91.0)}
            except Exception as e:  # only for the debug box
                self.app.log("test: sound level: %s" % e)

    def _title_worker(self):
        if not self.yt_id or self.given_title:
            return
        try:
            title, channel = self.yt.oembed(self.yt_id)
            if title:
                self.title, self.channel = title, channel
        except Exception as e:
            self.app.log("test: no title for YouTube video %s: %s" % (self.yt_id, e))

    def _thumb_worker(self):
        """Its picture: the one asked for, a YouTube video's, <name>.jpg or
        thumb.jpg in the test folder, else a frame of the video."""
        try:
            d = os.path.join(self.out, self.stamp)
            os.makedirs(d, exist_ok=True)
            name = self.thumb_file
            if not name and not (self.thumb_id or self.yt_id):
                stem = os.path.splitext(self.file)[0]
                name = next((n for n in [stem + e for e in IMAGE_EXTS] + ["thumb" + e for e in IMAGE_EXTS]
                             if os.path.isfile(os.path.join(self.yt.test_dir, n))), None)
            data, ext = None, ".jpg"
            if name:
                ext = os.path.splitext(name)[1].lower().replace(".jpeg", ".jpg")
                with open(os.path.join(self.yt.test_dir, name), "rb") as f:
                    data = f.read(5 * 1024 * 1024)
            elif self.thumb_id or self.yt_id:
                try:
                    data = self.yt.thumb(self.thumb_id or self.yt_id)
                except Exception as e:
                    self.app.log("test: no YouTube picture for %s: %s" % (self.thumb_id or self.yt_id, e))
            path = os.path.join(d, "thumb" + ext)
            if data:
                with open(path, "wb") as f:
                    f.write(data)
            else:
                self.app.prep.make_thumb(self.path, self.duration, int(self.app.config()["thumbWidth"]), path)
            if not self.cancelled:
                self.thumb_url = "media/yt/_test/%s/thumb%s" % (self.stamp, ext)
        except Exception as e:
            self.app.log("test: no picture: %s" % e)


class YtdlpError(Exception):
    pass
