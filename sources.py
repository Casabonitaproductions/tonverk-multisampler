#!/usr/bin/env python3
"""Détection du type de pack et chemins qui ne passent pas par Kontakt.

Couvre ce que ConvertWithMoss sait lire tel quel (Kontakt, SFZ/EXS24, dossier
de WAV) et le cas des wavetables Serum, qui ne sont pas des multi-samples :
un cycle périodique se joue en boucle sur une seule zone.

Falcon (UVI) n'a pas de parseur libre : on récupère les WAV du dossier et on
déduit la hauteur des noms de fichiers, avec un avertissement explicite.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import unicodedata
import wave
from pathlib import Path

import tonverkize

KINDS = {
    "auto": "Détection auto",
    "kontakt": "Kontakt (.nki)",
    "sfz": "SFZ / EXS24",
    "wav": "Pack de WAV",
    "serum": "Wavetables Serum",
    "falcon": "Falcon (WAV récupérés)",
}

AUDIO_EXT = (".wav", ".aif", ".aiff", ".flac")
ARCHIVE_EXT = (".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz")
WAVETABLE_MARKS = ("wavetable", "serum", "table")
MAX_SERUM_INSTRUMENTS = 64


def _slug(name: str) -> str:
    """Nom de dossier affichable sur le Tonverk (ASCII, court)."""
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = re.sub(r"[^A-Za-z0-9 ._()+-]+", " ", name).strip(" .'")
    return re.sub(r"\s{2,}", " ", name)[:64] or "Wavetable"


def _audio_files(path: Path) -> list[Path]:
    root = path if path.is_dir() else path.parent
    out = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in AUDIO_EXT:
            out.append(p)
    return out


def _frames(path: Path) -> int:
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes()
    except Exception:
        return 0


def detect(path: Path) -> dict:
    """Renvoie {kind, detail} — le type le plus probable du pack."""
    path = path.expanduser().resolve()
    if path.is_file():
        suffix = path.suffix.lower()
        if path.name.lower().endswith(ARCHIVE_EXT):
            return {"kind": "archive", "detail": "archive — décompressée à la conversion"}
        if suffix in (".nki", ".nkm"):
            return {"kind": "kontakt", "detail": "instrument Kontakt"}
        if suffix in (".sfz", ".exs"):
            return {"kind": "sfz", "detail": "mapping texte"}
        if suffix == ".fxp":
            return {"kind": "serum", "detail": "preset Serum (.fxp) — voir la limite"}
        if suffix in (".ufs", ".uvip"):
            return {"kind": "falcon", "detail": "programme UVI/Falcon — mapping non lisible"}
        return {"kind": "wav", "detail": "fichier audio seul"}

    files = list(path.rglob("*"))
    if any(f.suffix.lower() in (".nki", ".nkm") for f in files):
        return {"kind": "kontakt", "detail": "instrument Kontakt"}
    if any(f.suffix.lower() in (".sfz", ".exs") for f in files):
        return {"kind": "sfz", "detail": "mapping SFZ/EXS"}
    if any(f.suffix.lower() in (".uvip", ".ufs") for f in files):
        return {"kind": "falcon", "detail": "banque UVI — samples récupérables, mapping non"}
    if any(f.suffix.lower() == ".fxp" for f in files):
        return {"kind": "serum", "detail": "presets Serum (.fxp)"}

    audio = [f for f in files if f.suffix.lower() in AUDIO_EXT]
    if not audio:
        return {"kind": "wav", "detail": "aucun audio reconnu"}

    name_hint = any(mark in str(path).lower() for mark in WAVETABLE_MARKS)
    short_cycles = 0
    for f in audio[:40]:
        n = _frames(f)
        if 0 < n <= 262144 and n % 2048 == 0:
            short_cycles += 1
    if audio and (short_cycles >= max(1, int(len(audio[:40]) * 0.8)) and (name_hint or short_cycles >= 3)):
        return {"kind": "serum", "detail": f"{len(audio)} wavetable(s) de 2048 points"}
    return {"kind": "wav", "detail": f"{len(audio)} fichier(s) audio"}


def _write_serum_instrument(folder: Path, source: Path) -> dict | None:
    """Un cycle périodique → une zone en boucle, jouable chromatiquement."""
    frames = _frames(source)
    if frames <= 0:
        return None
    cycle = 2048 if frames % 2048 == 0 else min(frames, 8192)
    with wave.open(str(source), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        sampwidth = w.getsampwidth()
        data = w.readframes(cycle)

    folder.mkdir(parents=True, exist_ok=True)
    out_wav = folder / f"{folder.name}.wav"
    crossfade = ""

    if rate != 48000:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            tmp = folder / ".resample.wav"
            subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(source),
                            "-af", f"atrim=end_sample={cycle}", "-ar", "48000",
                            "-c:a", "pcm_s24le", str(tmp)], check=False)
            if tmp.exists() and tmp.stat().st_size > 44:
                tmp.replace(out_wav)
                # le cycle rééchantillonné n'a plus un nombre entier d'images :
                # un court fondant au point de bouclage évite le clic
                crossfade = "loop-crossfade = 16"
            else:
                tmp.unlink(missing_ok=True)
                out_wav.write_bytes(source.read_bytes())
        else:
            out_wav.write_bytes(source.read_bytes())
    else:
        with wave.open(str(out_wav), "wb") as o:
            o.setnchannels(channels)
            o.setsampwidth(sampwidth)
            o.setframerate(rate)
            o.writeframes(data)

    with wave.open(str(out_wav), "rb") as w:
        n = w.getnframes()

    elmulti = folder / f"{folder.name}.elmulti"
    elmulti.write_text(
        "\n".join([
            "# ELEKTRON MULTI-SAMPLE MAPPING FORMAT",
            "version = 0",
            f"name = '{folder.name}'",
            "",
            "[[key-zones]]",
            "pitch = 60",
            "key-center = 60.0",
            "",
            "[[key-zones.velocity-layers]]",
            f"velocity = {tonverkize._fmt(tonverkize.VEL_TOP)}",
            "strategy = 'Forward'",
            "",
            "[[key-zones.velocity-layers.sample-slots]]",
            f"sample = '{out_wav.name}'",
            "loop-mode = 'Forward'",
            "loop-start = 0",
            f"loop-end = {n}",
            *([crossfade] if crossfade else []),
            "keep-looping-on-release = true",
            "",
        ]), encoding="utf-8")
    return {"folder": folder, "elmulti": elmulti, "frames": n, "cycle": cycle,
            "source_frames": frames, "truncated": frames > cycle}


def build_serum(path: Path, out_root: Path, *, progress=None) -> list[dict]:
    """Une wavetable = un instrument à cycle unique (première trame)."""
    path = path.expanduser().resolve()
    sources = [path] if path.is_file() else _audio_files(path)
    sources = [p for p in sources if p.suffix.lower() in AUDIO_EXT][:MAX_SERUM_INSTRUMENTS]
    built = []
    for i, src in enumerate(sources):
        if progress:
            progress(100.0 * i / max(1, len(sources)), "serum", src.name)
        name = _slug(src.stem)
        folder = out_root / name
        if folder.exists():
            shutil.rmtree(folder)
        info = _write_serum_instrument(folder, src)
        if info:
            built.append(info)
    if progress:
        progress(100.0, "serum", "")
    return built
