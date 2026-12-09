# MusicCat

MusicCat (mcat) is a macOS command-line recorder for personal Apple Music
listening experiments and DSP dataset preparation. It watches the Music app,
captures eligible playback through a CoreAudio virtual device, validates the
recording, embeds metadata and artwork, and preserves MusicCat's album-oriented
library layout.

The 0.2 series was a ground-up rewrite. The logo and the original **Mcat Library**
format remain; the old multi-listener recording logic has been replaced by one
deterministic state machine.

## Recording a Music playlist in 0.5

To record a playlist as Transkun MIDI, leave the Mac Music app stopped or
paused and pass the exact name of the playlist in your library.

    mcat -p "Piano practice"

MusicCat downloads and starts playback itself. This shortcut uses AAC for new
downloads. For a full archive, add `-r`.

    mcat -r -p "Piano practice"

During a FaceTime call, managed playback can trigger Music’s SharePlay prompt.
For a new prompt it recognizes, MusicCat chooses **Start Only for Me**. It
confirms the recorder saw the requested track start before timing its duration.
On the test Mac, four recordings made during a call peaked 8 dB lower than
earlier captures of the same tracks at the same download quality. Record
outside a call when matching archive levels matters.

`--playlist` is the long spelling of `-p`. Explicit `-m` and `-r` also accept
the name as a positional argument, for example `mcat -m "Piano practice"`.
Both explicit modes use Music’s current download quality. All playlist modes
default to a ten-track buffer. Both buffer size and quality can be overridden.
With no playlist, `-m` and `-r` listen to playback as usual.

`--buffer-size N` caps the number of tracks held for the run, including the
current track, pending downloads and managed downloads awaiting verified output. The older spelling
`--batch-size` is accepted. The first track starts once its local asset is
complete. While it plays and transcribes, mcat asks Music to download later
tracks in order, one transfer at a time. A size of 1 disables lookahead.
A size of 2 allows the next track to download during the current recording.

MusicCat keeps the rolling buffer in its local journal and plays each track
from the existing Music playlist by its persistent ID. With a buffer of at least two tracks, `-p`, `-m -p` and `-r -p`
can record the next track while one offline worker finishes the previous take.
The recorder checks the audio and saves it with its metadata, artwork and
SHA-256 before handing it off. Each Music download stays on disk until the
required outputs verify. MusicCat removes verified downloads between tracks
and audits each buffer. At the download limit, MusicCat can still record the next
track if Music already has a complete, stable local copy. That copy stays in
your library. When resuming an older version's run, MusicCat removes
the temporary Music playlists recorded in that run's journal after finishing their work.

Checked audio is temporary and lives under
`<output>/.mcat-queues/<playlist ID>-<mode>.captures/`. Rerunning the same
command resumes these takes in queue order. If the saved buffer has room,
conversion can resume alongside the next recording. While
one long take is being transcribed, subsequent recordings can queue on disk
up to the configured buffer size, including the take being transcribed.
Recording waits when those slots fill or when the disk needs space for conversion. A one-track buffer
processes each take before starting the next recording. MIDI-only mode keeps
the MIDI, available cover and album metadata in the library.

Prefetch can span two consecutive buffers. MusicCat stops AutoPlay at track boundaries.
When Music exposes its AutoPlay switch, mcat turns it off for the run and
restores the previous setting on exit or recovery.
Use distinct names for playlists you want to select.

`--download-quality` accepts `system` (Music’s current setting), `aac` (High Quality,
AAC 256 kbps), `lossless` (ALAC up to 24-bit/48 kHz), or `hi-res` (ALAC up to
24-bit/192 kHz). The source determines the available resolution. An explicit
tier uses Music’s Playback settings for new downloads, then restores the
previous setting when the foreground playlist command finishes or is stopped. Automatic
controller retries share that override and the AutoPlay setting. A saved receipt is
reconciled after an unexpected exit. With `system`, a fresh run never opens
Music’s audio quality preferences. Previously
downloaded tracks play at their existing quality.

