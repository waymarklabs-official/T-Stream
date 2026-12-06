# Design notes

## Changes from the original spec, and why

| Spec | Built | Why |
|---|---|---|
| Phase 0 picks *one* backend + codec; prep encodes only that | prep makes an **H.264 track and an MPEG-1 track** for every video; the player picks per device at runtime (`videoTracks` in config) | No round trip between diag results and re-encoding. http vs https on the same toy needs different backends anyway. You can drop a track later to save time and space. |
| jsmpeg fallback = separate MPEG-TS file, jsmpeg's own player, WebAudio sound | MPEG-1 frames go in the **same CVS1 segments**; jsmpeg is used only as a decoder + WebGL renderer; sound stays on `<audio>` | One engine (fetching, clock, seek, resync, overlay) for both backends. No `.ts` file, which servers label `video/mp2t`. No dependence on WebAudio. |
| Worker owns decoder + OffscreenCanvas; main thread sends clock every 250 ms | Engine runs on the main thread, reading `audio.currentTime` every frame (with extrapolation if it updates coarsely) | `VideoDecoder` already decodes off-thread; the page does almost nothing else during playback. Reading the clock directly is more accurate than messages, and avoids OffscreenCanvas/VideoFrame-transfer differences between Chromium versions. jsmpeg can't run in a worker without patching. |
| ES modern syntax "if supported" | Player, UI and diag are **ES5** (Promises only) | Runs on any Chromium the toy might have; no build step. |
| `autoResyncMs` default 0 (off) | default **500** | Audio is the master, so video can only fall *behind*. If the decoder can't keep up, jumping to the next keyframe is the only fix, and nobody presses Resync during a cartoon. |
| Decoder error → reset once → error card | reset once → **switch to the MPEG-1 track** mid-video → error card only if that fails too. Plus a **stall watchdog** (decoder with data but no pictures for 4 s of media time) | Unknown toy hardware decoders sometimes hang without an error. |
| Seek decodes from the segment's first keyframe | decodes from the **last keyframe before the target** (keyframe every 1 s) | At most 1 s of hidden pre-roll instead of up to 4 s. |
| `skip if output newer than source` | skip if **source size+mtime and encoding settings** are unchanged; atomic swap of finished items; each build in its **own `<stamp>/` folder**, previous build kept; lock against parallel runs; skips files still being copied | Changing `config.json` rebuilds affected items; a half-copied file is never published; a toy that is watching a video while it is re-encoded keeps reading its own build. |
| WebP thumbnails | **JPEG** | No dependency on FFmpeg having libwebp; works on every browser. |
| config.json served with the site | config stays in `/srv/canvas-player/`; only the `player` section is copied into `catalog.json` | The hotspot password isn't published on the web server. |
| `prep.sh` wrapper | `prep` command **plus an auto-convert timer** (every 15 min, low priority) | Drop files in `source/` and they appear; no shell needed. |
| — | Loudness normalization (`normalizeAudio`) | Kids' videos vary wildly in volume. |
| `tls internal` (12 h certificates) | one-year certificates signed directly by Caddy's local root | The Pi has no battery clock; after a night unplugged in hotspot mode its time lags and short certificates would look expired to the toy. |
| — | A/V **alignment fix** in prep: t=0 is put on the first video frame for both streams | FFmpeg otherwise shifts everything by the earliest stream's start (e.g. AAC priming at −21 ms), then the fps filter rounds video by up to a frame. Measured 19 ms error before, <1 ms after. |

## Playback engine (`site/player.js`)

- **Clock:** `audio.currentTime` minus `avOffsetMs`. Between changes of
  `currentTime` the clock is extrapolated with `performance.now()` (capped at
  250 ms, so a stalled audio track also stalls the picture), and kept
  monotonic. Extrapolation starts only once `currentTime` has moved after a
  play/seek: Chrome holds it still while the sound output starts, which would
  otherwise show the first frames ~45 ms early.
