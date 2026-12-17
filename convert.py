#!/usr/bin/env python3
"""KONTAKT → TONVERK — conversion d'un instrument multi-échantillonné
vers le format natif Elektron `.elmulti` (+ WAV 48 kHz / 24 bits).

Moteur : ConvertWithMoss 21 (Jürgen Moßgraber, LGPLv3) — binaire Java
auto-porteur installé dans ~/tools/convertwithmoss. Il sait lire les .nki
Kontakt 1 à 8 (WAV et NCW) et écrire le format Tonverk.

    python3 convert.py /chemin/pack --out ~/Musique/OUT [--json]

La couche ajoutée ici n'est pas de la traduction de format (CWM le fait
mieux) mais le contrôle : nommage Elektron, 48 kHz / 24 bits, zéro champ
`trim-start` (rejeté par le Tonverk sur des WAV séparés), layers de
vélocité > 0, points de boucle dans les bornes, échantillons présents,
puis archive prête à copier dans USER/MULTI-SAMPLED INSTRUMENTS.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
import unicodedata
import wave
import zipfile
from pathlib import Path

import tonverkize
import sources

CWM_HOME = Path(os.environ.get("CWM_HOME", Path.home() / "tools/convertwithmoss"))
CWM_BIN = CWM_HOME / "root/opt/convertwithmoss/bin/ConvertWithMoss"
CONTAINERS = {".nki", ".nkm", ".sfz", ".exs", ".tvr"}
SOURCE_OF = {".nki": "nki", ".nkm": "nki", ".sfz": "sfz", ".exs": "exs24", ".tvr": "tonverk"}

# Limites Tonverk utiles à rappeler dans le rapport (pas des erreurs).
MAX_SLOTS_PER_PROJECT = 1023
MAX_RAM_PER_PROJECT_GB = 4.0


def log(msg: str) -> None:
    print(msg, flush=True)


def slug(name: str) -> str:
    """Nom de dossier sûr pour une carte exFAT, accents retirés."""
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = re.sub(r"[^A-Za-z0-9 ._()+-]+", " ", name).strip(" .")
    return re.sub(r"\s{2,}", " ", name)[:64] or "Instrument"


def find_containers(path: Path) -> list[Path]:
    if path.is_file():
        return [path] if path.suffix.lower() in CONTAINERS else []
    found = []
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if Path(f).suffix.lower() in CONTAINERS:
                found.append(Path(root) / f)
    return sorted(found)


def cwm_env() -> dict:
    """Environnement de la JVM : tas borné, GC simple.

    Sans plafond, la JVM prend un quart de la RAM (3,7 Go ici) et ConvertWithMoss
    peut déclencher l'OOM killer sur les gros packs — la machine part en swap et
    la conversion semble ne jamais finir.
    """
    env = os.environ.copy()
    env.setdefault("LC_ALL", "C.UTF-8")
    env["_JAVA_OPTIONS"] = "-Xmx2g -Xms256m -XX:+UseSerialGC"
    return env


def run_cwm(root: Path, source: str, out_dir: Path, *, max_samples: int = 0,
            mono: bool = False, progress=None, timeout: int = 7200) -> tuple[int, str]:
    """Lance ConvertWithMoss sur un dossier.

    On passe toujours un DOSSIER, jamais un fichier : avec un fichier en
    argument, CWM cherche les samples manquants dans tout le disque
    (« Looking for sample in '/' ») et n'en finit pas.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [str(CWM_BIN), f"-s={source}", "-d=emulti", "-Ze", "-Za",
           "-Zf=48000", "-Zb=24", "-P", str(root), str(out_dir)]
    if max_samples:
        cmd.insert(5, f"-Zx={max_samples}")
    if mono:
        cmd.insert(5, "-Zm")

    lines: list[str] = []
    stored = 0
    started = time.time()
    last_line = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, env=cwm_env())
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip()
        lines.append(line)
        last_line = time.time()
        if progress and line.startswith("CWM_PROGRESS"):
            fields = dict(re.findall(r"(\w+)=(\S+)", line))
            try:
                progress(float(fields.get("pct", 0)), fields.get("phase", ""),
                         fields.get("detail", ""))
            except ValueError:
                pass
        elif line.startswith("Storing:"):
            stored += 1
            if progress:
                progress(-1, "écriture", f"{stored} échantillons écrits")
        elif progress and ("Analyzing:" in line or "Detected " in line):
            progress(-1, "log", line[-140:])
        if time.time() - started > timeout:
            proc.kill()
            lines.append("délai dépassé")
            break
        if time.time() - last_line > 90 and proc.poll() is None:
            proc.kill()
            lines.append("arrêté : plus aucune sortie pendant 90 s "
                         "(échantillons introuvables, CWM scanne le disque)")
            break
    rc = proc.wait()
    return rc, "\n".join(lines)