Each album has an `album.json` in both recording modes, including ordinary
listening sessions. It contains the available album and track tags, per-disc
and track numbers, classical work and movement information, the matching
tracks visible in the Music library and the files published for each take.
Releases with the same album title get separate folders and covers when Music
provides distinct catalog album IDs or album artists. The first release keeps
the plain album folder name. Later releases use the catalog album ID as a suffix
when available. Entries use the Music persistent ID. Each published file has a relative path,
size and SHA-256. A second copy under `<output>/.mcat-index/` allows a missing
or damaged album sidecar to be rebuilt. For an offline subscription with an
unreadable Music cover, mcat can recover the artwork from Apple's public catalog
by matching the package asset ID, album, title, track and disc numbers, and
duration. It tries the Mac region, US and Japan storefronts. Set
`MUSICCAT_STOREFRONT` to another two-letter country code when needed.

MIDI mode checks the MIDI and available cover. Archive mode
checks FLAC, M4A, available artwork and the transcription stages enabled on this
Mac. MusicCat verifies checksums and file formats. If SoX reports discarded input
samples, the playlist retries that recording before releasing its download. It can recover renamed or
misfiled outputs with matching bytes from elsewhere in Mcat Library. It keeps
conflicting files and publishes a recovered copy. An intact, indexed FLAC can
regenerate a missing MIDI or M4A locally. A valid MIDI can regenerate the score.
The repaired files are checked and their source hashes are saved. When a recording cannot be
recovered, its ID and failure reason are recorded and it goes to the retry
queue. Every run consults the configured Mcat Library, even when its queue
journal is missing. Repeated persistent IDs share a recording across playlists.
A validated archive MIDI also satisfies MIDI-only mode. Managed downloads
supply an exact catalog song ID when Music exposes one in its package or MP4
metadata, allowing a reimported ID to reuse the same validated take. Legacy
files without a verifiable identity and checksum are preserved.

Only downloads acquired for this run or a resumed run are eligible for removal.
MusicCat selects the exact track in its source playlist, uses Music's
**Remove Download** command, and checks both the cloud track state and the
original path. Pre-existing downloads and imported originals are preserved.
Music may ask whether to keep the original copy of a song. For a protected
subscription download acquired by this queue, mcat confirms the file removal
after rechecking the selected track, playlist and path. An unexpected dialog
leaves the download pending and its message is reported in the journal.
If the Mac is locked at cleanup time, mcat saves its place and waits before
fetching the next batch. Unlocking lets it recheck the recordings and the
download path, then continue automatically. Ctrl-C saves progress for a later
run. The launching application needs Automation access to Music and System
Events and Accessibility access. English, Chinese and Japanese Music menu
labels are recognized.

Playlist mode uses Python 3.9 or later on `PATH` and its standard library.
For an unattended run, leave the playlist command running in the logged-in
Music session. It holds a macOS idle-sleep assertion for its lifetime. A
foreground supervisor restarts the controller after a crash, a stalled
recording worker, ten minutes without controller activity, or an exhausted
retry pass. Long recordings report activity throughout playback and transcription.
Local file repairs use their conversion deadlines. The supervisor retires the previous audio
and converter processes before resuming from the verified library. After
failures with no further verified progress it backs off for 5, 20 and 60
seconds, then reports the remaining work. Ctrl-C stops the run.

Playback polling reuses a compiled AppleScript in one helper process. Each
observation has a three-second deadline. While a track plays, mcat checks its ID,
position, playback state and audibility, and reuses the stable track tags. It checks
more frequently around the beginning and end of managed takes. Repeated unavailable
queries back off up to four seconds. If the desktop session ends or Music
temporarily disconnects, the playlist supervisor waits for the session and
resumes from verified files after login.

If Music loses focus while mcat is closing the download preferences it
opened, mcat brings Music forward and rechecks the window before clicking.
When another Music settings window or dialog is already open, mcat waits
and checks again at intervals of up to one minute. Recording resumes from
the verified library when Music becomes available.

If a Music dialog interrupts download cleanup, mcat keeps the verified take and
waits in the same session. It rechecks the recording and the downloaded file
before retrying removal. It can acknowledge the Japanese multi-device playback
notice when the only button is OK. Dialogs that offer a playback or account
choice stay open for the user.

Before starting a managed take, mcat samples the configured capture input while
Music is idle. Sustained clipping in both halves of the sample keeps the track
pending. Download prefetch continues during the wait, and playback resumes when
the input clears. A brief peak or an ordinary reverberation tail passes this check.

