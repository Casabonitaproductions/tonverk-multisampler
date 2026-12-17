"""Reconstruire un instrument Tonverk depuis un dossier de WAV.

Deux formes, pour les packs dont le mapping est illisible (Kontakt chiffré,
export brut, banque de one-shots) :

- `kit`   : une zone par sample, une touche par sample, aucune transposition.
- `pitch` : hauteur mesurée par autocorrélation, samples regroupés par note,
            `key-center` flottant — l'équivalent d'un Auto Sampler fait à la
            main, sans passer par Kontakt.

Aucune dépendance Python : ffmpeg décode, l'autocorrélation est en Python pur
sur 4 kHz (largeur suffisante pour une fondamentale entre 50 et 1200 Hz).
"""

from __future__ import annotations

import math
import operator
import re
import shutil
import subprocess
from array import array
from pathlib import Path

import tonverkize

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
RATE = 48000
DPI = 4000                     # fréquence d'analyse
MAX_KEYS = 128
FMIN, FMAX = 50.0, 1200.0
VEL_UNIT = 127.5


# ------------------------------------------------------------------ audio

def _decode(path: Path, rate: int = DPI, mono: bool = True) -> array:
    cmd = [FFMPEG, "-v", "quiet", "-i", str(path), "-f", "s16le"]
    if mono:
        cmd += ["-ac", "1"]
    cmd += ["-ar", str(rate), "-"]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=180).stdout
    except subprocess.TimeoutExpired:
        return array("h")
    data = array("h")
    data.frombytes(raw[: len(raw) // 2 * 2])
    return data


def _yin(seg: list[float], rate: int) -> tuple[float, float]:
    """YIN (CMND) : robuste aux erreurs d'octave sur les sons riches."""
    n = len(seg)
    tau_min = max(2, int(rate / FMAX))
    tau_max = min(n // 2, int(rate / FMIN))
    if tau_max <= tau_min + 2:
        return 0.0, 0.0
    diff = [0.0] * (tau_max + 1)
    for tau in range(1, tau_max + 1):
        a, b = seg[: n - tau], seg[tau:]
        diff[tau] = sum((p - q) * (p - q) for p, q in zip(a, b))
    cmnd = [1.0] * (tau_max + 1)
    running = 0.0
    for tau in range(1, tau_max + 1):
        running += diff[tau]
        cmnd[tau] = diff[tau] * tau / running if running > 1e-12 else 1.0
    best = None
    for tau in range(tau_min, tau_max):
        if cmnd[tau] < 0.15:
            while tau + 1 < tau_max and cmnd[tau + 1] < cmnd[tau]:
                tau += 1
            best = tau
            break
    if best is None:
        best = min(range(tau_min, tau_max), key=lambda t: cmnd[t])
    a, b, c = cmnd[best - 1], cmnd[best], cmnd[best + 1]
    denom = a - 2 * b + c
    shift = 0.5 * (a - c) / denom if abs(denom) > 1e-12 else 0.0
    period = best + shift
    if period <= 0:
        return 0.0, 0.0
    return rate / period, max(0.0, min(1.0, 1.0 - b))


def analyse(path: Path, with_pitch: bool = True) -> dict:
    """Hauteur, niveau et durée d'un sample — un seul décodage."""
    pcm = _decode(path)
    seconds = len(pcm) / DPI if pcm else 0.0
    peak = max((abs(v) for v in pcm), default=0) / 32768 if pcm else 0.0
    entry = {"file": path.name, "path": str(path), "seconds": round(seconds, 3),
             "peak": peak, "midi": None, "conf": 0.0}
    if not with_pitch or len(pcm) < DPI * 0.08:
        return entry
    start = int(0.03 * DPI)
    seg = [v / 32768 for v in pcm[start:start + int(0.35 * DPI)]]
    if not seg:
        return entry
    mean = sum(seg) / len(seg)
    seg = [v - mean for v in seg]
    freq, conf = _yin(seg, DPI)
    if freq > 0:
        entry["midi"] = round(69 + 12 * math.log2(freq / 440.0), 3)
        entry["freq"] = round(freq, 2)
        entry["conf"] = round(conf, 3)
    return entry


def _natural(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def scan(folder: Path, limit: int = 0, with_pitch: bool = True) -> list[dict]:
    files = [p for p in sorted(folder.iterdir(), key=lambda p: _natural(p.name))
             if p.is_file() and p.suffix.lower() in (".wav", ".aif", ".aiff")]
    if limit:
        files = files[:limit]
    return [analyse(p, with_pitch) for p in files]


# ------------------------------------------------------------------ plans

def plan_kit(entries: list[dict], base: int = 36) -> list[dict]:
    zones = []
    for i, e in enumerate(entries):
        pitch = base + i
        if pitch > 127:
            break
        zones.append({"pitch": pitch, "center": float(pitch),
                      "layers": [{"velocity": 127 / VEL_UNIT, "sample": e["file"],
                                  "peak": e["peak"]}]})
    return zones


def plan_pitch(entries: list[dict], min_conf: float = 0.45) -> tuple[list[dict], dict]:
    ok = [e for e in entries if e["midi"] is not None and e["conf"] >= min_conf]
    dropped = [e for e in entries if e not in ok]
    ok.sort(key=lambda e: e["midi"])
    groups: list[list[dict]] = []
    for e in ok:
        if groups and e["midi"] - groups[-1][-1]["midi"] <= 0.6:
            groups[-1].append(e)
        else:
            groups.append([e])

    zones: list[dict] = []
    for group in groups:
        values = sorted(x["midi"] for x in group)
        center = values[len(values) // 2]
        keep = [x for x in group if abs(x["midi"] - center) <= 0.5] or group
        keep.sort(key=lambda x: x["peak"])
        layers = [{"velocity": (i + 1) * 127 / len(keep) / VEL_UNIT,
                   "sample": x["file"], "peak": x["peak"], "midi": x["midi"]}
                  for i, x in enumerate(keep)]
        pitch = int(round(center))
        if zones and zones[-1]["pitch"] == pitch:
            zones[-1]["layers"].extend(layers)
            continue
        zones.append({"pitch": pitch, "center": round(center, 2), "layers": layers})
    off = [abs(x["midi"] - round(x["midi"])) for x in ok]
    spread = []
    for z in zones:
        values = [abs(l["midi"] - z["center"]) for l in z["layers"]]
        spread.append(max(values) if values else 0.0)
    return zones, {"detected": len(ok), "dropped": len(dropped),
                   "range": [zones[0]["pitch"], zones[-1]["pitch"]] if zones else [0, 0],
                   "detune": round(sum(off) / len(off), 3) if off else 0.0,
                   "spread": round(max(spread), 2) if spread else 0.0,
                   "dropped_names": [e["file"] for e in dropped][:12]}


# ------------------------------------------------------------------ sortie

def _convert(src: Path, dst: Path, mono: bool) -> bool:
    cmd = [FFMPEG, "-y", "-v", "error", "-i", str(src), "-map_metadata", "-1",
           "-ar", str(RATE), "-c:a", "pcm_s24le"]
    if mono:
        cmd += ["-ac", "1"]
    cmd.append(str(dst))
    try:
        return subprocess.run(cmd, capture_output=True, timeout=180).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _write_elmulti(path: Path, name: str, zones: list[dict], prefix: str) -> dict[str, str]:
    """Écrit un mapping intermédiaire et renvoie {sample source -> nom converti}."""
    mapping: dict[str, str] = {}
    lines = ["# ELEKTRON MULTI-SAMPLE MAPPING FORMAT", "version = 0", f"name = '{name}'", ""]
    for zone in zones:
        lines += ["[[key-zones]]", f"pitch = {zone['pitch']}",
                  f"key-center = {zone['center']:.1f}", ""]
        for i, layer in enumerate(zone["layers"]):
            src = layer["sample"]
            if src not in mapping:
                mapping[src] = f"{prefix}-{len(mapping):04d}.wav"
            lines += ["[[key-zones.velocity-layers]]",
                      f"velocity = {tonverkize._fmt(layer['velocity'])}",
                      "strategy = 'Forward'", "",
                      "[[key-zones.velocity-layers.sample-slots]]",
                      f"sample = '{mapping[src]}'", "loop-mode = 'Off'", ""]
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return mapping


def rebuild_many(source: Path, rels: list[str], out_root: Path, *, progress=None,
                 **opts) -> dict:
    """Un instrument de sortie par dossier choisi (packs à plusieurs instruments)."""
    import tempfile

    results, errors = [], []
    for i, rel in enumerate(rels):
        tmp = Path(tempfile.mkdtemp(prefix="rebuild-in-"))
        try:
            folder, _temp = materialise(source, rel, tmp)
            if progress:
                progress(100 * i / max(1, len(rels)), "reconstruction", folder.name)
            res = rebuild(folder, out_root, progress=None, **opts)
            res["source_folder"] = rel
            if res.get("ok"):
                results.append(res)
            else:
                errors.append(f"{rel or source.name} : {res.get('error')}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{rel or source.name} : {exc}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if progress:
        progress(100, "terminé", "")
    return {"ok": bool(results), "instruments": results, "errors": errors,
            "bytes": sum(r.get("bytes", 0) for r in results)}


def rebuild(source: Path, out_root: Path, *, mode: str = "pitch", step: int = 3,
            vel_layers: int = 1, max_seconds: float = 0.0, mono: bool = False,
            naming: str = "note", base: int = 36, trim_onset: bool = True,
            limit: int = 0, progress=None) -> dict:
    def say(pct: float, detail: str) -> None:
        if progress:
            progress(pct, "reconstruction", detail)

    files = [p for p in sorted(source.iterdir(), key=lambda p: _natural(p.name))
             if p.is_file() and p.suffix.lower() in (".wav", ".aif", ".aiff")]
    if not files:
        return {"ok": False, "error": "aucun WAV dans ce dossier"}
    if limit:
        files = files[:limit]
    say(2, f"{len(files)} WAV")

    entries: list[dict] = []
    for i, path in enumerate(files):
        entries.append(analyse(path, with_pitch=(mode != "kit")))
        if i % 8 == 0:
            say(2 + 55 * i / max(1, len(files)), path.name)

    if mode == "kit":
        zones = plan_kit(entries, base=base)
        stats = {"detected": 0, "dropped": 0, "range": [zones[0]["pitch"], zones[-1]["pitch"]],
                 "dropped_names": [], "skipped": max(0, len(entries) - len(zones))}
    else:
        zones, stats = plan_pitch(entries)
    if not zones:
        return {"ok": False, "error": "aucune hauteur exploitable dans ce dossier"}

    name = re.sub(r"[^A-Za-z0-9]+", "-", source.name).strip("-") or "instrument"
    final = out_root / name
    n = 2
    while final.exists():
        final = out_root / f"{name}-{n}"
        n += 1
    final.mkdir(parents=True, exist_ok=True)

    say(60, "conversion 48 kHz / 24 bits")
    elmulti = final / f"{final.name}.elmulti"
    mapping = _write_elmulti(elmulti, final.name, zones, "s")
    for src_name, dst_name in mapping.items():
        if not _convert(source / src_name, final / dst_name, mono):
            return {"ok": False, "error": f"conversion impossible : {src_name}"}

    say(80, "forme Tonverk")
    shape = tonverkize.build_files(final, elmulti, step=step, vel_layers=vel_layers,
                                   naming=naming, max_seconds=max_seconds,
                                   trim_onset=trim_onset)
    if not shape.get("ok"):
        return {"ok": False, "error": shape.get("reason", "forme impossible")}

    import convert as _convert_mod
    archive = _convert_mod.zip_folder(final)
    total = sum(p.stat().st_size for p in final.iterdir() if p.is_file())
    say(100, "terminé")
    return {"ok": True, "folder": str(final), "elmulti": elmulti.name,
            "zip": str(archive), "zip_bytes": archive.stat().st_size if archive.exists() else 0,
            "bytes": total, "mode": mode, "source": str(source), "stats": stats,
            "shape": shape, "zones": shape["zones_after"], "slots": shape["slots_after"],
            "issues": [], "warnings": []}


def wav_folders(root: Path, limit: int = 60) -> list[dict]:
    """Sous-dossiers contenant des WAV, avec leur nombre de fichiers."""
    out = []
    for folder in sorted({p.parent for p in root.rglob("*") if p.suffix.lower() == ".wav"
                          and "__MACOSX" not in p.parts}):
        count = sum(1 for p in folder.iterdir() if p.suffix.lower() == ".wav")
        if count:
            out.append({"rel": str(folder.relative_to(root)), "name": folder.name,
                        "count": count, "depth": len(folder.relative_to(root).parts)})
    out.sort(key=lambda d: (-d["count"], d["rel"]))
    return out[:limit]


# ------------------------------------------------------- archives / dossiers

AUDIO_SUFFIXES = (".wav", ".aif", ".aiff")


def _archive_listing(source: Path) -> list[str] | None:
    """Chemins internes d'une archive, ou None si le format n'est pas lisible ici."""
    import zipfile
    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as zf:
            return [n for n in zf.namelist() if not n.startswith("__MACOSX/")]
    import tarfile
    if tarfile.is_tarfile(source):
        with tarfile.open(source) as tf:
            return [m.name for m in tf.getmembers() if m.isfile()]
    return None


def folders(source: Path, limit: int = 40) -> list[dict]:
    """Dossiers contenant des WAV, dans un dossier ou une archive."""
    if source.is_dir():
        return wav_folders(source, limit)
    names = _archive_listing(source)
    if names is None:
        return []
    counts: dict[str, int] = {}
    for name in names:
        if name.lower().endswith(AUDIO_SUFFIXES):
            parent = str(Path(name).parent)
            counts[parent] = counts.get(parent, 0) + 1
    out = [{"rel": rel, "name": Path(rel).name, "count": n,
            "depth": len(Path(rel).parts)} for rel, n in counts.items()]
    out.sort(key=lambda d: (-d["count"], d["rel"]))
    return out[:limit]


def materialise(source: Path, rel: str, dest: Path) -> tuple[Path, bool]:
    """Extrait un sous-dossier d'archive (ou renvoie le dossier). (chemin, temporaire)."""
    if source.is_dir():
        folder = (source / rel).resolve()
        if not folder.is_relative_to(source.resolve()):
            raise ValueError("dossier hors du pack")
        return folder, False
    import zipfile
    if zipfile.is_zipfile(source):
        prefix = (rel.rstrip("/") + "/") if rel else ""
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(source) as zf:
            members = [n for n in zf.namelist()
                       if n.startswith(prefix) and n.lower().endswith(AUDIO_SUFFIXES)]
            if not members:
                raise ValueError("aucun WAV dans ce dossier")
            for name in members:
                zf.extract(name, dest)
        return dest / prefix, True
    import tarfile
    dest.mkdir(parents=True, exist_ok=True)
    prefix = (rel.rstrip("/") + "/") if rel else ""
    with tarfile.open(source) as tf:
        members = [m for m in tf.getmembers() if m.name.startswith(prefix)
                   and m.name.lower().endswith(AUDIO_SUFFIXES)]
        if not members:
            raise ValueError("aucun WAV dans ce dossier")
        tf.extractall(dest, members=members)
    return dest / prefix, True


def kontakt_instruments(source: Path, limit: int = 60) -> list[dict]:
    """Instruments (.nki/.nkm) contenus dans un pack, sans le décompresser."""
    import zipfile
    if source.is_dir():
        names = [str(p.relative_to(source)) for p in source.rglob("*")
                 if p.suffix.lower() in (".nki", ".nkm")]
    else:
        if not zipfile.is_zipfile(source):
            return []
        with zipfile.ZipFile(source) as zf:
            names = [i.filename for i in zf.infolist()
                     if i.filename.lower().endswith((".nki", ".nkm"))
                     and not i.filename.startswith("__MACOSX/")]
    out = [{"name": Path(n).name, "rel": n} for n in names]
    out.sort(key=lambda d: (d["name"].lower().startswith("fx"), d["name"].lower()))
    return out[:limit]