# ------------------------------------------------------------------ contrôle

def wav_info(path: Path) -> dict:
    try:
        with wave.open(str(path), "rb") as w:
            return {"channels": w.getnchannels(), "bits": w.getsampwidth() * 8,
                    "rate": w.getframerate(), "frames": w.getnframes()}
    except Exception as exc:  # 24 bits float, etc.
        return {"error": str(exc)}


def lint_elmulti(elmulti: Path) -> dict:
    """Relit le fichier produit et vérifie ce que le Tonverk attend."""
    text = elmulti.read_text(encoding="utf-8", errors="replace")
    report = {"file": elmulti.name, "zones": 0, "layers": 0, "slots": 0,
              "samples": [], "missing": [], "issues": [], "warnings": [],
              "velocity_min": None, "velocity_max": None, "loops": 0,
              "trim_fields": 0, "rates": {}, "bits": {}, "channels": {}}
    try:
        doc = tomllib.loads(text)
    except Exception as exc:
        report["issues"].append(f"fichier illisible ({exc})")
        return report

    zones = doc.get("key-zones", [])
    report["zones"] = len(zones)
    vels: list[float] = []
    for zone in zones:
        if not isinstance(zone.get("pitch"), int) or not 0 <= zone["pitch"] <= 127:
            report["issues"].append(f"pitch hors 0-127 : {zone.get('pitch')!r}")
        for layer in zone.get("velocity-layers", []) or []:
            report["layers"] += 1
            v = layer.get("velocity")
            if isinstance(v, (int, float)):
                vels.append(float(v))
                if float(v) <= 0:
                    report["issues"].append("layer de vélocité à 0.0 (rejeté par le Tonverk)")
            slots = layer.get("sample-slots", []) or []
            if len(slots) > 1:
                pass  # round-robin : normal
            for slot in slots:
                report["slots"] += 1
                name = slot.get("sample")
                if not name:
                    report["issues"].append("slot sans nom d'échantillon")
                    continue
                if name not in report["samples"]:
                    report["samples"].append(name)
                if slot.get("trim-start") or slot.get("trim-end"):
                    report["trim_fields"] += 1
                if slot.get("loop-mode") and slot["loop-mode"] != "Off":
                    report["loops"] += 1
                    ls, le = slot.get("loop-start"), slot.get("loop-end")
                    if not isinstance(ls, int) or not isinstance(le, int) or le <= ls:
                        report["issues"].append(f"boucle invalide sur {name}")
    if vels:
        report["velocity_min"], report["velocity_max"] = round(min(vels), 6), round(max(vels), 6)

    base = elmulti.parent
    total_bytes = 0
    for name in report["samples"]:
        p = base / name
        if not p.exists():
            report["missing"].append(name)
            continue
        total_bytes += p.stat().st_size
        info = wav_info(p)
        if "error" in info:
            report["issues"].append(f"{name} : {info['error']}")
            continue
        report["rates"][info["rate"]] = report["rates"].get(info["rate"], 0) + 1
        report["bits"][info["bits"]] = report["bits"].get(info["bits"], 0) + 1
        report["channels"][info["channels"]] = report["channels"].get(info["channels"], 0) + 1
        if info["rate"] != 48000:
            report["warnings"].append(f"{name} à {info['rate']} Hz")
        if info["bits"] not in (16, 24, 32):
            report["warnings"].append(f"{name} en {info['bits']} bits")
        if info["channels"] not in (1, 2):
            report["issues"].append(f"{name} : {info['channels']} canaux")
    report["bytes"] = total_bytes
    if report["missing"]:
        report["issues"].append(f"{len(report['missing'])} échantillon(s) référencé(s) mais absent(s)")
    if report["trim_fields"]:
        report["warnings"].append("trim-start/trim-end présents : le Tonverk peut refuser le preset")
    if report["slots"] > MAX_SLOTS_PER_PROJECT:
        report["warnings"].append(f"{report['slots']} slots > {MAX_SLOTS_PER_PROJECT} (limite projet)")
    if total_bytes > MAX_RAM_PER_PROJECT_GB * 1024 ** 3:
        report["warnings"].append(f"{total_bytes/1024**3:.1f} Go > {MAX_RAM_PER_PROJECT_GB:g} Go de RAM")
    return report