Before accepting a take, mcat also checks the aligned audio for digital clipping
in each original channel. An explicit SoX clipped-sample warning or a confirmed
full-scale plateau rejects the take before
Transkun or archive publication. Managed playlists keep the source recording pending
for a fresh take. Older staged audio receives the same check when processing resumes.

When a managed playlist needs recording, mcat acknowledges Music's minimum-volume
startup notice before accessing playback settings. It checks Music's own volume
after arming the capture device. If Music is muted or its volume is zero, mcat restores the last audible
level seen by the controller. After clipping, the playlist journal also saves the
lower retry level for recovery from zero after a restart. A positive playback
level selected separately takes precedence during ordinary capture. A playlist
without a saved level uses 55/100 when it starts at zero to leave
headroom at the recording input. When the recorder reports digital clipping, it can
retry the track immediately at a lower Music volume. A second rejection defers
the track for a fresh take later. The run keeps that headroom for
subsequent tracks and still applies the full audio check to every recording. If Music
is silenced, paused, or stopped early during managed playback, mcat discards
that take and retries the same track from the beginning once before deferring
it to the playlist queue. After an early pause or stop, downloads continue through
a five-second wait before the retry so a burst of accessory pause commands can pass.
At exit it restores the setting it temporarily changed if
the active setting still matches its override. System output volume is independent.

A take below the silence threshold stays pending with its measured failure reason.
Fresh work takes priority over replaying that download after a restart. If Music
loses the selection or closes the Song menu before a download removal, mcat waits
and checks the exact track, local file and verified output again before retrying.
To keep Music off the speakers during Loopback capture, enable **Mute when
capturing** on the Music source. The audio quality check also rejects a continuous
near-silent interval below −85 dB that spans at least 60 seconds and 90% of a
recording.

Before starting each new recording, the controller checks free space on the
output volume against the duration of the track and the temporary files for
the selected mode. If space is low it records the reason, waits, and resumes
automatically when space returns. Plan room for the accumulated FLAC and
M4A files when using `-r`. After a logout, reboot or loss of the entire
foreground command, start the same command again.

The progress journal is under `<output>/.mcat-queues/`. During a run its
`pendingCount` includes the current buffer and its remaining queue at the
latest buffer checkpoint. The source order is stored once per run. Run the same command
to resume after interruption or a cleanup failure. If Music reports a download
error for an identifiable request and the track is still remote, its ID goes
to the end of the queue and frees its download slot. After an explicit network
connection failure, MusicCat can use one unclaimed slot in a later buffer to try
that track again after ten minutes. For an identified track with Music error 7518,
the ten-minute wait starts when another managed download reaches disk. MusicCat
tries each unresolved track early at most once, including across restarts.
A downloaded asset or
an unconfirmed transfer keeps its slot. An unnamed Music error 8363 can be
attributed when only one request could have caused it. On restart mcat checks
local assets and waits briefly for a previously submitted transfer before
requesting it again. A partial package or an incomplete protected MP4 stays
pending until its media is complete and its size has stabilized. Music manages
the network transfer. While a download stays pending, mcat gradually spaces its
checks up to 16 seconds apart. Once a complete asset appears, it checks again
one second later. At the next buffer, mcat checks whether a timed-out
transfer has finished and records it to free its slot. When all slots are occupied, held tracks
are retried before starting more downloads. After three unsuccessful attempts
in a run, remaining IDs stay in the journal and mcat exits with an error.

After two full five-minute waits for a managed track that stayed remote, mcat
can cancel its stalled transfer while Music is stopped. It matches the title,
album, artist and track ID, checks the Activity row for progress, and confirms
cancellation and remote status before freeing the slot. The track goes to the
end of the queue. An ambiguous result keeps the download reservation.

## Transkun input in 0.5.9

`mcat -p "Opus L0"`, `mcat -m` and the MIDI stage of `mcat -r` use
`--midi-input auto`. MusicCat measures the sum and difference of the two
channels over the trimmed recording. A wide recording with a stable center
feeds Transkun an equal mix of left and right. A center-dominant recording,
substantial phase cancellation, or an inconclusive measurement selects stereo.
Transkun runs once per take. The archive encoders read the original capture.

Use `--midi-input stereo` for the original stereo conversion, or
`--midi-input center` to select the equal mix explicitly. For an album with
a measured tonal correction, add `--midi-eq path/to/curve.json`.

    mcat -m -p "Piano recordings" --midi-input center --midi-eq piano.json