- **Render loop** (`requestAnimationFrame`): drop queued frames that a newer
  frame has replaced, draw the newest frame whose time ≤ clock + 8 ms, close
  everything. At most 6 decoded frames are held (WebCodecs) or 1 (MPEG-1,
  where jsmpeg owns the picture buffers).
- **Feeding:** chunks go to the decoder while `decodeQueueSize < 3`, fewer
  than 16 are in flight, and the frame queue has room. Segments are fetched
  3 ahead (~12 s) and evicted behind; failed fetches retry 3 times, then that
  segment is skipped (the picture freezes, the sound continues).
- **Seek:** pause audio → set `audio.currentTime` → reset decoder → decode from
  the keyframe before the target, hiding earlier frames → once the target
  frame is on screen and audio has seeked → resume. A newer seek supersedes
  an older one (token); a segment that will not load is skipped, as in
  normal playback.
- **Resync:** the same video-only seek to (clock + 150 ms) while the sound keeps
  playing. **Auto-resync** jumps to the next keyframe when video is
  `autoResyncMs` behind.
- **Backends** share one interface (`decode`, `canAccept`, `reset`, `flush`,
  `destroy`; frames delivered as `{ts, dur, draw(), close()}`).

## File formats

**Segment** (`seg_NNNNN.bin`, little-endian), served as `application/octet-stream`:

```
magic "CVS1" | version u8 = 1 | reserved u8 x3 | frameCount u32
index: frameCount x { pts_us u64, dur_us u32, flags u8 (bit0 = key), size u32 }
payload: frame bytes in index order (H.264: AVCC length-prefixed; MPEG-1: one picture,
         sequence header included on keyframes)
```

**manifest.json** (per video):

```json
{ "format": 1, "id": "6435819bbe", "title": "…", "category": "Animals", "duration": 89.99, "v": "e7440b18",
  "audio": [ { "format": "opus", "src": "e7440b18/audio.opus", "mime": "audio/ogg; codecs=opus" }, { "format": "mp3", … } ],
  "tracks": [
    { "kind": "h264", "backend": "webcodecs", "codec": "avc1.4D401F", "description": "<base64 avcC>",
      "width": 852, "height": 480, "fps": 29.97, "fpsFraction": "30000/1001", "frames": 2697, "duration": 89.99,
      "dir": "e7440b18/h264", "segmentDuration": 4,
      "segments": [ { "i": 0, "start": 0, "dur": 4.004, "file": "seg_00000.bin", "bytes": 402067, "frames": 120 } ] },
    { "kind": "mpeg1", "backend": "mpeg1", "codec": "mpeg1video", "description": null, … } ],
  "thumb": "e7440b18/thumb.jpg", "live": false, "source": { "path": "Animals/x.mp4", "mtime": 0, "size": 0 }, "prepKey": "…" }
```

`v` is the build stamp: every rebuild writes into a new `media/<id>/<v>/`
folder (the previous one is kept for players that still use it), so file
URLs never change content and the server marks them cacheable forever. **catalog.json** lists categories → items (`id`,
`title`, `duration`, `thumb`, `manifest`) plus the `player` settings.

**Live (Phase 6, not built):** `cvs.Segmenter` already accepts frames one at
a time and emits segments as they complete, so a `live.py` can append to a
manifest with `"live": true`. The player would poll the manifest; nothing in
the format blocks this.

## Adding videos from a phone (`add/addserver.py`)

