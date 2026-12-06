# T-Stream: canvas player for a toddler tablet

A small offline video library served from a Raspberry Pi to a children's
tablet whose browser blocks video. Video is decoded in JavaScript and drawn on
a `<canvas>`; sound plays from a normal `<audio>` element. The page never uses
`<video>`, Media Source Extensions, or any video file type. To the browser
it looks like a page that plays audio and draws pictures.

```
 source/<Category>/*.mp4 ──prep──▶ site/media/<id>/ manifest.json, thumb.jpg, audio.opus|mp3,
                                                   h264/seg_*.bin, mpeg1/seg_*.bin
 Pi: Caddy serves site/ on http://:80 and https://:443 ──Wi-Fi──▶ toy browser:
     <audio> = clock, decoder → <canvas> (WebCodecs, or MPEG-1 via WebAssembly)
```

## How you use it

### 1. Install on the Pi (one command)

```bash
git clone https://github.com/waymarklabs-official/T-Stream && bash T-Stream/install.sh
```

It installs everything, prints the addresses, and is safe to run again.
Later updates are one word: `tstream update`.

### 2. Phase 0: run the diagnostics on the toy (do this first)

1. With the Pi and toy on the same Wi-Fi, open `http://<pi-address>/diag.html`
   on the toy. The installer printed the address, or run `tstream`.
2. Wait for **"Basic report sent to the Pi"**, then tap **Run playback tests**
   and wait about a minute for **"Done. Report sent"**.
3. On the Pi, run `read-diag`. To send the report on, open
   `http://<pi-address>/diag/last-report.json` from a phone or laptop and copy it.
4. If the summary says *"HTTPS works on this device"*, tap **Open this page
   over https** and run the tests again.

The summary tells you if anything in `config.json` should change. Usually
nothing does, because the player picks the best working mode by itself.

### 3. Add videos

**From your phone: the add-videos page.** Open `http://<pi-address>/add/` on
your phone and type the PIN that `tstream` shows (once; the phone remembers
it). Pick the category the video should go in on the toy, then:

- **A YouTube video:** in the YouTube app tap **Share → Copy link**. On the
  page, press and hold in the box and tap **Paste**: it is sent right away. The
  Pi downloads it at 480p (H.264 when YouTube has it, which the Pi converts
  fastest), converts it, and it appears on the toy's home screen by itself.
  The **Activity** list shows each step with a progress bar.
- **A whole playlist:** paste a playlist link. With **Keep watching** ticked,
  videos added to that playlist later come by themselves (checked hourly).
  YouTube doesn't let you save made-for-kids videos to a playlist, so this
  suits playlists made by others or from other videos.
- **Videos on the phone, Google Drive or iCloud:** tap **Choose videos**.
  Uploads go in pieces: if the phone locks or the Wi-Fi drops, they continue
  from where they stopped when you come back to the page.
- **Share straight from the YouTube app**, without copy and paste:
  - **Android:** with Tailscale on the phone, open the Pi's
    `https://<pi>.<tailnet>.ts.net:8444/add/` address (shown under **Help and
    settings**, and by `tstream`) in Chrome and tap **⋮ → Install app**. From
    then on YouTube's **Share** menu lists **Add videos**.
  - **iPhone:** make a **Send to toy** Shortcut once (5 minutes); the steps,
    with the values to copy, are under **Help and settings** on the page.
- **On the toy** lists the library; **Remove** takes a video off the toy and
  deletes its file, freeing the space within about 15 minutes.

The page works on your home Wi-Fi, on the Pi's hotspot (`http://10.42.0.1/add/`),
and anywhere through Tailscale (`http://<tailscale-ip>/add/`, or the https
address above). It is never on the toy's internet link (`remote-on`), and
everything on it needs the PIN. `tstream new-pin` makes a new PIN and logs
every phone out. The page keeps an eye on space and refuses a video that
would not fit.

