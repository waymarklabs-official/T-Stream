#!/usr/bin/env python3
"""Integration test for the toy's YouTube tab (add/ytplay.py via addserver.py).

A fake yt-dlp serves a Home feed, Subscriptions, search results and two
"YouTube videos": a frame-counter picture (H.264, fragmented MP4 like
YouTube's own) and a beeping sound (Opus in WebM), each delivered slowly like
a real download. Checks that a tapped video becomes playable while it is
still converting, that every frame and beep of the result is right, the
sound formats, the cache, cancelling, errors and sign-in. Then the testing page's API (the toy page with ?test): files from
ROOT/test/ through the same conversion.

    tools/test_yt.py [--keep]          (needs ffmpeg and PyAV)
    tools/test_yt.py --setup ROOT      (only make the root: tools/e2e-add.sh --yt)
"""

import glob
import http.client
import http.server
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, os.path.join(REPO, "prep"))
import check_prep  # noqa: E402
import make_test_media  # noqa: E402
import prep  # noqa: E402
import test_add  # noqa: E402

SECONDS = 24
FAKE_YTDLP = r'''#!/usr/bin/env python3
import json, os, re, shutil, sys, time
args = sys.argv[1:]
root = os.environ["FAKE_ROOT"]
media = os.path.join(root, "fake-media")
with open(os.path.join(root, "ytdlp-calls.log"), "a") as f:
    f.write(json.dumps(args) + "\n")
url = args[args.index("--") + 1] if "--" in args else ""
def entry(i, title, **kw):
    return dict({"id": i, "title": title, "duration": 24, "channel": "Fake Kids"}, **kw)
def offline():  # set by the test: the Pi has no internet (the car hotspot)
    try:
        return open(os.path.join(root, "offline")).read() == "1"
    except OSError:
        return False
if "--flat-playlist" in args:
    if offline():
        sys.stderr.write("ERROR: [youtube:tab] Unable to download webpage: <urlopen error [Errno -3] Temporary "
                         "failure in name resolution> (caused by URLError)\n")
        sys.exit(1)
    if url in (":ytrec", ":ytsubs"):
        if "--cookies" not in args:
            sys.stderr.write("ERROR: [youtube:tab] recommended: This page needs you to sign in\n"); sys.exit(1)
        jar = open(args[args.index("--cookies") + 1]).read()
        assert "SAPISID" in jar
        if "EXPIRED" in jar:
            sys.stderr.write("WARNING: [youtube] The provided YouTube account cookies are no longer valid. They "
                             "have likely been rotated in the browser as a security measure.\n"
                             "ERROR: [youtube:recommended] recommended: Login details are needed to download this "
                             "content. Use --cookies-from-browser or --cookies for the authentication.\n")
            sys.exit(1)
        ents = [entry("countvideo1", "Counting Song"), entry("countvideo2", "Counting Song 2"),
                entry("livestream1", "Live Now", live_status="is_live")]
        if url == ":ytsubs":
            ents = ents[:1]
    elif url.startswith("ytsearch"):
        q = url.split(":", 1)[1]
        ents = [entry("countvideo2", "Result for " + q), entry("livevideo01", "Live result", is_live=True)]
    else:
        sys.exit(2)
    print(json.dumps({"title": url, "entries": ents})); sys.exit(0)
if "--load-info-json" in args:
    info = json.load(open(args[args.index("--load-info-json") + 1]))
    fid = args[args.index("-f") + 1]
    fmt = [f for f in info["requested_formats"] if f["format_id"] == fid][0]
    out = args[args.index("-o") + 1].replace("%(ext)s", fmt["ext"])
    src = os.path.join(media, fmt["file"])
    def speed():  # bytes per second, set by the test while it runs
        try:
            return float(open(os.path.join(root, "speed")).read())
        except (OSError, ValueError):
            return 400000.0
    with open(src, "rb") as s, open(out, "wb") as d:
        while True:
            b = s.read(32768)
            if not b:
                break
            d.write(b); d.flush()
            time.sleep(len(b) / speed())
    sys.exit(0)
if "-J" in args:
    vid = re.search(r"v=([\w-]{11})", url).group(1)
    if vid == "privatevid0":
        sys.stderr.write("ERROR: [youtube] privatevid0: Private video. Sign in if you've been granted access\n")
        sys.exit(1)
    if vid in ("livevideo01", "livestream1"):
        print(json.dumps({"id": vid, "title": "Live", "is_live": True, "duration": None})); sys.exit(0)
    sort = args[args.index("-S") + 1]
    audio = {"fid": "251", "ext": "webm", "acodec": "opus", "file": "audio.webm"}
    if "acodec:aac" in sort:
        audio = {"fid": "140", "ext": "m4a", "acodec": "mp4a.40.2", "file": "audio.m4a"}
    info = {"id": vid, "title": "Counting Song" if vid == "countvideo1" else "Counting: Song 2", "duration": 24,
            "requested_formats": [
                {"format_id": "135", "ext": "mp4", "vcodec": "avc1.4d401e", "acodec": "none", "fps": 30,
                 "height": 480, "width": 854, "filesize": os.path.getsize(os.path.join(media, "video.mp4")),
                 "file": "video.mp4"},
                {"format_id": audio["fid"], "ext": audio["ext"], "vcodec": "none", "acodec": audio["acodec"],
                 "filesize": os.path.getsize(os.path.join(media, audio["file"])), "file": audio["file"]}]}
    print(json.dumps(info)); sys.exit(0)
sys.exit(3)
'''

PASS, FAIL = test_add.PASS, test_add.FAIL
check = test_add.check
Client = test_add.Client
wait_for = test_add.wait_for


def make_media(d):
    """YouTube-like files: picture and sound apart, the picture as fragmented
    MP4 with B-frames and 2 s keyframes."""
    os.makedirs(d, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=854x480:rate=30:duration=%d" % SECONDS, "-vf", make_test_media.pattern_filter(),
                    "-c:v", "libx264", "-preset", "veryfast", "-g", "60", "-bf", "2", "-pix_fmt", "yuv420p",
                    "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-an",
                    os.path.join(d, "video.mp4")], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=1:duration=1",
                    "-frames:v", "1", os.path.join(d, "thumb.jpg")], check=True)
    for name, codec in (("audio.webm", ["-c:a", "libopus", "-b:a", "96k"]),
                        ("audio.m4a", ["-c:a", "aac", "-b:a", "128k"])):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", make_test_media.BEEPS % SECONDS]
                       + codec + [os.path.join(d, name)], check=True)