A small Python service (standard library only) on `127.0.0.1:8098`, run as
the library owner by `tstream-add.service`. Caddy forwards `/add/*` to it from
the `http://` and `https://` sites only, after checking that the client is on
a private, hotspot, Tailscale or loopback address, and refuses anything
carrying Tailscale's `Tailscale-Funnel-Request` header. The `:8099` site that
Tailscale Funnel puts on the internet does not import that route, and
`e2e-add` checks that `/add/` and `/k/<key>/add/` are 404 there. The page's
files live in `$ROOT/add/`, not in `site/`, so the Funnel link can't serve
them either. The service checks the address again (a global IPv6 address
must be in the Pi's own /64), and the Host name: an IP address, the Pi's
name with a home-network suffix (`.local`, `.lan`, ...), or its ts.net name.
So a web page elsewhere can't aim its own domain at the Pi (DNS rebinding).

Over Tailscale the page also has an https address,
`https://<pi>.<tailnet>.ts.net:8444/add/`. It is made with `tailscale serve`,
visible to tailnet devices only, and points at Caddy's plain-http site; Android
needs https to offer the page in the share menu. It is deliberately not on
port 443. Newer `tailscaled` versions really listen on the Tailscale address
for every served port, and Caddy, which listens on 443 on every address, then
can't start (or restart, or come up after a reboot if tailscaled wins the
race). `remote-on --add-page` moves an old 443 setup to 8444. It warns about
anything else on 443, as do `tstream` and `install.sh`.

- **Access:** an 8-digit PIN (`state/add-pin.txt`). Wrong PINs are limited
  to 5 per address per 5 minutes and 100 in all for one PIN; after that only
  `tstream new-pin` helps. That caps a guesser's chance at 1 in a million.
  The count lives in `state/add-pin-fails.json`, and `tstream` shows it.
  - A correct PIN gives the phone a one-year HttpOnly cookie.
  - API calls must carry an `X-TStream` header, so other web sites can't use
    the cookie.
  - iPhone Shortcuts send a key made on the page as
    `Authorization: Bearer <key>`, a header Caddy leaves out of its log.
  - `tstream new-pin` empties `state/add-sessions.json`, which ends every
    cookie and key. It writes as the owner, like everything that touches
    `state/`, so root never follows a link planted there.
- **The service** is sandboxed by systemd: it may write only `source/`,
  `site/media/`, `state/`, `yt-dlp/` and `prep.log`. It handles at most 24
  requests at a time and 10 minutes per request.
- **Uploads** go in 8 MB pieces (`PUT .../upload/<id>?offset=N`) into
  `source/.incoming/<id>.part`. prep never looks in dot folders. Each piece is
  fsynced, and one that is cut off is truncated back, so the file is always
  whole up to its offset. A wrong offset gets 409 with the right one. The id
  comes from name + size + lastModified, so picking the same file
  after a reload resumes it.
- **Finished files** are hard-linked to `source/<Category>/<Title>.<ext>`.
  Linking never overwrites; ` (2)` is added when the name is taken. If the
  drive can't hard-link, the name is claimed with `O_EXCL` and the file
  renamed. The file time is set to 61 s ago, so prep doesn't wait for "still
  copying". Then the service starts prep if none is running.
- **YouTube** goes through yt-dlp in `$ROOT/yt-dlp`, a venv owned by the
  library owner, with Deno from the `[deno]` extra on 64-bit.
  - The page updates it to the nightly build once a day before downloading,
    and once more when a download fails in a way that usually means it is out
    of date.
  - Command line: `-f bv*+ba/b -S res:480,vcodec:h264,acodec:aac`, which is
    480 on the short side so Shorts aren't tiny, and H.264 when available
    because the Pi decodes it fastest. Plus `--no-playlist`, `--ignore-config`,
    `--match-filters !is_live`, and machine-readable `--print` and
    `--progress-template` lines.
  - Downloads run one at a time, with a short pause in between: YouTube
    allows a guest a few hundred videos an hour.
  - A ledger (`state/add-ledger.json`) of video ids answers "already on the
    toy". It also stops a watched playlist from bringing back a video that
    was removed on purpose.
- **Removing** a video deletes its source file and drops a `.removed` marker
  in its media folder. `build_catalog` skips marked items at once, under a
  lock shared with prep. prep deletes the files 10 minutes later, after any
  toy still playing it is done.
- **Conversion progress** comes from `state/prep-status.json`, which prep
  writes atomically at most every 2 s.

prep changes that came with it:
- It rescans `source/` after every video and converts the newest file first,
  so a video added while a long batch runs doesn't wait for the batch.
- It checks free space before starting ffmpeg (worst-case bytes per hour per
  track, plus 300 MB).