**From a computer:** put files in `/srv/canvas-player/source/<Category>/`.
Each folder becomes a category. They are converted within 15 minutes, or run
`prep`. Any common format works (mp4, mkv, avi, mov, mpg, ...). To encode on a
faster computer instead, see
[docs/DESIGN.md](docs/DESIGN.md#encoding-on-another-computer).

New videos are converted newest first. A file that fails to convert is not
tried again until it changes (`prep --force` retries it). Once a video is on
the toy you may delete its original from `source/` to save space; it keeps
playing, but it can't be re-encoded after a settings change, and
`prep --prune` would remove it.

### 4. Play

Open `http://<pi-address>/` on the toy, pick a category, tap a picture.
Add that address to the toy's allowed sites in its parental settings.

### YouTube on the toy

The toy's category menu also has **YouTube**: **Home** and **Subscriptions**
(your account's, once signed in), a **Search** box, and **Watched**. YouTube
itself is never opened on the toy: the Pi reads the lists with yt-dlp and
shows them in the T-Stream page, thumbnails included.

- **Tap a video** and it starts after a few seconds. The Pi downloads it at
  480p and converts it for this toy's decoder while it plays (4-second pieces,
  one after another); the seek bar shows the part that isn't ready yet. If
  playback ever catches up with the conversion, it waits a moment with a
  spinner and goes on. The sound is YouTube's own, not re-encoded.
- **Watched** keeps the last videos (3 GB, least recently watched go first) on
  the Pi. They play again at once, and without internet: on the hotspot in the
  car, the YouTube tab opens **Watched** by itself.
- **Sign in** on the add-videos page under **YouTube on the toy**: export
  `youtube.com` cookies once from a private browser window on a computer and
  send the file. The sign-in is used for the Home and Subscriptions lists
  only; search and downloads go without it. YouTube's rules don't allow
  downloaders, and it may sign out or flag an account it sees using one: a
  separate Google account for the toy is the safe choice. When the toy says to
  sign in again, export again.
- **Search is open YouTube search.** There is no filter beyond YouTube's own
  ranking; if that isn't right for your child, don't sign in and don't show
  the toy the tab (or ask for a "no search" switch).
- Live streams and premieres are left out; videos over 4 hours are refused.

### Testing page

For trying the convert-while-playing path with your own files: copy a video
to the Pi's test folder, then open the toy page with `?test` added.

```
scp clip.mp4 <user>@<pi-name>.local:/srv/canvas-player/test/video.mp4
```

The Pi watches that folder: a video that arrives there starts converting at
once, exactly as a tapped YouTube video, before any page asks for it (with the
formats the toy asked for last). Only the newest video stays: as soon as a new
one is there (and is surely a video), **older videos in the folder are
deleted**, so an older file is never converted again. Files with sound only
(for `audio=`) and pictures stay. To turn either off, add to
`/srv/canvas-player/config.json`:

```
"testFolder": { "autoStart": false, "keepNewest": false }
```

`http://<pi-address>/?test` (or the toy's secret link with `?test` after the last
`/`) plays the newest video in that folder (the one copied or recorded last; a
file with sound only doesn't count) once the first 8 seconds are ready. If the
Pi is already converting it, the page joins that (a reload too) instead of
starting over; add `restart=1` to start over. With no video there yet, the page
waits and starts by itself when one arrives, and when a newer one arrives while
it plays, it moves on to that one. Two screens can have the page open (the toy
and a phone): they share one conversion, in a sound both can play (MP3 if they
have no other in common). If one of them can't play the other's at all (a
different picture format), the one opened last plays it and the other says so. The first tap goes full screen (browsers only
allow that after a tap). If the page is loaded 4 times within 30
seconds (the browser reloading it by itself), it waits for a tap instead of
starting the test again each time, and says so. The debug box shows the file's streams,
how fast it converted, when it became playable, and the usual sync numbers.

Add these after `?test`, joined with `&`:

| | |
|---|---|
| `test=<file>` | that file in the test folder (`?test=long.mkv`). If it isn't there, the page lists the videos that are: tap one |
| `title=<text>` | the title shown |
| `yt=<video or link>` | a YouTube video's title and picture (`yt=https://youtu.be/...`) |
| `thumb=<file or link>` | the picture: `cover.jpg`/`.png`/`.webp` in the test folder, or a YouTube video. Without it: `<name>.jpg` or `thumb.jpg` there, else a frame of the video |
| `audio=<file>` | the sound from another file there (mix any picture with any sound) |
| `speed=<KB/s>` | feed the picture in at this speed, like a download (`speed=300`); slower than the video's bitrate makes playback catch up and wait |
| `restart=1` | convert it again from the start, even if the Pi already has it |
| `backend=mpeg1` | test the MPEG-1 decoder instead of H.264 |
| `debug=0` | hide the debug box |

Files with the sound inside them are fine as they are: the page takes the
sound out by itself.

**A file that is still being written** (a recording, a download, a copy: it
changed in the last 10 seconds) plays while it is written, sound and all: the
picture converts as the file grows (in 2-second pieces), and its sound is
encoded as it comes and streamed to the toy like a radio station. The toy plays
about 5 seconds behind the recording: a page opened (or reloaded) once the
recording has been going a while starts near where it has got to, not at its
start, and if the toy falls further behind (the Pi converting too slowly for a
while) it skips forward to catch up. If the sound stops coming to the toy
while the recording goes on (its stream cut off or held up on the way), the toy
asks for it again from where it got to, after 3 seconds at most. Skipping
(−10 s, the bar) works while it records. The file is done once it has not
changed for 10 seconds. The debug box says `audio ... (live stream)` while this
is going on, and shows:

- `live`: how much has been recorded, converted and played, and how far
  behind the recording the toy is; `converting at ...x`: below 1 the Pi
  can't keep up (it says TOO SLOW): record smaller or at a lower frame rate
- `level`: how loud the recording's sound is (SILENT: there is no sound in
  the recording itself, so none on the toy either; `no sound track` or
  `... s of silence put in`: the recording has none there, and the Pi plays
  silence instead)
- `sound`: what the toy's audio player is doing (playing or paused,
  volume, MUTED, an ERROR, how far it has loaded)