The JSON file contains paired `Hz` and `dB` arrays, such as
`{"Hz":[60,200,2000,8000],"dB":[0,2,-1,0]}`. Supply 2–128 increasing
frequencies between 0 and 22050 Hz and gains within ±4.5 dB. The filter
compensates its delay and preserves the input length. EQ is opt-in.
Each new MIDI entry in `album.json` stores the selected channels and any
EQ curve. Repair from an archived FLAC reuses these settings, including
after the curve file has moved. Older entries without settings use the
options on the current command. Already verified MIDIs retain their takes.

## MIDI-only recording in 0.4

Run `mcat -m` (or `mcat --midi-only`), then play tracks from the beginning.
Each complete recording passes the same alignment and audio checks as `-r`.
Transkun writes `Mcat Library/<Album>/midi/<Track>.mid`. Available artwork is
saved alongside it as `Cover.jpg`. Both the album folder shown in Mcat Library
and its `midi` subfolder use that image as their Finder icon. Repeated takes receive numbered filenames.

This mode skips MusicXML and removes its temporary audio after every attempt,
including interrupted recordings and failed transcriptions. A Transkun error
is logged and recording continues with the next track. Earlier recordings in
the library are preserved. Press Ctrl-C to finish queued transcriptions and exit.

## What 0.3 adds

- A fully optional two-stage notation pipeline:
  `captured audio -> Transkun -> MIDI -> midiscribe/MIDI2ScoreTransformer -> MusicXML`
- A published `<Album>/midi/<Track>.mid` contains at least one played note. If Transkun
  returns a valid MIDI with no played notes, a managed playlist defers that track for a new take.
- `<Album>/score/<Track>.musicxml` is created only when the `midiscribe` CLI and
  its model are installed and conversion succeeds. Missing tools or weights do
  not create empty folders and never prevent FLAC/M4A publication.
- MusicXML receives the Apple Music title and composer/artist metadata. MIDI
  and MusicXML have no portable album-art attachment field, so `Cover.jpg`
  remains the artwork source for the album, MIDI and score folder icons in Finder.
- `mcat --models` reports which optional stages are ready.
- A missing Loopback-provided capture device is detected before SoX starts and
  now explains that Loopback must be opened before `mcat --test` is retried.