def collect_results(out_dir: Path) -> list[Path]:
    """Dossiers d'instruments produits (un par .elmulti)."""
    folders = {p.parent for p in out_dir.rglob("*.elmulti")}
    return sorted(folders)


def zip_folder(folder: Path) -> Path:
    """Archive dont la racine est le dossier de l'instrument (prêt à déposer
    dans USER/MULTI-SAMPLED INSTRUMENTS)."""
    target = folder.parent / f"{folder.name}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                z.write(p, Path(folder.name) / p.relative_to(folder))
    return target


def _convert_serum(path: Path, out_root: Path, result: dict, progress=None) -> dict:
    """Wavetables : un instrument à cycle unique par fichier (pas de chaîne)."""
    out_root.mkdir(parents=True, exist_ok=True)
    built = sources.build_serum(path, out_root, progress=progress)
    for info in built:
        report = lint_elmulti(info["elmulti"])
        if info.get("truncated"):
            report["warnings"].append(
                f"wavetable de {info['source_frames']} images : seule la première "
                f"trame ({info['cycle']} points) est jouée, en boucle")
        archive = zip_folder(info["folder"])
        report.update({"folder": str(info["folder"]), "zip": str(archive),
                       "zip_bytes": archive.stat().st_size, "shape": None})
        report["ok"] = not report["issues"]
        result["instruments"].append(report)
    result["ok"] = bool(result["instruments"]) and all(i["ok"] for i in result["instruments"])
    if not built:
        result["log"] = "aucun fichier wavetable exploitable dans ce dossier"
    return result


ARCHIVE_EXT = (".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz")