- It remembers failed files (by mtime, size and settings) and only retries
  them when they change or with `--force`. "Not enough space" is always
  retried.
- It deletes a rebuilt video's previous version 6 h after the rebuild.
- It discards a build whose source was removed meanwhile.

## YouTube on the toy (`add/ytplay.py`)

The toy's YouTube tab talks to the add service under `/yt/api/` (no PIN: the
toy can't log in). Caddy forwards `/yt/*` from the `http://`/`https://` sites
with the same address checks as `/add/`, and on the Funnel port only inside
the secret `/k/<key>/` path. `POST play` needs the `X-TStream` header.

- **Lists:** `feed/home` and `feed/subs` are yt-dlp `--flat-playlist -J` of
  `:ytrec` / `:ytsubs` with the parent's cookies; `search?q=` is `ytsearch48:`
  without them. Each yt-dlp run gets its own copy of the cookie file (yt-dlp
  writes the jar back on exit). Lists are cached 10 min (feeds) / 30 min
  (search); live entries are dropped. A failed feed run whose stderr talks
  about sign-in or rotated cookies is a 403 "sign in again". Thumbnails come
  from `i.ytimg.com` through the Pi (`thumb/<id>.jpg`, kept 7 days, served
  stale when offline), so the toy only ever talks to the Pi.
- **Cookies:** `POST /add/api/youtube-cookies` (PIN) takes a Netscape
  cookies.txt with YouTube sign-in cookies (`#HttpOnly_` lines count) and
  keeps it as `state/youtube-cookies.txt`, mode 0600.
