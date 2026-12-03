# -*- coding: utf-8 -*-
"""
Archiveur YouTube FR
--------------------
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
"""

import concurrent.futures
import datetime
import html
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import traceback
from pathlib import Path

# pythonw n'a pas de console : certaines bibliothèques écrivent quand même sur stdout.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# ---------------------------------------------------------------- réglages
APP_NAME = "Archiveur YouTube FR"
CLAUDE_MODEL = "sonnet"      # sonnet = bon compromis qualité / consommation du quota Max
CHUNK_SIZE = 60              # sous-titres envoyés par requête de traduction
CONTEXT_CUES = 6             # sous-titres précédents fournis pour le contexte
PARALLEL_REQUESTS = 3        # requêtes de traduction simultanées
MAX_LINE = 42                # caractères par ligne de sous-titre
VIDEO_FORMAT = (
    "bv*[vcodec^=avc1][height<=1080]+ba[ext=m4a]/"
    "b[vcodec^=avc1]/bv*[height<=1080]+ba/b"
)
CONFIG_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "ArchiveurYouTubeFR"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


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


def request_cancel():
    """Demande l'arrêt : stoppe immédiatement les programmes externes en cours."""
    CANCEL.set()
    with _PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    for proc in procs:
        try:
            proc.kill()
        except OSError:
            pass


def _track(proc, active=True):
    with _PROCS_LOCK:
        (_ACTIVE_PROCS.add if active else _ACTIVE_PROCS.discard)(proc)


# ---------------------------------------------------------------- outils système
def _extend_path():
    """Ajoute les emplacements d'installation habituels (winget, Claude Code, Deno)."""
    extra = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links",
        Path.home() / ".local" / "bin",
        Path.home() / ".deno" / "bin",
    ]
    current = os.environ.get("PATH", "")
    for p in extra:
        if p.is_dir() and str(p) not in current:
            current = str(p) + os.pathsep + current
    os.environ["PATH"] = current


_extend_path()


def find_exe(name):
    return shutil.which(name)


