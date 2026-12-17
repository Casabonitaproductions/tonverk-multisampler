#!/usr/bin/env python3
"""« Tonverkisation » d'un instrument converti.

Un pack Kontakt, c'est souvent un échantillon par demi-ton et 4 à 12 couches
de vélocité. Le Tonverk, lui, ne sait pas faire de crossfade de vélocité et
son propre Auto Sampler produit une grille beaucoup plus pauvre :

    START / END        plage de notes
    SAMPLE EVERY       un échantillon tous les N demi-tons (STEP)
    VEL LAYERS         N couches, également réparties sur 0-127
    LENGTH + REL       durée fixe par note, pas de boucle

et il écrit **une seule chaîne WAV** avec, par zone, `sample` + `trim-start` /
`trim-end`. C'est ce que fait ce module : sélectionner dans le matériau
Kontakt ce que l'Auto Sampler aurait échantillonné, puis le mettre dans la
même forme (un WAV + un .elmulti à tranches).

Aucune dépendance hors stdlib.
"""
from __future__ import annotations

import tomllib
import wave
from pathlib import Path

# Valeurs de vélocité telles que l'Auto Sampler les écrit : l'échelle interne
# est un entier 0-255 (d'où le /127.5), pas un flottant MIDI /127.
VEL_TOP = 127 / 127.5          # 0.9960785 : la valeur d'une couche unique
VEL_UNIT = 127.5
VEL_LIBRARY = 0.49411765       # valeur d'une couche unique dans les instruments d'usine / exportés

NOTE_NAMES = ("c", "c#", "d", "d#", "e", "f", "f#", "g", "g#", "a", "a#", "b")


def note_name(pitch: int) -> str:
    """Nom de note à la convention Elektron : MIDI 60 = c3."""
    return f"{NOTE_NAMES[pitch % 12]}{pitch // 12 - 2}"


def velocities_for(n: int, chain: bool) -> list[float]:
    """Valeurs de vélocité d'une couche unique : 127 pour un autosample
    (0.9960785), 63 pour un instrument de bibliothèque/exporté (0.49411765)."""
    if n <= 1:
        return [VEL_TOP] if chain else [VEL_LIBRARY]
    return [round((i + 1) * 127 / n) / VEL_UNIT for i in range(n)]


def autosampler_velocities(n: int) -> list[float]:
    """Les N seuils d'une grille de vélocité « comme le Tonverk ».

    1 couche → 0.9960785, exactement ce qu'écrit l'Auto Sampler avec VEL
    LAYERS = 1 (et ce que porte chaque instrument d'usine à une seule couche).
    N couches → N bandes égales sur 0-127, exprimées en haut de bande :
    2 → 0.5019608 / 0.9960785, 4 → 0.2509804 / 0.5019608 / 0.7450980 /
    0.9960785. L'échelle interne est un entier 0-255, d'où le /127.5.
    """
    if n <= 1:
        return [VEL_TOP]
    return [round((i + 1) * 127 / n) / VEL_UNIT for i in range(n)]


