# -*- coding: utf-8 -*-
"""
Archiveur YouTube FR : moteur d'archivage, indépendant de l'interface.
----------------------------------------------------------------------
Une URL YouTube en entrée, et en sortie un dossier contenant :
  - <titre>.mp4     vidéo H.264 avec sous-titres intégrés (français par défaut + anglais)
  - <titre>.wav     copie de la piste audio
  - srt/<titre>.en.srt  sous-titres anglais
  - srt/<titre>.fr.srt  sous-titres français
  - infos.txt       origine de la vidéo et méthode utilisée

Logique d'économie :
  - sous-titres FR rédigés à la main sur YouTube  -> utilisés tels quels
  - sinon sous-titres EN rédigés à la main        -> traduits par Claude Code
  - sinon transcription Whisper small.en          -> traduite par Claude Code
Les sous-titres automatiques et traduits automatiquement par YouTube sont ignorés.

Isolement (voir CLAUDE.md, « Dépendances et isolement ») : yt-dlp, ffmpeg, ffprobe et Deno
sont appelés par leur chemin complet dans %LOCALAPPDATA%\\ArchiveurYouTubeFR\\bin (ytfr_deps),
jamais via le PATH, avec une liste d'arguments et sans shell.
"""

import concurrent.futures
import datetime
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # lancé avec python -I : dossier du script absent
import ytfr_deps as deps  # noqa: E402

# pythonw n'a pas de console : certaines bibliothèques écrivent quand même sur stdout.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# Les modèles Whisper sont téléchargés et vérifiés par ytfr_deps.ensure_model (deps.json), puis chargés
# depuis leur dossier : la bibliothèque Hugging Face n'accède jamais au réseau.
os.environ["HF_HOME"] = str(deps.CACHE / "huggingface")
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
WHISPER_DIR = deps.WHISPER_DIR

# ---------------------------------------------------------------- réglages
APP_NAME = "Archiveur YouTube FR"
APP_VERSION = "2.1.0"
CLAUDE_MODEL = "sonnet"      # sonnet = bon compromis qualité / consommation du quota Max
CHUNK_SIZE = 60              # sous-titres envoyés par requête de traduction
CONTEXT_CUES = 6             # sous-titres précédents fournis pour le contexte
PARALLEL_REQUESTS = 3        # requêtes de traduction simultanées
MAX_LINE = 42                # caractères par ligne de sous-titre
VIDEO_FORMAT = (
    "bv*[vcodec^=avc1][height<=1080]+ba[ext=m4a]/"
    "b[vcodec^=avc1]/bv*[height<=1080]+ba/b"
)
CONFIG_DIR = deps.APP_DIR
deps.migrate_old_config()
deps.cleanup_legacy_whisper_cache()
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SYSTEM32 = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32"


class PipelineError(Exception):
    """Erreur attendue, affichée telle quelle à l'utilisateur."""


class PipelineCancelled(Exception):
    """Archivage interrompu à la demande de l'utilisateur."""


CANCEL = threading.Event()
_ACTIVE_PROCS = set()
_PROCS_LOCK = threading.Lock()


def check_cancel():
    if CANCEL.is_set():
        raise PipelineCancelled()