def run(cmd, input_text=None, env=None, timeout=None, cwd=None):
    """Lance un programme externe ; il est arrêté si l'utilisateur annule."""
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", creationflags=NO_WINDOW, env=env, cwd=cwd,
    )
    _track(proc)
    try:
        out, err = proc.communicate(input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    finally:
        _track(proc, False)
    check_cancel()
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def check_prerequisites():
    missing = []
    for exe, label in (("ffmpeg", "ffmpeg"), ("ffprobe", "ffprobe"),
                       ("deno", "Deno (requis par yt-dlp pour YouTube)"),
                       ("claude", "Claude Code")):
        if not find_exe(exe):
            missing.append(label)
    import importlib.util
    for mod, label in (("yt_dlp", "yt-dlp"), ("faster_whisper", "faster-whisper")):
        # find_spec ne charge pas le module : une mise à jour de yt-dlp reste prise en compte
        if importlib.util.find_spec(mod) is None:
            missing.append(label)
    return missing


# ---------------------------------------------------------------- mises à jour
UPDATE_YTDLP_HOURS = 24      # yt-dlp : vérifié une fois par jour
UPDATE_TOOLS_DAYS = 7        # ffmpeg et Deno : une fois par semaine
WINGET_NO_UPDATE = (0x8A15002B, -1978335189)   # code winget « aucune mise à jour disponible »


def _python_console():
    exe = Path(sys.executable)
    alt = exe.with_name("python.exe")
    return str(alt) if exe.name.lower() == "pythonw.exe" and alt.exists() else sys.executable


def update_ytdlp(log):
    py = _python_console()
    try:
        p = run([py, "-m", "pip", "install", "--upgrade", "--disable-pip-version-check", "yt-dlp[default]"],
                timeout=300)
    except subprocess.TimeoutExpired:
        log("Mise à jour de yt-dlp : délai dépassé, nouvel essai au prochain lancement.")
        return False
    version = run([py, "-c", "import yt_dlp.version as v; print(v.__version__)"]).stdout.strip() or "?"
    if p.returncode != 0:
        log(f"Mise à jour de yt-dlp impossible (connexion ?). Version actuelle : {version}.")
        return False
    if re.search(r"Successfully installed.*yt-dlp", p.stdout or ""):
        log(f"yt-dlp mis à jour : version {version}.")
    else:
        log(f"yt-dlp est à jour (version {version}).")
    return True


def update_tools(log):
    winget = find_exe("winget")
    if not winget:
        return False
    ok = True
    for pkg, label in (("Gyan.FFmpeg", "ffmpeg"), ("DenoLand.Deno", "Deno")):
        try:
            p = run([winget, "upgrade", "-e", "--id", pkg, "--source", "winget", "--silent", "--disable-interactivity",
                     "--accept-source-agreements", "--accept-package-agreements"], timeout=900)
        except subprocess.TimeoutExpired:
            log(f"{label} : délai dépassé.")
            ok = False
            continue
        if p.returncode == 0:
            log(f"{label} : mis à jour ou déjà à jour.")
        elif p.returncode in WINGET_NO_UPDATE:
            log(f"{label} est à jour.")
        else:
            log(f"{label} : vérification impossible (code {p.returncode}).")
            ok = False
    return ok


def run_updates(cfg, log, force=False):
    import time
    now = time.time()
    if force or now - cfg.get("last_ytdlp_update", 0) > UPDATE_YTDLP_HOURS * 3600:
        if update_ytdlp(log):
            cfg["last_ytdlp_update"] = now
    if force or now - cfg.get("last_tools_update", 0) > UPDATE_TOOLS_DAYS * 86400:
        if update_tools(log):
            cfg["last_tools_update"] = now
    save_config(cfg)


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


def download_manual_subs(ydl, info, lang):
    formats = info["subtitles"][lang]
    fmt = next((f for f in formats if f.get("ext") == "vtt"), None) \
        or next((f for f in formats if f.get("ext") in ("srt", "vtt")), None)
    if not fmt:
        return None
    raw = ydl.urlopen(fmt["url"]).read().decode("utf-8", errors="replace")
    cues = parse_subtitles(raw)
    return cues or None


# ---------------------------------------------------------------- Whisper
def load_audio_16k(path):
    """Décode l'audio en mono 16 kHz via ffmpeg (évite les conflits de version de PyAV)."""
    import numpy as np
    p = subprocess.run([find_exe("ffmpeg"), "-v", "error", "-i", str(path), "-ac", "1", "-ar", "16000",
                        "-f", "s16le", "-"], capture_output=True, creationflags=NO_WINDOW)
    if p.returncode != 0 or not p.stdout:
        raise PipelineError("Lecture audio impossible pour la transcription.")
    return np.frombuffer(p.stdout, np.int16).astype(np.float32) / 32768.0


GPU_MIN_VRAM_TURBO = 6000    # Mo de mémoire vidéo pour passer à large-v3-turbo
MIN_NVIDIA_DRIVER = 528      # pilote minimal pour CUDA 12 sous Windows


def _child_env():
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _script_path():
    return str(Path(globals().get("__file__", "ytfr.pyw")).resolve())


def _enable_cuda_dlls():
    """Rend visibles les DLL NVIDIA installées par pip (cuBLAS, cuDNN)."""
    import site
    bases = list(site.getsitepackages()) + [site.getusersitepackages()]
    for base in bases:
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
    smi = find_exe("nvidia-smi")
    if not smi:
        return None
    try:
        p = run([smi, "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"], timeout=20)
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
    else:
        log(f"Test de la carte graphique {info['name']}...")
        try:
            p = run([_python_console(), _script_path(), "--probe-cuda"], env=_child_env(), timeout=600)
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
        model = WhisperModel("small.en", device="cuda", compute_type="int8_float16")
        segments, _ = model.transcribe(np.zeros(32000, dtype=np.float32), language="en",
                                       vad_filter=False, beam_size=1)
        list(segments)
        print(json.dumps({"ok": True}), flush=True)
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)[:300]}), flush=True)


def transcribe_core(wav_path, model_name, device, compute_type, log, progress):
    from faster_whisper import WhisperModel

    where = "la carte graphique" if device == "cuda" else "le processeur"
    log(f"Chargement de Whisper {model_name} sur {where} (premier usage : téléchargement du modèle)...")
    kwargs = {"cpu_threads": os.cpu_count() or 4} if device == "cpu" else {}
    model = WhisperModel(model_name, device=device, compute_type=compute_type, **kwargs)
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