def parse_elmulti(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    doc = tomllib.loads(text)
    zones = []
    for z in doc.get("key-zones", []):
        zones.append({
            "pitch": z.get("pitch"),
            "key_center": z.get("key-center", z.get("pitch")),
            "layers": [
                {"velocity": l.get("velocity"),
                 "slots": [{"sample": s.get("sample"),
                            "loop-mode": s.get("loop-mode"),
                            "loop-start": s.get("loop-start"),
                            "loop-end": s.get("loop-end"),
                            "loop-crossfade": s.get("loop-crossfade"),
                            "keep-looping-on-release": s.get("keep-looping-on-release")}
                           for s in (l.get("sample-slots") or [])]}
                for l in (z.get("velocity-layers") or [])
            ],
        })
    return {"name": doc.get("name") or path.stem, "zones": zones}


# ------------------------------------------------------------------ sélection

def _pick_indices(n_available: int, n_wanted: int) -> list[int]:
    """Indices répartis sur [0, n-1], extrémités comprises."""
    if n_wanted <= 0 or n_wanted >= n_available:
        return list(range(n_available))
    if n_wanted == 1:
        return [n_available - 1]           # la plus forte : ce que sample un autosampler 1 couche
    return sorted({round(i * (n_available - 1) / (n_wanted - 1)) for i in range(n_wanted)})


def choose(zones: list[dict], step: int, vel_layers: int) -> list[dict]:
    """Grille « Auto Sampler » : un échantillon tous les `step` demi-tons,
    `vel_layers` couches choisies dans les couches Kontakt disponibles.

    On garde toujours la note la plus basse et la plus haute, comme le fait
    l'Auto Sampler avec START et END.
    """
    usable = [z for z in zones
              if isinstance(z.get("pitch"), int) and any(l["slots"] for l in z["layers"])]
    if not usable:
        return []
    usable.sort(key=lambda z: z["pitch"])
    pitches = [z["pitch"] for z in usable]

    if step <= 1 or len(usable) <= 2:
        kept = usable
    else:
        lo, hi = pitches[0], pitches[-1]
        targets = list(range(lo, hi + 1, step))
        if targets[-1] != hi:
            targets.append(hi)
        kept = []
        for t in targets:
            best = min(usable, key=lambda z: (abs(z["pitch"] - t), z["pitch"]))
            if best not in kept:
                kept.append(best)

    out = []
    for z in kept:
        layers = [l for l in z["layers"] if l["slots"]]
        layers.sort(key=lambda l: l["velocity"] if isinstance(l["velocity"], (int, float)) else 0)
        idx = _pick_indices(len(layers), vel_layers)
        out.append({"pitch": z["pitch"], "key_center": z["key_center"],
                    "layers": [layers[i] for i in idx]})
    return out


# ---------------------------------------------------------------------- audio

def _fade_tail(data: bytes, sampwidth: int, channels: int, frames: int) -> bytes:
    """Fondu sortant linéaire sur `frames` images, en place (8/16/24/32 bits)."""
    if frames <= 0 or sampwidth not in (1, 2, 3, 4):
        return data
    step = sampwidth * channels
    total = len(data) // step
    frames = min(frames, total)
    start = total - frames
    out = bytearray(data)
    for i in range(frames):
        gain = 1.0 - (i / max(1, frames - 1))
        base = (start + i) * step
        for c in range(channels):
            off = base + c * sampwidth
            if sampwidth == 2:
                v = int.from_bytes(out[off:off + 2], "little", signed=True)
                out[off:off + 2] = int(v * gain).to_bytes(2, "little", signed=True)
            elif sampwidth == 3:
                v = int.from_bytes(out[off:off + 3], "little", signed=True)
                out[off:off + 3] = int(v * gain).to_bytes(3, "little", signed=True)
            elif sampwidth == 4:
                v = int.from_bytes(out[off:off + 4], "little", signed=True)
                out[off:off + 4] = int(v * gain).to_bytes(4, "little", signed=True)
    return bytes(out)


def _onset_frames(data: bytes, sampwidth: int, channels: int, rate: int,
                  preroll_ms: float = 2.0) -> int:
    """Images de silence à couper avant l'attaque.

    Un échantillon Kontakt commence souvent par quelques millisecondes de
    silence : le Tonverk les joue, et la note « arrive » en retard. On repère
    la première image qui dépasse 1 % du pic local (fenêtre de 250 ms), on
    garde 2 ms de pré-rouleau pour ne pas raboter le transitoire.
    """
    if sampwidth not in (1, 2, 3, 4):
        return 0
    step = sampwidth * channels
    total = len(data) // step
    window = min(total, int(0.25 * rate))
    peak = 0
    for i in range(window):
        base = i * step
        for c in range(channels):
            off = base + c * sampwidth
            v = int.from_bytes(data[off:off + sampwidth], "little", signed=True)
            if abs(v) > peak:
                peak = abs(v)
    if peak <= 0:
        return 0
    threshold = peak * 0.01
    onset = 0
    for i in range(window):
        base = i * step
        loud = False
        for c in range(channels):
            off = base + c * sampwidth
            if abs(int.from_bytes(data[off:off + sampwidth], "little", signed=True)) >= threshold:
                loud = True
                break
        if loud:
            onset = i
            break
    keep_from = max(0, onset - int(preroll_ms * rate / 1000))
    return keep_from


def _slice(path: Path, max_frames: int, fade_frames: int,
           trim_onset: bool = True) -> tuple[tuple[int, int, int], bytes, int, int]:
    with wave.open(str(path), "rb") as w:
        params = (w.getnchannels(), w.getsampwidth(), w.getframerate())
        n = w.getnframes()
        keep = n if max_frames <= 0 else min(n, max_frames)
        data = w.readframes(keep)
    cut = 0
    if trim_onset:
        cut = _onset_frames(data, params[1], params[0], params[2])
        if cut:
            step = params[1] * params[0]
            data = data[cut * step:]
            keep -= cut
    if keep < n and fade_frames > 0:
        data = _fade_tail(data, params[1], params[0], fade_frames)
    return params, data, keep, cut


def _fmt(value: float) -> str:
    return f"{value:.8f}".rstrip("0").rstrip(".")


def build_files(folder: Path, elmulti: Path, *, step: int, vel_layers: int,
                naming: str = "note", max_seconds: float = 0.0,
                trim_onset: bool = True) -> dict:
    """Forme « instrument exporté » : un WAV par note (et par couche), boucles
    conservées, nommage `Nom-VVV-NNN-note.wav` ou `Nom-NNN.wav`."""
    parsed = parse_elmulti(elmulti)
    chosen = choose(parsed["zones"], step, vel_layers)
    if not chosen:
        return {"ok": False, "reason": "aucune zone exploitable"}

    before_slots = sum(len(l["slots"]) for z in parsed["zones"] for l in z["layers"])
    before_bytes = sum(p.stat().st_size for p in folder.iterdir() if p.suffix.lower() == ".wav")
    max_frames = int(max_seconds * 48000) if max_seconds > 0 else 0
    fade_frames = min(int(0.04 * 48000), max_frames // 4) if max_frames else 0

    name = folder.name
    first_pitch = min(z["pitch"] for z in chosen)
    out_lines = ["# ELEKTRON MULTI-SAMPLE MAPPING FORMAT", "version = 0",
                 f"name = '{name}'", ""]
    kept: set[Path] = set()
    slots_after = 0
    loops_kept = 0
    total = 0

    for zone in chosen:
        pitch = zone["pitch"]
        center = zone.get("key_center")
        center = center if isinstance(center, (int, float)) else pitch
        vels = velocities_for(len(zone["layers"]), chain=False)
        out_lines += ["[[key-zones]]", f"pitch = {pitch}",
                      f"key-center = {float(center):.1f}", ""]
        for i, layer in enumerate(zone["layers"]):
            slot = layer["slots"][0]
            src = folder / slot["sample"]
            if not src.exists():
                continue
            params, data, frames, cut = _slice(src, max_frames, fade_frames, trim_onset)
            if naming == "index":
                target = folder / f"{name}-{pitch - first_pitch + 1:03d}.wav"
            else:
                target = folder / f"{name}-{i:03d}-{pitch:03d}-{note_name(pitch)}.wav"
            tmp = folder / (".tmp-" + target.name)
            with wave.open(str(tmp), "wb") as o:
                o.setnchannels(params[0])
                o.setsampwidth(params[1])
                o.setframerate(params[2])
                o.writeframes(data)
            tmp.replace(target)
            kept.add(target)
            total += target.stat().st_size
            slots_after += 1

            out_lines += ["[[key-zones.velocity-layers]]",
                          f"velocity = {_fmt(vels[min(i, len(vels) - 1)])}",
                          "strategy = 'Forward'", "",
                          "[[key-zones.velocity-layers.sample-slots]]",
                          f"sample = '{target.name}'"]

            loop_mode = slot.get("loop-mode")
            ls = slot.get("loop-start")
            le = slot.get("loop-end")
            if loop_mode and loop_mode != "Off" and isinstance(ls, int) and isinstance(le, int):
                ls, le = ls - cut, le - cut
                if ls >= 0 and le > ls and le <= frames:
                    out_lines += ["loop-mode = 'Forward'", f"loop-start = {ls}",
                                  f"loop-end = {le}"]
                    cf = slot.get("loop-crossfade")
                    if isinstance(cf, int) and cf > 0:
                        out_lines.append(f"loop-crossfade = {min(cf, (le - ls) // 2)}")
                    if slot.get("keep-looping-on-release"):
                        out_lines.append("keep-looping-on-release = true")
                    loops_kept += 1
                else:
                    out_lines.append("loop-mode = 'Off'")
            else:
                out_lines.append("loop-mode = 'Off'")
            out_lines.append("")

        # un fichier par note : les couches supplémentaires gardent leur suffixe

    elmulti.write_text("\n".join(out_lines).rstrip() + "\n", encoding="utf-8")
    for p in folder.iterdir():
        if p.is_file() and p.suffix.lower() in (".wav", ".aif", ".aiff") and p not in kept:
            p.unlink()

    return {"ok": True, "zones_before": len(parsed["zones"]), "slots_before": before_slots,
            "bytes_before": before_bytes, "zones_after": len(chosen),
            "slots_after": slots_after, "bytes_after": total,
            "chain": "", "loops_kept": loops_kept,
            "dropped_loops": False}


def reshape(folder: Path, elmulti: Path, *, step: int, vel_layers: int,
            naming: str = "note", max_seconds: float = 0.0,
            trim_onset: bool = True, trim_unit: str = "frames") -> dict:
    """Applique la forme demandée : `chain` (autosampler) ou fichiers par note."""
    if naming == "chain":
        return build_chain(folder, elmulti, step=step, vel_layers=vel_layers,
                           max_seconds=max_seconds, trim_unit=trim_unit,
                           trim_onset=trim_onset)
    return build_files(folder, elmulti, step=step, vel_layers=vel_layers,
                       naming=naming, max_seconds=max_seconds, trim_onset=trim_onset)


def build_chain(folder: Path, elmulti: Path, *, step: int, vel_layers: int,
                max_seconds: float = 0.0, keep_loops: bool = False,
                trim_unit: str = "frames", trim_onset: bool = True) -> dict:
    """Réécrit le dossier d'instrument en une seule chaîne WAV + un .elmulti."""
    parsed = parse_elmulti(elmulti)
    chosen = choose(parsed["zones"], step, vel_layers)
    if not chosen:
        return {"ok": False, "reason": "aucune zone exploitable"}

    before_slots = sum(len(l["slots"]) for z in parsed["zones"] for l in z["layers"])
    before_bytes = sum(p.stat().st_size for p in folder.iterdir() if p.suffix.lower() == ".wav")

    name = folder.name
    chain = folder / f"{name}.wav"
    tmp_chain = folder / f".{name}.chain.wav"
    max_frames = int(max_seconds * 48000) if max_seconds > 0 else 0
    fade_frames = min(int(0.04 * 48000), max_frames // 4) if max_frames else 0

    plan: list[tuple[int, float, tuple[int, int] | None]] = []
    params: tuple[int, int, int] | None = None
    offset = 0
    with wave.open(str(tmp_chain), "wb") as out:
        first = True
        for zone in chosen:
            zone_vels = autosampler_velocities(len(zone["layers"]))
            for i, layer in enumerate(zone["layers"]):
                slot = layer["slots"][0]
                src = folder / slot["sample"]
                if not src.exists():
                    plan.append((zone["pitch"], zone_vels[i], None))
                    continue
                p, data, frames, _cut = _slice(src, max_frames, fade_frames, trim_onset)
                if params is None:
                    params = p
                if p != params:
                    # mélange mono/stéréo ou de résolutions : on ne chaîne pas
                    tmp_chain.unlink(missing_ok=True)
                    return {"ok": False, "reason": f"formats audio hétérogènes ({src.name})"}
                if first:
                    out.setnchannels(p[0])
                    out.setsampwidth(p[1])
                    out.setframerate(p[2])
                    first = False
                out.writeframes(data)
                plan.append((zone["pitch"], zone_vels[i], (offset, offset + frames)))
                offset += frames

    if params is None or not plan:
        tmp_chain.unlink(missing_ok=True)
        return {"ok": False, "reason": "aucun échantillon lisible"}

    keep_loop_flags = keep_loops   # les boucles ne sont pas réécrites : voir le rapport
    lines = ["# ELEKTRON MULTI-SAMPLE MAPPING FORMAT", "version = 0", f"name = '{name}'", ""]
    by_pitch: dict[int, list] = {}
    for pitch, vel, span in plan:
        by_pitch.setdefault(pitch, []).append((vel, span))

    centers = {}
    for z in chosen:
        c = z.get("key_center")
        centers[z["pitch"]] = c if isinstance(c, (int, float)) else z["pitch"]
    last_span_end = None
    for pitch in sorted(by_pitch):
        center = centers.get(pitch, pitch)
        lines += ["[[key-zones]]", f"pitch = {pitch}",
                  f"key-center = {float(center):.1f}", ""]
        for vel, span in sorted(by_pitch[pitch], key=lambda x: x[0]):
            lines += ["[[key-zones.velocity-layers]]",
                      f"velocity = {_fmt(vel)}",
                      "strategy = 'Forward'", "",
                      "[[key-zones.velocity-layers.sample-slots]]",
                      f"sample = '{chain.name}'"]
            if span is None:
                continue
            start, end = span
            if trim_unit == "interleaved":
                ch = params[0] if params else 1
                start, end = start * ch, end * ch
            lines.append(f"trim-start = {start}")
            last_span_end = end
            lines.append(f"trim-end = {end}")
            if keep_loop_flags:
                pass
            lines.append("")
    # le dernier trim-end est facultatif : on le laisse, il vaut la fin du fichier

    # garder une boucle n'a de sens que sur un fichier isolé : on prévient.
    had_loops = before_slots and any(
        l["slots"] and l["slots"][0].get("loop-mode") not in (None, "Off")
        for z in parsed["zones"] for l in z["layers"])

    elmulti.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    tmp_chain.replace(chain)

    # le dossier ne garde que la chaîne et le .elmulti
    for p in folder.iterdir():
        if p.is_file() and p.suffix.lower() in (".wav", ".aif", ".aiff") and p != chain:
            p.unlink()

    kept_slots = sum(1 for _, _, span in plan if span is not None)
    return {
        "ok": True,
        "zones_before": len(parsed["zones"]), "slots_before": before_slots,
        "bytes_before": before_bytes,
        "zones_after": len(by_pitch), "slots_after": kept_slots,
        "bytes_after": chain.stat().st_size,
        "chain": chain.name,
        "dropped_loops": bool(had_loops and not keep_loops),
    }