def make_test_folder(d):
    """ROOT/test/ for the testing page: an ordinary MP4 (H.264 and AAC, its
    index at the end), the same picture alone in an MKV, beeps alone in a
    WebM, and pictures."""
    os.makedirs(d, exist_ok=True)

    def ff(args):
        subprocess.run(["ffmpeg", "-v", "error", "-y"] + args, check=True)

    ff(["-f", "lavfi", "-i", "testsrc2=size=854x480:rate=30:duration=%d" % SECONDS, "-f", "lavfi", "-i",
        make_test_media.BEEPS % SECONDS, "-vf", make_test_media.pattern_filter(), "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "veryfast", "-g", "60", "-bf", "2", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", os.path.join(d, "video.mp4")])
    ff(["-i", os.path.join(d, "video.mp4"), "-map", "0:v", "-c", "copy", os.path.join(d, "picture only.mkv")])
    ff(["-f", "lavfi", "-i", make_test_media.BEEPS % SECONDS, "-c:a", "libopus", "-b:a", "96k",
        os.path.join(d, "beeps.webm")])
    for name, size in (("picture only.jpg", "320x180"), ("cover.png", "200x120")):
        ff(["-f", "lavfi", "-i", "testsrc2=size=%s:rate=1:duration=1" % size, "-frames:v", "1", os.path.join(d, name)])


SLOW_COPY = r"""
import sys, time
src, dst, seconds = sys.argv[1], sys.argv[2], float(sys.argv[3])
data = open(src, "rb").read()
step = max(1, len(data) // int(seconds * 10))
with open(dst, "wb") as o:
    for i in range(0, len(data), step):
        o.write(data[i:i + step])
        o.flush()
        time.sleep(0.1)
"""


def slow_copy(src, dst, seconds):
    """A file being written (a copy, a download) over about `seconds`."""
    return subprocess.Popen([sys.executable, "-c", SLOW_COPY, src, dst, str(seconds)])