def transcribe(wav_path, gpu, use_gpu, log, progress):
    """Renvoie (sous-titres, description). Carte graphique dans un processus isolé, repli processeur."""
    model_name, device, compute = choose_model(gpu, use_gpu)
    if device == "cuda":
        log(f"Carte graphique {gpu['name']} : Whisper {model_name}.")
        fd, tmp = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        out_json = Path(tmp)
        tail = []
        try:
            proc = subprocess.Popen(
                [_python_console(), _script_path(), "--transcribe-gpu", str(wav_path), model_name, str(out_json)],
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
    claude = find_exe("claude")
    if not claude:
        raise PipelineError("Claude Code est introuvable. Lancez installer.bat, puis « claude » une fois pour vous connecter.")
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
    p = run([find_exe("ffprobe"), "-v", "error", "-show_entries", "stream=codec_type,codec_name",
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
    cmd = [find_exe("ffmpeg"), "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0"]
    cmd += ["-c:v", "copy"] if v == "h264" else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "copy"] if a == "aac" else ["-c:a", "aac", "-b:a", "192k"]
    cmd += [str(dst)]
    p = run(cmd)
    if p.returncode != 0:
        raise PipelineError("Réencodage H.264 impossible : " + p.stderr[-400:])
    src.unlink(missing_ok=True)
    return dst


def extract_wav(src, wav):
    p = run([find_exe("ffmpeg"), "-y", "-i", str(src), "-vn", "-map", "0:a:0", "-c:a", "pcm_s16le", str(wav)])
    if p.returncode != 0:
        raise PipelineError("Extraction audio impossible : " + p.stderr[-400:])


def mux(src, tracks, dst, title, url):
    cmd = [find_exe("ffmpeg"), "-y", "-i", str(src)]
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
class _YdlLogger:
    def __init__(self, log):
        self.log = log

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        if "JavaScript runtime" in msg or "SABR" in msg or "formats may be missing" in msg:
            self.log("Avertissement yt-dlp : " + msg)

    def error(self, msg):
        self.log("Erreur yt-dlp : " + msg)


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


def _run_pipeline(url, out_dir, use_gpu, log, step, gpu, ask, ctx):
    import yt_dlp

    def S(n, text, pct):
        check_cancel()
        step(f"Étape {n}/6 · {text}", pct)

    missing = check_prerequisites()
    if missing:
        raise PipelineError("Composants manquants : " + ", ".join(missing) + ". Relancez installer.bat.")

    ffmpeg_dir = str(Path(find_exe("ffmpeg")).parent)
    base_opts = {"quiet": True, "noprogress": True, "noplaylist": True,
                 "logger": _YdlLogger(log), "ffmpeg_location": ffmpeg_dir}

    # 1. Informations et sous-titres existants
    S(1, "Lecture des informations de la vidéo", 2)
    with yt_dlp.YoutubeDL(base_opts) as ydl:
        try:
            info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as e:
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
        fr_cues = download_manual_subs(ydl, info, fr_lang) if fr_lang else None
        en_cues = download_manual_subs(ydl, info, en_lang) if en_lang else None
        log(f"  Sous-titres français manuels : {'oui (' + fr_lang + ')' if fr_cues else 'non'}")
        log(f"  Sous-titres anglais manuels : {'oui (' + en_lang + ')' if en_cues else 'non'}")

        lang = (info.get("language") or "").lower()
        if not fr_cues and not en_cues and lang and not lang.startswith("en"):
            raise PipelineError(f"La vidéo est en « {lang} » et n'a pas de sous-titres manuels. "
                                "L'outil ne transcrit que l'anglais.")

    # 2. Vidéo H.264
    S(2, "Téléchargement de la vidéo", 8)

    def hook(d):
        check_cancel()
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                pct = d.get("downloaded_bytes", 0) / total
                step(f"Étape 2/6 · Téléchargement : {int(pct * 100)} %", 8 + int(pct * 30))

    dl_opts = dict(base_opts, format=VIDEO_FORMAT, merge_output_format="mp4",
                   outtmpl={"default": str(folder / "source.%(ext)s")}, progress_hooks=[hook])
    with yt_dlp.YoutubeDL(dl_opts) as ydl:
        try:
            ydl.download([url])
        except PipelineCancelled:
            raise
        except Exception as e:
            check_cancel()
            if isinstance(e, yt_dlp.utils.DownloadError):
                raise PipelineError(friendly_ytdlp_error(e, "Téléchargement impossible"))
            raise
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
                                  lambda p: step(f"Étape 4/6 · Transcription : {p} %", 50 + int(p * 0.25)))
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


# ---------------------------------------------------------------- fenêtre
YOUTUBE_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|live/|embed/)|youtu\.be/)"
    r"[\w-]{6,}", re.I)


def is_youtube_url(text):
    return bool(YOUTUBE_RE.match((text or "").strip()))


