# tonverk-multisampler

**Turn Kontakt, SFZ/EXS24, WAV, Serum and Falcon packs into Elektron Tonverk multi-sampled instruments — shaped the way the Tonverk actually reads them.**

Give it a pack, get back a folder for `USER/MULTI-SAMPLED INSTRUMENTS` on the Tonverk SD card: a `.elmulti` file and its samples (48 kHz / 24-bit), with the note/velocity grid, trimmed attacks and quality checks that make the difference between an instrument that loads and one the Tonverk silently rejects.

![Web interface](docs/screenshot.png)

## Why this exists

Kontakt keeps one sample per semitone and 4–12 velocity layers with crossfades. The Tonverk does not: no crossfades, no layered velocity stacks, no fine tuning — and its own Auto Sampler produces a deliberately sparse grid (`START / END / SAMPLE EVERY / VEL LAYERS / LENGTH`) and writes a single chained WAV with one trim pair per zone. This tool reproduces that form.

| Setting | Default | Effect |
|---|---|---|
| `--step` | 3 | one sample every N semitones (like `SAMPLE EVERY`) |
| `--vel` | 1 | number of velocity layers (`0.49411765` for a library-style single layer) |
| `--length` | 0 | max note duration in seconds, 40 ms fade-out (0 = original length) |
| `--mono` | off | halves the size |
| `--naming` | `note` | `note` = one WAV per note (`Name-000-060-c3.wav`), `chain` = one WAV + trims, `index` = `Name-001.wav` |

Measured on a small test instrument (25 notes × 3 layers, 1.5 s): **30.9 MB → 3.7 MB in 0.75 s per note (×8.3)**, one single WAV.

Velocity values follow the Tonverk's internal 0–255 scale (`value / 127.5`): a single layer is `0.9960785`, N layers split the range evenly (`0.5019608 / 0.9960785` for 2).

## Supported sources

| Type | What is read | Status |
|---|---|---|
| **Kontakt** | `.nki` / `.nkm`, Kontakt 1–8, WAV + NCW | complete |
| **SFZ / EXS24** | text mappings / Logic binaries | complete |
| **WAV** | a folder of samples; pitch from the file name (`Piano-C3.wav`) or the `smpl` chunk | complete |
| **Serum** | wavetables `.wav` (2048 points per frame) → single-cycle looping instrument | first frame only; an `.fxp` synth preset contains no audio |
| **Falcon** | UVI bank: WAVs are collected, the mapping is **inferred from names** | approximate, check by ear |

Type detection is automatic, and the picker lets you force a type when a pack is ambiguous (a WAV folder that also contains `.nki` files). Archives (`.zip`, `.rar`, `.7z`, `.tar.gz`) are accepted as-is: unpacked to a temporary folder, then removed.

**What works without the converter at all:** packs whose mapping is lost (encrypted `.nki`, one-shot banks, preset exports) can be rebuilt straight from the WAVs — `pitch` mode (YIN pitch detection, grouped per note) for tonal material, `kit` mode (one key per sample) for hits, risers and percussion. See `rebuild.py` / the UI button « from WAVs ».

## Install

Requirements: **Python 3.11+** (standard library only — no pip install), and the **ConvertWithMoss** engine (22, LGPLv3) which does the Kontakt/SFZ reading.

```bash
# 1. ConvertWithMoss: grab the .deb from its GitHub releases and unpack it
#    https://github.com/git-moss/ConvertWithMoss/releases
mkdir -p ~/tools/convertwithmoss
dpkg-deb -x ConvertWithMoss_*.deb ~/tools/convertwithmoss
# or set CWM_HOME to wherever you unpacked it

# 2. This tool
git clone https://github.com/Casabonitaproductions/tonverk-multisampler.git
cd tonverk-multisampler
python3 server.py --port 8097        # web interface
```

Open `http://localhost:8097`. Drop a pack in, convert, listen in the browser, download the zip. Everything is also usable from the command line:

```bash
python3 convert.py ~/Musique/IN/"My Pack" --step 3 --vel 1 --length 2.5
python3 convert.py ~/Musique/IN/"My Pack" --kind serum
python3 convert.py ~/Musique/IN/"My Pack" --mode fichiers   # one WAV per note
python3 convert.py ~/Musique/IN/"My Pack" --no-onset-trim    # keep leading silence
```

Default folders: `~/Musique/IN` (packs in), `~/Musique/OUT` (instruments out, plus a `.zip` each), `~/Musique/.corbeille` (reversible trash). A systemd user unit is provided in `tonverk.service` (edit the paths).

## Pitch accuracy and attack

- **`key-center` is preserved** from the pack: an instrument recorded an octave below its key stays in tune. Rewriting it to `pitch` would detune every zone.
- The grid never re-pitches: each sample stays at its recorded pitch and the Tonverk interpolates to the neighbouring notes.
- **Leading silence is trimmed**: Kontakt samples often start with 10–150 ms of silence, which the Tonverk would play — the note arrives late. The tool detects the first frame above 1 % of the local peak and keeps 2 ms of pre-roll. Untick « keep attack silence » to disable.