def is_archive(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(ARCHIVE_EXT)



def stage_subset(archive: Path, nki_name: str, dest: Path, *, mic: str = "auto",
                 vel: str = "max", rr: str = "first", progress=None) -> Path:
    """Extrait d'une archive UNIQUEMENT ce qu'un instrument peut utiliser.

    Les librairies Kontakt rangent leurs samples par note, couche de vélocité et
    round-robin (`Samples/a/Strum_Slow/n18_G5/v6/...`). Pour un Tonverk on ne
    garde qu'une position de micro, une couche et un round-robin : 96 fichiers
    au lieu de 4 380, 364 Mo au lieu de 12 Go, et la conversion passe de vingt
    minutes à quinze secondes.
    """
    import zipfile

    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        infos = [i for i in zf.infolist() if not i.filename.startswith("__MACOSX/")]
        nki = next((i for i in infos
                    if i.filename == nki_name or i.filename.endswith("/" + nki_name)), None)
        if nki is None:
            raise RuntimeError(f".nki introuvable dans l'archive : {nki_name}")

        samples = [i for i in infos if i.filename.lower().endswith((".wav", ".ncw"))]
        mics = sorted({m.group(1) for i in samples
                       if (m := re.search(r"/Samples/([^/]+)/", i.filename))
                       and len(m.group(1)) <= 2})
        chosen_mic = mic if mic in mics else (mics[0] if mics else "")

        def layer_of(name: str) -> int | None:
            m = re.search(r"/v(\d+)/", name) or re.search(r"_v(\d+)_", name)
            return int(m.group(1)) if m else None

        layers = sorted({layer_of(i.filename) for i in samples if layer_of(i.filename)})
        if vel == "max":
            keep_layer = layers[-1] if layers else None
        elif vel == "min":
            keep_layer = layers[0] if layers else None
        elif vel.isdigit():
            keep_layer = int(vel)
        else:
            keep_layer = layers[len(layers) // 2] if layers else None

        kept = []
        for info in samples:
            name = info.filename
            m = re.search(r"/Samples/([^/]+)/", name)
            if m and len(m.group(1)) <= 2 and mics and m.group(1) != chosen_mic:
                continue
            if keep_layer is not None:
                lay = layer_of(name)
                if lay is not None and lay != keep_layer:
                    continue
            if rr in ("first", "1"):
                r = re.search(r"_r(\d+)_", name)
                if r and int(r.group(1)) != 1:
                    continue
            kept.append(info)

        if progress:
            progress(-1, "extraction", f"{len(kept)} samples retenus sur {len(samples)}")
        for info in [nki] + kept:
            zf.extract(info, dest)

    root = dest
    entries = [p for p in root.iterdir() if not p.name.startswith(".")]
    if len(entries) == 1 and entries[0].is_dir():
        root = entries[0]
    return root


def extract_archive(path: Path, dest: Path) -> Path:
    """Décompresse dans `dest` et renvoie le dossier racine utile.

    Un pack arrive presque toujours en archive : on l'ouvre sans rien laisser
    traîner, et on descend d'un niveau si l'archive contient un seul dossier.
    """
    dest.mkdir(parents=True, exist_ok=True)
    name = path.name.lower()
    if name.endswith(".zip"):
        # `unzip` plutôt que zipfile : 3 à 5 fois plus rapide sur un pack de 12 Go
        unzip = shutil.which("unzip")
        if unzip:
            subprocess.run([unzip, "-q", "-o", str(path), "-d", str(dest)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            with zipfile.ZipFile(path) as z:
                for member in z.infolist():
                    target = (dest / member.filename).resolve()
                    if not str(target).startswith(str(dest.resolve())):
                        continue  # entrée malveillante
                    z.extract(member, dest)
    elif name.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
        with tarfile.open(path) as t:
            t.extractall(dest, filter="data")
    else:
        seven = shutil.which("7z") or shutil.which("7za")
        if not seven:
            raise RuntimeError("7z absent : impossible d'ouvrir cette archive")
        subprocess.run([seven, "x", "-y", f"-o{dest}", str(path)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    entries = [p for p in dest.iterdir() if not p.name.startswith(".")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest


def convert(path: Path, out_root: Path, *, verbose=True, progress=None,
            max_samples: int = 0, mono: bool = False, mode: str = "tonverk",
            step: int = 3, vel_layers: int = 1, max_seconds: float = 0.0,
            trim_unit: str = "frames", kind: str = "auto",
            trim_onset: bool = True, naming: str = "note",
            instruments: list[str] | None = None, mic_of: str = "auto",
            vel_of: str = "max", rr_of: str = "first") -> dict:
    """Bout en bout : détection du type, conversion, « tonverkisation », contrôle.

    mode="tonverk" (défaut) : sélection type Auto Sampler + chaîne WAV unique.
    mode="fichiers" : un WAV par zone, comme sort ConvertWithMoss.
    kind : auto | kontakt | sfz | wav | serum | falcon (force la lecture).
    """
    path = path.expanduser().resolve()
    out_root = out_root.expanduser().resolve()
    source_display = path
    archive_note = ""
    extract_dir: Path | None = None
    if not path.exists():
        return {"input": str(path), "containers": [], "instruments": [], "ok": False,
                "log": f"chemin introuvable : {path}", "kind": kind, "kind_detail": ""}
    if path.is_file() and is_archive(path):
        out_root.mkdir(parents=True, exist_ok=True)
        for stale in out_root.glob(".in-*"):
            shutil.rmtree(stale, ignore_errors=True)
        target = out_root / f".in-{int(time.time())}"
        if progress:
            progress(-1, "archive", path.name)
        if instruments:
            path = stage_subset(path, instruments[0], target, mic=mic_of, vel=vel_of,
                                rr=rr_of, progress=progress)
        else:
            path = extract_archive(path, target)
        extract_dir = target
        archive_note = f"archive décompressée : {target}"
    containers = find_containers(path)
    guess = sources.detect(path)
    if kind == "auto":
        kind = guess["kind"]
    result = {"input": str(source_display), "containers": [str(c) for c in containers],
              "instruments": [], "ok": False, "log": archive_note, "kind": kind,
              "kind_detail": guess.get("detail", "")}

    root = path if path.is_dir() else path.parent

    hidden: list[Path] = []
    if instruments:
        wanted = {Path(i).name.lower() for i in instruments if i}
        for container in containers:
            if container.suffix.lower() in (".nki", ".nkm") and container.name.lower() not in wanted:
                off = container.with_name(container.name + ".off")
                try:
                    container.rename(off)
                    hidden.append(off)
                except OSError:
                    pass
        if progress:
            progress(-1, "sélection", f"{len(containers) - len(hidden)} instrument(s) retenus")

    def _restore() -> None:
        for off in hidden:
            try:
                off.rename(off.with_name(off.name[:-4]))
            except OSError:
                pass
        hidden.clear()

    if kind == "serum":
        _restore()
        return _convert_serum(path, out_root, result, progress)

    if kind in ("kontakt", "sfz"):
        if not containers:
            result["log"] = ("aucun .nki / .nkm / .sfz trouvé — un pack Kontakt "
                             "contient au moins un .nki à sa racine ou dans Instruments/")
            _restore()
            return result

    sample_files = 0
    for pattern in ("*.wav", "*.WAV", "*.aif", "*.aiff", "*.ncw", "*.NCW", "*.flac"):
        sample_files += sum(1 for _ in root.rglob(pattern))
        if sample_files > 0:
            break
    if sample_files == 0:
        result["log"] = ("aucun échantillon (.wav/.ncw) dans le dossier — le pack est "
                         "incomplet ou le .nki est sorti de son arborescence. Sans samples, "
                         "ConvertWithMoss part chercher sur tout le disque.")
        return result

    out_root.mkdir(parents=True, exist_ok=True)
    source = {"kontakt": "nki", "sfz": "sfz", "wav": "samplefile",
              "falcon": "samplefile"}.get(kind, "nki")
    staging = out_root / f".tmp-{int(time.time())}"
    t_cwm = time.time()
    rc, log_text = run_cwm(root, source, staging, max_samples=max_samples,
                           mono=mono, progress=progress)
    result["timings"] = {"cwm": round(time.time() - t_cwm, 1)}
    result["log"] = log_text
    result["returncode"] = rc
    if verbose:
        log(log_text)

    folders = collect_results(staging) if staging.exists() else []
    t_shape = time.time()
    for folder in folders:
        elmulti = next(iter(folder.glob("*.elmulti")))
        final = out_root / slug(folder.name)
        n = 2
        while final.exists():          # jamais écraser une sortie existante
            final = out_root / f"{slug(folder.name)}-{n}"
            n += 1
        shutil.move(str(folder), str(final))
        elmulti = final / elmulti.name

        shape = None
        if mode == "tonverk":
            shape = tonverkize.reshape(final, elmulti, step=step, vel_layers=vel_layers,
                                       naming=naming, max_seconds=max_seconds,
                                       trim_unit=trim_unit, trim_onset=trim_onset)
            if not shape.get("ok"):
                report = lint_elmulti(elmulti)
                report["issues"].append(f"chaîne impossible : {shape.get('reason')}")
                report.update({"folder": str(final), "zip": "", "zip_bytes": 0, "ok": False})
                result["instruments"].append(report)
                continue

        report = lint_elmulti(elmulti)
        archive = zip_folder(final)
        report.update({"folder": str(final), "zip": str(archive),
                       "zip_bytes": archive.stat().st_size, "shape": shape})
        if shape and shape.get("dropped_loops"):
            report["warnings"].append("boucles d'origine retirées (une chaîne samplée n'en a pas)")
        if kind == "falcon":
            report["warnings"].append("Falcon : mapping déduit des noms de fichiers — vérifier "
                                      "les hauteurs à l'oreille")
        if shape:
            report["warnings"] = [w for w in report["warnings"] if "trim-start" not in w]
        report["ok"] = not report["issues"]
        result["instruments"].append(report)
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    result.setdefault("timings", {})["forme"] = round(time.time() - t_shape, 1)
    result["ok"] = bool(result["instruments"]) and all(i["ok"] for i in result["instruments"])
    if not result["ok"] and "encrypted sub-tree" in result.get("log", ""):
        result["log"] += (
            "\n→ instrument Kontakt CHIFFRÉ (librairie Kontakt Player) : le mapping est protégé, "
            "ConvertWithMoss ne peut pas le lire.\n"
            "  Les WAV du pack, eux, sont lisibles. Trois issues :\n"
            "  1. Kontakt complet : ouvrir l'instrument puis « Save as… » un .nki non chiffré "
            "à côté des samples, et convertir ce nouveau fichier ;\n"
            "  2. Auto Sampler du Tonverk : jouer l'instrument depuis Kontakt et le sampler "
            "directement sur la machine — c'est même le rendu le plus fidèle ;\n"
            "  3. one-shots : convertir les WAV (Raw Sounds / Preset Exports) en instrument "
            "non tempéré, une zone par sample.")
    if not folders:
        result["log"] += "\naucun .elmulti produit — voir les erreurs ci-dessus"
    _restore()
    if extract_dir:
        shutil.rmtree(extract_dir, ignore_errors=True)
    return result


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Kontakt → Tonverk (.elmulti)")
    ap.add_argument("path", help="pack, .nki, .nkm ou .sfz")
    ap.add_argument("--out", default=str(Path.home() / "Musique/OUT"))
    ap.add_argument("--max-samples", type=int, default=0)
    ap.add_argument("--mono", action="store_true")
    ap.add_argument("--mode", choices=("tonverk", "fichiers"), default="tonverk",
                    help="tonverk = un échantillon tous les N demi-tons + chaîne WAV unique")
    ap.add_argument("--step", type=int, default=3, help="1 échantillon tous les N demi-tons (0/1 = tous)")
    ap.add_argument("--vel", type=int, default=1, help="nombre de couches de vélocité (0 = toutes)")
    ap.add_argument("--length", type=float, default=0.0, help="durée max par note en secondes (0 = entier)")
    ap.add_argument("--trim-unit", choices=("frames", "interleaved"), default="frames",
                    help="unité des trim-* : images par canal (défaut) ou échantillons entrelacés")
    ap.add_argument("--kind", choices=("auto", "kontakt", "sfz", "wav", "serum", "falcon"),
                    default="auto", help="type de pack (détecté par défaut)")
    ap.add_argument("--no-onset-trim", action="store_true",
                    help="ne pas couper le silence avant l'attaque")
    ap.add_argument("--naming", choices=("note", "index", "chain"), default="note",
                    help="forme de sortie : fichiers par note (bibliothèque), "
                         "numérotation courte, ou chaîne unique (autosampler)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    def prog(pct, phase, detail):
        if pct >= 0:
            print(f"\r{pct:5.1f} % {phase:<10} {detail[:60]}", end="", flush=True)

    res = convert(Path(args.path), Path(args.out), progress=prog,
                  max_samples=args.max_samples, mono=args.mono, verbose=not args.json,
                  mode=args.mode, step=args.step, vel_layers=args.vel,
                  max_seconds=args.length, trim_unit=args.trim_unit,
                  kind=args.kind, trim_onset=not args.no_onset_trim, naming=args.naming)
    print()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        if not res["instruments"]:
            print("✗ " + (res.get("log") or "aucun instrument produit"))
        for inst in res["instruments"]:
            shape = inst.get("shape") or {}
            print(f"\n{inst['file']} — {inst['zones']} zones, {inst['layers']} layers, "
                  f"{inst['slots']} slots, {inst['bytes']/1e6:.1f} Mo")
            if shape.get("ok"):
                print(f"  forme Tonverk : {shape['zones_before']} → {shape['zones_after']} notes, "
                      f"{shape['slots_before']} → {shape['slots_after']} tranches, "
                      f"{shape['bytes_before']/1e6:.1f} → {shape['bytes_after']/1e6:.1f} Mo "
                      f"(×{shape['bytes_before']/max(1, shape['bytes_after']):.1f})")
            print(f"  → {inst['folder']}")
            print(f"  → {inst['zip']}")
            for issue in inst["issues"]:
                print(f"  ✗ {issue}")
            for warn in inst["warnings"]:
                print(f"  ! {warn}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