def _enable_high_dpi():
    """Texte net sur les écrans haute résolution (portables notamment)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _flash_taskbar(root):
    """Fait clignoter l'icône dans la barre des tâches si la fenêtre n'est pas au premier plan."""
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        ctypes.windll.user32.FlashWindow(hwnd, True)
    except Exception:
        pass


def _dark_title_bar(root, dark):
    """Accorde la barre de titre Windows au thème de la fenêtre."""
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        value = ctypes.c_int(int(dark))
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


LIGHT = {
    "bg": "#F7F6F3", "field": "white", "ink": "#1F2A37", "muted": "#5B6470", "line": "#E3DED4",
    "accent": "#9C6B30", "ok": "#2E6B3F", "err": "#A33A2A", "trough": "#E6E2DA",
    "btn_active": "#EEEBE7", "btn_pressed": "#BAB5AB", "btn_disabled": "#DCDAD5",
    "edge_light": "#EEEBE7", "edge_dark": "#CFCDC8", "border": "#9E9A91",
    "text_disabled": "#9A9FA7", "link_disabled": "#B9B4AA",
    "start_disabled": "#D8CBB8", "start_text_disabled": "#F4EFE7",
}
DARK = {
    "bg": "#1B1E23", "field": "#262A31", "ink": "#E6E3DC", "muted": "#A3A9B2", "line": "#414750",
    "accent": "#D09A55", "ok": "#7CC08F", "err": "#EC8F80", "trough": "#31363E",
    "btn_active": "#363C45", "btn_pressed": "#414750", "btn_disabled": "#1F2328",
    "edge_light": "#31363E", "edge_dark": "#31363E", "border": "#5B6470",
    "text_disabled": "#7B828C", "link_disabled": "#5B6470",
    "start_disabled": "#4A3D2C", "start_text_disabled": "#A39782",
}


def main_gui():
    _enable_high_dpi()
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    BRONZE = "#9C6B30"
    cfg = load_config()
    colors = dict(DARK if cfg.get("dark") else LIGHT)

    root = tk.Tk()
    root.title(APP_NAME)
    scale = root.winfo_fpixels("1i") / 96
    root.minsize(int(620 * scale), int(300 * scale))
    width = int(cfg.get("width", 760 * scale))
    pos = cfg.get("pos", "")
    m = re.match(r"\+(-?\d+)\+(-?\d+)$", pos)
    if m and 0 <= int(m.group(1)) < root.winfo_screenwidth() - 100 and 0 <= int(m.group(2)) < root.winfo_screenheight() - 100:
        root.geometry(f"{width}x{int(470 * scale)}{pos}")
    else:
        root.geometry(f"{width}x{int(470 * scale)}")

    style = ttk.Style(root)
    style.theme_use("clam")

    def apply_styles():
        c = colors
        root.configure(bg=c["bg"])
        style.configure(".", background=c["bg"], foreground=c["ink"], font=("Segoe UI", 10),
                        bordercolor=c["border"], lightcolor=c["edge_light"], darkcolor=c["edge_dark"])
        style.configure("TEntry", fieldbackground=c["field"], insertcolor=c["ink"], padding=5,
                        bordercolor=c["line"], lightcolor=c["line"])
        style.map("TEntry", bordercolor=[("focus", c["accent"])], lightcolor=[("focus", c["accent"])],
                  fieldbackground=[("readonly", c["field"])])
        style.configure("Muted.TLabel", foreground=c["muted"])
        style.configure("TCheckbutton", indicatorbackground=c["field"], indicatorforeground=c["ink"])
        style.map("TCheckbutton", background=[("disabled", c["bg"]), ("active", c["bg"])],
                  foreground=[("disabled", c["text_disabled"])],
                  indicatorbackground=[("disabled", c["btn_disabled"]), ("pressed", c["btn_disabled"])])
        style.configure("Small.TLabel", foreground=c["muted"], font=("Segoe UI", 9))
        style.configure("Ok.TLabel", foreground=c["ok"], font=("Segoe UI", 9))
        style.configure("Err.TLabel", foreground=c["err"], font=("Segoe UI", 9))
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 16))
        style.configure("Section.TLabel", font=("Segoe UI Semibold", 10))
        style.configure("TButton", padding=(12, 5), bordercolor=c["line"])
        style.map("TButton", background=[("disabled", c["btn_disabled"]), ("pressed", c["btn_pressed"]),
                                         ("active", c["btn_active"])],
                  foreground=[("disabled", c["text_disabled"])],
                  lightcolor=[("pressed", c["btn_pressed"])], darkcolor=[("pressed", c["btn_pressed"])])
        style.configure("Accent.TButton", background=BRONZE, foreground="white",
                        font=("Segoe UI Semibold", 10), padding=(18, 7), borderwidth=0, focuscolor="white")
        style.map("Accent.TButton", background=[("disabled", c["start_disabled"]), ("pressed", "#7A5424"),
                                                ("active", "#86592A")],
                  foreground=[("disabled", c["start_text_disabled"])])
        style.configure("Link.TButton", background=c["bg"], foreground=c["muted"], borderwidth=0, padding=(2, 2),
                        font=("Segoe UI", 9, "underline"))
        style.map("Link.TButton", background=[("active", c["bg"])],
                  foreground=[("active", c["accent"]), ("disabled", c["link_disabled"])])
        style.configure("Bronze.Horizontal.TProgressbar", background=BRONZE, troughcolor=c["trough"],
                        bordercolor=c["bg"], lightcolor=BRONZE, darkcolor=BRONZE, thickness=8)
        style.configure("TScrollbar", background=c["btn_active"], troughcolor=c["field"],
                        bordercolor=c["line"], arrowcolor=c["muted"])
        style.map("TScrollbar", background=[("disabled", c["field"]), ("active", c["btn_pressed"])])
        style.configure("Banner.TFrame", background=c["field"], relief="solid", borderwidth=1)
        style.configure("Banner.TLabel", background=c["field"])
        style.configure("BannerOk.TLabel", background=c["field"], foreground=c["ok"], font=("Segoe UI Semibold", 10))
        style.configure("BannerErr.TLabel", background=c["field"], foreground=c["err"], font=("Segoe UI Semibold", 10))
        style.configure("Banner.TButton", padding=(10, 4))

    apply_styles()

    frm = ttk.Frame(root, padding=(22, 18, 22, 14))
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(0, weight=1)

    # --- en-tête
    ttk.Label(frm, text=APP_NAME, style="Title.TLabel").grid(row=0, column=0, sticky="w")
    theme_btn = ttk.Button(frm, style="Link.TButton")
    theme_btn.grid(row=0, column=1, columnspan=2, sticky="e")
    ttk.Label(frm, text="Vidéo YouTube archivée en H.264, sous-titres français et anglais intégrés",
              style="Muted.TLabel").grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 14))

    # --- lien
    ttk.Label(frm, text="Lien de la vidéo", style="Section.TLabel").grid(row=2, column=0, sticky="w")
    PLACEHOLDER = "https://www.youtube.com/watch?v=..."
    url_var = tk.StringVar()
    url_entry = ttk.Entry(frm, textvariable=url_var)
    url_entry.grid(row=3, column=0, sticky="ew", pady=(3, 0))
    paste_btn = ttk.Button(frm, text="Coller")
    paste_btn.grid(row=3, column=1, padx=(8, 0), pady=(3, 0))
    clear_url_btn = ttk.Button(frm, text="Effacer")
    clear_url_btn.grid(row=3, column=2, padx=(8, 0), pady=(3, 0))
    url_hint = ttk.Label(frm, text="Collez le lien d'une vidéo YouTube (Ctrl+V).", style="Small.TLabel")
    url_hint.grid(row=4, column=0, columnspan=3, sticky="w", pady=(3, 10))
    placeholder_on = {"v": False}

    def show_placeholder():
        if not url_var.get():
            placeholder_on["v"] = True
            url_entry.configure(foreground="#9A9FA7")
            url_var.set(PLACEHOLDER)

    def hide_placeholder(_=None):
        if placeholder_on["v"]:
            placeholder_on["v"] = False
            url_var.set("")
            url_entry.configure(foreground=colors["ink"])

    def current_url():
        return "" if placeholder_on["v"] else url_var.get().strip()

    # --- dossier
    ttk.Label(frm, text="Dossier d'archivage", style="Section.TLabel").grid(row=5, column=0, sticky="w")
    out_var = tk.StringVar(value=cfg.get("output", str(Path.home() / "Videos" / "Archives YouTube")))
    out_entry = ttk.Entry(frm, textvariable=out_var, state="readonly")
    out_entry.grid(row=6, column=0, sticky="ew", pady=(3, 10))
    browse_btn = ttk.Button(frm, text="Modifier...")
    browse_btn.grid(row=6, column=1, padx=(8, 0), pady=(3, 10))
    open_root_btn = ttk.Button(frm, text="Ouvrir")
    open_root_btn.grid(row=6, column=2, padx=(8, 0), pady=(3, 10))

    # --- carte graphique
    gpu_var = tk.BooleanVar(value=False)
    gpu_text = tk.StringVar(value="Carte graphique : détection en cours...")
    gpu_chk = ttk.Checkbutton(frm, textvariable=gpu_text, variable=gpu_var, state="disabled")
    gpu_chk.grid(row=7, column=0, columnspan=3, sticky="w")

    # --- actions
    actions = ttk.Frame(frm)
    actions.grid(row=8, column=0, columnspan=3, sticky="ew", pady=(16, 10))
    start_btn = ttk.Button(actions, text="Lancer l'archivage", style="Accent.TButton", state="disabled")
    start_btn.pack(side="left")
    cancel_btn = ttk.Button(actions, text="Annuler")
    ttk.Label(actions, text="Entrée pour lancer · Échap pour annuler", style="Small.TLabel").pack(side="right")

    # --- avancement
    status = ttk.Frame(frm)
    status.grid(row=9, column=0, columnspan=3, sticky="ew")
    status.columnconfigure(0, weight=1)
    step_var = tk.StringVar(value="Prêt.")
    time_var = tk.StringVar(value="")
    ttk.Label(status, textvariable=step_var, style="Muted.TLabel").grid(row=0, column=0, sticky="w")
    ttk.Label(status, textvariable=time_var, style="Small.TLabel").grid(row=0, column=1, sticky="e")
    bar = ttk.Progressbar(status, style="Bronze.Horizontal.TProgressbar", maximum=100)
    bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))

    # --- bandeau de résultat (masqué au départ)
    banner = ttk.Frame(frm, style="Banner.TFrame", padding=(12, 10))
    banner.grid(row=10, column=0, columnspan=3, sticky="ew", pady=(12, 0))
    banner.columnconfigure(0, weight=1)
    banner_title = ttk.Label(banner, style="BannerOk.TLabel")
    banner_title.grid(row=0, column=0, sticky="w")
    banner_msg = ttk.Label(banner, style="Banner.TLabel", wraplength=int(520 * scale), justify="left")
    banner_msg.grid(row=1, column=0, sticky="w", pady=(2, 0))
    banner_btns = ttk.Frame(banner, style="Banner.TFrame", padding=0)
    banner_btns.configure(relief="flat", borderwidth=0)
    banner_btns.grid(row=0, column=1, rowspan=2, sticky="e", padx=(10, 0))
    play_btn = ttk.Button(banner_btns, text="Lire la vidéo", style="Banner.TButton")
    folder_btn = ttk.Button(banner_btns, text="Ouvrir le dossier", style="Banner.TButton")
    banner.grid_remove()

    # --- journal repliable
    footer = ttk.Frame(frm)
    footer.grid(row=11, column=0, columnspan=3, sticky="ew", pady=(12, 0))
    details_btn = ttk.Button(footer, text="Afficher les détails", style="Link.TButton")
    details_btn.pack(side="left")
    clear_log_btn = ttk.Button(footer, text="Effacer les détails", style="Link.TButton")
    upd_btn = ttk.Button(footer, text="Rechercher les mises à jour", style="Link.TButton")
    upd_btn.pack(side="right")

    logbox = ScrolledText(frm, height=10, font=("Consolas", 9), relief="flat",
                          borderwidth=1, highlightthickness=1, state="disabled", wrap="word")
    # la barre de défilement native de Windows ignore les couleurs du thème
    log_scroll = ttk.Scrollbar(logbox.frame, command=logbox.yview)
    log_scroll.pack(side="right", fill="y", before=logbox.vbar)
    logbox.vbar.pack_forget()
    logbox.configure(yscrollcommand=log_scroll.set)
    logbox.grid(row=12, column=0, columnspan=3, sticky="nsew", pady=(6, 0))
    logbox.grid_remove()

    q = queue.Queue()
    state = {"running": False, "busy": False, "folder": None, "video": None, "gpu": None,
             "t0": None, "details": False, "closing": False}
    log_file = CONFIG_DIR / "journal.txt"

    # ---------- utilitaires
    def log(msg):
        q.put(("log", msg))

    def step(text, pct=None):
        q.put(("step", (text, pct)))

    def append(msg):
        logbox.configure(state="normal")
        logbox.insert("end", msg + "\n")
        logbox.see("end")
        logbox.configure(state="disabled")
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
        except Exception:
            pass

    def clear_log():
        """Vide l'affichage ; le fichier journal.txt est conservé."""
        logbox.configure(state="normal")
        logbox.delete("1.0", "end")
        logbox.configure(state="disabled")

    def apply_theme():
        apply_styles()
        logbox.configure(bg=colors["field"], fg=colors["ink"],
                         highlightbackground=colors["line"], highlightcolor=colors["line"])
        if not placeholder_on["v"]:
            url_entry.configure(foreground=colors["ink"])
        theme_btn.configure(text="Mode clair" if cfg.get("dark") else "Mode sombre")
        _dark_title_bar(root, bool(cfg.get("dark")))

    def toggle_theme():
        cfg["dark"] = not cfg.get("dark")
        colors.update(DARK if cfg["dark"] else LIGHT)
        apply_theme()
        save_config(cfg)

    def fit_height():
        root.update_idletasks()
        h = root.winfo_reqheight()
        if state["details"]:
            h = max(h, root.winfo_height())
        root.geometry(f"{root.winfo_width()}x{h}")

    def set_details(show):
        state["details"] = show
        if show:
            logbox.grid()
            frm.rowconfigure(12, weight=1)
            details_btn.configure(text="Masquer les détails")
            clear_log_btn.pack(side="left", padx=(12, 0))
        else:
            logbox.grid_remove()
            frm.rowconfigure(12, weight=0)
            details_btn.configure(text="Afficher les détails")
            clear_log_btn.pack_forget()
        fit_height()

    def show_banner(kind, title, msg="", buttons=()):
        banner_title.configure(text=title, style="BannerOk.TLabel" if kind == "ok" else "BannerErr.TLabel")
        banner_msg.configure(text=msg)
        banner_msg.grid() if msg else banner_msg.grid_remove()
        for b in (play_btn, folder_btn):
            b.pack_forget()
        for b in buttons:
            b.pack(side="left", padx=(6, 0))
        banner.grid()
        fit_height()

    def hide_banner():
        banner.grid_remove()

    def validate(*_):
        url = current_url()
        ok = is_youtube_url(url)
        if not url:
            url_hint.configure(text="Collez le lien d'une vidéo YouTube (Ctrl+V).", style="Small.TLabel")
        elif ok:
            url_hint.configure(text="✓ Lien YouTube valide.", style="Ok.TLabel")
        else:
            url_hint.configure(text="Ce lien ne ressemble pas à une vidéo YouTube.", style="Err.TLabel")
        start_btn.configure(state="normal" if ok and not state["busy"] else "disabled")

    def set_busy(busy, running=False):
        """busy : bouton Lancer indisponible ; running : archivage en cours, champs verrouillés."""
        state["busy"] = busy
        state["running"] = running
        lock = "disabled" if running else "normal"
        for w in (url_entry, paste_btn, clear_url_btn, browse_btn):
            w.configure(state=lock)
        upd_btn.configure(state="disabled" if busy else "normal")
        gpu_ok = bool(state["gpu"] and state["gpu"].get("ok"))
        gpu_chk.configure(state="normal" if (not running and gpu_ok) else "disabled")
        if running:
            cancel_btn.configure(state="normal", text="Annuler")
            cancel_btn.pack(side="left", padx=(8, 0))
        else:
            cancel_btn.pack_forget()
        validate()

    def tick():
        if state["running"] and state["t0"]:
            secs = int(datetime.datetime.now().timestamp() - state["t0"])
            time_var.set(f"Temps écoulé : {secs // 60:02d}:{secs % 60:02d}")
            root.after(1000, tick)

    # ---------- presse-papiers
    def clipboard_text():
        try:
            return root.clipboard_get().strip()
        except tk.TclError:
            return ""

    def paste():
        text = clipboard_text()
        hide_placeholder()
        url_var.set(text)
        url_entry.icursor("end")
        validate()
        if is_youtube_url(text):
            start_btn.focus_set()

    def clear_url():
        state["clip_seen"] = clipboard_text()   # évite que le lien effacé soit aussitôt reproposé
        hide_placeholder()
        url_var.set("")
        url_entry.focus_set()

    def autofill(_=None):
        """Si le champ est vide et qu'un lien YouTube est dans le presse-papiers, le propose directement."""
        if state["busy"] or current_url():
            return
        text = clipboard_text()
        if is_youtube_url(text) and text not in (cfg.get("last_url"), state.get("clip_seen")):
            state["clip_seen"] = text          # proposé une seule fois
            hide_placeholder()
            url_var.set(text)
            validate()
            url_hint.configure(text="✓ Lien repris automatiquement du presse-papiers.", style="Ok.TLabel")

    # ---------- actions
    def worker(url, out, gpu):
        def ask(question):
            ev, box = threading.Event(), {}
            q.put(("ask", (question, ev, box)))
            ev.wait()
            return box.get("answer", False)
        try:
            q.put(("done", run_pipeline(url, Path(out), gpu, log, step, state["gpu"], ask)))
        except PipelineCancelled as e:
            q.put(("cancelled", str(e)))
        except PipelineError as e:
            q.put(("error", str(e)))
        except Exception as e:
            log(traceback.format_exc())
            q.put(("error", f"Erreur inattendue : {e}"))

    def start(_=None):
        url = current_url()
        if state["busy"] or not is_youtube_url(url):
            return
        if not re.match(r"https?://", url, re.I):
            url = "https://" + url
        out = out_var.get().strip()
        try:
            Path(out).mkdir(parents=True, exist_ok=True)
        except OSError:
            show_banner("err", "Dossier d'archivage inaccessible", out)
            return
        cfg.update(output=out, gpu=gpu_var.get(), last_url=url)
        save_config(cfg)
        hide_banner()
        bar["value"] = 0
        state["t0"] = datetime.datetime.now().timestamp()
        set_busy(True, running=True)
        tick()
        append("-" * 60)
        append(f"Début : {url}")
        threading.Thread(target=worker, args=(url, out, gpu_var.get()), daemon=True).start()

    def cancel(_=None):
        if not state["running"] or CANCEL.is_set():
            return
        if messagebox.askyesno(APP_NAME, "Annuler l'archivage en cours ?\n\n"
                               "Les fichiers incomplets seront supprimés.", icon="warning", default="no"):
            step_var.set("Annulation en cours...")
            cancel_btn.configure(state="disabled", text="Annulation...")
            threading.Thread(target=request_cancel, daemon=True).start()

    def browse():
        d = filedialog.askdirectory(initialdir=out_var.get() or str(Path.home()),
                                    title="Choisir le dossier d'archivage")
        if d:
            out_var.set(str(Path(d)))
            cfg["output"] = str(Path(d))
            save_config(cfg)

    def open_path(path):
        if path and Path(path).exists():
            os.startfile(str(path))  # Windows

    def open_root():
        p = Path(out_var.get())
        p.mkdir(parents=True, exist_ok=True)
        open_path(p)

    def updates(force=False):
        set_busy(True)
        step_var.set("Recherche de mises à jour...")

        def job():
            try:
                run_updates(cfg, log, force)
            except Exception as e:
                log(f"Mise à jour interrompue : {e}")
            step("Détection de la carte graphique...")
            try:
                q.put(("gpu", probe_gpu(cfg, log, force)))
            except Exception as e:
                q.put(("gpu", {"ok": False, "reason": f"détection impossible ({e})"}))
            q.put(("updated", force))

        threading.Thread(target=job, daemon=True).start()

    def finish_run():
        if state["t0"]:
            secs = int(datetime.datetime.now().timestamp() - state["t0"])
            time_var.set(f"Durée totale : {secs // 60:02d}:{secs % 60:02d}")
        state["t0"] = None
        set_busy(False)
        root.title(APP_NAME)
        root.bell()
        _flash_taskbar(root)

    # ---------- boucle d'événements
    def poll():
        try:
            while True:
                kind, data = q.get_nowait()
                if kind == "log":
                    append(data)
                elif kind == "step":
                    text, pct = data
                    if not CANCEL.is_set():
                        step_var.set(text)
                    if pct is not None:
                        bar["value"] = pct
                        if state["running"]:
                            root.title(f"{int(pct)} % · {APP_NAME}")
                elif kind == "ask":
                    question, ev, box = data
                    box["answer"] = messagebox.askyesno(APP_NAME, question, icon="question", default="no")
                    ev.set()
                elif kind == "gpu":
                    state["gpu"] = data
                    model = choose_model(data)[0]
                    if data.get("ok"):
                        go = round(data.get("vram_mb", 0) / 1024)
                        gpu_text.set(f"Utiliser la carte graphique {data['name']} ({go} Go) : Whisper {model}")
                        gpu_var.set(cfg.get("gpu", True))
                        append(f"Carte graphique prête : {data['name']} ({go} Go), modèle {model}.")
                    else:
                        gpu_text.set(f"Carte graphique indisponible ({data.get('reason', '?')}) : "
                                     "processeur, Whisper small.en")
                        gpu_var.set(False)
                        append(f"Carte graphique non utilisée : {data.get('reason', '?')}.")
                elif kind == "updated":
                    set_busy(False)
                    step_var.set("Prêt.")
                    if data:
                        show_banner("ok", "Vérification terminée",
                                    "Les détails des mises à jour figurent dans le journal.")
                    autofill()
                elif kind == "done":
                    state["folder"], state["video"] = data["folder"], data["video"]
                    bar["value"] = 100
                    step_var.set("Terminé.")
                    finish_run()
                    placeholder_on["v"] = False
                    url_var.set("")
                    show_placeholder()
                    validate()
                    show_banner("ok", "✓ Archivage terminé", data["title"], (play_btn, folder_btn))
                    play_btn.focus_set()
                elif kind == "cancelled":
                    bar["value"] = 0
                    finish_run()
                    if data == "deja_archivee":
                        step_var.set("Prêt.")
                        show_banner("ok", "Rien n'a été modifié", "Cette vidéo était déjà archivée.")
                    else:
                        step_var.set("Archivage annulé.")
                        show_banner("err", "Archivage annulé", "Aucun fichier incomplet n'a été conservé.")
                    if state["closing"]:
                        close_now()
                        return
                elif kind == "error":
                    step_var.set("Échec.")
                    bar["value"] = 0
                    finish_run()
                    append("ÉCHEC : " + data)
                    first, _, rest = data.partition("\n")
                    show_banner("err", "L'archivage a échoué", first[:300] + (("\n" + rest) if rest else ""))
                    if not state["details"]:
                        set_details(True)
        except queue.Empty:
            pass
        root.after(120, poll)

    def close_now():
        if state.get("closed"):
            return
        state["closed"] = True
        cfg["width"] = root.winfo_width()
        cfg["pos"] = f"+{root.winfo_x()}+{root.winfo_y()}"
        save_config(cfg)
        root.destroy()

    def on_close():
        if state["running"]:
            if not messagebox.askyesno(APP_NAME, "Un archivage est en cours.\n\n"
                                       "Il sera interrompu et les fichiers incomplets supprimés. Quitter quand même ?",
                                       icon="warning", default="no"):
                return
            state["closing"] = True
            step_var.set("Arrêt en cours...")
            threading.Thread(target=request_cancel, daemon=True).start()
            root.after(15000, close_now)     # sécurité si l'arrêt tarde
            return
        if messagebox.askyesno(APP_NAME, "Quitter l'Archiveur YouTube FR ?", icon="question", default="yes"):
            close_now()

    # ---------- liaisons
    theme_btn.configure(command=toggle_theme)
    paste_btn.configure(command=paste)
    clear_url_btn.configure(command=clear_url)
    browse_btn.configure(command=browse)
    open_root_btn.configure(command=open_root)
    start_btn.configure(command=start)
    cancel_btn.configure(command=cancel)
    play_btn.configure(command=lambda: open_path(state["video"]))
    folder_btn.configure(command=lambda: open_path(state["folder"]))
    details_btn.configure(command=lambda: set_details(not state["details"]))
    clear_log_btn.configure(command=clear_log)
    upd_btn.configure(command=lambda: updates(force=True))
    url_var.trace_add("write", validate)
    url_entry.bind("<FocusIn>", hide_placeholder)
    url_entry.bind("<FocusOut>", lambda e: show_placeholder())
    root.bind("<Return>", start)
    root.bind("<Escape>", cancel)
    root.bind("<FocusIn>", autofill)
    root.protocol("WM_DELETE_WINDOW", on_close)

    missing = check_prerequisites()
    if missing:
        append("Composants manquants : " + ", ".join(missing))
        show_banner("err", "Installation incomplète",
                    "Composants manquants : " + ", ".join(missing) + ". Relancez installer.bat.")
    else:
        append("Tous les composants sont présents.")
    show_placeholder()
    poll()
    fit_height()
    apply_theme()
    updates(force=False)   # n'agit que si la dernière vérification est assez ancienne
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--probe-cuda":
        _child_probe()
    elif len(sys.argv) > 4 and sys.argv[1] == "--transcribe-gpu":
        _child_transcribe(*sys.argv[2:5])
    else:
        main_gui()