## Reduce before converting (the real lever)

A Kontakt library is huge because it stacks microphone positions, velocity layers and round-robins. The Tonverk wants one sample per note: **filter before converting, never after**.

Libraries encode everything in the path: `Samples/a/Strum_Slow/n18_G5/v6/sibh_…_n18_G5_v6_r01_a.wav` — mic (`a`/`b`), note, layer (`v6`), round-robin (`r01`). `convert.py::stage_subset()` pulls a single `.nki` + one mic + one velocity layer + one round-robin out of the archive, then runs ConvertWithMoss on that subset.

Measured on Hopkin Alt Alt (Soundiron, 12 GB, 4 380 samples): extraction 12 GB / 2m15 → 364 MB / 2s; samples 4 380 → 96; ConvertWithMoss > 10 min (OOM) → 15 s; output 113 MB, 21 notes.

ConvertWithMoss tolerates missing samples (it converts those it finds), and the tonverkizer brings the resulting 17 520 slots back to 21 slices.

## Estimate the weight before converting

Every pack has a link « estimate output weight »: the tool runs ConvertWithMoss analysis (`-a -ad`, writes nothing), reads root key, velocity range, channels and duration for every zone, then applies the same rules as the conversion (step, layers, max length, mono). The result shows on the card — `≈ 412 MB · 61 notes · 122 slices · 6:12` — and recomputes when a setting changes. Analysis is cached per pack (mtime). For an archive it is unpacked to a temp folder, analysed, then deleted.

## Listen in the browser

Section **Listen**: pick a converted instrument; the keyboard shows one octave (white/black keys, C…C) with note names. Playback is WebAudio: the `.elmulti` is parsed client-side, each zone plays at its pitch (`playbackRate = 2^((note − key-center)/12)`), `trim-start/end` become slices and loops are respected. Chord button (major/minor triads) and computer keyboard `A W S E D F T G Y H U J K`. Everything is served by `/api/file` from the output folder, nothing is copied.

## Upload from the browser

Drag an archive (`.zip/.rar/.7z/.tar.gz`) or a whole folder onto the drop zone. Upload is a raw stream (`POST /api/upload`, 1 MB reads, never held in memory); a folder is one POST per file (`?folder=&rel=`). `.DS_Store` and empty files are ignored. Progress is shown in percent and volume, and the server refuses if free disk space is not enough.

## What the checker verifies

| Check | Why |
|---|---|
| `velocity` > 0 on every layer | the Tonverk rejects the whole preset if one layer is 0.0 |
| no `trim-*` outside a chain | rejected on separate WAVs, valid on a single chained WAV |
| 48 kHz / 16–24 bit / mono or stereo | otherwise playback degrades; the pack is resampled |
| loop points within bounds | a bad loop fails with "failed to load sample" |
| referenced samples present | one missing file breaks the instrument |
| ≤ 1023 slots and ≤ 4 GB | Tonverk project limits (internal RAM) |

## Architecture

- **Engine**: [ConvertWithMoss](https://github.com/git-moss/ConvertWithMoss) 22 (LGPLv3) — Java binary, invoked as a subprocess; not bundled.
- **`tonverkize.py`**: picks from that material what the Auto Sampler would have sampled, then rebuilds a single chain + a sliced `.elmulti`.
- **`sources.py`**: pack type detection, native WAV path, Serum wavetables (looped cycle, without the engine).
- **`convert.py`**: orchestration, subset staging, checks, archive build.
- **`rebuild.py`**: rebuild a mapping from raw WAVs (kit / pitch modes, YIN).
- **`server.py`**: single-job web interface (port 8097).

## Known pitfalls

- **`trim-*` units**: written as frames per channel, which matches known examples and the 24000 multiples of drum-set models. If an instrument plays shifted on the hardware, retry with `--trim-unit interleaved` (× channel count) — not verifiable without a Tonverk at hand.
- **Original loops are lost**: a chained sample has none. A held pad stops at the end of its slice; `--length 0` keeps the original duration and limits the annoyance.
- **Encrypted Kontakt Player library**: the engine cannot read the samples (silent/authorisation message) — re-save from Kontakt Full, or rebuild from the WAVs.
- **A pack with many `.nki` files** (articulations) yields **one `.elmulti` per articulation**, not a single instrument.
- **Instrument names are truncated** on the Tonverk screen beyond ~24 characters.
- **Cap the JVM** when converting huge packs (`_JAVA_OPTIONS=-Xmx2g -Xms256m`) or the engine can eat all RAM.
- **Always pass a directory to ConvertWithMoss**, never a file (missing samples would make it scan the whole disk).

## License

MIT — do what you want, no warranty. ConvertWithMoss is a separate work under LGPLv3.
