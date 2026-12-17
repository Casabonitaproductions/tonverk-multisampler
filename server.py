#!/usr/bin/env python3
"""TONVERK — atelier de conversion Kontakt → Elektron Tonverk.

    python3 server.py [--port 8097]

Un pack Kontakt déposé dans ~/Musique/IN est converti en instrument natif
`.elmulti` (WAV 48 kHz / 24 bits) puis archivé, prêt à être copié dans
USER/MULTI-SAMPLED INSTRUMENTS de la carte SD.

Le moteur est ConvertWithMoss (voir convert.py) ; ce serveur ne fait que
piloter, suivre la progression et présenter le contrôle qualité.
Aucune dépendance hors stdlib.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import posixpath
import re
import shutil
import subprocess
import threading
import time
import tomllib
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import convert
import sources
import rebuild

APP = Path(__file__).resolve().parent
STATIC = APP / "static"
VERSION = (APP / "VERSION").read_text().strip() if (APP / "VERSION").exists() else "0"
MUSIQUE = Path.home() / "Musique"
INBOX = MUSIQUE / "IN"
OUT = MUSIQUE / "OUT"
WORK = APP / "work"
TRASH = MUSIQUE / ".corbeille"          # suppression réversible
TRASH_OUT = TRASH / "instruments"        # instruments retirés de la liste

for d in (INBOX, OUT, WORK):
    d.mkdir(parents=True, exist_ok=True)

JOB = {"running": False, "name": "", "started": 0.0, "pct": 0.0, "phase": "",
       "detail": "", "log": [], "result": None, "error": ""}
JOB_LOCK = threading.Lock()

HISTORY = WORK / "history.jsonl"
HISTORY_LOCK = threading.Lock()

ANALYSIS: dict[str, tuple[float, dict]] = {}
ANALYSIS_LOCK = threading.Lock()
ZONE_RE = re.compile(
    r"root [^,]*, velocity (\d+)\.\.(\d+), (\d+) Hz, (\d+) bits, (\w+), (\d+) frames")
NOTE_RE = re.compile(r"Zone '([^']*)'")


def analyze_pack(path: Path) -> dict:
    """Zones réelles d'un pack, via l'analyse de ConvertWithMoss (-a -ad).

    Donne pour chaque zone : racine, plage de vélocité, fréquence, canaux et
    durée — de quoi calculer le poids exact du rendu selon les réglages.
    """
    key = str(path)
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return {"ok": False, "error": "chemin introuvable"}
    with ANALYSIS_LOCK:
        hit = ANALYSIS.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    if path.is_file() and convert.is_archive(path):
        tmp = WORK / "estimate-in"
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            root = convert.extract_archive(path, tmp)
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(tmp, ignore_errors=True)
            return {"ok": False, "error": f"archive illisible : {exc}"}
        try:
            info = _analyze_dir(root)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if info.get("ok"):
            with ANALYSIS_LOCK:
                ANALYSIS[key] = (stamp, info)
        return info

    return _analyze_dir(path, key, stamp)


def _analyze_dir(path: Path, key: str = "", stamp: float = 0.0) -> dict:
    """Analyse un dossier/paquet déjà sur disque et met le résultat en cache."""
    source = {"kontakt": "nki", "sfz": "sfz", "wav": "samplefile",
              "falcon": "samplefile"}.get(sources.detect(path)["kind"], "nki")
    root = path if path.is_dir() else path.parent
    tmp = WORK / "analysis-out"
    tmp.mkdir(parents=True, exist_ok=True)
    cmd = [str(convert.CWM_BIN), f"-s={source}", "-d=emulti", "-a", "-ad",
           str(root), str(tmp)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "analyse trop longue (pack énorme ?)"}
    zones = []
    for line in proc.stdout.splitlines():
        m = ZONE_RE.search(line)
        if not m:
            continue
        vmin, vmax, rate, _bits, layout, frames = m.groups()
        zones.append({"minvel": int(vmin), "maxvel": int(vmax), "rate": int(rate),
                      "channels": 1 if layout.startswith("mono") else 2,
                      "frames": int(frames)})
        name = NOTE_RE.search(line)
        root_note = re.search(r"root [^/]*/(\d+)", line)
        zones[-1]["root"] = int(root_note.group(1)) if root_note else 60
        zones[-1]["name"] = name.group(1) if name else ""
    if not zones:
        return {"ok": False, "error": "aucune zone lisible"}
    data = {"ok": True, "zones": zones, "count": len(zones), "source": source}
    if key:
        with ANALYSIS_LOCK:
            ANALYSIS[key] = (stamp, data)
    return data


def estimate(path: Path, step: int, vel_layers: int, max_seconds: float,
             mono: bool) -> dict:
    """Poids du rendu : mêmes règles de sélection que la conversion."""
    info = analyze_pack(path)
    if not info.get("ok"):
        return info
    zones = info["zones"]
    by_root: dict[int, list] = {}
    for z in zones:
        by_root.setdefault(z["root"], []).append(z)
    pitches = sorted(by_root)
    if step > 1 and len(pitches) > 2:
        targets, lo, hi = [], pitches[0], pitches[-1]
        targets = list(range(lo, hi + 1, step))
        if targets[-1] != hi:
            targets.append(hi)
        kept = []
        for t in targets:
            best = min(pitches, key=lambda p: (abs(p - t), p))
            if best not in kept:
                kept.append(best)
        pitches = kept

    total = 0
    slices = 0
    seconds = 0.0
    for pitch in pitches:
        layers = sorted(by_root[pitch], key=lambda z: z["minvel"])
        if vel_layers and vel_layers > 0:
            if vel_layers == 1:
                idx = [len(layers) - 1]
            elif vel_layers < len(layers):
                idx = sorted({round(i * (len(layers) - 1) / (vel_layers - 1))
                              for i in range(vel_layers)})
            else:
                idx = list(range(len(layers)))
        else:
            idx = list(range(len(layers)))
        for i in idx:
            z = layers[i]
            dur = z["frames"] / max(1, z["rate"])
            if max_seconds > 0:
                dur = min(dur, max_seconds)
            ch = 1 if mono else z["channels"]
            total += int(dur * 48000) * 3 * ch + 44
            seconds += dur
            slices += 1
    return {"ok": True, "bytes": total, "notes": len(pitches), "slices": slices,
            "seconds": round(seconds, 1), "zones_total": len(zones)}


def history_add(event: str, name: str = "", size: int = 0, kind: str = "",
                detail: str = "") -> None:
    entry = {"t": datetime.now().isoformat(timespec="seconds"), "event": event,
             "name": name, "bytes": size, "kind": kind, "detail": detail}
    with HISTORY_LOCK:
        with HISTORY.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def history_read(limit: int = 40) -> list[dict]:
    if not HISTORY.exists():
        return []
    try:
        lines = HISTORY.read_text(encoding="utf-8").splitlines()[-limit * 2:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return list(reversed(out[-limit:]))


def job_log(line: str) -> None:
    with JOB_LOCK:
        JOB["log"].append(line)
        JOB["log"] = JOB["log"][-200:]


def human(n: float) -> str:
    for unit in ("o", "Ko", "Mo", "Go"):
        if n < 1024 or unit == "Go":
            return f"{n:.0f} {unit}" if unit in ("o", "Ko") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} Go"


def dir_size(path: Path, budget: float = 1.2) -> int:
    """Somme des fichiers, abandonnée au-delà du budget (packs de plusieurs Go)."""
    total, start = 0, time.time()
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
        if time.time() - start > budget:
            break
    return total


_PACK_CACHE: dict[str, tuple[float, dict]] = {}


def describe_pack(path: Path) -> dict:
    key = str(path)
    hit = _PACK_CACHE.get(key)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    if path.is_file() and convert.is_archive(path):
        data = {"name": path.name, "path": str(path), "containers": 0, "instruments": 0,
                "multis": 0, "samples": 0, "size": path.stat().st_size,
                "kind": "archive", "detail": "archive — décompressée à la conversion",
                "mtime": int(path.stat().st_mtime)}
        _PACK_CACHE[key] = (time.time(), data)
        return data
    containers = convert.find_containers(path)
    samples = 0
    for root, _dirs, files in os.walk(path):
        samples += sum(1 for f in files if f.lower().endswith((".wav", ".aif", ".aiff", ".ncw")))
        if samples > 20000:
            break
    nki = [c for c in containers if c.suffix.lower() == ".nki"]
    nkm = [c for c in containers if c.suffix.lower() == ".nkm"]
    guess = sources.detect(path)
    data = {
        "name": path.name,
        "path": str(path),
        "containers": len(containers),
        "instruments": len(nki),
        "multis": len(nkm),
        "samples": samples,
        "size": dir_size(path),
        "kind": guess["kind"],
        "detail": guess.get("detail", ""),
        "mtime": int(path.stat().st_mtime),
    }
    _PACK_CACHE[key] = (time.time(), data)
    return data


def describe_output(folder: Path) -> dict:
    elmulti = next(iter(folder.glob("*.elmulti")), None)
    info = {"name": folder.name, "path": str(folder), "size": dir_size(folder, 0.4),
            "zones": 0, "layers": 0, "slots": 0, "loops": 0, "wav": 0, "mtime": 0,
            "zip": None, "zip_size": 0, "vel": [None, None], "issues": [],
            "chain": False}
    try:
        info["mtime"] = int(folder.stat().st_mtime)
    except OSError:
        pass
    zip_path = folder.parent / f"{folder.name}.zip"
    if zip_path.exists():
        info["zip"] = zip_path.name
        info["zip_size"] = zip_path.stat().st_size
    if elmulti is None:
        info["issues"].append("pas de .elmulti")
        return info
    try:
        doc = tomllib.loads(elmulti.read_text(encoding="utf-8", errors="replace"))
        vels = []
        for zone in doc.get("key-zones", []):
            info["zones"] += 1
            for layer in zone.get("velocity-layers", []) or []:
                info["layers"] += 1
                if isinstance(layer.get("velocity"), (int, float)):
                    vels.append(float(layer["velocity"]))
                for slot in layer.get("sample-slots", []) or []:
                    info["slots"] += 1
                    if slot.get("loop-mode") and slot["loop-mode"] != "Off":
                        info["loops"] += 1
        if vels:
            info["vel"] = [round(min(vels), 4), round(max(vels), 4)]
    except Exception as exc:
        info["issues"].append(str(exc))
    info["wav"] = sum(1 for p in folder.iterdir() if p.suffix.lower() == ".wav")
    info["chain"] = info["wav"] == 1 and info["slots"] > 1
    info["elmulti"] = elmulti.name if elmulti else None
    return info


def scan() -> dict:
    packs = [describe_pack(p) for p in sorted(INBOX.iterdir()) if p.is_dir() and not p.name.startswith(".")]
    loose = [describe_pack(p) for p in sorted(INBOX.iterdir())
             if p.is_file() and (p.suffix.lower() in convert.CONTAINERS
                                 or convert.is_archive(p))]
    packs += loose
    outs = [describe_output(p) for p in sorted(OUT.iterdir(), key=lambda x: -x.stat().st_mtime)
            if p.is_dir() and not p.name.startswith(".") and any(p.glob("*.elmulti"))]
    history = history_read(60)
    done = {h["name"] for h in history if h.get("event") == "convert" and h.get("detail") == "ok"}
    for p in packs:
        p["converted"] = p["name"] in done
    usage = shutil.disk_usage(INBOX)
    return {"version": VERSION, "inbox": str(INBOX), "out": str(OUT),
            "packs": packs, "outputs": outs, "history": history,
            "disk": {"free": usage.free, "total": usage.total},
            "in_bytes": sum(p["size"] for p in packs), "job": public_job(),
            "trash": trash_items()}


def trash_items(limit: int = 20) -> dict:
    items = []
    for base, kind in ((TRASH, "pack"), (TRASH_OUT, "instrument")):
        if not base.is_dir():
            continue
        for p in base.iterdir():
            if kind == "pack" and p.name == "instruments":
                continue
            if p.suffix.lower() == ".zip" and (base / p.stem).exists():
                continue          # archive d'un instrument déjà listé
            try:
                items.append({"name": p.name, "kind": kind,
                              "size": p.stat().st_size if p.is_file() else dir_size(p),
                              "mtime": int(p.stat().st_mtime)})
            except OSError:
                pass
    items.sort(key=lambda i: -i["mtime"])
    return {"items": items[:limit], "bytes": sum(i["size"] for i in items)}


def public_job() -> dict:
    with JOB_LOCK:
        j = dict(JOB)
        j["log"] = JOB["log"][-40:]
        j["elapsed"] = round(time.time() - JOB["started"]) if JOB["running"] else 0
        return j


def start_rebuild_job(source: Path, rel: str, opts: dict) -> tuple[bool, str]:
    """Reconstruit un instrument depuis un dossier de WAV (kit ou hauteurs)."""
    with JOB_LOCK:
        if JOB["running"]:
            return False, "un travail est déjà en cours"
        JOB.update({"running": True, "name": source.name, "started": time.time(),
                    "pct": 0.0, "phase": "départ", "detail": "", "log": [],
                    "result": None, "error": "", "opts": opts})

    def progress(pct: float, phase: str, detail: str) -> None:
        with JOB_LOCK:
            if pct >= 0:
                JOB["pct"] = pct
            JOB["phase"] = phase or JOB["phase"]
            JOB["detail"] = detail or JOB["detail"]

    def run() -> None:
        tmp = WORK / "rebuild-in"
        try:
            job_log(f"reconstruction {opts.get('mode')} depuis {rel or source.name}")
            progress(1, "extraction", rel or source.name)
            shutil.rmtree(tmp, ignore_errors=True)
            rels = opts.get("_rels") or [rel]
            res = rebuild.rebuild_many(
                source, rels, OUT, progress=progress,
                mode=opts.get("mode", "pitch"),
                step=int(opts.get("step", 3) or 0),
                vel_layers=int(opts.get("vel", 1) or 0),
                max_seconds=float(opts.get("length", 0) or 0),
                mono=bool(opts.get("mono", False)),
                naming=opts.get("naming", "note") or "note",
                base=int(opts.get("base", 36) or 36),
                trim_onset=not bool(opts.get("no_onset", False)),
                limit=int(opts.get("limit", 0) or 0),
            )
            shutil.rmtree(tmp, ignore_errors=True)
            for inst in res.get("instruments", []):
                stats = inst.get("stats", {})
                job_log(f"{Path(inst['folder']).name} — {inst['zones']} notes / "
                        f"{inst['slots']} tranches, {human(inst['bytes'])}")
                if inst.get("mode") == "pitch":
                    job_log(f"    hauteurs : {stats.get('detected', 0)} samples exploitables, "
                            f"{stats.get('dropped', 0)} écartés, justesse "
                            f"{stats.get('detune', 0):.2f} demi-ton")
                else:
                    job_log(f"    kit : {inst['zones']} samples posés sur les touches")
            for err in res.get("errors", []):
                job_log("✗ " + err)
            if not res.get("ok"):
                job_log("✗ aucune sortie produite")
            with JOB_LOCK:
                JOB.update({"running": False, "pct": 100.0, "phase": "terminé",
                            "result": res, "detail": ""})
            history_add("reconstruit", source.name, int(res.get("bytes") or 0),
                        opts.get("mode", "pitch"), "ok" if res.get("ok") else "échec")
        except Exception as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            job_log("erreur : " + str(exc))
            job_log(traceback.format_exc(limit=3))
            with JOB_LOCK:
                JOB.update({"running": False, "phase": "échec", "error": str(exc)})

    threading.Thread(target=run, daemon=True).start()
    return True, "reconstruction lancée"


def start_job(path: str, opts: dict | None = None) -> tuple[bool, str]:
    opts = opts or {}
    with JOB_LOCK:
        if JOB["running"]:
            return False, "une conversion est déjà en cours"
        target = Path(path).expanduser()
        if not target.exists():
            return False, f"chemin introuvable : {target}"
        JOB.update({"running": True, "name": target.name, "started": time.time(),
                    "pct": 0.0, "phase": "départ", "detail": "", "log": [],
                    "result": None, "error": "", "opts": opts})

    def progress(pct: float, phase: str, detail: str) -> None:
        with JOB_LOCK:
            if pct >= 0:
                JOB["pct"] = pct
            JOB["phase"] = phase or JOB["phase"]
            JOB["detail"] = detail or JOB["detail"]

    def run() -> None:
        try:
            res = convert.convert(
                target, OUT, verbose=False, progress=progress,
                mode=opts.get("mode", "tonverk"),
                step=int(opts.get("step", 3) or 0),
                vel_layers=int(opts.get("vel", 1) or 0),
                max_seconds=float(opts.get("length", 0) or 0),
                mono=bool(opts.get("mono", False)),
                kind=opts.get("kind", "auto") or "auto",
                trim_onset=not bool(opts.get("no_onset", False)),
                naming=opts.get("naming", "note") or "note",
                instruments=opts.get("instruments") or None,
                mic_of=opts.get("mic", "auto") or "auto",
                vel_of=str(opts.get("vel_layer", "max") or "max"),
                rr_of=str(opts.get("rr", "first") or "first"),
            )
            for inst in res.get("instruments", []):
                job_log(f"{inst['file']} — {inst['zones']} zones / {inst['layers']} layers / "
                        f"{inst['slots']} slots, {human(inst['bytes'])}")
                shape = inst.get("shape") or {}
                if shape.get("ok"):
                    job_log(f"forme Tonverk : {shape['zones_before']} → {shape['zones_after']} notes, "
                            f"{shape['slots_before']} → {shape['slots_after']} tranches, "
                            f"{human(shape['bytes_before'])} → {human(shape['bytes_after'])}")
                for issue in inst["issues"]:
                    job_log(f"✗ {issue}")
                for warn in inst["warnings"]:
                    job_log(f"! {warn}")
            if not res.get("instruments"):
                job_log(res.get("log", "")[-1500:] or "aucun instrument produit")
            with JOB_LOCK:
                JOB.update({"running": False, "pct": 100.0, "phase": "terminé",
                            "result": res, "detail": ""})
            ok = bool(res.get("instruments")) and all(i.get("ok") for i in res["instruments"])
            produced = sum(int(i.get("bytes") or 0) for i in res.get("instruments", []))
            history_add("convert", target.name, produced, res.get("kind", ""),
                        "ok" if ok else "échec")
        except Exception as exc:
            job_log("erreur : " + str(exc))
            job_log(traceback.format_exc(limit=3))
            with JOB_LOCK:
                JOB.update({"running": False, "phase": "échec", "error": str(exc)})

    threading.Thread(target=run, daemon=True).start()
    return True, "conversion lancée"


class Handler(BaseHTTPRequestHandler):
    server_version = "TonverkAtelier/" + VERSION

    def log_message(self, format: str, *args) -> None:  # journal compact
        print("%s - %s" % (self.address_string(), format % args), flush=True)

    # ---------------------------------------------------------------- outils
    def send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, download: bool = False) -> None:
        if not path.is_file():
            self.send_json({"error": "fichier absent"}, 404)
            return
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(path.stat().st_size))
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        with path.open("rb") as fh:
            shutil.copyfileobj(fh, self.wfile, 512 * 1024)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return {}

    # ------------------------------------------------------------------ routes
    def do_GET(self) -> None:
        url = urlparse(self.path)
        route, query = url.path, parse_qs(url.query)
        if route in ("/", "/index.html"):
            self.send_file(STATIC / "index.html")
        elif route == "/api/version":
            self.send_json({"version": VERSION})
        elif route == "/api/state":
            self.send_json(scan())
        elif route == "/api/job":
            self.send_json(public_job())
        elif route == "/api/instruments":
            path = (query.get("path") or [""])[0]
            if not path:
                self.send_json({"ok": False, "error": "chemin manquant"}, 400)
                return
            target = Path(path).expanduser().resolve()
            try:
                self.send_json({"ok": True, "instruments": rebuild.kontakt_instruments(target)})
            except Exception as exc:  # noqa: BLE001
                self.send_json({"ok": False, "error": str(exc)}, 500)
        elif route == "/api/trash":
            items = []
            if TRASH.is_dir():
                for p in sorted(TRASH.iterdir()):
                    try:
                        size = p.stat().st_size if p.is_file() else dir_size(p)
                        items.append({"name": p.name, "size": size,
                                      "mtime": int(p.stat().st_mtime)})
                    except OSError:
                        pass
            self.send_json({"ok": True, "items": items})
        elif route == "/api/wavfolders":
            path = (query.get("path") or [""])[0]
            if not path:
                self.send_json({"ok": False, "error": "chemin manquant"}, 400)
                return
            target = Path(path).expanduser().resolve()
            try:
                self.send_json({"ok": True, "folders": rebuild.folders(target)})
            except Exception as exc:  # noqa: BLE001
                self.send_json({"ok": False, "error": str(exc)}, 500)
        elif route == "/api/estimate":
            path = (query.get("path") or [""])[0]
            if not path:
                self.send_json({"ok": False, "error": "chemin manquant"}, 400)
                return
            try:
                self.send_json(estimate(
                    Path(path).expanduser().resolve(),
                    int(float((query.get("step") or ["3"])[0]) or 3),
                    int(float((query.get("vel") or ["1"])[0]) or 1),
                    float((query.get("length") or ["0"])[0] or 0),
                    bool(int(float((query.get("mono") or ["0"])[0] or 0))),
                ))
            except Exception as exc:  # noqa: BLE001
                self.send_json({"ok": False, "error": str(exc)}, 500)
        elif route == "/api/file":
            folder = posixpath.basename((query.get("dir") or [""])[0])
            fname = posixpath.basename((query.get("f") or [""])[0])
            target = (OUT / folder / fname).resolve()
            if not folder or not fname or not target.is_relative_to(OUT.resolve()):
                self.send_json({"error": "chemin refusé"}, 400)
                return
            self.send_file(target)
        elif route == "/api/download":
            name = (query.get("name") or [""])[0]
            safe = posixpath.basename(unquote(name))
            archive = OUT / safe
            if archive.suffix != ".zip":
                archive = OUT / (safe + ".zip")
            self.send_file(archive, download=True)
        elif route.startswith("/static/"):
            rel = posixpath.normpath(unquote(route[len("/static/"):]))
            self.send_file((STATIC / rel).resolve())
        else:
            self.send_json({"error": "inconnu"}, 404)

    def handle_upload(self, q, length: int) -> None:
        """Reçoit un pack : une archive (un POST) ou un dossier (un POST par fichier).

        Corps brut, pas de multipart : on écrit en flux de 1 Mo, jamais en
        mémoire — un pack Kontakt fait plusieurs gigaoctets.
        """
        name = (q.get("name") or [""])[0].strip()[:160]
        folder = (q.get("folder") or [""])[0].strip()[:120]
        rel = (q.get("rel") or [""])[0].strip()[:500]
        if length <= 0:
            self.send_json({"error": "fichier vide"}, 400)
            return
        free = shutil.disk_usage(INBOX).free
        if length > free * 0.95:
            self.send_json({"error": f"pas assez d'espace libre ({human(free)})"}, 507)
            return

        if folder:
            pack = convert.slug(folder)
            parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
            if not parts or any(p == ".." for p in parts):
                self.send_json({"error": "chemin refusé"}, 400)
                return
            dest = INBOX / pack
            if parts[0] == pack:
                parts = parts[1:]
            if not parts:
                self.send_json({"error": "chemin refusé"}, 400)
                return
            fresh = not dest.exists()
            for part in parts[:-1]:
                dest = dest / part
            dest = dest / parts[-1]
            new_pack = pack if fresh else ""
        else:
            safe = posixpath.basename(name)
            if not safe or safe.startswith("."):
                self.send_json({"error": "nom refusé"}, 400)
                return
            dest = INBOX / safe
            new_pack = safe

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        got = 0
        try:
            with open(tmp, "wb") as fh:
                while got < length:
                    chunk = self.rfile.read(min(1 << 20, length - got))
                    if not chunk:
                        break
                    fh.write(chunk)
                    got += len(chunk)
        except Exception as exc:  # noqa: BLE001 - on remonte l'erreur au client
            tmp.unlink(missing_ok=True)
            self.send_json({"error": f"transfert interrompu : {exc}"}, 500)
            return
        if got != length:
            tmp.unlink(missing_ok=True)
            self.send_json({"error": f"transfert incomplet ({got}/{length} octets)"}, 400)
            return
        tmp.replace(dest)
        _PACK_CACHE.clear()
        if new_pack:
            history_add("upload", new_pack, got, "dossier" if folder else "archive")
        self.send_json({"ok": True, "path": str(dest), "bytes": got})

    def do_POST(self) -> None:
        url = urlparse(self.path)
        query = parse_qs(url.query)
        length = int(self.headers.get("Content-Length") or 0)
        if url.path == "/api/upload":
            self.handle_upload(query, length)
            return
        body = self.read_json()
        if url.path == "/api/convert":
            path = (body.get("path") or "").strip()
            if not path:
                self.send_json({"error": "chemin manquant"}, 400)
                return
            resolved = Path(path).expanduser().resolve()
            if not (resolved.is_relative_to(INBOX) or resolved.is_dir() or resolved.is_file()):
                self.send_json({"error": "chemin refusé"}, 400)
                return
            opts = {k: body.get(k) for k in ("mode", "step", "vel", "length", "mono",
                                             "kind", "no_onset", "naming")
                    if body.get(k) is not None}
            if body.get("instruments"):
                opts["instruments"] = [str(x) for x in body["instruments"]]
            for key in ("mic", "vel_layer", "rr"):
                if body.get(key) is not None:
                    opts[key] = body[key]
            ok, msg = start_job(str(resolved), opts)
            self.send_json({"ok": ok, "message": msg}, 200 if ok else 409)
        elif url.path == "/api/trash-restore":
            name = posixpath.basename((body.get("name") or "").strip())
            src = (TRASH / name).resolve()
            kind = "pack"
            if not src.exists():
                src = (TRASH_OUT / name).resolve()
                kind = "instrument"
            if not name or not src.is_relative_to(TRASH.resolve()) or not src.exists():
                self.send_json({"error": "introuvable"}, 400)
                return
            dest = (INBOX if kind == "pack" else OUT) / name
            n = 2
            while dest.exists():
                dest = INBOX / f"{Path(name).stem}-{n}{Path(name).suffix}"
                n += 1
            shutil.move(str(src), str(dest))
            if kind == "instrument":
                back = TRASH_OUT / f"{name}.zip"
                if back.exists():
                    shutil.move(str(back), str(OUT / back.name))
            _PACK_CACHE.clear()
            history_add("restauré", dest.name)
            self.send_json({"ok": True, "name": dest.name})
        elif url.path == "/api/trash-empty":
            for base in (TRASH, TRASH_OUT):
              if base.is_dir():
                for p in base.iterdir():
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink(missing_ok=True)
            history_add("corbeille vidée", "")
            self.send_json({"ok": True})
        elif url.path == "/api/rebuild":
            path = (body.get("path") or "").strip()
            rel = (body.get("folder") or "").strip()
            if not path:
                self.send_json({"error": "chemin manquant"}, 400)
                return
            resolved = Path(path).expanduser().resolve()
            if not resolved.exists():
                self.send_json({"error": "chemin introuvable"}, 400)
                return
            o = {k: body.get(k) for k in ("mode", "step", "vel", "length", "mono",
                                          "naming", "base", "no_onset", "limit")
                 if body.get(k) is not None}
            o["_rels"] = [r for r in (body.get("folders") or [rel]) if r != ""]
            ok, msg = start_rebuild_job(resolved, rel, o)
            self.send_json({"ok": ok, "message": msg}, 200 if ok else 409)
        elif url.path == "/api/delete-pack":
            name = posixpath.basename((body.get("name") or "").strip())
            target = (INBOX / name).resolve()
            if not name or not target.is_relative_to(INBOX.resolve()) or not target.exists():
                self.send_json({"error": "nom refusé"}, 400)
                return
            TRASH.mkdir(parents=True, exist_ok=True)
            dest = TRASH / name
            if dest.exists():
                dest = TRASH / f"{dest.stem}-{int(time.time())}{dest.suffix}"
            shutil.move(str(target), str(dest))
            _PACK_CACHE.clear()
            history_add("delete", name, dest.stat().st_size if dest.is_file() else 0, "corbeille")
            self.send_json({"ok": True, "trash": dest.name})
        elif url.path == "/api/delete":
            name = posixpath.basename((body.get("name") or "").strip())
            folder = OUT / name
            if not name or not folder.is_dir() or not folder.is_relative_to(OUT):
                self.send_json({"error": "nom refusé"}, 400)
                return
            TRASH_OUT.mkdir(parents=True, exist_ok=True)
            dest = TRASH_OUT / name
            if dest.exists():
                dest = TRASH_OUT / f"{name}-{int(time.time())}"
            shutil.move(str(folder), str(dest))
            archive = OUT / f"{name}.zip"
            if archive.exists():
                shutil.move(str(archive), str(TRASH_OUT / archive.name))
            history_add("retiré", name, dir_size(dest), "corbeille")
            self.send_json({"ok": True})
        else:
            self.send_json({"error": "inconnu"}, 404)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("TONVERK_PORT", 8097)))
    args = ap.parse_args()
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    print(f"Tonverk atelier → http://0.0.0.0:{args.port}  (entrée {INBOX}, sortie {OUT})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