- **Play now:** `POST play {id, kind, audio}`. `kind` is what the toy decodes
  (`CanvasPlayer.preferredKind()`: `h264` when WebCodecs takes avc1 at 854x480,
  else `mpeg1`); `audio` the sound formats it plays (`opus`, `mp4`, `mp3`).
  One build at a time; a new tap cancels the previous unfinished one.
  1. `yt-dlp -J -f "bv*+ba/b" -S res:480,vcodec:h264,acodec:<opus|aac>`
     reads the formats once (refuses live, over 4 h).
  2. Two `yt-dlp --load-info-json ... -f <id> --no-part` downloads start at
     once from that JSON (no second extraction): picture and sound.
  3. A feeder thread follows the growing picture file into
     `ffmpeg -i pipe:0` (same filter chain as prep: `prep.video_chain`, with
     `PTS` unshifted since YouTube's streams both start at 0) writing
     Matroska to a pipe, which `cvs.packetize(..., on_segment=)` cuts into
     CVS1 segments as they come.
  4. A sound thread waits for the sound download and copies it as is: Opus
     from WebM into Ogg (`-c:a copy -f ogg`, the library's own format), AAC
     `.m4a` moved; MP3 only when the toy takes neither. A single file with
     both (YouTube's fallback format) gets its sound once it is all there,
     by `_sound_file`: ffprobe, then Opus or AAC copied, else MP3, and
     silence (`anullsrc`) for a file without sound.
  5. Every segment rewrites `manifest.json` with `"growing": true`; the build
     reports `ready` once the sound and 2 segments (8 s) are there. The last
     write has `"growing": false` and the real duration.
- **Cache:** `site/media/yt/<kind>/<id>/<stamp>/` (prep ignores it: no
  `manifest.json` at `media/yt/`), indexed in `state/yt-cache.json`. Least
  recently watched go first above 3 GB (`TSTREAM_YT_CACHE_BYTES`) or when the
  card needs room; one watched in the last 10 minutes stays. An H.264 toy
  takes a cached MPEG-1 copy too. A build only ever deletes its own stamp
  folder and its own manifest, so taps A, B, A in quick succession can't
  remove the new A. A restart removes unfinished builds.
- **Player:** with `growing`, `player.js` re-reads the manifest every 1.5 s
  (cache-busted), waits at the end of the converted segments instead of
  ending, pauses the sound 0.4 s before the edge (state `buffering`,
  `edgeWait`) and resumes once 3 s more are converted (each further wait
  asks for twice as much, up to 30 s: a conversion slower than the video
  stops it a few times for longer rather than every few seconds), keeps
  seeks 1 s inside the converted part, and fails with a plain message if the
  manifest disappears (404) or belongs to another build.
- **yt-dlp lock:** an `RWLock`: list reads, downloads and builds share it; the
  hourly update takes it alone, so yt-dlp is never replaced mid-run.
- **Testing page:** the toy page with `?test` (see the README) is
  `TestBuild`, a `Build` that skips yt-dlp: `POST /yt/api/test {file, sound,
  kind, audio, speed, title, yt, thumb, restart, join}` (`X-TStream` header) takes a file
  from `ROOT/test/` (a bare name, nothing hidden; without one, the one the
  watcher below saw arrive last, else the newest file with a video
  extension that has a picture or can't be read yet; none is a 404 with
  `novideo`, and the page asks again every 2 s; a missing name is a 404
  whose `files` lists the videos there, newest first, for the page to offer
  as buttons). The same file (same inode), kind and settings
  (`same_test`) joins the running or finished build instead of starting
  over, unless `restart`, if the page can play its sound (`plays_on`: the
  format it has, or until that is decided every format it may choose).
  If the page can't, the build starts over in the formats both screens
  play (MP3 at least), which the watcher then also uses: two screens on
  the testing page (the toy and a phone) used to start it over for each
  other again and again, each one's start a new build for the other to
  follow and start over. A page that sees the build change to another one
  of the same file (another screen started it, not the watcher) asks with
  `join`: that only joins, and is a 409 when it can't play it (the page
  then says so, and still follows the next video that arrives). A file
  that is empty is waited for however long it is unchanged ("nothing
  written to it yet"): ffmpeg holds a recording's first seconds back (up
  to 10 s) while one of its streams has nothing yet, so a recording with
  an empty sound track was 10 s of nothing and then "ffprobe failed".
  Otherwise it runs the same
  `_convert` (ffmpeg, `cvs.packetize`, growing manifest, `ready` at 2
  segments) and `_sound_file` into `site/media/yt/_test/<stamp>/`. With
  `speed` a copier process writes the file at that many KB/s and the feeder
  follows it, as it follows a download; an MP4 with its index at the end is
  first rewritten as fragmented MP4 (`-c copy`), since nothing can read it
  while it grows. Without `speed` ffmpeg reads the file itself. It takes the
  one build slot (a test cancels a YouTube build and the other way round),
  writes no cache entry (not in Watched), and removes the last test's files
  when it starts and at service start. The title comes from `title`, else
  YouTube's oEmbed for `yt` (`TSTREAM_YT_OEMBED` overrides the URL in tests),
  else the file name. The picture comes from `thumb` (a picture in the folder,
  or a YouTube video), else `yt`'s, else `<name>.jpg` or `thumb.jpg` in the
  folder, else `prep.make_thumb`. `GET /yt/api/test` adds the timings and the
  source's streams for the page's debug box.
  A test file changed in the last 10 s (`WRITING_SECONDS`,
  `TSTREAM_TEST_SETTLE` in tests) is still being written. Once ffprobe can
  read it (an MP4 whose index comes last can't be read until it is
  complete), it is followed as it grows (a picture without a sound track
  is looked at once more, a second later, in case its sound track shows
  up): the copier follows it, at `speed` or as fast as it can, until it
  has not changed for that long, and the feeder hands it to ffmpeg. The
  manifest's duration is the length so far (or the `sound` file's length if
  that is longer), never less than what is converted, and the player takes
  it up at each poll. Its own sound can't be cut from an incomplete file,
  so `_live_sound` runs a second ffmpeg on the same growing copy (its own
  feeder) that decodes the sound as it comes (`aresample=async=1:first_pts=0`,
  16-bit stereo PCM, flushed every packet), and a third that encodes what
  `_pump_sound` hands it (Opus in Ogg at a constant bitrate, else MP3) into
  `<stamp>/audio.<ext>`. The sound is the toy's clock, so it has to keep up
  with the picture even where the recording has none: once the decoder has
  given nothing for 2 s (`QUIET_SECONDS`: a sound track with nothing in
  it, or sound that stops), or it has ended, or there is no sound track at
  all (no decoder then), the pump writes silence up to the end of the
  converted picture, and at the end up to the picture's full length.
  Sound decoded later for a time already filled is left out, so what
  comes after stays in step. (Without this the toy waited 20 s for sound
  that never came, then said it couldn't play it.) The constant bitrate
  matters for the silence: at Opus's usual variable bitrate, silence is a
  few hundred bytes a second, and a browser's `<audio>` waits for far more
  than that before it starts. `GET /yt/api/test` says `nosound` (no sound
  track: silence only), `filled` (seconds of silence put in) and `quiet`
  (none coming now: how far the recording has got isn't known then, so
  the debug box measures from the converted picture). The manifest's audio entry is then
  `{"live": true, "src": "../../../yt/api/test/live/<stamp>.<ext>"}`:
  `GET /yt/api/test/live/<stamp>.<ext>` sends that file from its start and
  then each new piece, with no length (HTTP/1.0: the end is the connection
  closing), until the encoder is done, like an internet radio station. Such
  a stream doesn't take one of the 24 request slots (at most 4 at once,
  closed after an hour without reading). Once the
  encoder is done, the manifest names the finished file instead; the
  player's next seek, or playing again after the end, reattaches the
  `<audio>` to it (`_leaveLive`) and seeks as usual. An MP4 whose index
  comes last is waited for (state `waiting`, `wait` says why), then
  converted like a finished file.
  **Any place in the live sound:** `LiveSound` indexes the growing file as it
  is written: every Ogg page that starts a packet (0.2 s, `-page_duration`)
  and every 8th MP3 frame is a place a stream can start. `?at=<t>` answers
  `{cut, from}`, the last place at or before video time t, and `?cut=<n>`
  streams from it. An Ogg stream from a place starts with the header pages
  (the OpusHead's pre-skip set to 0) and then the pages from there with
  granule positions and page numbers moved back so it starts at 0 (CRC
  redone; `from` = (granule before it − pre-skip) / 48000). An MP3 stream
  from a place is just the frames from there, without the ID3 tag and Info
  frame; it starts at (frame × 1152 − encoder delay − 529) / 44100 (the
  Info frame's delay is 0 until the file is finished: 576 then). Decoded,
  both are in step with the whole file to the sample (`test_yt.py` checks
  the beeps). The player plays such a stream with `audioBase` = `from`
  (video time = `audio.currentTime + audioBase`), so a live sound can seek
  (`_liveSeek`: a new stream from the place, then the picture goes to it).
  `load(url, Infinity)` (the page, for a file still being written) starts
  3 s (`LIVE_MARGIN`) before the end of what is converted, 0 if that is
  under 2 s. At the conversion edge a live player waits for 3 s, never
  more (each second waited would stay as delay behind the recording), and
  one that is more than 9 s behind the converted end while following it
  (not after a skip back) skips forward to 3 s behind it. A live sound that
  stops coming while the recording goes on (`_liveWatch`): its stream ends
  early (`ended` with more picture after it, or the manifest still
  growing), breaks off (`error`), or stands still for 3 s
  (`LIVE_STALL_MS`) while it plays with the picture there. The player then
  asks for a new stream from where the sound got to (`_liveSeek`; the
  finished file with `_leaveLive` once there is one), at most every
  2 s × the tries that got the sound no further (up to 10 s), never giving
  up while the recording goes on (a test started again ends it: the
  manifest's `v` changes, or `?at=` is a 404). On the toy, the sound played
  what was there when it asked (about 5 s) and then nothing more came;
  `TSTREAM_TEST_LIVE_FAULT` (a file with `end=<s>` or `stall=<s>` in it,
  read as each stream goes) makes the Pi end, or stop sending for 8 s,
  every live stream that many seconds after it starts, for the tests. The
  Pi counts the streams it sends (`TestBuild._counted`): status `streams`
  = {`open`: [{`from`, `seconds`, `kb`}], `started`, `last`: {..., `how`
  it ended: all of the sound sent, the player (or something on the way)
  closed it, another test replaced this one}}, and logs a line as each
  ends; the debug box shows them with the player's `liveRestarts` and why.
  A file still
  being written is cut into 2 s segments (`LIVE_SEGMENT_SECONDS`), playable
  after 4 s. `GET /yt/api/test` adds `recorded` (seconds of sound encoded:
  how far the recording has got) and `level` (`volumedetect` on the last
  3 s of the live sound every 4 s); the debug box shows how far behind the
  recording the toy plays, how fast it converts compared with the
  recording, how loud its sound is, and what the `<audio>` element is
  doing (paused, readyState, networkState, volume, muted, how far it has
  loaded, how often its clock moves).
  **The test folder's watcher** (`YouTube.watch_tests`, a thread of the add
  service) lists `ROOT/test/` every second and remembers when each video
  file arrived (same name and inode, not shorter: the same file). The one
  that arrived last and isn't a sound (ffprobe finds no picture once it is
  complete) is the newest. Once ffprobe finds its picture, every older video
  file there is deleted (sounds, which `audio=` may use, stay), and if it
  arrived while the service runs it starts converting at once with the
  formats the toy asked for last (`state/test-toy.json`), unless a page
  started it first. config.json `"testFolder": {"autoStart": false,
  "keepNewest": false}` turns these off (`prep_key` ignores it). A page with
  plain `?test` waits for a video, joins what runs, and follows the next
  test the watcher starts (a new stamp) instead of calling it another
  screen's.
  The page counts its own loads in `localStorage` (`testLoads`): at 4
  within 30 s (a browser that reloads it by itself) it shows the count and
  waits for a tap instead of starting yet another test.

## How prep runs FFmpeg

Bookworm's FFmpeg 5.1 runs one process's work mostly one step after another,
so a single `ffmpeg` that decodes, encodes two video tracks and normalises the
sound kept fewer than 2 of the Pi's 4 cores busy. Audio and video simply took
turns. prep now runs these side by side (`build_ffmpeg_jobs`, `run_encode`):

- **video:** decodes and scales the source once and encodes the H.264 track.
  It passes the picture to a second `ffmpeg` that encodes the MPEG-1 track,
  as raw video through a pipe.
- **audio:** runs `loudnorm` once (it used to run once per audio format) and
  encodes Opus and MP3.

The output is the same as before: video segments and MP3 are byte-identical,
and the Opus audio decodes to the same samples. Only the Ogg stream serial
number differs, and it is random anyway.

Speed, measured on a 4-core PC: about 2x faster, 53-57% less time, at the same
quality. Estimated for a Pi 4, not measured: a 10-minute 480p YouTube video
takes about 6-10 minutes instead of about 18. If any of the processes fails
or stalls, or prep is stopped, all of them are stopped, and the error from
the one that failed is reported.

Possible later steps:
- A faster x264 setting (`me=dia:subme=1`) saves about another 10% for 3-8%
  bigger files. It would change the settings hash, and that rebuilds the
  whole library.
- A static loudness gain instead of `loudnorm` is cheaper, but it changes the
  sound of every video.
- The Pi 4's hardware H.264 encoder is untested and absent on a Pi 5.

## Encoding on another computer

Encoding is faster on a desktop (needs Python 3, FFmpeg, `pip install av`):

```bash
python3 prep/prep.py --source ~/Videos/kids --media ./media-out --config config.json
```

Copy everything inside `media-out/` (the item folders and `catalog.json`) to
`/srv/canvas-player/site/media/` on the Pi. Items made this way have no source
on the Pi; the Pi's own `prep` leaves them alone. Don't use `--prune` there.

## Developer tests

Everything below runs headless on a Linux machine with FFmpeg, PyAV, Caddy and
Playwright.

```bash
tools/make_test_media.py /tmp/lib/source            # synthetic videos: frame counter drawn as bits, beep every second
python3 prep/prep.py --source /tmp/lib/source --media /tmp/lib/media --config tools/test-config.json
tools/check_prep.py /tmp/lib/media                  # decodes every segment, checks frame numbers + beep timing
ln -s /tmp/lib/media site/media                     # then serve site/ with server/Caddyfile.template
node tools/e2e.js http://127.0.0.1/ --only=auto,mpeg1,crash,stall,touch [--long=18]
node tools/e2e-robust.js http://127.0.0.1/     # size change, missing segment, decoder dying while loading,
                                               # lip-sync offset, Back while loading, racing seeks
node tools/e2e-diag.js http://127.0.0.1/
tools/make_diag_clips.py                            # regenerates site/diag/clips
tools/test_add.py       # add-videos service + real prep, fake yt-dlp: PIN, uploads (resume, cut-off
                        # pieces, chunked), links, errors, yt-dlp update+retry, playlists, removal, keys
tools/e2e-add.sh        # the page at phone size through Caddy (spare ports): paste, 3-piece upload,
                        # toy picks it up by itself, removal, share target, Funnel port can't reach /add/
tools/test_yt.py        # YouTube tab API with a fake YouTube (slow downloads, frame-counter video): lists,
                        # sign-in, play-now states, every frame + beep of the result, Opus/AAC/MP3,
                        # cache + eviction, cancel, quick taps A-B-A, offline, expired sign-in;
                        # testing page: MP4 with its index last fed slowly, AAC/Opus/MP3/silence,
                        # sound from another file, titles and pictures, bad names, files still being
                        # copied (MP4 index last: waited for, then live), written with another sound
                        # (followed), recordings (MKV/Opus, TS/MP3) followed with their sound streamed
                        # live: the stream grows, then is the finished file; every frame + beep;
                        # no sound track, an empty one, sound that stops at 8 s: silence where it
                        # has none, as long as the picture, the beeps before it in step, steady bitrate;
                        # the live sound from a later place in step with the whole file (Opus, MP3),
                        # 2 s segments, recorded/level; no name: the newest video; a missing one
                        # lists the videos; the same test again joins it, restart starts over;
                        # two screens with different sounds share it (MP3), join-only is a 409 when
                        # it can't play; an empty file is waited for, not an error; the live
                        # streams sent are counted (status "streams");
                        # the watcher: only the newest video stays, a recording arriving starts at
                        # once and the page joins it, a sound arriving changes nothing
tools/e2e-add.sh --yt   # the toy's YouTube tab through Caddy: plays while converting, waits at the edge,
                        # every frame and sync checked, cache replay, search, Watched, offline, Funnel;
                        # the testing page (?test) the same way, full screen on the first tap, an MP4
                        # still being copied, a picture still being written, a recording with an empty
                        # sound track (plays, silence put in), recordings with their
                        # own sound streamed live (MKV/Opus, TS/MP3): in sync, -10 s while it is
                        # recorded, a reload joins it near its end (MP3), then seeks with the
                        # finished sound; a missing file's list (one tap plays one), a page loaded
                        # again and again waits for a tap; the watched folder: plain ?test waits, a
                        # recording plays by itself a few seconds behind, the next replaces it; two
                        # screens (one without Opus) on ?test: one conversion, both play it; its
                        # live sound stream ending early, then stalling: a new one each time, every
                        # frame and sync checked to the end
tools/test_hotspot.sh   # hotspot scripts against a fake NetworkManager
```

`e2e.js` reads the frame number back off the canvas after every draw, and
compares it with the frame's timestamp (decode correctness) and with
`audio.currentTime` (sync). It covers playback, seek, ±10 s, pause, resync,
resume, injected decoder crash/hang (→ MPEG-1 fallback), and an optional long
run for memory. Older Playwright Chromium builds had no H.264, hence the VP9
track in `tools/test-config.json`; Chromium 157 has it (the YouTube test
decodes H.264 through WebCodecs).