- `restart`: how often the toy asked for the sound again, and why (its
  stream ended early, broke off, or nothing came for 3 s)
- `streams`: the sound the Pi has sent (to every screen): how many streams,
  how much each one sending now has sent, and how the last one ended. A
  stream still sending while the toy's sound stands still (`loaded to` in
  `sound` doesn't grow) is held up somewhere between the Pi and the toy. The
  Pi's log (`journalctl -u tstream-add`) has a line for each stream as it ends

This needs a file that can be read before it is complete: MKV, WebM, TS
(`.ts`, `.m2ts`), fragmented MP4, or an MP4 with its index at the front
(`-movflags +faststart`; a copy of one, too). An ordinary MP4 straight from a
recorder or encoder writes its index last, so nothing can read it until it is
complete: the page then waits ("Waiting for video.mp4 to be complete ... it is
an MP4 with its index at the end") and plays it once it is (use `speed=` to
feed it like a download). To record for live testing, for example:

```
ffmpeg -re -i clip.mp4 -c:v copy -c:a pcm_s16le -f matroska /srv/canvas-player/test/live.mkv
```

then open `?test` (in OBS: record as MKV or "Hybrid MP4"). A recording without
sound (no sound track, an empty one, or sound that stops) plays too: the Pi
puts in silence where there is none, as the toy needs a sound to keep time by.
The debug box then says `no sound track` or `... s of silence put in`, and
measures how far behind it is from the converted picture instead.

Only one conversion runs at a time, so a test (also one the Pi starts because
a video arrived in the folder) stops a YouTube video that is
converting (and the other way round). The test folder is made by
`tstream update`; the last test's output is replaced by the next one.

### 5. Away from home (Tailscale)

Run `remote-on` on the Pi once (the Pi on a Wi-Fi with internet). It installs
Tailscale, shows a QR code to log the Pi into your free Tailscale account,
and prints a secret link for the toy:
`https://<pi>.<tailnet>.ts.net:8443/k/<key>/`. Bookmark it on the toy and add it
to its allowed sites; nothing is installed on the toy. Anyone with that link
can watch, so keep it private (`remote-on --new-link` replaces it,
`remote-off` stops it). It also sets up the https add-videos address for your
own Tailscale devices. The YouTube tab works through the link too.