- The companion [midiscribe](https://github.com/opus-arc/midiscribe) CLI wraps a
  separately installed MIDI2ScoreTransformer checkout and either its complete
  upstream checkpoint or a compatible inference-only checkpoint. MusicCat does
  not download or redistribute the unlicensed upstream source or weights.

## What 0.2 adds

- A bbpl-style CLI built around getopt_long, one command per invocation,
  centralized exception handling, RAII lifetime guards, stop tokens, jthreads,
  and sigwait
- A single owner for playback state, recording state, and track identity
- Atomic lightweight Apple Music snapshots with hard timeouts
- Separate one-shot rich-metadata and artwork reads so network metadata cannot
  block the real-time monitoring loop
- Explicit recording outcomes:
  - local downloads are recommended but not mandatory; when no local reference
    is available, MusicCat records without trying to repair network playback
  - brief Apple Music observation failures at startup are tolerated
  - a track is accepted only when the armed capture actually contains its beginning
  - confirmed pause, seek, prolonged stall, early track change, or app exit
    rejects only the affected recording and keeps the service usable
  - missing tools, an unusable device, an unwritable output, an unexpected SoX
    exit, or failed post-processing is a fatal error
- Source-aware pre-roll alignment: ordinary local audio files use envelope
  plus waveform correlation to locate the Apple Music output exactly; other
  playback uses repeated player-position observations with conservative
  head/tail padding and never predicts network latency
- Natural-end drain: capture remains open briefly after the player reports the
  end so CoreAudio can flush the final buffered samples before validation
- Gapless album transitions: a second CoreAudio capture is pre-armed while the
  current track is playing, so stopping and processing one track cannot miss
  the beginning of the next
- Continuous idle pre-roll: the armed recorder is never rotated through a gap
  while Music is paused or changing state
- An explicit pre-roll coverage check instead of a guessed query/network-delay
  threshold, plus a visible message when the recorder did not capture the beginning
- A bounded background post-processing queue with error propagation
- Non-destructive rejection: unsuitable captures are moved to
  **Mcat Library/.Rejected** and never mixed into the usable dataset
- Built-in audio QC for effective duration and non-silence before publication
- Atomic temporary outputs and matching collision-safe M4A/FLAC names
- **--record-once** for controlled tests and one-track experiments
- **--status**, **--list-devices**, and an end-to-end **--test** command
- Silent optional Transkun integration: when a `transkun` executable is on
  `PATH`, MusicCat creates `<Album>/midi/<Track>.mid`; otherwise it does nothing
- Compatibility aliases for **ready**, **log**, **zh**, and **ja**

## 0.2.4 reliability fixes

- Refuses to record while Apple Music AutoMix or Crossfade is enabled. Those
  modes overlap adjacent songs, so the captured output cannot be separated into
  complete, isolated tracks after the fact.
- Warns when Apple Music's playback queue jumps over track numbers within the
  same album instead of silently making the resulting album look complete.
- Adds `designed by Ziyang Tan` to the CLI identity block.
- Release executables are checked for an available Apple Developer signing
  identity, signed when possible, and verified before publication.

## 0.2.3 reliability fixes

- Replaced the fixed start-time window with a direct check that the live
  CoreAudio pre-roll covers the observed Apple Music position.
- Removed idle capture rotation, which could restart SoX in the same instant a
  user clicked Play and lose the opening seconds.
- Kept the reserve recorder armed through album transitions and ignored the
  transient `old track + position 0` snapshot Music can expose before updating
  the next track's metadata.
- Added a visible waiting message for a track whose beginning was not captured;
  restarting that track or allowing the next track to begin remains automatic.

## Requirements

- macOS with the Music app
- SoX with CoreAudio support
- FFmpeg and ffprobe
- A CoreAudio input device that receives Apple Music's output, such as the
  default **Apple Music Virtual Device**
- Automation permission for the terminal or host that launches mcat
- Apple Music song transitions disabled: AutoMix and Crossfade combine adjacent
  tracks and cannot produce isolated, complete per-track recordings
- MusicCat sets Finder folder covers through the native macOS icon API. The optional
  `fileicon` tool provides a fallback if the native write fails.
- Transkun CLI on `PATH` is required for `-m` and optional for `-r`.
  Unset `MUSICCAT_DISABLE_TRANSKUN` if it was set to `1` before using `-m`.
- Optional: `midiscribe`, a separately installed MIDI2ScoreTransformer checkout,
  and a separately downloaded model, discovered at runtime for MIDI-to-MusicXML
  conversion

MusicCat does not bypass Apple Music access controls or DRM. Use it only with
audio you are authorized to play and capture.

On first use, macOS asks whether the launching app (for example Terminal) may
control Music. Choose **Allow**, then verify the setup with **mcat --test**. If
the prompt was previously denied, enable Music under **System Settings → Privacy
& Security → Automation → Terminal** (or the actual host application).

## Build

    cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
    cmake --build build --parallel
    ctest --test-dir build --output-on-failure

The executable is **build/mcat**.

### Optional model tools

MusicCat does not install Python, model code, or weights automatically. A
Python 3.11 environment may opt into Transkun with its existing package:

    python3.11 -m pip install transkun

Install the small CLI wrapper, then separately clone MIDI2ScoreTransformer and
download `MIDI2ScoreTF.ckpt` from its upstream v0.0.1 release:

    python3.11 -m pip install git+https://github.com/opus-arc/midiscribe.git
    midiscribe --status
    mcat --models

Set `MIDISCRIBE_SOURCE` and `MIDISCRIBE_MODEL` when the checkout or checkpoint
is outside the default locations. These optional downloads are never performed
by MusicCat. Without them, MusicCat publishes audio and MIDI normally and does
not create `score/`.

## CLI

    mcat --record
    mcat -m
    mcat --record-once
    mcat --output "/path/to/output"
    mcat --device "Apple Music Virtual Device"
    mcat --status
    mcat --models
    mcat --list-devices
    mcat --test
    mcat --log
    mcat --help
    mcat --version

`--output`/`-o` and `--device`/`-d` are persistent settings, stored in
`~/Library/Application Support/MusicCat/config`; they are not one-run options.

For the most reliable capture, download the album in Apple Music first. Run
**mcat --record**, then play a track from its beginning. Downloads are not
mandatory: MusicCat also accepts streaming playback, but it does not conceal,
repair, or splice network interruptions. It stays idle when Music is stopped,
ignores tracks already in progress, and continues listening after a rejected
attempt. Press Ctrl-C to stop cleanly. For decodable local
files, the file is used only as a correlation reference; protected `.movpkg`
packages remain inside Music. In both cases the saved FLAC and M4A contain the
captured CoreAudio output.

**mcat --test** checks the required tools, output directory, Music automation
access, capture device, FLAC creation, and ffprobe readability without adding a
track to the library.

## Preserved library format

Archive mode (`-r` or `--record-once`) uses the original MusicCat organization:

    <output>/
      Mcat Library/
        <Album>/
          Cover.jpg
          <Track>.m4a
          flac/
            <Track>.flac
          midi/
            <Track>.mid
          score/
            <Track>.musicxml
        .Rejected/
          <Track>--<reason>.flac
      .mcat-work/

- M4A is the convenient 256 kbit/s AAC listening copy.
- FLAC is the 24-bit lossless capture used for analysis and DSP work.
- Both files receive the available Apple Music metadata and embedded artwork.
- The first cover saved for an album becomes **Cover.jpg** and is also applied to
  its Finder folder and any MIDI and score folders. Standard MIDI and MusicXML have no portable
  embedded-cover field, so the album `Cover.jpg` remains their artwork source.
- Name collisions use the same numbered suffix for the M4A and FLAC pair.
- **.mcat-work** contains only in-flight material. A clean shutdown drains
  queued post-processing before returning.

## Recording policy

MusicCat distinguishes recoverable playback conditions from fatal infrastructure
errors:

| Situation | Result |
| --- | --- |
| Apple Music not running or the beginning is absent from pre-roll | Explain that it is waiting for the next track or a restart |
| Track has no local source reference | Record it using player-position alignment and recommend downloading first |
| Track starts cleanly | Record pre-roll; correlate a normal file when available or use player-position alignment |
| A few timed-out Music queries | Continue the current attempt |
| Confirmed pause, seek, long stall, early switch, or app exit | Isolate that capture in archive mode or discard it in MIDI-only mode |
| Natural end followed by pause or the next track | Validate and publish |
| Transkun missing or disabled | Archive mode publishes audio. MIDI-only mode reports the missing prerequisite at startup |
| Transkun invocation fails | Log the error and continue. Archive mode keeps its published audio |
| midiscribe CLI or model missing | Keep audio/MIDI and do not create a score folder |
| midiscribe conversion fails | Keep audio/MIDI and log a non-fatal warning |
| Wrong/missing device, SoX exit, unwritable output, FFmpeg failure | Stop service with a non-zero exit |

For decodable files, the acceptance gate requires strong envelope and waveform
correlation with the downloaded reference. Every mode rejects an aligned
recording that is more than 1.25 seconds short, more than 5 seconds long after
alignment, or effectively silent before any file enters a normal album
directory.

## Mobile MIDI library

The optional library website reads a Mac's existing `Mcat Library`. It shows
album covers, searches tracks and performers, and refreshes while the page is
open. Each track can be downloaded as its original MIDI. For listening, the Mac
renders the selected MIDI through the installed bBpl piano and sends AAC audio
to the browser. Playback uses a separate process from the recorder.

Use a Python environment with `mido`, and put `bbpl`, `ffmpeg` and `ffprobe` on
its `PATH`. From the checkout, start the loopback server and forward it within
your tailnet with Tailscale Serve.

```sh
python3 web/library_server.py --library "/path/to/Mcat Library" --port 8787
# In another terminal
tailscale serve --bg --tcp=8788 tcp://127.0.0.1:8787
```

Connect the phone to Tailscale and open `http://<Mac Tailscale IP>:8788/` in
its browser. On Safari, the first listen starts from the opening as bBpl
renders the rest of the performance. During that first render, seeking reaches
the audio prepared so far. Browsers without native HLS support play the full
AAC file when it is ready.

The server processes one render at a time and reuses recent previews from
`~/Library/Caches/org.opusarc.mcat-library/`. It removes the temporary WAV after
each render. The default preview cache target is 192 MiB.

## License

Apache-2.0

## Acknowledgements

Thanks to Apple Music for the listening source, and to the open-source SoX and
FFmpeg projects for the audio tooling used by MusicCat.