class FakeOembed(http.server.BaseHTTPRequestHandler):
    """YouTube's oEmbed: a video's title and channel."""

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        url = urllib.parse.parse_qs(u.query).get("url", [""])[0]
        vid = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("v", [""])[0]
        body = json.dumps({"title": "Oembed title of %s" % vid, "author_name": "Oembed channel"}).encode()
        self.send_response(200 if u.path == "/oembed" and vid else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def check_item(c, root, key, kind, audio_ext):
    """Every frame shows its own number and every beep is on a whole second."""
    item = os.path.join(root, "site", "media", "yt", key)
    m = json.load(open(os.path.join(item, "manifest.json")))
    t = m["tracks"][0]
    check("%s: finished, %d frames, %s" % (key, SECONDS * 30, kind),
          not m["growing"] and t["frames"] == SECONDS * 30 and t["kind"] == kind, (m["growing"], t["frames"]))
    wrong, n = 0, 0
    for n, gray in enumerate(check_prep.decode_track(item, t)):
        scale = gray.shape[0] / 480.0
        if check_prep.read_pattern(gray, scale, 12, 60, 50) != n:
            wrong += 1
    check("%s: every frame is the right one" % key, n + 1 == SECONDS * 30 and wrong == 0, (n + 1, wrong))
    a = m["audio"][0]
    check("%s: sound kept as %s" % (key, audio_ext), a["src"].endswith(audio_ext), a)
    onsets = check_prep.beep_onsets(os.path.join(item, a["src"]))
    worst = max(abs(x - round(x)) for x in onsets) if onsets else 9
    check("%s: beeps on whole seconds (worst %.1f ms)" % (key, worst * 1000), len(onsets) >= SECONDS - 1
          and worst < 0.03, onsets[:5])
    return m


def set_speed(root, bytes_per_second):
    with open(os.path.join(root, "speed"), "w") as f:
        f.write(str(bytes_per_second))


def set_offline(root, on):
    with open(os.path.join(root, "offline"), "w") as f:
        f.write("1" if on else "0")


def run(port, root):
    toy = Client(port, ip="192.168.1.77")
    toy.cookie = None

    print("toy API")
    st, j, _ = toy.req("GET", "/yt/api/info", raw=True)
    check("info: enabled, not signed in", st == 200 and j == {"enabled": True, "signedIn": False}, (st, j))
    st, j, _ = toy.req("GET", "/yt/api/feed/home", raw=True)
    check("Home feed before sign-in -> says where to sign in", st == 403 and "Sign in" in j.get("error", ""), (st, j))
    st, j, _ = Client(port, ip="8.8.8.8").req("GET", "/yt/api/info", raw=True)
    check("internet address refused", st == 403, st)

    print("sign-in (add page, PIN)")
    parent = Client(port)
    pin = open(os.path.join(root, "state", "add-pin.txt")).read().strip()
    parent.post("/add/api/login", {"pin": pin})
    st, j, _ = parent.req("POST", "/add/api/youtube-cookies", b"just some text")
    check("not a cookies file -> explained", st == 400 and "cookies.txt" in j.get("error", ""), (st, j))
    st, j, _ = parent.req("POST", "/add/api/youtube-cookies",
                          b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tPREF\tf6=40000000\n")
    check("signed-out cookies -> explained", st == 400 and "signed in" in j.get("error", ""), (st, j))
    st, j, _ = parent.req("POST", "/add/api/youtube-cookies",
                          b"\xef\xbb\xbf# HTTP Cookie File\r\n#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-3PSID\tx\r\n")
    check("sign-in cookies marked #HttpOnly_ (Windows line ends, BOM) accepted", st == 200, (st, j))
    jar = ("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1893456000\tSAPISID\tabc/def\n"
           ".youtube.com\tTRUE\t/\tTRUE\t1893456000\t__Secure-3PSID\txyz\n")
    st, j, _ = parent.req("POST", "/add/api/youtube-cookies", jar.encode())
    check("cookies saved", st == 200 and j.get("ok"), (st, j))
    check("cookies file private", oct(os.stat(os.path.join(root, "state", "youtube-cookies.txt")).st_mode & 0o777)
          == "0o600")
    st, s, _ = parent.get("/add/api/state")
    check("add page shows signed in", s.get("youtube", {}).get("signedIn") is True, s.get("youtube"))
    st, j, _ = toy.req("GET", "/yt/api/feed/home", raw=True)
    ids = [i["id"] for i in j.get("items", [])]
    check("Home feed (live stream left out)", st == 200 and ids == ["countvideo1", "countvideo2"], (st, j))
    check("items carry a thumbnail on the Pi", j["items"][0]["thumb"] == "yt/api/thumb/countvideo1.jpg")
    st, j, _ = toy.req("GET", "/yt/api/feed/subs", raw=True)
    check("Subscriptions", st == 200 and [i["id"] for i in j["items"]] == ["countvideo1"], (st, j))
    st, j, _ = toy.req("GET", "/yt/api/search?q=" + "bus%20song", raw=True)
    check("search", st == 200 and [i["title"] for i in j["items"]] == ["Result for bus song"], (st, j))
    calls = [json.loads(line) for line in open(os.path.join(root, "ytdlp-calls.log"))]
    check("search runs as ytsearch, after --", any(c[c.index("--") + 1].startswith("ytsearch48:bus song")
                                                   for c in calls if "--" in c), calls[-1])
    jars = [c[c.index("--cookies") + 1] for c in calls if "--cookies" in c]
    check("yt-dlp gets a copy of the cookies, removed after", jars and not any(os.path.exists(p) for p in jars)
          and os.path.join(root, "state") not in jars[0], jars)
    n = len(calls)
    toy.req("GET", "/yt/api/feed/home", raw=True)
    check("feed cached (no second yt-dlp run)", len(open(os.path.join(root, "ytdlp-calls.log")).readlines()) == n)

    os.makedirs(os.path.join(root, "state", "yt-thumbs"), exist_ok=True)
    with open(os.path.join(root, "state", "yt-thumbs", "countvideo1.jpg"), "wb") as f:
        f.write(b"\xff\xd8fakejpeg")
    st, _, r = toy.req("GET", "/yt/api/thumb/countvideo1.jpg", raw=True)
    check("thumbnail served by the Pi", st == 200 and r.getheader("Content-Type") == "image/jpeg", st)
    st, _, _ = toy.req("GET", "/yt/api/thumb/../../x.jpg", raw=True)
    check("bad thumbnail id -> 404", st == 404, st)

    print("play while converting (MPEG-1, Opus sound in Ogg)")
    body = {"id": "countvideo1", "kind": "mpeg1", "audio": ["opus", "mp4", "mp3"]}
    st, j, _ = toy.req("POST", "/yt/api/play", body, raw=True)
    check("play needs the page's header", st == 403, st)
    st, j, _ = toy.req("POST", "/yt/api/play", body)
    check("play starts", st == 200 and j.get("state") in ("starting", "downloading"), (st, j))
    states, ready_seen = [], None
    end = time.time() + 120
    while time.time() < end:
        _, s, _ = toy.get("/yt/api/play/mpeg1/countvideo1")
        if not states or states[-1] != s["state"]:
            states.append(s["state"])
        if s["state"] == "ready" and ready_seen is None:
            m = json.load(open(os.path.join(root, "site", "media", "yt", "mpeg1", "countvideo1", "manifest.json")))
            ready_seen = (m["growing"], len(m["tracks"][0]["segments"]), s.get("manifest"))
        if s["state"] == "failed":
            break
        m_path = os.path.join(root, "site", "media", "yt", "mpeg1", "countvideo1", "manifest.json")
        if ready_seen and os.path.exists(m_path) and not json.load(open(m_path))["growing"]:
            break
        time.sleep(0.2)
    check("states: downloading -> ready", "downloading" in states and "ready" in states, states)
    check("ready while still growing, with sound and >= 2 segments",
          ready_seen and ready_seen[0] is True and 2 <= ready_seen[1] < SECONDS // 4, ready_seen)
    check("manifest URL for the toy", ready_seen and ready_seen[2].startswith("media/yt/mpeg1/countvideo1/manifest.json?v="),
          ready_seen)
    check_item(toy, root, "mpeg1/countvideo1", "mpeg1", ".opus")
    st, j, _ = toy.req("POST", "/yt/api/play", body)
    check("tapped again -> ready at once from the cache", j.get("state") == "ready", j)

    print("H.264 for WebCodecs toys, AAC sound")
    set_speed(root, 4000000)
    body = {"id": "countvideo2", "kind": "h264", "audio": ["mp4", "mp3"]}
    toy.req("POST", "/yt/api/play", body)
    done = wait_for(lambda: not json.load(open(os.path.join(root, "site", "media", "yt", "h264", "countvideo2",
                                                             "manifest.json")))["growing"]
                    if os.path.exists(os.path.join(root, "site", "media", "yt", "h264", "countvideo2",
                                                   "manifest.json")) else False, 120)
    check("H.264 build finished", done)
    m = check_item(toy, root, "h264/countvideo2", "h264", ".m4a")
    check("H.264 track for WebCodecs", m["tracks"][0]["codec"].startswith("avc1.") and m["tracks"][0]["description"])

    print("MP3 when the toy plays nothing else")
    toy.req("POST", "/yt/api/play", {"id": "countvideo2", "kind": "mpeg1", "audio": ["mp3"]})
    wait_for(lambda: toy.get("/yt/api/play/mpeg1/countvideo2")[1].get("state") in ("ready", "failed")
             and not json.load(open(os.path.join(root, "site", "media", "yt", "mpeg1", "countvideo2",
                                                  "manifest.json")))["growing"], 120)
    check_item(toy, root, "mpeg1/countvideo2", "mpeg1", ".mp3")

    print("errors and cancelling")
    _, j, _ = toy.req("POST", "/yt/api/play", {"id": "privatevid0", "kind": "mpeg1", "audio": ["mp3"]})
    f = wait_for(lambda: toy.get("/yt/api/play/mpeg1/privatevid0")[1].get("state") == "failed"
                 and toy.get("/yt/api/play/mpeg1/privatevid0")[1], 30)
    check("private video -> plain reason", f and f.get("error") == "This video is private.", f)
    _, j, _ = toy.req("POST", "/yt/api/play", {"id": "livevideo01", "kind": "mpeg1", "audio": ["mp3"]})
    f = wait_for(lambda: toy.get("/yt/api/play/mpeg1/livevideo01")[1].get("state") == "failed"
                 and toy.get("/yt/api/play/mpeg1/livevideo01")[1], 30)
    check("live stream -> not yet", f and "Live" in f.get("error", ""), f)
    set_speed(root, 50000)
    toy.req("POST", "/yt/api/play", {"id": "countvideo6", "kind": "h264", "audio": ["opus"]})
    wait_for(lambda: toy.get("/yt/api/play/h264/countvideo6")[1].get("state") == "downloading", 30)
    toy.req("POST", "/yt/api/play", {"id": "countvideo2", "kind": "h264", "audio": ["mp4"]})  # cached: instant
    _, s, _ = toy.get("/yt/api/play/h264/countvideo6")
    check("a cached video doesn't stop the one converting", s.get("state") in ("downloading", "converting", "ready"),
          s)
    set_speed(root, 4000000)
    toy.req("POST", "/yt/api/play", {"id": "countvideo3", "kind": "mpeg1", "audio": ["opus"]})
    gone = wait_for(lambda: not os.path.exists(os.path.join(root, "site", "media", "yt", "h264", "countvideo6")), 15)
    check("a new video stops the unfinished one and removes its files", gone)
    leftovers = [p for p in glob.glob(os.path.join(root, "source", ".incoming", ".yt", "*"))
                 if "h264-countvideo6" in p]
    check("no downloads left behind", not leftovers, leftovers)
    _, s, _ = toy.get("/yt/api/play/h264/countvideo6")
    check("the stopped one reports nothing", s.get("state") == "none", s)
    done = wait_for(lambda: toy.get("/yt/api/play/mpeg1/countvideo3")[1].get("state") == "ready"
                    and not json.load(open(os.path.join(root, "site", "media", "yt", "mpeg1", "countvideo3",
                                                        "manifest.json")))["growing"], 120)
    check("and the new one finishes", done)
    cache = json.load(open(os.path.join(root, "state", "yt-cache.json")))
    check("cache lists the finished videos", sorted(cache) == ["h264/countvideo2", "mpeg1/countvideo1",
                                                                "mpeg1/countvideo2", "mpeg1/countvideo3"],
          sorted(cache))

    print("quick taps: A, B, A")
    set_speed(root, 100000)
    toy.req("POST", "/yt/api/play", {"id": "countvideo4", "kind": "h264", "audio": ["opus"]})
    wait_for(lambda: toy.get("/yt/api/play/h264/countvideo4")[1].get("state") == "downloading", 30)
    toy.req("POST", "/yt/api/play", {"id": "countvideo5", "kind": "h264", "audio": ["opus"]})
    time.sleep(0.3)
    set_speed(root, 4000000)
    toy.req("POST", "/yt/api/play", {"id": "countvideo4", "kind": "h264", "audio": ["opus"]})
    a_dir = os.path.join(root, "site", "media", "yt", "h264", "countvideo4")
    done = wait_for(lambda: os.path.exists(os.path.join(a_dir, "manifest.json"))
                    and not json.load(open(os.path.join(a_dir, "manifest.json")))["growing"], 120)
    check("A tapped again finishes", done)
    time.sleep(1)
    m = json.load(open(os.path.join(a_dir, "manifest.json")))
    check("only the last build's files remain", sorted(os.listdir(a_dir)) == sorted(["manifest.json", m["v"]]),
          os.listdir(a_dir))
    check("B's files are gone", not os.path.exists(os.path.join(root, "site", "media", "yt", "h264",
                                                                "countvideo5")))
    check_item(toy, root, "h264/countvideo4", "h264", ".opus")

    print("watched (plays without internet)")
    _, j, _ = toy.get("/yt/api/watched?kind=mpeg1&audio=opus,mp3")
    ids = [i["id"] for i in j.get("items", [])]
    check("MPEG-1 toy: the MPEG-1 copies, last watched first", ids[:1] == ["countvideo3"] and
          set(ids) == {"countvideo1", "countvideo2", "countvideo3"}, ids)
    check("with title and length", j["items"][0]["title"] == "Counting: Song 2" and
          abs(j["items"][0]["duration"] - SECONDS) < 0.1, j["items"][0])
    _, j, _ = toy.get("/yt/api/watched?kind=h264&audio=mp3")
    check("toy without Opus/AAC: only the MP3 copy", [i["id"] for i in j["items"]] == ["countvideo2"], j)
    _, j, _ = toy.req("POST", "/yt/api/play", {"id": "countvideo1", "kind": "h264", "audio": ["opus", "mp3"]})
    check("H.264 toy gets the MPEG-1 copy at once", j.get("state") == "ready"
          and "/mpeg1/countvideo1/" in j.get("manifest", ""), j)
    _, j, _ = toy.req("POST", "/yt/api/play", {"id": "countvideo3", "kind": "mpeg1", "audio": ["mp4", "mp3"]})
    check("a copy with sound this toy can't play is made again", j.get("state") != "ready", j)
    wait_for(lambda: toy.get("/yt/api/play/mpeg1/countvideo3")[1].get("state") == "ready"
             and not json.load(open(os.path.join(root, "site", "media", "yt", "mpeg1", "countvideo3",
                                                  "manifest.json")))["growing"], 120)
    check_item(toy, root, "mpeg1/countvideo3", "mpeg1", ".m4a")

    print("no internet")
    set_offline(root, True)
    st, j, _ = toy.req("GET", "/yt/api/search?q=offline%20words", raw=True)
    check("offline search -> plain reason", st == 502 and "internet" in j.get("error", ""), (st, j))
    _, j, _ = toy.get("/yt/api/watched?kind=mpeg1&audio=opus,mp3")
    # (countvideo3's copy now has AAC sound, which this toy doesn't take)
    check("Watched still lists what is on the Pi", sorted(i["id"] for i in j.get("items", [])) ==
          ["countvideo1", "countvideo2"], j)
    set_offline(root, False)

    print("sign-in expired")
    st, j, _ = parent.req("POST", "/add/api/youtube-cookies", (jar + ".youtube.com\tTRUE\t/\tTRUE\t0\tX\tEXPIRED\n")
                          .encode())
    st, j, _ = toy.req("GET", "/yt/api/feed/home", raw=True)
    check("rotated cookies -> toy says sign in again", st == 403 and "signed the toy out" in j.get("error", ""),
          (st, j))
    st, j, _ = toy.req("GET", "/yt/api/search?q=more", raw=True)
    check("search still works", st == 200 and j["items"], (st, j))

    print("sign out")
    st, j, _ = parent.post("/add/api/youtube-signout")
    st2, j2, _ = toy.req("GET", "/yt/api/feed/home", raw=True)
    check("signed out: Home feed asks for sign-in", st == 200 and st2 == 403, (st, st2))

    test_page(toy, root)
    test_watcher(toy, root)


def test_page(toy, root):
    print("testing page (?test)")
    tdir = os.path.join(root, "test")
    out = os.path.join(root, "site", "media", "yt", "_test")

    def start(body, raw=False):
        return toy.req("POST", "/yt/api/test", dict({"kind": "h264", "audio": ["mp4", "mp3"]}, **body), raw=raw)

    def finish(timeout=120):
        wait_for(lambda: toy.get("/yt/api/test")[1].get("finished") or toy.get("/yt/api/test")[1].get("state")
                 == "failed", timeout)
        return toy.get("/yt/api/test")[1]

    st, j, _ = toy.req("POST", "/yt/api/test", {"kind": "h264"}, headers={}, raw=True)
    check("needs the page's header (other sites can't start it)", st == 403, (st, j))
    st, j, _ = start({"file": "../state/add-pin.txt"})
    check("a path, not a file name -> 400", st == 400, (st, j))
    st, j, _ = start({"file": ".hidden"})
    check("a hidden name -> 400", st == 400, (st, j))
    st, j, _ = start({"file": "nothing.mp4"})
    check("a missing file -> says where, and what is there", st == 404 and tdir in j.get("error", "")
          and "video.mp4" in j.get("error", "") and "beeps.webm" in j.get("error", ""), (st, j))
    # no name: the video written last; sound alone (beeps.webm, newest) and pictures don't count
    now = time.time()
    for i, n in enumerate(("video.mp4", "picture only.mkv", "beeps.webm", "cover.png")):
        os.utime(os.path.join(tdir, n), (now - 300 + i * 60, now - 300 + i * 60))
    check("... with the videos there, the last written first, to tap one",
          j.get("files") == ["beeps.webm", "picture only.mkv", "video.mp4"], j.get("files"))
    st, j, _ = start({"file": "", "speed": 1})
    check("no file named: the video written last (picture only.mkv; beeps.webm is sound alone)",
          st == 200 and j.get("file") == "picture only.mkv", (st, j))
    os.utime(os.path.join(tdir, "video.mp4"), (now - 30, now - 30))
    st, j, _ = start({"yt": "not a link"})
    check("yt= that isn't YouTube -> 400", st == 400 and "yt=" in j.get("error", ""), (st, j))
    st, j, _ = start({"thumb": "cover.gif"})
    check("thumb= neither a picture nor YouTube -> 400", st == 400, (st, j))
    st, j, _ = start({"speed": "fast"})
    check("speed= not a number -> 400", st == 400, (st, j))

    # 1. the defaults (the newest video: video.mp4), fed slowly like a download, YouTube's title and picture
    with open(os.path.join(root, "state", "yt-thumbs", "testvideo01.jpg"), "wb") as f:
        f.write(b"\xff\xd8 youtube picture")
    size = os.path.getsize(os.path.join(tdir, "video.mp4"))
    kbs = max(1, size // 1024 // 10)  # 10 s to arrive, the conversion is faster
    st, j, _ = start({"file": "", "yt": "https://youtu.be/testvideo01?t=3", "speed": kbs})
    check("started: the newest video (video.mp4) by default", st == 200 and j.get("file") == "video.mp4"
          and j.get("state") in ("starting", "downloading"), (st, j))
    first = {}

    def playable():
        s = toy.get("/yt/api/test")[1]
        if s.get("state") == "ready" and not first:
            first.update(s, growing=json.load(open(os.path.join(out, "manifest.json")))["growing"])
        return s.get("finished") or s.get("state") == "failed"
    wait_for(playable, 120, every=0.2)
    j = toy.get("/yt/api/test")[1]
    check("playable while the picture is still arriving", first.get("growing") and not first.get("finished")
          and first.get("readyAfter") is not None and first["readyAfter"] < j.get("elapsed", 0) - 2,
          (first.get("readyAfter"), j.get("elapsed")))
    check("finished", j.get("finished") and j.get("state") == "ready" and j.get("segments") >= 6, j)
    check("title and channel from YouTube (yt=)", j.get("title") == "Oembed title of testvideo01"
          and j.get("channel") == "Oembed channel", j)
    check("YouTube's picture", j.get("thumb", "").startswith("media/yt/_test/") and open(
        os.path.join(root, "site", j["thumb"]), "rb").read() == b"\xff\xd8 youtube picture", j.get("thumb"))
    check("source described, index at the end rewritten to stream it", "video.mp4: h264 854x480 30 fps, aac 1 ch"
          in j["source"][0] and "index at the end" in j["source"][0], j.get("source"))
    m = check_item(toy, root, "_test", "h264", ".m4a")
    check("manifest marks it YouTube's", m.get("youtube") == "testvideo01" and m["title"] ==
          "Oembed title of testvideo01", m)
    _, w, _ = toy.get("/yt/api/watched?kind=h264&audio=mp4,mp3")
    check("not in Watched", "test" not in [i["id"] for i in w.get("items", [])], w)

    # 2. all at once, MPEG-1, a toy without AAC: MP3; a frame for its picture
    old = m["v"]
    st, j, _ = start({"file": "video.mp4", "kind": "mpeg1", "audio": ["opus", "mp3"]})
    j = finish()
    check("all at once: finished, title from the file name", j.get("finished") and j.get("title") == "video"
          and j.get("speed") == 0, j)
    check_item(toy, root, "_test", "mpeg1", ".mp3")
    check("a frame of the video as its picture", j.get("thumb", "").endswith(".jpg") and os.path.getsize(
        os.path.join(root, "site", j["thumb"])) > 1000, j.get("thumb"))
    check("the last test's files are gone", sorted(os.listdir(out)) == sorted(["manifest.json", j["manifest"]
          .split("v=")[1]]) and old not in os.listdir(out), os.listdir(out))

    # 3. the picture alone with beeps from another file, its own title, picture <name>.jpg
    st, j, _ = start({"file": "picture only.mkv", "sound": "beeps.webm", "audio": ["opus", "mp3"],
                      "title": "My title\x07"})
    j = finish()
    check("sound from another file (audio=)", j.get("finished") and j.get("sound") == "beeps.webm"
          and "sound from beeps.webm: opus" in " ".join(j.get("source", [])), j)
    check("the title given is kept", j.get("title") == "My title", j.get("title"))
    check_item(toy, root, "_test", "h264", ".opus")
    check("<name>.jpg in the folder as its picture", open(os.path.join(root, "site", j["thumb"]), "rb").read() ==
          open(os.path.join(tdir, "picture only.jpg"), "rb").read(), j.get("thumb"))

    # 4. no sound at all: silence as long as the picture; thumb= a file there
    st, j, _ = start({"file": "picture only.mkv", "kind": "mpeg1", "audio": ["mp3"], "thumb": "cover.png"})
    j = finish()
    m = json.load(open(os.path.join(out, "manifest.json")))
    a = os.path.join(out, m["audio"][0]["src"])
    check("no sound: silence as long as the picture", j.get("finished") and a.endswith(".mp3") and
          abs(prep.media_duration(a) - SECONDS) < 0.2 and not check_prep.beep_onsets(a), (j, a))
    check("thumb=cover.png", j.get("thumb", "").endswith("/thumb.png"), j.get("thumb"))

    # 5. files still being written (TSTREAM_TEST_SETTLE=2: done 2 s after the last write)
    def watch(w, body, each=None):
        """Starts a test on a file `w` is still writing; returns every status seen and the manifest's
        "growing" when it first became playable."""
        time.sleep(0.5)
        st, j, _ = start(body)
        seen, at_ready = [], {}

        def look():
            x = toy.get("/yt/api/test")[1]
            x["writer_done"] = w.poll() is not None
            seen.append(x)
            if each:
                each(x)
            if x.get("state") == "ready" and not at_ready:
                at_ready.update(x, growing=json.load(open(os.path.join(out, "manifest.json")))["growing"])
            return x.get("finished") or x.get("state") == "failed"
        wait_for(look, 90, every=0.2)
        w.wait()
        return seen, at_ready

    # its own sound (the usual file): waited for, then converted live like a finished one
    size = os.path.getsize(os.path.join(tdir, "video.mp4"))
    w = slow_copy(os.path.join(tdir, "video.mp4"), os.path.join(tdir, "copying.mp4"), 4)
    seen, at_ready = watch(w, {"file": "copying.mp4", "speed": max(1, size // 1024 // 8)})
    check("a file with its own sound still being copied: waits for it",
          any(x.get("state") == "waiting" and x.get("size") and not x["writer_done"] for x in seen),
          [(x.get("state"), x.get("size")) for x in seen[::10]])
    check("then plays live: playable while still converting, after the copy ended",
          at_ready.get("growing") and at_ready.get("writer_done") and not at_ready.get("writing")
          and seen[-1].get("finished"), {k: at_ready.get(k) for k in ("growing", "writer_done", "state")})
    check_item(toy, root, "_test", "h264", ".m4a")

    # no sound track at all: plays while it is written, silence as its sound (kept up with the picture)
    w = slow_copy(os.path.join(root, "fake-media", "video.mp4"), os.path.join(tdir, "live2.mp4"), 10)
    seen, at_ready = watch(w, {"file": "live2.mp4", "kind": "mpeg1", "audio": ["mp3"]})
    m = json.load(open(os.path.join(out, "manifest.json")))
    a = os.path.join(out, m["audio"][0]["src"])
    check("a picture alone still being written: plays while it is written, silence as its sound",
          at_ready.get("writing") and at_ready.get("live") and at_ready.get("nosound")
          and not at_ready.get("writer_done") and seen[-1].get("finished") and m["tracks"][0]["frames"] == SECONDS * 30
          and a.endswith(".mp3") and abs(prep.media_duration(a) - SECONDS) < 0.2 and not check_prep.beep_onsets(a),
          ({k: at_ready.get(k) for k in ("writing", "live", "nosound", "writer_done")}, m["tracks"][0]["frames"], a))

    # sound from a finished file: the picture is followed as it is written
    w = slow_copy(os.path.join(root, "fake-media", "video.mp4"), os.path.join(tdir, "live.mp4"), 8)
    seen, at_ready = watch(w, {"file": "live.mp4", "sound": "beeps.webm", "audio": ["opus", "mp3"]})
    check("a picture still being written, sound from a finished file: plays while it is written",
          at_ready.get("writing") and at_ready.get("growing") and not at_ready.get("writer_done"),
          {k: at_ready.get(k) for k in ("writing", "growing", "writer_done")})
    check("then follows it to the end", seen[-1].get("finished") and "still being written" in seen[-1]["source"][0],
          seen[-1])
    check_item(toy, root, "_test", "h264", ".opus")

    # its own sound in a recording (MKV, TS: readable while written; Opus, else MP3):
    # followed as it is written, the sound encoded as it comes and streamed live.
    # (The MKV's sound is PCM: AAC's first 21 ms of encoder start-up would
    # make the MKV muxer start the picture 21 ms late, so not a frame exactly.)
    for name, args, audio, ext, ctype in (
            ("rec.mkv", ["-c:v", "copy", "-c:a", "pcm_s16le", "-f", "matroska"], ["opus", "mp3"], ".opus",
             "audio/ogg; codecs=opus"),
            ("rec.ts", ["-c", "copy", "-f", "mpegts"], ["mp4", "mp3"], ".mp3", "audio/mpeg")):
        w = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-re", "-i", os.path.join(tdir, "video.mp4")] + args
                             + [os.path.join(tdir, name)])
        got, got2, listener, place = [], [], [], {}

        def listen(stamp, query, into):
            c = http.client.HTTPConnection("127.0.0.1", toy.port, timeout=60)
            c.request("GET", "/yt/api/test/live/%s%s%s" % (stamp, ext, query),
                      headers={"X-Forwarded-For": toy.ip, "Host": "192.168.1.20"})
            r = c.getresponse()
            into.append((r.status, r.getheader("Content-Type"), r.getheader("Content-Length")))
            while True:
                b = r.read1(65536)
                if not b:
                    break
                into.append((b, w.poll() is not None))

        def each(x):
            if x.get("live") and not listener:
                listener.append(threading.Thread(target=listen, args=(x["stamp"], "", got)))
                listener[0].start()
            if x.get("live") and not place and (x.get("recorded") or 0) > 9:  # a page opened late, or a skip
                place.update(toy.get("/yt/api/test/live/%s%s?at=6" % (x["stamp"], ext))[1])
                listener.append(threading.Thread(target=listen, args=(x["stamp"], "?cut=%d" % place["cut"], got2)))
                listener[-1].start()

        seen, at_ready = watch(w, {"file": name, "audio": audio}, each)
        for t in listener:
            t.join(30)
        check("%s, sound inside, being recorded: plays while it is written, its sound live" % name,
              at_ready.get("writing") and at_ready.get("growing") and at_ready.get("live")
              and not at_ready.get("writer_done"), {k: at_ready.get(k) for k in ("writing", "growing", "live", "writer_done")})
        m = json.load(open(os.path.join(out, "manifest.json")))
        a = m["audio"][0]
        data = b"".join(g[0] for g in got[1:])
        check("%s: the live sound is an endless %s stream (no length)" % (name, ext),
              got and got[0][0] == 200 and got[0][1] == ctype and got[0][2] is None, got[:1])
        check("%s: it came as it was encoded (before and after the recording ended)" % name,
              any(not g[1] for g in got[1:]) and any(g[1] for g in got[1:]), len(got))
        final = open(os.path.join(out, a["src"]), "rb").read()
        # (an MP3's first frame says how long it is: filled in at the end)
        check("%s: then the finished file is the sound, the same bytes" % name, not a.get("live") and
              a["src"].endswith("/audio" + ext) and len(final) == len(data)
              and final[4096 if ext == ".mp3" else 0:] == data[4096 if ext == ".mp3" else 0:], (a, len(data)))
        check_item(toy, root, "_test", "h264", ext)
        later = b"".join(g[0] for g in got2[1:])
        lag = onsets_lag(os.path.join(out, a["src"]), later, place.get("from", 0), os.path.join(root, "later" + ext))
        check("%s: the live sound from a later place (?at=6, then ?cut=): starts where the Pi says it does, "
              "beeps in step with the whole file (%s ms)" % (name, lag), got2 and got2[0][0] == 200
              and 5.7 < place.get("from", 0) <= 6 and lag is not None and abs(lag) < 1.5, (place, lag, got2[:1]))
        segs = m["tracks"][0]["segments"]
        check("%s: 2 s segments (less delay behind the recording)" % name,
              all(1.9 < x["dur"] < 2.1 for x in segs[:-1]), [x["dur"] for x in segs])
        check("%s: says how far the recording has got, and how loud its sound is" % name,
              any((x.get("recorded") or 0) > 10 and not x["writer_done"] for x in seen)
              and any((x.get("level") or {}).get("max", -99) > -20 for x in seen),
              [(x.get("recorded"), x.get("level")) for x in seen[::15]])
        streams = toy.get("/yt/api/test")[1].get("streams") or {}
        check("%s: counts the live sound it sent, for the debug box (the last stream: %s)" % (name, streams.get("last")),
              streams.get("started") == 2 and not streams.get("open")
              and (streams.get("last") or {}).get("how") == "all of the sound was sent"
              and any(o["kb"] > 0 for x in seen for o in (x.get("streams") or {}).get("open", [])), streams)

    # a recording whose sound track has nothing in it, or whose sound stops: silence where it has none,
    # kept up with the picture (the sound is the toy's clock: without it the toy waited, then gave up),
    # in Opus at a steady bitrate (silence at Opus's usual variable bitrate is too little for the toy to start)
    empty = os.path.join(root, "empty.wav")
    with open(empty, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, 48000, 192000, 4, 16)
                + b"data" + struct.pack("<I", 0))
    # (the picture with a keyframe every 0.5 s: without sound the MKV is written a keyframe at a time,
    # and here a file not written for 2 s is complete)
    vcodec = ["-c:v", "libx264", "-preset", "ultrafast", "-g", "15", "-pix_fmt", "yuv420p"]
    for name, args, what in (
            ("empty.mkv", ["-i", empty, "-map", "0:v", "-map", "1:a", "-c:a", "copy"], "nothing in its sound track"),
            ("stops.mkv", ["-af", "atrim=0:8", "-c:a", "pcm_s16le"], "its sound stopping at 8 s")):
        w = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-re", "-i", os.path.join(tdir, "video.mp4")] + args
                             + vcodec + ["-max_interleave_delta", "200000", "-f", "matroska", os.path.join(tdir, name)])
        seen, at_ready = watch(w, {"file": name, "audio": ["opus", "mp3"]})
        m = json.load(open(os.path.join(out, "manifest.json")))
        a = os.path.join(out, m["audio"][0]["src"])
        length = prep.media_duration(a)
        rate = os.path.getsize(a) / max(1, length)
        filled = seen[-1].get("filled") or 0
        onsets = check_prep.beep_onsets(a)
        beeps_ok = (not onsets if name == "empty.mkv" else
                    7 <= len(onsets) <= 8 and max(abs(x - round(x)) for x in onsets) < 0.03)
        check("a recording with %s: plays while it is written, silence where it has none (%.0f s of it), "
              "as long as the picture, %s" % (what, filled, "no beeps" if name == "empty.mkv" else "its beeps in step"),
              at_ready.get("writing") and at_ready.get("live") and not at_ready.get("nosound")
              and not at_ready.get("writer_done") and any(x.get("quiet") for x in seen) and seen[-1].get("finished")
              and m["tracks"][0]["frames"] == SECONDS * 30 and a.endswith(".opus") and abs(length - SECONDS) < 0.2
              and SECONDS - (0 if name == "empty.mkv" else 8) - 2 < filled < SECONDS + 1 and beeps_ok,
              ({k: at_ready.get(k) for k in ("writing", "live", "writer_done")}, filled, length, onsets[:10]))
        check("%s: its live sound at a steady bitrate, silence too (%.0f bytes/s)" % (name, rate), rate > 6000, rate)

    # the same test asked for again (a reload, a second screen) joins it; restart=1 starts over
    _, j1, _ = start({"file": "video.mp4"})
    _, j2, _ = start({"file": "video.mp4"})
    _, j3, _ = start({"file": "video.mp4", "restart": True})
    _, j4, _ = start({"file": "video.mp4", "speed": 300})
    check("the same test again joins it instead of starting over; restart=1 or other settings start over",
          j1["stamp"] == j2["stamp"] and j3["stamp"] != j2["stamp"] and j4["stamp"] != j3["stamp"],
          [j.get("stamp") for j in (j1, j2, j3, j4)])
    finish()
    _, j5, _ = start({"file": "video.mp4", "speed": 300})
    check("... also once it has finished (it plays at once)", j5["stamp"] == j4["stamp"] and j5.get("finished"), j5)

    # two screens on the testing page (the toy, a phone) that play different sounds: they share one test,
    # in a sound both play, and a page following a test another screen started only joins it (409 if it
    # can't play it), so they never start it over for each other (it did, again and again)
    toy_ = {"file": "video.mp4", "speed": 300, "audio": ["opus", "mp3"]}
    phone = dict(toy_, audio=["mp4", "mp3"])
    _, a, _ = start(dict(toy_, restart=True))
    _, b, _ = start(phone)
    _, a2, _ = start(dict(toy_, join=True))
    _, b2, _ = start(phone)
    st, c, _ = start(dict(toy_, kind="mpeg1", join=True))
    now = toy.get("/yt/api/test")[1]
    remembered = json.load(open(os.path.join(root, "state", "test-toy.json")))
    check("two screens playing different sounds share the test (MP3: both play it), never starting it over "
          "for each other; one that can't play it is told so",
          b["stamp"] != a["stamp"] and a2["stamp"] == b["stamp"] and b2["stamp"] == b["stamp"] and st == 409
          and "Another screen" in c.get("error", "") and now["stamp"] == b["stamp"] and remembered["audio"] == ["mp3"],
          ([x.get("stamp") for x in (a, b, a2, b2, now)], st, c, remembered))

    # a file with nothing in it yet (ffmpeg holds back a recording's first seconds, up to 10 s, while one of
    # its streams has nothing): waited for, however long it is unchanged, not "ffprobe failed"
    held = os.path.join(tdir, "held.mkv")
    open(held, "wb").close()
    os.utime(held, (time.time() - 30, time.time() - 30))
    start({"file": "held.mkv"})
    time.sleep(3)
    x = toy.get("/yt/api/test")[1]
    shutil.copy(os.path.join(tdir, "picture only.mkv"), held)  # then it comes
    y = finish()
    check("a file with nothing in it yet: waited for, not an error; then converted",
          x.get("state") == "waiting" and "nothing written" in (x.get("wait") or "") and y.get("finished")
          and "held.mkv" in y["source"][0], (x, y))

    # 6. a YouTube tap cancels a test; the test's status then says so
    st, j, _ = start({"file": "video.mp4", "speed": 50})
    toy.req("POST", "/yt/api/play", {"id": "testcancel1", "kind": "h264", "audio": ["opus", "mp3"]})
    _, j, _ = toy.get("/yt/api/test")
    check("a YouTube video started meanwhile -> test status none", j.get("state") == "none", j)


def onsets_lag(whole, part, start, tmp):
    """How many ms the beeps in `part` (sound from `start` s on) are off from
    the same beeps in the file `whole` (None: no beeps to compare)."""
    with open(tmp, "wb") as f:
        f.write(part)
    a, b = check_prep.beep_onsets(whole), [t + start for t in check_prep.beep_onsets(tmp)]
    diffs = [min((y - x for x in a), key=abs) for y in b[1:]]  # (the first beep may be cut)
    return round(max(diffs, key=abs) * 1000, 2) if diffs else None


def test_watcher(toy, root):
    """config.json testFolder on: a video arriving in the test folder starts
    at once, older videos there go, and a page joins what is running."""
    print("test folder watcher")
    tdir = os.path.join(root, "test")
    shutil.copy(os.path.join(tdir, "video.mp4"), os.path.join(root, "rec-src.mp4"))
    shutil.copy(os.path.join(tdir, "beeps.webm"), os.path.join(root, "beeps.bin"))
    set_test_folder(root, True)
    vids = lambda: sorted(n for n in os.listdir(tdir) if os.path.splitext(n)[1] in (".mp4", ".mkv", ".webm", ".ts"))
    time.sleep(3)
    left = vids()
    check("only the newest video stays (and beeps.webm, a sound; pictures)", len(left) == 2 and "beeps.webm" in left
          and os.path.exists(os.path.join(tdir, "cover.png")), left)
    _, before, _ = toy.get("/yt/api/test")
    recs = []

    def record(name):
        recs.append(subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-re", "-i", os.path.join(root, "rec-src.mp4"),
                                      "-c:v", "copy", "-c:a", "pcm_s16le", "-f", "matroska", os.path.join(tdir, name)]))

    record("one.mkv")
    t0 = time.time()
    ok = wait_for(lambda: toy.get("/yt/api/test")[1].get("file") == "one.mkv", 15, every=0.2)
    j = toy.get("/yt/api/test")[1]
    check("a recording arriving starts converting by itself, at once (%.1f s), with the toy's formats"
          % (time.time() - t0),
          ok and j.get("auto") and j.get("stamp") != before.get("stamp"), j)
    wait_for(lambda: vids() == ["beeps.webm", "one.mkv"], 10)
    check("the older video is gone", vids() == ["beeps.webm", "one.mkv"], vids())
    _, j2, _ = toy.req("POST", "/yt/api/test", {"kind": "h264", "audio": ["mp4", "mp3"]})
    check("the toy page (plain ?test) joins it", j2.get("stamp") == j.get("stamp"), (j.get("stamp"), j2.get("stamp")))
    shutil.copy(os.path.join(root, "beeps.bin"), os.path.join(tdir, "music.webm"))
    time.sleep(4)
    j3 = toy.get("/yt/api/test")[1]
    check("a sound arriving doesn't stop it or remove the video", j3.get("stamp") == j.get("stamp")
          and j3.get("state") != "failed" and vids() == ["beeps.webm", "music.webm", "one.mkv"], (j3, vids()))
    record("two.mkv")
    ok = wait_for(lambda: toy.get("/yt/api/test")[1].get("file") == "two.mkv", 15, every=0.2)
    wait_for(lambda: "one.mkv" not in vids(), 10)
    check("the next recording replaces it, and the first one is removed (never converted again)",
          ok and vids() == ["beeps.webm", "music.webm", "two.mkv"], vids())
    for r in recs:
        r.kill()
        r.wait()
    set_test_folder(root, False)


def unit(root):
    """The cache outside the server: eviction and a restart's clean-up."""
    sys.path.insert(0, os.path.join(REPO, "add"))
    import ytplay

    uroot = os.path.join(root, "unit")

    class App:
        root = uroot
        media = os.path.join(root, "unit", "media")
        incoming = os.path.join(root, "unit", "incoming")
        state = os.path.join(root, "unit", "state")

        def log(self, msg):
            pass

    app = App()
    for d in (app.media, app.incoming, app.state):
        os.makedirs(d, exist_ok=True)
    now = int(time.time())
    cache = {}
    for i, (vid, age) in enumerate((("aaaaaaaaaa1", 9000), ("aaaaaaaaaa2", 5000), ("aaaaaaaaaa3", 100))):
        d = os.path.join(app.media, "yt", "mpeg1", vid)
        os.makedirs(d)
        with open(os.path.join(d, "manifest.json"), "w") as f:
            f.write("{}")
        cache["mpeg1/" + vid] = {"bytes": 400, "complete": True, "last": now - age}
    os.makedirs(os.path.join(app.media, "yt", "mpeg1", "unfinished1"))
    os.makedirs(os.path.join(app.media, "yt", "h264", "unlisted001"))
    cache["h264/unfinished1"] = {"bytes": 1}
    with open(os.path.join(app.state, "yt-cache.json"), "w") as f:
        json.dump(cache, f)

    class Http(Exception):
        def __init__(self, code, msg):
            super().__init__(msg)
            self.code = code

    yt = ytplay.YouTube(app, Http, str, lambda e: False)
    check("restart: unfinished and unlisted builds removed", sorted(yt.cache) == [
        "mpeg1/aaaaaaaaaa1", "mpeg1/aaaaaaaaaa2", "mpeg1/aaaaaaaaaa3"] and not os.path.exists(
        os.path.join(app.media, "yt", "h264", "unlisted001")), sorted(yt.cache))
    ytplay.CACHE_BYTES = 800
    yt.make_room(0)
    check("over the limit: the least recently watched goes", sorted(yt.cache) == [
        "mpeg1/aaaaaaaaaa2", "mpeg1/aaaaaaaaaa3"] and not os.path.exists(
        os.path.join(app.media, "yt", "mpeg1", "aaaaaaaaaa1")), sorted(yt.cache))
    ytplay.CACHE_BYTES = 100
    yt.make_room(0)
    check("one watched in the last 10 minutes stays (may be playing)", sorted(yt.cache) == ["mpeg1/aaaaaaaaaa3"],
          sorted(yt.cache))
    try:
        yt.make_room(shutil.disk_usage(app.media).free * 2)
        check("card too full -> plain message", False)
    except Http as e:
        check("card too full -> plain message", e.code == 507 and "too full" in str(e), e)
    check("index saved", sorted(json.load(open(os.path.join(app.state, "yt-cache.json")))) == ["mpeg1/aaaaaaaaaa3"])


def set_test_folder(root, on):
    """config.json "testFolder": start a video that arrives at once, keep only the newest."""
    path = os.path.join(root, "config.json")
    cfg = json.load(open(path))
    cfg["testFolder"] = {"autoStart": on, "keepNewest": on}
    with open(path + ".tmp", "w") as f:
        json.dump(cfg, f)
    os.replace(path + ".tmp", path)


def setup(root):
    """Scratch root with the fake YouTube (also used by tools/e2e-add.sh --yt)."""
    test_add.setup(root)
    set_test_folder(root, False)  # files stay where the tests put them (test_watcher turns it on)
    with open(os.path.join(root, "yt-dlp", "bin", "yt-dlp"), "w") as f:
        f.write(FAKE_YTDLP)
    make_media(os.path.join(root, "fake-media"))
    make_test_folder(os.path.join(root, "test"))


def main():
    if sys.argv[1:2] == ["--setup"]:
        setup(sys.argv[2])
        return
    keep = "--keep" in sys.argv
    root = tempfile.mkdtemp(prefix="tstream-yt-")
    print("root:", root)
    setup(root)
    port = test_add.free_port()
    oembed = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeOembed)
    threading.Thread(target=oembed.serve_forever, daemon=True).start()
    env = dict(os.environ, FAKE_ROOT=root, TSTREAM_YT_OEMBED="http://127.0.0.1:%d/oembed" % oembed.server_port,
               TSTREAM_TEST_SETTLE="2")
    log = open(os.path.join(root, "addserver.log"), "w")
    srv = subprocess.Popen([sys.executable, "-u", os.path.join(REPO, "add", "addserver.py"), "--root", root,
                            "--port", str(port), "--prep-dir", os.path.join(REPO, "prep")],
                           stdout=log, stderr=subprocess.STDOUT, env=env)
    try:
        def up():
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                return True
            except OSError:
                return False
        if not wait_for(up, 15):
            raise SystemExit("the server did not start")
        run(port, root)
        print("cache")
        unit(root)
    finally:
        srv.terminate()
        srv.wait(10)
        log.close()
        print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
        if FAIL:
            print("server log:\n" + open(os.path.join(root, "addserver.log")).read()[-4000:])
        if not keep and not FAIL:
            shutil.rmtree(root, ignore_errors=True)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