### 6. Offline (no internet, no router)

Run `hotspot-on` on the Pi. The Pi becomes a Wi-Fi network, with the name and
password printed and stored in `/srv/canvas-player/config.json`. Join it on the
toy and open **`http://10.42.0.1/`**. The hotspot stays on across reboots
until `hotspot-off`.

**If the Pi has only Wi-Fi** (no ethernet cable), it is either on your home
Wi-Fi or running its hotspot, never both:

| Pi is... | Reach it by SSH | Internet on the Pi |
|---|---|---|
| on home Wi-Fi | `ssh <user>@<pi-name>.local` from your home network | yes |
| running the hotspot | join the hotspot Wi-Fi, then `ssh <user>@10.42.0.1` | no |

- Switching cuts your SSH session; both commands print what you need to
  reconnect *before* switching, finish on their own, and log to
  `/var/log/tstream-hotspot.log`.
- **You can't get locked out:** nothing working is switched off before its
  replacement is up. If the hotspot can't start, the Pi goes back to the
  network it was on. If `hotspot-off` can't join your home Wi-Fi, the hotspot
  comes back. A bad name or password is refused before anything changes. If the Pi joins no Wi-Fi within 3 minutes of booting (router off,
  or you're away from home), it starts the hotspot by itself until the next
  reboot, so the toy keeps working on trips too.
- Updates need internet: `hotspot-off`, reconnect over home Wi-Fi,
  `tstream update`, then `hotspot-on` again.

## Commands (on the Pi)

| Command | What it does |
|---|---|
| `tstream` | Status (web server, hotspot, addresses, library) and help |
| `prep` | Convert new or changed videos. `prep --force` rebuilds all (needed after changing encoding settings); `prep --prune` **deletes** every video whose original file is gone from `source/` |
| `hotspot-on` / `hotspot-off` | Pi Wi-Fi hotspot for the toy on / back to your home Wi-Fi (with automatic fallback either way). `hotspot-on "Name" "password"` sets new ones |
| `read-diag` | Show the latest report from `diag.html` (`read-diag 3` for three) |
| `remote-on` / `remote-off` | Secret link for the toy anywhere with internet (Tailscale Funnel) on / off; `remote-on --new-link` replaces the link |
| `tstream new-pin` | New PIN for the add-videos page; logs out every phone and Shortcut |
| `tstream update` | Download the newest version and reinstall; keeps videos and settings (needs internet: not in hotspot mode) |

## The player

- Tap a picture to start. The video goes full screen if the browser allows it,
  and resumes where it was left off (if more than 10 s in and more than 30 s
  from the end). When a video ends it returns to the grid.
- The controls hide after 3 s; tap anywhere to bring them back. They are
  Back, Play/Pause, −10 s, +10 s, the scrub bar, and **Resync**, which
  re-aligns the picture with the sound without stopping it.
- **Debug overlay:** tap the top-right corner 5 times quickly. It shows the
  backend, codec, fps, dropped frames, drift, buffer, and errors, plus
  **Video −20 ms / +20 ms** buttons to fine-tune lip sync. The offset is
  remembered on the toy.
- Add `?debug=1` to the address to open the overlay at start, or
  `?backend=mpeg1` / `?backend=webcodecs` to force a backend.

### Two ways to decode, chosen automatically

| | **WebCodecs** (fast path) | **MPEG-1** (fallback) |
|---|---|---|
| How | Browser's own decoder (often hardware), H.264 | jsmpeg's WebAssembly decoder + WebGL |
| Needs | Chromium 94+ **and https://** (a "secure context") | Almost any Chromium, works on plain http:// |
| Picture | Better per MB | Fine on local Wi-Fi (more MB, same look) |

`prep` makes both tracks for every video. The player uses WebCodecs when the
page is https and the codec works, and otherwise MPEG-1. If WebCodecs errors
or freezes mid-video, it switches to MPEG-1 on the spot and keeps the sound
playing.

**About https:** WebCodecs only exists on https pages. The Pi serves https with
its own certificate, which the toy will not trust unless you install
`http://<pi>/ca.crt` on it. On Android that's Settings → Security → Encryption
& credentials → Install a certificate → CA certificate. Many kid browsers are
app WebViews that ignore user certificates; then just use http:// and MPEG-1.
`diag.html` checks all of this for you.

## Settings (`/srv/canvas-player/config.json`)

| Key | Default | Meaning |
|---|---|---|
| `videoTracks` | `["h264","mpeg1"]` | Tracks to make, in order of preference. Also `vp9`, `vp8`. Drop one to save encoding time and space once diag shows what works |
| `height` | `480` | Picture size: the height of wide videos, the width of upright ones such as YouTube Shorts (never upscales). `360` for weak devices |
| `maxFps` | `30` | Frame-rate cap (`25` or `24` for weak devices) |
| `keyframeSeconds` / `segmentSeconds` | `1` / `4` | Seek granularity / file size per request |
| `h264` | main, veryfast, crf 23 | x264 settings. `"profile": "baseline"` is cheaper to decode in software |
| `mpeg1.quality` | `5` | 2 (best, bigger) … 10 (smaller) |
| `audioFormats` | `["opus","mp3"]` | The player uses the first format the toy can play |
| `normalizeAudio` | `true` | Even out loudness between videos (no sudden loud ones) |
| `player.autoResyncMs` | `500` | If the picture falls this far behind the sound, jump to the next keyframe. `0` = off |
| `player.avOffsetMs` | `0` | Positive = show the picture later (lip-sync fine-tuning for all devices) |
| `player.bufferSegments` | `3` | Segments fetched ahead (~12 s) |
| `hotspot` | name, random password, country | Used by `hotspot-on`. Name 1-32 bytes, password 8-63 plain characters. `country` is only used if the Pi has no Wi-Fi country set yet |

Run `prep --force` after changing anything above `player`. Player and hotspot
settings take effect on the next `prep` or `hotspot-on`.

## Troubleshooting

- **A YouTube video fails:** the Activity list says why in plain words
  (private, members only, age-restricted, not available, no internet). "Prove
  it is not a robot" means YouTube is limiting the Pi for a while; try later.
  The downloader updates itself daily and once more when a download breaks;
  `tstream update` also updates it.
- **Made-for-kids videos fail with "not available":** check that the Pi runs
  the 64-bit Raspberry Pi OS (`dpkg --print-architecture` says `arm64`). The
  YouTube downloader needs a helper (Deno) that only exists for 64-bit.
- **"Not enough space on the Pi":** remove videos under **On the toy** on the
  add-videos page.

- **The toy shows "Couldn't play this one":** open the debug overlay on a video
  that plays, or run `diag.html`, then run `read-diag` and look at the summary.
- **Picture lags the sound a bit:** tap Resync. If it keeps happening, the
  device is too slow for the current settings: set `"height": 360` or
  `"maxFps": 25`, then run `prep --force`.
- **Lip sync is consistently early or late:** use the ±20 ms buttons in the
  debug overlay.
- **The screen turns off during videos:** the wake lock only works on https.
  Set the toy's screen timeout to 30 minutes or more.
- **The toy leaves the hotspot ("no internet"):** on the toy, choose "stay
  connected" for that network, or forget your home Wi-Fi there.
- **Nothing on port 80:** run `tstream`. The installer warns if another program
  (for example a Kodi web interface set to port 80) is using it.
- Logs: `/srv/canvas-player/prep.log`, `/var/log/caddy/canvas-player.log`,
  `journalctl -u caddy -u canvas-prep -u tstream-add`.

## More

- [docs/CHECKLISTS.md](docs/CHECKLISTS.md): what to check on the toy, phase by phase
- [docs/DESIGN.md](docs/DESIGN.md): how it works, what changed from the original spec and why, file formats, developer tests