def _kill_tree(proc):
    """Arrête le programme et ses sous-programmes (claude.cmd lance node, par exemple)."""
    if os.name == "nt":
        try:
            subprocess.run([str(SYSTEM32 / "taskkill.exe"), "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
                           creationflags=NO_WINDOW, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def request_cancel():
    """Demande l'arrêt : stoppe immédiatement les programmes externes en cours."""
    CANCEL.set()
    with _PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    for proc in procs:
        _kill_tree(proc)


def _track(proc, active=True):
    with _PROCS_LOCK:
        (_ACTIVE_PROCS.add if active else _ACTIVE_PROCS.discard)(proc)


# ---------------------------------------------------------------- outils système
def find_claude():
    """Claude Code, prérequis installé par l'utilisateur : emplacements connus, puis le PATH."""
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
    for cand in (home / ".local" / "bin" / "claude.exe", appdata / "npm" / "claude.cmd"):
        if cand.is_file():
            return str(cand)
    return shutil.which("claude")


def find_nvidia_smi():
    for cand in (SYSTEM32 / "nvidia-smi.exe",
                 Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"):
        if cand.is_file():
            return str(cand)
    return None


def run(cmd, input_text=None, env=None, timeout=None, cwd=None, cancellable=True):
    """Lance un programme externe ; il est arrêté si l'utilisateur annule l'archivage.
    cancellable=False : hors archivage (aperçu, détection de la carte), l'annulation ne s'applique pas."""
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", creationflags=NO_WINDOW, env=env, cwd=cwd,
    )
    if cancellable:
        _track(proc)
    try:
        out, err = proc.communicate(input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    finally:
        if cancellable:
            _track(proc, False)
    if cancellable:
        check_cancel()
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def check_prerequisites():
    missing = [f"{name} (relancez installer.bat)" for name in deps.missing_tools()]
    if not find_claude():
        missing.append("Claude Code (à installer vous-même, voir le README)")
    import importlib.util
    if importlib.util.find_spec("faster_whisper") is None:
        missing.append("faster-whisper (relancez installer.bat)")
    return missing


# ---------------------------------------------------------------- yt-dlp
def checked_url(url):
    """Seules les adresses http(s) sont transmises à yt-dlp, toujours après « -- »."""
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I) or any(c.isspace() or ord(c) < 32 for c in url):
        raise PipelineError("Adresse invalide : elle doit commencer par http:// ou https://.")
    return url


def ytdlp_cmd(*args):
    """Commande yt-dlp isolée : aucune configuration, aucun plugin ni cache de l'utilisateur,
    ffmpeg et Deno du dossier de l'outil. Jamais de -U : les mises à jour passent par deps.json."""
    return [str(deps.YTDLP), "--ignore-config", "--no-plugin-dirs",
            "--cache-dir", str(deps.CACHE / "yt-dlp"),
            "--ffmpeg-location", str(deps.BIN),
            "--no-js-runtimes", "--js-runtimes", f"deno:{deps.DENO}",
            "--no-remote-components", "--no-playlist", "--color", "never", *args]


def _ytdlp_warnings(text, log):
    for line in (text or "").splitlines():
        if line.startswith("WARNING:") and any(k in line for k in ("JavaScript runtime", "SABR", "formats may be missing")):
            log("Avertissement yt-dlp : " + line[8:].strip())


def _ytdlp_error(text):
    lines = [l for l in (text or "").splitlines() if l.strip()]
    errors = [l for l in lines if l.startswith("ERROR:")]
    return (errors or lines or ["yt-dlp a échoué sans message"])[-1]


class YtdlpError(Exception):
    """Erreur renvoyée par yt-dlp (message brut, traduit ensuite par friendly_ytdlp_error)."""


def ytdlp_info(url, log=lambda m: None, timeout=300, cancellable=True):
    """Informations de la vidéo (yt-dlp -J), sous forme de dictionnaire."""
    p = run(ytdlp_cmd("-J", "--", checked_url(url)), env=deps.tool_env(), timeout=timeout,
            cancellable=cancellable)
    _ytdlp_warnings(p.stderr, log)
    if p.returncode != 0:
        raise YtdlpError(_ytdlp_error(p.stderr))
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        raise PipelineError("Réponse illisible de yt-dlp.")


# ---------------------------------------------------------------- mises à jour
def run_updates(cfg, log, force=False):
    """Mise à jour des outils selon deps.json. Désactivable (réglage « maj_auto ») ; ne lève jamais."""
    if not force and not cfg.get("maj_auto", True):
        return
    deps.check_for_updates(log, force)


def tools_versions():
    return {n: deps.installed_version(n) for n in ("yt-dlp", "deno", "ffmpeg")}


def safe_name(title, limit=80):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", title or "video")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name[:limit].rstrip(" .")) or "video"


# ---------------------------------------------------------------- sous-titres
TIME_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")


def parse_ts(s):
    m = TIME_RE.search(s)
    if not m:
        raise ValueError(f"horodatage illisible : {s!r}")
    h, mi, se, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(se) + int(ms.ljust(3, "0")) / 1000


def fmt_ts(t):
    ms = max(0, int(round(t * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def parse_subtitles(text):
    """Lit du SRT ou du WebVTT et renvoie une liste de {start, end, text}."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.split("\n")
        idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if idx is None:
            continue
        a, b = lines[idx].split("-->", 1)
        body = " ".join(l.strip() for l in lines[idx + 1:] if l.strip())
        body = re.sub(r"<[^>]+>", "", body)
        body = re.sub(r"\{\\[^}]*\}", "", body)
        body = " ".join(html.unescape(body).split())
        if body:
            cues.append({"start": parse_ts(a), "end": parse_ts(b.strip().split()[0]), "text": body})
    return cues


def wrap_text(t):
    t = " ".join(t.split())
    if len(t) <= MAX_LINE:
        return t
    spaces = [i for i, c in enumerate(t) if c == " "]
    if len(t) <= 2 * MAX_LINE + 6 and spaces:
        cut = min(spaces, key=lambda i: abs(i - len(t) // 2))   # deux lignes équilibrées
        return t[:cut] + "\n" + t[cut + 1:]
    return "\n".join(textwrap.wrap(t, max(MAX_LINE, -(-len(t) // 2) + 4)))


def write_srt(cues, path):
    out = []
    for n, c in enumerate(cues, 1):
        out.append(f"{n}\n{fmt_ts(c['start'])} --> {fmt_ts(c['end'])}\n{wrap_text(c['text'])}\n")
    Path(path).write_text("\n".join(out), encoding="utf-8")


def pick_lang(subs, prefix):
    """Choisit la meilleure piste manuelle pour une langue ('en' -> en, en-US, en-GB...)."""
    keys = [k for k in subs if k.lower().split("-")[0] == prefix]
    if not keys:
        return None
    return prefix if prefix in keys else sorted(keys)[0]


def download_manual_subs(info, langs, log):
    """Télécharge les sous-titres manuels demandés ; renvoie {langue: sous-titres}.
    yt-dlp réutilise les informations déjà lues (--load-info-json) : pas de seconde extraction."""
    langs = [l for l in langs if l]
    if not langs:
        return {}
    work = Path(tempfile.mkdtemp(prefix="ytfr_subs_"))
    try:
        info_file = work / "info.json"
        info_file.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        p = run(ytdlp_cmd("--load-info-json", str(info_file), "--skip-download", "--write-subs",
                          "--no-write-auto-subs", "--sub-langs", ",".join(re.escape(l) for l in langs),
                          "--sub-format", "vtt/srt/best", "-o", str(work / "s.%(ext)s")),
                env=deps.tool_env(), timeout=300)
        _ytdlp_warnings(p.stderr, log)
        out = {}
        for lang in langs:
            files = [f for ext in ("vtt", "srt") for f in work.glob(f"s.{lang}.{ext}")]
            if files:
                cues = parse_subtitles(files[0].read_text(encoding="utf-8", errors="replace"))
                if cues:
                    out[lang] = cues
        if p.returncode != 0 and len(out) < len(langs):
            log("  Sous-titres : " + _ytdlp_error(p.stderr))
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- Whisper
def load_audio_16k(path):
    """Décode l'audio en mono 16 kHz via ffmpeg (évite les conflits de version de PyAV)."""
    import numpy as np
    p = subprocess.run([str(deps.FFMPEG), "-v", "error", "-i", str(path), "-ac", "1", "-ar", "16000",
                        "-f", "s16le", "-"], capture_output=True, creationflags=NO_WINDOW)
    if p.returncode != 0 or not p.stdout:
        raise PipelineError("Lecture audio impossible pour la transcription.")
    return np.frombuffer(p.stdout, np.int16).astype(np.float32) / 32768.0


GPU_MIN_VRAM_TURBO = 6000    # Mo de mémoire vidéo pour passer à large-v3-turbo
MIN_NVIDIA_DRIVER = 528      # pilote minimal pour CUDA 12 sous Windows


def _child_env():
    return deps.python_env()


def _python_console():
    exe = Path(sys.executable)
    alt = exe.with_name("python.exe")
    return str(alt) if exe.name.lower() == "pythonw.exe" and alt.exists() else sys.executable


def _child_cmd(*args):
    """Processus Python enfant isolé (-I : ni PYTHONPATH, ni site-packages de l'utilisateur).
    -I ignore aussi PYTHONIOENCODING : -X utf8 garantit une sortie lisible par le parent."""
    return [_python_console(), "-I", "-X", "utf8", _script_path(), *args]


def _script_path():
    return str(Path(globals().get("__file__", "ytfr.pyw")).resolve())


def _enable_cuda_dlls():
    """Rend visibles les DLL NVIDIA de l'environnement de l'outil (cuBLAS, cuDNN).
    Seul le PATH de ce processus est modifié, jamais celui de l'utilisateur ou de la machine."""
    import site
    for base in site.getsitepackages():
        for sub in ("cublas", "cudnn"):
            d = Path(base) / "nvidia" / sub / "bin"
            if d.is_dir():
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
                if hasattr(os, "add_dll_directory"):
                    try:
                        os.add_dll_directory(str(d))
                    except OSError:
                        pass


def query_nvidia():
    smi = find_nvidia_smi()
    if not smi:
        return None
    try:
        p = run([smi, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"],
                timeout=20, cancellable=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = (p.stdout or "").strip().splitlines()
    if p.returncode != 0 or not lines:
        return None
    parts = [x.strip() for x in lines[0].split(",")]
    if len(parts) < 3:
        return None
    name = parts[0].replace("NVIDIA ", "").replace("GeForce ", "")
    try:
        vram = int(float(parts[1]))
    except ValueError:
        vram = 0
    return {"name": name, "vram_mb": vram, "driver": parts[2]}


def choose_model(gpu, use_gpu=True):
    """(modèle, périphérique, précision) selon la carte disponible."""
    if use_gpu and gpu and gpu.get("ok"):
        if gpu.get("vram_mb", 0) >= GPU_MIN_VRAM_TURBO:
            return "large-v3-turbo", "cuda", "int8_float16"
        return "small.en", "cuda", "int8_float16"
    return "small.en", "cpu", "int8"


def probe_gpu(cfg, log, force=False):
    """Détecte la carte et vérifie que Whisper peut l'utiliser. Résultat mis en cache par poste."""
    info = query_nvidia()
    if not info:
        result = {"ok": False, "reason": "aucune carte NVIDIA détectée"}
        cfg["gpu_probe"] = result
        return result
    key = f"{info['name']}|{info['driver']}"
    cached = cfg.get("gpu_probe") or {}
    if not force and cached.get("key") == key and cached.get("ok"):
        return cached
    result = dict(info, key=key, ok=False)
    try:
        major = int(info["driver"].split(".")[0])
    except ValueError:
        major = 0
    if major and major < MIN_NVIDIA_DRIVER:
        result["reason"] = f"pilote NVIDIA trop ancien ({info['driver']}), mettez-le à jour"
    elif not deps.model_ready("small.en"):
        result["reason"] = "modèle Whisper small.en pas encore téléchargé, test de la carte au premier archivage"
        result["model_missing"] = True
    else:
        log(f"Test de la carte graphique {info['name']}...")
        try:
            p = run(_child_cmd("--probe-cuda"), env=_child_env(), timeout=600, cancellable=False)
            lines = [l for l in (p.stdout or "").strip().splitlines() if l.startswith("{")]
            data = json.loads(lines[-1]) if lines else {}
            if data.get("ok"):
                result["ok"] = True
            else:
                detail = data.get("error") or (p.stderr or "").strip()[-200:] or f"code {p.returncode}"
                result["reason"] = f"carte non utilisable par Whisper ({detail})"
        except subprocess.TimeoutExpired:
            result["reason"] = "test de la carte trop long"
        except (OSError, json.JSONDecodeError) as e:
            result["reason"] = f"test impossible ({e})"
    cfg["gpu_probe"] = result
    save_config(cfg)
    return result


def _child_probe():
    """Exécuté dans un processus séparé : un plantage de la carte n'affecte pas la fenêtre."""
    try:
        _enable_cuda_dlls()
        import ctranslate2
        if ctranslate2.get_cuda_device_count() < 1:
            raise RuntimeError("CUDA indisponible, bibliothèques NVIDIA absentes ?")
        import numpy as np
        from faster_whisper import WhisperModel
        model = WhisperModel(str(deps.model_dir("small.en")), device="cuda", compute_type="int8_float16")
        segments, _ = model.transcribe(np.zeros(32000, dtype=np.float32), language="en",
                                       vad_filter=False, beam_size=1)
        list(segments)
        print(json.dumps({"ok": True}), flush=True)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)[:300]}), flush=True)


def transcribe_core(wav_path, model_name, device, compute_type, log, progress):
    from faster_whisper import WhisperModel

    where = "la carte graphique" if device == "cuda" else "le processeur"
    log(f"Chargement de Whisper {model_name} sur {where}...")
    kwargs = {"cpu_threads": os.cpu_count() or 4} if device == "cpu" else {}
    model = WhisperModel(str(deps.model_dir(model_name)), device=device, compute_type=compute_type, **kwargs)
    audio = load_audio_16k(wav_path)
    segments, info = model.transcribe(audio, language="en", beam_size=5,
                                      vad_filter=True, word_timestamps=True)
    duration = info.duration or 1
    cues, cur = [], []

    def flush():
        if cur:
            txt = " ".join("".join(w.word for w in cur).split())
            if txt:
                cues.append({"start": cur[0].start, "end": cur[-1].end, "text": txt})
            cur.clear()

    last_pct = -1
    for seg in segments:
        check_cancel()
        for w in (seg.words or []):
            if cur:
                cand = "".join(x.word for x in cur) + w.word
                if len(cand.strip()) > 84 or w.end - cur[0].start > 7 or w.start - cur[-1].end > 1.2:
                    flush()
            cur.append(w)
            if w.word.strip()[-1:] in ".?!" and len("".join(x.word for x in cur).strip()) >= 20:
                flush()
        pct = int(seg.end / duration * 100)
        if pct >= last_pct + 5:
            last_pct = pct
            progress(pct)
            log(f"  Transcription : {pct} %")
    flush()
    # durée d'affichage minimale d'une seconde quand l'espace le permet
    for i, c in enumerate(cues):
        nxt = cues[i + 1]["start"] if i + 1 < len(cues) else c["end"] + 1
        if c["end"] - c["start"] < 1:
            c["end"] = min(c["start"] + 1, nxt - 0.05)
    return cues


def _child_transcribe(wav_path, model_name, out_json):
    _enable_cuda_dlls()
    cues = transcribe_core(wav_path, model_name, "cuda", "int8_float16",
                           lambda m: print("LOG " + m, flush=True),
                           lambda p: print(f"PROGRESS {p}", flush=True))
    Path(out_json).write_text(json.dumps(cues), encoding="utf-8")


def format_progress(done, total, speed, note=None):
    """« 612 Mo / 1 617 Mo (38 %) · 22,4 Mo/s · environ 1 min restante »."""
    mb = lambda n: f"{n / 1048576:,.0f}".replace(",", " ")  # noqa: E731
    pct = int(done * 100 / total) if total else 0
    parts = [f"{mb(done)} Mo / {mb(total)} Mo ({pct} %)"]
    if note:
        parts.append(note)
    elif speed > 0:
        parts.append(f"{speed / 1048576:.1f} Mo/s".replace(".", ",") if speed >= 1048576
                     else f"{speed / 1024:.0f} Ko/s")
        left = (total - done) / speed
        parts.append("moins d'une minute restante" if left < 60 else
                     f"environ {round(left / 60)} min restantes" if left < 5400 else
                     f"environ {round(left / 3600)} h restantes")
    return " · ".join(parts)


def ensure_whisper_model(name, log, status=None):
    """Télécharge le modèle s'il manque (première utilisation), avec progression ; annulable."""
    if deps.model_ready(name):
        return
    last = {"pct": -10}

    def progress(done, total, speed, note=None):
        pct = int(done * 100 / total) if total else 0
        if status:     # l'interface lit le pourcentage final (« : NN % ») pour la barre et le temps restant
            mb = lambda n: f"{n / 1048576:,.0f}".replace(",", " ")  # noqa: E731
            extra = note or (f"{speed / 1048576:.1f} Mo/s".replace(".", ",") if speed >= 1048576
                             else f"{speed / 1024:.0f} Ko/s" if speed > 0 else "")
            status(f"Téléchargement du modèle Whisper {name} · {mb(done)} / {mb(total)} Mo"
                   + (f" · {extra}" if extra else "") + f" : {pct} %")
        if pct >= last["pct"] + 10 or note:
            last["pct"] = pct
            log(f"  Modèle {name} : {format_progress(done, total, speed, note)}")

    try:
        deps.ensure_model(name, log, progress, cancel=check_cancel)
    except deps.ModelDownloadError as e:
        raise PipelineError(f"Téléchargement du modèle Whisper {name} impossible : {e}.\n"
                            "Vérifiez votre connexion, puis relancez l'archivage : le téléchargement reprendra "
                            "là où il s'est arrêté.")


def transcribe(wav_path, gpu, use_gpu, log, progress, status=None):
    """Renvoie (sous-titres, description). Carte graphique dans un processus isolé, repli processeur.
    status(texte, pourcentage) affiche le téléchargement du modèle s'il manque."""
    if use_gpu and gpu and gpu.get("model_missing"):
        # le test de la carte a besoin de small.en : téléchargement puis nouveau test
        ensure_whisper_model("small.en", log, status)
        gpu = probe_gpu(load_config(), log, force=True)
    model_name, device, compute = choose_model(gpu, use_gpu)
    try:
        ensure_whisper_model(model_name, log, status)
    except PipelineError as e:
        if model_name == "small.en":
            raise
        log(f"{e}\nRepli sur Whisper small.en.")
        model_name = "small.en"
        ensure_whisper_model(model_name, log, status)
    if device == "cuda":
        log(f"Carte graphique {gpu['name']} : Whisper {model_name}.")
        fd, tmp = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        out_json = Path(tmp)
        tail = []
        try:
            proc = subprocess.Popen(
                _child_cmd("--transcribe-gpu", str(wav_path), model_name, str(out_json)),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", creationflags=NO_WINDOW, env=_child_env())
            _track(proc)
            for line in proc.stdout:
                line = line.rstrip()
                if line.startswith("PROGRESS "):
                    progress(int(line.split()[1]))
                elif line.startswith("LOG "):
                    log(line[4:])
                elif line.strip() and not set(line.strip()) <= set("^~ "):
                    tail = (tail + [line.strip()])[-4:]
            proc.wait()
            _track(proc, False)
            check_cancel()      # annulé : on ne bascule pas sur le processeur
            if proc.returncode == 0 and out_json.stat().st_size > 2:
                return json.loads(out_json.read_text(encoding="utf-8")), \
                    f"Whisper {model_name} (carte graphique {gpu['name']})"
            log("La carte graphique a échoué : " + (tail[-1] if tail else f"code {proc.returncode}")[-300:])
        except OSError as e:
            log(f"La carte graphique a échoué : {e}")
        finally:
            out_json.unlink(missing_ok=True)
        log("Bascule automatique sur le processeur (Whisper small.en).")
        model_name, device, compute = "small.en", "cpu", "int8"
        ensure_whisper_model(model_name, log, status)
    cues = transcribe_core(wav_path, model_name, device, compute, log, progress)
    return cues, f"Whisper {model_name} (processeur)"


# ---------------------------------------------------------------- traduction (Claude Code)
SYSTEM_PROMPT = """Tu es traducteur professionnel de sous-titres, de l'anglais vers le français.

Entrée : un objet JSON.
- "a_traduire" : numéros de sous-titres et texte anglais correspondant.
- "contexte_precedent" (facultatif) : sous-titres anglais qui précèdent, pour la continuité. Ne les traduis pas.

Règles :
- Une phrase est souvent coupée sur plusieurs sous-titres. Comprends la phrase entière, puis répartis la traduction sur les mêmes numéros, dans le même ordre, pour que chaque sous-titre corresponde à ce qui est dit à ce moment-là.
- Chaque numéro reçu doit recevoir une traduction non vide. N'ajoute, ne supprime et ne fusionne aucun numéro.
- Français naturel, fidèle et concis, facile à lire rapidement. Vouvoiement quand l'orateur s'adresse au public.
- Conserve les noms propres, les marques et les chiffres. Garde les termes techniques exacts.

Sortie : uniquement un objet JSON {"numéro": "traduction", ...}, sans aucun texte autour et sans bloc de code."""


def _claude_env():
    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)   # force l'utilisation de l'abonnement Max
    return env


def _call_claude(claude, prompt_file, workdir, payload):
    cmd = [claude, "-p", "Traduis en français les sous-titres JSON fournis sur l'entrée standard, selon tes consignes.",
           "--output-format", "json", "--model", CLAUDE_MODEL,
           "--tools", "", "--strict-mcp-config", "--no-session-persistence",
           "--system-prompt-file", str(prompt_file)]
    p = run(cmd, input_text=json.dumps(payload, ensure_ascii=False), env=_claude_env(),
            timeout=900, cwd=workdir)
    out = (p.stdout or "").strip()
    if p.returncode != 0 and not out:
        raise PipelineError("Claude Code a échoué : " + (p.stderr or "aucun message").strip()[:400])
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        raise PipelineError("Réponse illisible de Claude Code : " + out[:300])
    if data.get("is_error"):
        msg = str(data.get("result", "erreur inconnue"))[:400]
        if "auth" in msg.lower() or "log in" in msg.lower() or "login" in msg.lower():
            msg += "\nOuvrez un terminal, tapez « claude » et reconnectez-vous à votre compte, puis relancez."
        elif "limit" in msg.lower():
            msg += "\nLe quota de l'abonnement est atteint : relancez plus tard."
        raise PipelineError("Claude Code : " + msg)
    res = str(data.get("result", ""))
    m = re.search(r"\{.*\}", res, re.S)
    if not m:
        raise ValueError("pas de JSON dans la réponse")
    return json.loads(m.group(0))


def translate_cues(cues, log, progress):
    claude = find_claude()
    if not claude:
        raise PipelineError("Claude Code est introuvable. Installez-le (voir le README), "
                            "puis lancez « claude » une fois pour vous connecter.")
    workdir = Path(tempfile.mkdtemp(prefix="ytfr_"))
    prompt_file = workdir / "consignes.txt"
    prompt_file.write_text(SYSTEM_PROMPT, encoding="utf-8")

    chunks = [list(range(s, min(s + CHUNK_SIZE, len(cues)))) for s in range(0, len(cues), CHUNK_SIZE)]
    results = [None] * len(cues)

    def do_chunk(idx):
        payload = {}
        start = idx[0]
        ctx = [cues[i]["text"] for i in range(max(0, start - CONTEXT_CUES), start)]
        if ctx:
            payload["contexte_precedent"] = ctx
        payload["a_traduire"] = {str(i + 1): cues[i]["text"] for i in idx}
        last_err = None
        for attempt in range(3):
            check_cancel()
            try:
                res = _call_claude(claude, prompt_file, workdir, payload)
                missing = [k for k in payload["a_traduire"] if not str(res.get(k, "")).strip()]
                if missing:
                    raise ValueError(f"{len(missing)} sous-titre(s) sans traduction")
                return idx, {k: " ".join(str(res[k]).split()) for k in payload["a_traduire"]}
            except PipelineError:
                raise
            except (ValueError, json.JSONDecodeError, subprocess.TimeoutExpired, AttributeError) as e:
                last_err = e
                log(f"  Bloc {start + 1} : nouvel essai ({e})")
        raise PipelineError(f"Traduction impossible pour le bloc commençant au sous-titre {start + 1} : {last_err}")

    done = 0
    try:
        with concurrent.futures.ThreadPoolExecutor(PARALLEL_REQUESTS) as pool:
            for idx, res in pool.map(do_chunk, chunks):
                for i in idx:
                    results[i] = res[str(i + 1)]
                done += 1
                progress(int(done / len(chunks) * 100))
                log(f"  Traduction : bloc {done}/{len(chunks)}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return [dict(c, text=t) for c, t in zip(cues, results)]


# ---------------------------------------------------------------- ffmpeg
def video_codecs(path):
    p = run([str(deps.FFPROBE), "-v", "error", "-show_entries", "stream=codec_type,codec_name",
             "-of", "json", str(path)])
    streams = json.loads(p.stdout or "{}").get("streams", [])
    v = next((s["codec_name"] for s in streams if s.get("codec_type") == "video"), None)
    a = next((s["codec_name"] for s in streams if s.get("codec_type") == "audio"), None)
    return v, a


def ensure_h264(src, log):
    v, a = video_codecs(src)
    if v == "h264" and a == "aac":
        return src
    log(f"Réencodage nécessaire (vidéo {v}, audio {a}) : cela peut prendre du temps...")
    dst = src.with_name("source_h264.mp4")
    cmd = [str(deps.FFMPEG), "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0"]
    cmd += ["-c:v", "copy"] if v == "h264" else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "copy"] if a == "aac" else ["-c:a", "aac", "-b:a", "192k"]
    cmd += [str(dst)]
    p = run(cmd)
    if p.returncode != 0:
        raise PipelineError("Réencodage H.264 impossible : " + p.stderr[-400:])
    src.unlink(missing_ok=True)
    return dst


def extract_wav(src, wav):
    p = run([str(deps.FFMPEG), "-y", "-i", str(src), "-vn", "-map", "0:a:0", "-c:a", "pcm_s16le", str(wav)])
    if p.returncode != 0:
        raise PipelineError("Extraction audio impossible : " + p.stderr[-400:])


def mux(src, tracks, dst, title, url):
    cmd = [str(deps.FFMPEG), "-y", "-i", str(src)]
    for t in tracks:
        cmd += ["-i", str(t["path"])]
    cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    for i in range(len(tracks)):
        cmd += ["-map", f"{i + 1}:0"]
    cmd += ["-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
            "-metadata", f"title={title}", "-metadata", f"comment={url}"]
    for i, t in enumerate(tracks):
        cmd += [f"-metadata:s:s:{i}", f"language={t['lang']}",
                f"-metadata:s:s:{i}", f"handler_name={t['title']}",
                f"-metadata:s:s:{i}", f"title={t['title']}",
                f"-disposition:s:{i}", "default" if i == 0 else "0"]
    cmd += ["-movflags", "+faststart", str(dst)]
    p = run(cmd)
    if p.returncode != 0:
        raise PipelineError("Intégration des sous-titres impossible : " + p.stderr[-400:])


# ---------------------------------------------------------------- chaîne complète
YTDLP_ERRORS = [
    (("private video", "this video is private"), "Cette vidéo est privée."),
    (("video unavailable", "has been removed", "no longer available", "account associated"),
     "Cette vidéo n'est plus disponible sur YouTube."),
    (("confirm your age", "age-restricted", "inappropriate for some users"),
     "Cette vidéo est soumise à une limite d'âge et demande une connexion à YouTube."),
    (("sign in to confirm", "not a bot"),
     "YouTube demande une vérification anti-robot. Réessayez plus tard ou depuis une autre connexion."),
    (("members-only", "join this channel"), "Cette vidéo est réservée aux membres de la chaîne."),
    (("not available in your country", "geo restrict", "blocked it in your country"),
     "Cette vidéo n'est pas disponible depuis votre pays."),
    (("premieres in", "live event will begin", "is upcoming"), "Cette vidéo n'est pas encore diffusée."),
    (("unable to download webpage", "getaddrinfo", "timed out", "connection"),
     "Connexion à YouTube impossible. Vérifiez votre accès à Internet."),
    (("http error 403", "forbidden", "sabr", "signature", "nsig"),
     "YouTube a refusé le téléchargement. Une mise à jour de yt-dlp corrige généralement ce problème."),
]


def friendly_ytdlp_error(err, action):
    raw = re.sub(r"^(?:ERROR:\s*)?(?:\[[\w:]+\]\s*[\w-]*:\s*)?", "", str(err).strip())
    low = raw.lower()
    for keys, message in YTDLP_ERRORS:
        if any(k in low for k in keys):
            hint = "\nCliquez sur « Rechercher les mises à jour », puis réessayez." if "mise à jour" in message else ""
            return f"{message}{hint}\n(Détail technique : {raw[:200]})"
    return (f"{action} : {raw[:300]}\n"
            "Si le problème persiste, cliquez sur « Rechercher les mises à jour » puis réessayez.")


def run_pipeline(url, out_dir, use_gpu, log, step, gpu=None, ask=None):
    """step(texte, pourcentage_global) ; ask(question) -> bool (confirmation dans la fenêtre)."""
    CANCEL.clear()
    ctx = {"folder": None, "created": False}
    try:
        with deps.GATE.use():           # pas de mise à jour des outils pendant l'archivage
            return _run_pipeline(url, out_dir, use_gpu, log, step, gpu, ask, ctx)
    except BaseException as e:
        folder = ctx["folder"]
        if folder and folder.exists():
            if isinstance(e, PipelineCancelled) and ctx["created"]:
                shutil.rmtree(folder, ignore_errors=True)       # dossier créé pour rien
                log("Dossier incomplet supprimé.")
            else:
                for f in list(folder.glob("source.*")) + [folder / "source_h264.mp4"]:
                    f.unlink(missing_ok=True)                    # fichiers temporaires
        raise


PROGRESS_PREFIX = "YTFR-PROGRESS"


def ytdlp_download(url, folder, log, on_progress):
    """Télécharge la vidéo (yt-dlp.exe) dans folder/source.<ext> ; on_progress(fraction 0..1)."""
    cmd = ytdlp_cmd("-f", VIDEO_FORMAT, "--merge-output-format", "mp4",
                    "-o", str(folder / "source.%(ext)s"), "--newline",
                    "--progress-template", f"download:{PROGRESS_PREFIX} %(progress.downloaded_bytes)s "
                                           "%(progress.total_bytes)s %(progress.total_bytes_estimate)s",
                    "--", checked_url(url))
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                            env=deps.tool_env())
    _track(proc)
    tail = []
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith(PROGRESS_PREFIX):
                parts = line.split()[1:]
                try:
                    done = float(parts[0])
                    total = next((float(x) for x in parts[1:] if x not in ("NA", "None")), 0)
                except (ValueError, IndexError):
                    continue
                if total:
                    on_progress(min(done / total, 1.0))
            elif line.strip():
                tail = (tail + [line])[-40:]
        proc.wait()
    finally:
        _track(proc, False)
    check_cancel()
    output = "\n".join(tail)
    _ytdlp_warnings(output, log)
    if proc.returncode != 0:
        raise YtdlpError(_ytdlp_error(output))


def _run_pipeline(url, out_dir, use_gpu, log, step, gpu, ask, ctx):
    def S(n, text, pct):
        check_cancel()
        step(f"Étape {n}/6 · {text}", pct)

    missing = check_prerequisites()
    if missing:
        raise PipelineError("Composants manquants : " + ", ".join(missing) + ".")
    url = checked_url(url)

    # 1. Informations et sous-titres existants
    S(1, "Lecture des informations de la vidéo", 2)
    try:
        info = ytdlp_info(url, log)
    except YtdlpError as e:
        check_cancel()
        raise PipelineError(friendly_ytdlp_error(e, "Vidéo inaccessible"))
    if info.get("_type") == "playlist":
        raise PipelineError("Cette adresse est une playlist. Indiquez l'adresse d'une seule vidéo.")

    title = info.get("title") or info.get("id")
    name = safe_name(title)
    folder = out_dir / name
    step(f"Étape 1/6 · {title}", 4)
    if (folder / f"{name}.mp4").exists() and ask and not ask(
            f"« {title} » est déjà archivée dans :\n{folder}\n\n"
            "Voulez-vous la traiter à nouveau et remplacer les fichiers existants ?"):
        raise PipelineCancelled("deja_archivee")
    ctx["created"] = not folder.exists()
    folder.mkdir(parents=True, exist_ok=True)
    ctx["folder"] = folder
    log(f"Vidéo : {title}")
    log(f"Dossier : {folder}")

    S(1, "Recherche de sous-titres existants", 6)
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    fr_lang, en_lang = pick_lang(manual, "fr"), pick_lang(manual, "en")
    subs = download_manual_subs(info, [fr_lang, en_lang], log)
    fr_cues, en_cues = subs.get(fr_lang), subs.get(en_lang)
    log(f"  Sous-titres français manuels : {'oui (' + fr_lang + ')' if fr_cues else 'non'}")
    log(f"  Sous-titres anglais manuels : {'oui (' + en_lang + ')' if en_cues else 'non'}")

    lang = (info.get("language") or "").lower()
    if not fr_cues and not en_cues and lang and not lang.startswith("en"):
        raise PipelineError(f"La vidéo est en « {lang} » et n'a pas de sous-titres manuels. "
                            "L'outil ne transcrit que l'anglais.")

    # 2. Vidéo H.264
    S(2, "Téléchargement de la vidéo", 8)
    try:
        ytdlp_download(url, folder, log, lambda f: step(f"Étape 2/6 · Téléchargement : {int(f * 100)} %",
                                                       8 + int(f * 30)))
    except YtdlpError as e:
        raise PipelineError(friendly_ytdlp_error(e, "Téléchargement impossible"))
    src = folder / "source.mp4"
    if not src.exists():
        cands = [p for p in folder.glob("source.*") if p.suffix not in (".part", ".ytdl")]
        if not cands:
            raise PipelineError("Fichier vidéo introuvable après téléchargement.")
        src = cands[0]
    S(2, "Vérification du codec H.264", 40)
    src = ensure_h264(src, log)

    # 3. WAV
    S(3, "Extraction de la piste audio (WAV)", 45)
    wav = folder / f"{name}.wav"
    extract_wav(src, wav)
    log("  WAV créé.")

    # 4. Transcription si nécessaire
    method = []
    if fr_cues:
        method.append("Sous-titres français : manuels (YouTube)")
    if en_cues:
        method.append("Sous-titres anglais : manuels (YouTube)")
    if not fr_cues and not en_cues:
        S(4, "Transcription Whisper", 50)
        en_cues, how = transcribe(wav, gpu, use_gpu, log,
                                  lambda p: step(f"Étape 4/6 · Transcription : {p} %", 50 + int(p * 0.25)),
                                  status=lambda text: step(f"Étape 4/6 · {text}", 50))
        if not en_cues:
            raise PipelineError("Whisper n'a détecté aucune parole dans la vidéo.")
        method.append(f"Sous-titres anglais : transcription {how}")
    else:
        S(4, "Transcription inutile (sous-titres existants)", 75)

    # 5. Traduction si nécessaire
    if not fr_cues:
        S(5, "Traduction en français (Claude Code)", 76)
        log(f"  {len(en_cues)} sous-titres à traduire.")
        fr_cues = translate_cues(en_cues, log,
                                 lambda p: step(f"Étape 5/6 · Traduction : {p} %", 76 + int(p * 0.19)))
        method.append(f"Sous-titres français : traduction Claude Code ({CLAUDE_MODEL})")
    else:
        S(5, "Traduction inutile (sous-titres français existants)", 95)

    # 6. SRT + intégration
    S(6, "Intégration des sous-titres", 96)
    tracks = []
    # sous-dossier « srt » : VLC chargerait sinon les SRT voisins en plus des pistes intégrées
    srt_dir = folder / "srt"
    srt_dir.mkdir(exist_ok=True)
    fr_srt = srt_dir / f"{name}.fr.srt"
    write_srt(fr_cues, fr_srt)
    tracks.append({"path": fr_srt, "lang": "fre", "title": "Français"})
    if en_cues:
        en_srt = srt_dir / f"{name}.en.srt"
        write_srt(en_cues, en_srt)
        tracks.append({"path": en_srt, "lang": "eng", "title": "English"})
    final = folder / f"{name}.mp4"
    mux(src, tracks, final, title, url)
    src.unlink(missing_ok=True)

    upload = info.get("upload_date") or ""
    if len(upload) == 8:
        upload = f"{upload[6:]}/{upload[4:6]}/{upload[:4]}"
    infos = [
        f"Titre : {title}",
        f"Chaîne : {info.get('channel') or info.get('uploader') or '?'}",
        f"Publication : {upload or '?'}",
        f"Durée : {datetime.timedelta(seconds=int(info.get('duration') or 0))}",
        f"Adresse : {url}",
        f"Archivé le : {datetime.date.today():%d/%m/%Y}",
        "", *method,
    ]
    (folder / "infos.txt").write_text("\n".join(infos) + "\n", encoding="utf-8")
    step("Terminé", 100)
    log("Terminé.")
    return {"folder": folder, "video": final, "title": title}


# ---------------------------------------------------------------- configuration
def load_config():
    try:
        return json.loads((CONFIG_DIR / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        (CONFIG_DIR / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass



# ---------------------------------------------------------------- liens YouTube
YOUTUBE_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|live/|embed/)|youtu\.be/)"
    r"[\w-]{6,}", re.I)


def is_youtube_url(text):
    return bool(YOUTUBE_RE.match((text or "").strip()))


# ---------------------------------------------------------------- aperçu
def fetch_metadata(url):
    """Titre, chaîne, durée et miniature d'une vidéo, sans la télécharger."""
    import urllib.request

    with deps.GATE.use():               # attend la fin d'une éventuelle mise à jour des outils
        if deps.missing_tools():
            raise PipelineError("Aperçu indisponible : outils manquants, relancez installer.bat.")
        try:
            info = ytdlp_info(url, timeout=120, cancellable=False)
        except YtdlpError as e:
            raise PipelineError(friendly_ytdlp_error(e, "Aperçu indisponible"))
    if info.get("_type") == "playlist":
        raise PipelineError("Cette adresse est une playlist. Indiquez l'adresse d'une seule vidéo.")
    vid = info.get("id") or ""
    thumb = None
    for src in (f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg" if vid else None, info.get("thumbnail")):
        if not src:
            continue
        try:
            with urllib.request.urlopen(src, timeout=10) as r:
                thumb = r.read()
            break
        except Exception:
            continue
    return {
        "id": vid,
        "title": info.get("title") or vid,
        "channel": info.get("channel") or info.get("uploader") or "",
        "duration": int(info.get("duration") or 0),
        "live": bool(info.get("is_live")),
        "thumbnail": thumb,
    }


def format_duration(seconds):
    seconds = int(seconds or 0)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def ytdlp_version():
    return deps.installed_version("yt-dlp")


# ---------------------------------------------------------------- historique
HISTORY_FILE = CONFIG_DIR / "historique.json"


def read_infos(folder):
    """Lit le fichier infos.txt écrit à la fin de chaque archivage."""
    try:
        text = (Path(folder) / "infos.txt").read_text(encoding="utf-8")
    except OSError:
        return None
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(" : ")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def history_entry(folder, video=None, title=None):
    folder = Path(folder)
    infos = read_infos(folder) or {}
    if video is None:
        video = folder / f"{folder.name}.mp4"
        if not video.exists():
            video = next(iter(sorted(folder.glob("*.mp4"))), video)
    archived = datetime.datetime.now()
    try:
        day = datetime.datetime.strptime(infos.get("Archivé le", ""), "%d/%m/%Y")
        mtime = datetime.datetime.fromtimestamp((folder / "infos.txt").stat().st_mtime)
        archived = mtime if mtime.date() == day.date() else day
    except (ValueError, OSError):
        pass
    return {
        "title": title or infos.get("Titre") or folder.name,
        "channel": infos.get("Chaîne", ""),
        "duration": infos.get("Durée", ""),
        "url": infos.get("Adresse", ""),
        "folder": str(folder),
        "video": str(video),
        "archived": archived.isoformat(timespec="seconds"),
    }


def load_history():
    try:
        items = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return [i for i in items if isinstance(i, dict) and i.get("folder")]
    except Exception:
        return []


def save_history(items):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        HISTORY_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def add_to_history(entry):
    key = os.path.normcase(entry["folder"])
    items = [entry] + [i for i in load_history() if os.path.normcase(i["folder"]) != key]
    save_history(items)
    return items


def import_history(out_dir):
    """Premier lancement : retrouve les archives déjà présentes dans le dossier d'archivage."""
    items = load_history()
    known = {os.path.normcase(i["folder"]) for i in items}
    try:
        folders = [p.parent for p in Path(out_dir).glob("*/infos.txt")]
    except OSError:
        folders = []
    for folder in folders:
        if os.path.normcase(str(folder)) not in known:
            items.append(history_entry(folder))
    items.sort(key=lambda i: i.get("archived", ""), reverse=True)
    save_history(items)
    return items


def prepare_models_cli():
    """Installateur : télécharge les modèles nécessaires à ce poste, avec le même choix que l'outil.
    small.en d'abord (processeur, repli, test de la carte), puis le modèle de la carte si elle convient."""
    state = {"width": 0}

    def line(text, final=False):
        text = "   " + text
        sys.stdout.write("\r" + text.ljust(state["width"]) + ("\n" if final else ""))
        sys.stdout.flush()
        state["width"] = 0 if final else len(text)

    def progress_for(name):
        total = deps.model_size(name)

        def progress(done, total_, speed, note=None):
            line(format_progress(done, total_, speed, note), final=(done >= total and not note))
        return progress, total

    def fetch(name):
        if deps.model_ready(name):
            print(f"   Whisper {name} : déjà présent et vérifié.")
            return True
        progress, total = progress_for(name)
        size = f"{total / 1048576:,.0f}".replace(",", " ")
        print(f"   Whisper {name} ({size} Mo, vérifié par SHA-256)")
        try:
            deps.ensure_model(name, progress=progress)
            return True
        except deps.ModelDownloadError as e:
            if state["width"]:
                line("", final=True)
            print(f"   Téléchargement impossible : {e}. Il reprendra au premier usage, là où il s'est arrêté.")
            return False
        except KeyboardInterrupt:
            print("\n   Interrompu : le téléchargement reprendra là où il s'est arrêté.")
            raise

    if not fetch("small.en"):
        return 1
    cfg = load_config()
    gpu = probe_gpu(cfg, lambda m: print("   " + m), force=True)
    model = choose_model(gpu)[0]
    if gpu.get("ok"):
        print(f"   Carte graphique utilisable : {gpu['name']} ({gpu['vram_mb'] // 1024} Go) : Whisper {model}.")
    else:
        print(f"   Carte graphique non utilisée ({gpu.get('reason', '?')}) : Whisper small.en sur le processeur.")
    if model != "small.en" and not fetch(model):
        return 1
    return 0


if __name__ == "__main__":
    # processus enfants lancés pour la carte graphique (voir probe_gpu et transcribe), et installateur
    if len(sys.argv) > 1 and sys.argv[1] == "--preparer-modeles":
        sys.exit(prepare_models_cli())
    elif len(sys.argv) > 1 and sys.argv[1] == "--probe-cuda":
        _child_probe()
    elif len(sys.argv) > 4 and sys.argv[1] == "--transcribe-gpu":
        _child_transcribe(*sys.argv[2:5])
