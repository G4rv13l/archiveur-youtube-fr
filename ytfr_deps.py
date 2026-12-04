# -*- coding: utf-8 -*-
"""
Archiveur YouTube FR : emplacements et mise à jour des outils externes.

Tout ce que l'outil installe vit dans %LOCALAPPDATA%\\ArchiveurYouTubeFR :
  bin\\       yt-dlp.exe, deno.exe, ffmpeg.exe, ffprobe.exe, uv.exe, versions.json
  cache\\     caches de yt-dlp, Deno et uv ; modèles Whisper dans cache\\whisper\\<modèle>
  python\\    Python géré par uv (jamais inscrit dans le registre ni ajouté au PATH)
  venv\\      environnement Python de l'outil
  app\\       code de l'outil
Supprimer ce dossier (et le raccourci du bureau) désinstalle tout.

Les outils sont décrits par deps.json (version, adresse, SHA-256). La vérification
des mises à jour lit le deps.json de la branche main du dépôt au plus une fois par
jour, ne télécharge que les composants modifiés, vérifie leur SHA-256, prépare un
nouveau dossier bin complet puis le substitue à l'ancien d'un seul coup.
Elle ne lève jamais d'exception : en cas d'échec, les outils en place restent utilisés.

Les modèles Whisper sont eux aussi décrits par deps.json (section « models » : dépôt Hugging Face,
commit, taille et SHA-256 de chaque fichier). ensure_model() les télécharge par une seule connexion,
reprend au point d'arrêt (même d'un lancement à l'autre), se reconnecte si le débit s'effondre et
vérifie chaque fichier avant de l'utiliser.
"""

import contextlib
import hashlib
import http.client
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

APP_DIR = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "ArchiveurYouTubeFR"
BIN = APP_DIR / "bin"
CACHE = APP_DIR / "cache"
YTDLP = BIN / "yt-dlp.exe"
FFMPEG = BIN / "ffmpeg.exe"
FFPROBE = BIN / "ffprobe.exe"
DENO = BIN / "deno.exe"
VERSIONS_FILE = BIN / "versions.json"
WHISPER_DIR = CACHE / "whisper"
LOCAL_MANIFEST = Path(__file__).resolve().parent / "deps.json"     # deps.json livré avec l'outil
CHECK_FILE = APP_DIR / "derniere-verification-maj.txt"

MANIFEST_URL = "https://raw.githubusercontent.com/G4rv13l/archiveur-youtube-fr/main/deps.json"
MANIFEST_TIMEOUT = 5         # secondes : hors ligne, le démarrage n'est pas retardé
DOWNLOAD_TIMEOUT = 30        # secondes sans données avant abandon d'un téléchargement
CHECK_INTERVAL = 24 * 3600   # au plus une vérification par jour

COMPONENTS = ("yt-dlp", "deno", "ffmpeg", "uv")
# Sources autorisées : une adresse de deps.json qui n'y figure pas est refusée.
# Même liste dans scripts/install-deps.ps1 ($AllowedPrefixes).
ALLOWED_PREFIXES = {
    "yt-dlp": "https://github.com/yt-dlp/yt-dlp/releases/download/",
    "deno": "https://github.com/denoland/deno/releases/download/",
    "ffmpeg": "https://github.com/GyanD/codexffmpeg/releases/download/",
    "uv": "https://github.com/astral-sh/uv/releases/download/",
}
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]*$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*\.exe$")


# ---------------------------------------------------------------- accès exclusif à bin
class _BinGate:
    """Windows verrouille un exécutable en cours d'utilisation : la mise à jour attend
    que plus aucun outil ne tourne, et aucun outil ne démarre pendant la mise à jour."""

    def __init__(self):
        self._cond = threading.Condition()
        self._users = 0
        self._updating = False

    @contextlib.contextmanager
    def use(self):
        with self._cond:
            while self._updating:
                self._cond.wait()
            self._users += 1
        try:
            yield
        finally:
            with self._cond:
                self._users -= 1
                self._cond.notify_all()

    @contextlib.contextmanager
    def exclusive(self):
        with self._cond:
            while self._updating:
                self._cond.wait()
            self._updating = True
            while self._users:
                self._cond.wait()
        try:
            yield
        finally:
            with self._cond:
                self._updating = False
                self._cond.notify_all()


GATE = _BinGate()


# ---------------------------------------------------------------- environnement des sous-processus
def tool_env(extra=None):
    """Environnement des outils externes : caches dans le dossier de l'outil, rien hérité de Python."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    env.update({
        "PYTHONUTF8": "1",                  # yt-dlp.exe est un programme Python : sortie en UTF-8
        "PYTHONIOENCODING": "utf-8",
        "DENO_DIR": str(CACHE / "deno"),
        "DENO_NO_UPDATE_CHECK": "1",
    })
    if extra:
        env.update(extra)
    return env


def python_env():
    """Environnement des processus Python enfants (lancés en plus avec -I)."""
    env = tool_env()
    env.pop("DENO_DIR", None)
    env.pop("DENO_NO_UPDATE_CHECK", None)
    env["PYTHONNOUSERSITE"] = "1"
    return env


# ---------------------------------------------------------------- versions installées
def read_installed():
    """Contenu de bin\\versions.json (écrit avec BOM par PowerShell 5.1, d'où utf-8-sig)."""
    try:
        data = json.loads(VERSIONS_FILE.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def installed_version(name):
    entry = read_installed().get(name)
    return entry.get("version", "?") if isinstance(entry, dict) else "?"


def missing_tools():
    return [p.name for p in (YTDLP, FFMPEG, FFPROBE, DENO) if not p.is_file()]


def last_check_time():
    try:
        return float(CHECK_FILE.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def check_due():
    last = last_check_time()
    return last is None or not (0 <= time.time() - last < CHECK_INTERVAL)


# ---------------------------------------------------------------- manifeste
def validate_manifest(deps):
    """Renvoie {nom: composant} ; lève ValueError si le manifeste est incomplet ou suspect."""
    if not isinstance(deps, dict) or deps.get("schema") != 1:
        raise ValueError("schéma de deps.json non pris en charge")
    comps = deps.get("components")
    if not isinstance(comps, dict):
        raise ValueError("deps.json sans composants")
    out = {}
    for name in COMPONENTS:
        c = comps.get(name)
        if not isinstance(c, dict):
            raise ValueError(f"composant {name} absent")
        if not _VERSION_RE.match(str(c.get("version", ""))):
            raise ValueError(f"version invalide pour {name}")
        if not _SHA_RE.match(str(c.get("sha256", ""))):
            raise ValueError(f"SHA-256 invalide pour {name}")
        if not str(c.get("url", "")).startswith(ALLOWED_PREFIXES[name]):
            raise ValueError(f"adresse non autorisée pour {name} : {c.get('url')}")
        if c.get("archive") not in ("none", "zip"):
            raise ValueError(f"type d'archive inconnu pour {name}")
        files = c.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError(f"aucun fichier listé pour {name}")
        for f in files:
            path, fname = str(f.get("path", "")), str(f.get("name", ""))
            if not _NAME_RE.match(fname):
                raise ValueError(f"nom de fichier invalide : {fname}")
            parts = re.split(r"[\\/]", path)
            if not path or ".." in parts or re.match(r"^([A-Za-z]:|[\\/])", path):
                raise ValueError(f"chemin d'archive invalide : {path}")
        out[name] = c
    return out


def _changed(name, comp, installed):
    old = installed.get(name)
    if not isinstance(old, dict) or old.get("version") != comp["version"] or old.get("sha256") != comp["sha256"]:
        return True
    files = old.get("files") or {}
    return any(not (BIN / f["name"]).is_file() or f["name"] not in files for f in comp["files"])


# ---------------------------------------------------------------- téléchargement et vérification
def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "ArchiveurYouTubeFR"})
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as r, open(dest, "wb") as out:
        for block in iter(lambda: r.read(1 << 20), b""):
            h.update(block)
            out.write(block)
    return h.hexdigest()


def _install_component(name, comp, stage, tmp, log):
    log(f"  Téléchargement de {name} {comp['version']}…")
    download = tmp / f"{name}-download"
    actual = _download(comp["url"], download)
    if actual != comp["sha256"]:
        raise ValueError(f"SHA-256 incorrect pour {name} (attendu {comp['sha256']}, obtenu {actual})")
    hashes = {}
    if comp["archive"] == "none":
        name0 = comp["files"][0]["name"]
        shutil.copyfile(download, stage / name0)
        hashes[name0] = actual
    else:
        with zipfile.ZipFile(download) as z:
            entries = {i.filename.replace("\\", "/"): i for i in z.infolist()}
            for f in comp["files"]:
                info = entries.get(f["path"].replace("\\", "/"))
                if info is None:
                    raise ValueError(f"{f['path']} introuvable dans l'archive de {name}")
                with z.open(info) as src, open(stage / f["name"], "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                hashes[f["name"]] = _sha256(stage / f["name"])
    return hashes


# ---------------------------------------------------------------- bascule du dossier bin
def _repair_previous_run():
    """Un remplacement interrompu a pu laisser bin absent et bin.old-* présent."""
    if not APP_DIR.is_dir():
        return
    olds = sorted(APP_DIR.glob("bin.old-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not BIN.exists() and olds:
        olds[0].rename(BIN)
        olds = olds[1:]
    for d in olds + list(APP_DIR.glob("bin.new-*")) + list(APP_DIR.glob("tmp-*")):
        shutil.rmtree(d, ignore_errors=True)


def _swap(stage, backup):
    had_bin = BIN.exists()
    try:
        if had_bin:
            BIN.rename(backup)
        stage.rename(BIN)
    except OSError:
        if not BIN.exists() and backup.exists():
            backup.rename(BIN)
        raise


def _apply(comps, changed, log):
    tag = uuid.uuid4().hex[:8]
    stage, tmp, backup = APP_DIR / f"bin.new-{tag}", APP_DIR / f"tmp-{tag}", APP_DIR / f"bin.old-{tag}"
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        _repair_previous_run()
        # copie complète de bin, puis remplacement des seuls composants modifiés
        if BIN.is_dir():
            shutil.copytree(BIN, stage)
        else:
            stage.mkdir()
        tmp.mkdir()
        versions = read_installed()
        for name in changed:
            comp = comps[name]
            for f in (versions.get(name) or {}).get("files") or {}:
                if _NAME_RE.match(f):
                    (stage / f).unlink(missing_ok=True)
            hashes = _install_component(name, comp, stage, tmp, log)
            versions[name] = {"version": comp["version"], "sha256": comp["sha256"],
                              "url": comp["url"], "files": hashes}
        (stage / "versions.json").write_text(json.dumps(versions, indent=2), encoding="utf-8")
        _swap(stage, backup)
    finally:
        for d in (tmp, stage):
            shutil.rmtree(d, ignore_errors=True)
        if BIN.exists():                       # la sauvegarde n'est supprimée que si bin est en place
            shutil.rmtree(backup, ignore_errors=True)


# ---------------------------------------------------------------- point d'entrée
def check_for_updates(log, force=False):
    """Vérifie et installe les nouvelles versions des outils. Renvoie True si les outils sont à jour.
    Ne lève jamais d'exception ; à appeler quand aucun outil n'est en cours d'utilisation."""
    try:
        if not force and not check_due():
            return True
        APP_DIR.mkdir(parents=True, exist_ok=True)
        CHECK_FILE.write_text(str(time.time()), encoding="ascii")
        req = urllib.request.Request(MANIFEST_URL, headers={"User-Agent": "ArchiveurYouTubeFR",
                                                            "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=MANIFEST_TIMEOUT) as r:
            comps = validate_manifest(json.loads(r.read(1 << 20).decode("utf-8-sig")))
        installed = read_installed()
        changed = [n for n in COMPONENTS if _changed(n, comps[n], installed)]
        if not changed:
            log("Outils à jour : " + ", ".join(f"{n} {comps[n]['version']}" for n in COMPONENTS) + ".")
            return True
        log("Mise à jour des outils : " + ", ".join(
            f"{n} {installed.get(n, {}).get('version', '—')} → {comps[n]['version']}" for n in changed) + ".")
        with GATE.exclusive():
            _apply(comps, changed, log)
        log("Outils mis à jour.")
        return True
    except Exception as e:     # hors ligne, manifeste invalide, fichier verrouillé... : on garde l'existant
        log(f"Vérification des mises à jour impossible, les outils actuels restent utilisés ({e}).")
        return False


# ---------------------------------------------------------------- modèles Whisper
MODEL_URL_PREFIX = "https://huggingface.co/"
MODEL_CHUNK = 1 << 20            # lecture par blocs de 1 Mo
MODEL_READ_TIMEOUT = 30          # secondes sans aucune donnée : nouvelle connexion
MODEL_SLOW_WINDOW = 20           # secondes d'observation du débit
MODEL_SLOW_RATE = 256 * 1024     # sous 256 Ko/s sur cette fenêtre : nouvelle connexion (souvent plus rapide)
MODEL_MAX_IDLE = 300             # 5 minutes sans aucune donnée reçue : abandon
MODEL_MARKER = ".verifie"        # contient le commit du modèle une fois tous les fichiers vérifiés
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_REV_RE = re.compile(r"^[0-9a-f]{40}$")
_FILE_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$")


class ModelDownloadError(Exception):
    """Téléchargement ou vérification d'un modèle impossible (message lisible)."""


class _SlowConnection(Exception):
    pass


def model_specs():
    """Modèles décrits dans le deps.json livré avec l'outil, après validation."""
    deps = json.loads(LOCAL_MANIFEST.read_text(encoding="utf-8-sig"))
    models = deps.get("models")
    if not isinstance(models, dict) or not models:
        raise ValueError("deps.json sans modèles Whisper")
    for name, m in models.items():
        if not _FILE_RE.match(name):
            raise ValueError(f"nom de modèle invalide : {name}")
        if not _REPO_RE.match(str(m.get("repo", ""))) or not _REV_RE.match(str(m.get("revision", ""))):
            raise ValueError(f"dépôt ou commit invalide pour le modèle {name}")
        files = m.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError(f"aucun fichier pour le modèle {name}")
        for f in files:
            if not _FILE_RE.match(str(f.get("name", ""))) or not _SHA_RE.match(str(f.get("sha256", ""))) \
                    or not isinstance(f.get("size"), int) or f["size"] <= 0:
                raise ValueError(f"fichier invalide pour le modèle {name} : {f.get('name')}")
    return models


def model_dir(name):
    return WHISPER_DIR / name


def model_ready(name):
    """Vrai si tous les fichiers du modèle ont été téléchargés et vérifiés pour le commit attendu."""
    try:
        spec = model_specs()[name]
        d = model_dir(name)
        if (d / MODEL_MARKER).read_text(encoding="ascii").strip() != spec["revision"]:
            return False
        return all((d / f["name"]).is_file() and (d / f["name"]).stat().st_size == f["size"] for f in spec["files"])
    except (OSError, ValueError, KeyError):
        return False


def model_size(name):
    return sum(f["size"] for f in model_specs()[name]["files"])


def cleanup_legacy_whisper_cache():
    """Version 2.1 initiale : modèles dans le cache Hugging Face (models--*), parfois avec des fichiers
    partiels orphelins. Les modèles vivent désormais dans cache\\whisper\\<modèle>."""
    for p in list(WHISPER_DIR.glob("models--*")) + [WHISPER_DIR / ".locks"]:
        shutil.rmtree(p, ignore_errors=True)
    with contextlib.suppress(OSError):
        (WHISPER_DIR / "CACHEDIR.TAG").unlink()


def _file_sha256(path):
    return _sha256(path)


def _download_model_file(url, part, size, on_bytes, note, cancel):
    """Télécharge url dans part (reprise possible) jusqu'à size octets."""
    pos = part.stat().st_size if part.exists() else 0
    if pos > size:
        part.unlink()
        pos = 0
    last_data = time.monotonic()
    while pos < size:
        if cancel:
            cancel()
        headers = {"User-Agent": "ArchiveurYouTubeFR"}
        if pos:
            headers["Range"] = f"bytes={pos}-"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=MODEL_READ_TIMEOUT) as r:
                if pos and r.status != 206:           # le serveur ignore la reprise : on repart de zéro
                    on_bytes(-pos)
                    pos = 0
                with open(part, "ab" if pos else "wb") as out:
                    win_start, win_bytes = time.monotonic(), 0
                    while pos < size:
                        if cancel:
                            cancel()
                        block = r.read(MODEL_CHUNK)
                        if not block:
                            break
                        out.write(block)
                        pos += len(block)
                        win_bytes += len(block)
                        last_data = time.monotonic()
                        on_bytes(len(block))
                        elapsed = last_data - win_start
                        if elapsed >= MODEL_SLOW_WINDOW:
                            if win_bytes / elapsed < MODEL_SLOW_RATE and size - pos > 4 * MODEL_SLOW_RATE:
                                raise _SlowConnection()
                            win_start, win_bytes = last_data, 0
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code not in (408, 429):
                raise ModelDownloadError(f"le serveur refuse le fichier (HTTP {e.code})")
            note(f"serveur indisponible (HTTP {e.code}), nouvel essai…")
        except _SlowConnection:
            note("connexion lente, reconnexion…")
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError, OSError) as e:
            if isinstance(e, PermissionError):
                raise
            note("connexion interrompue, reprise…")
        if pos < size:
            if time.monotonic() - last_data > MODEL_MAX_IDLE:
                raise ModelDownloadError("aucune donnée reçue depuis 5 minutes")
            time.sleep(2)


def ensure_model(name, log=lambda m: None, progress=None, cancel=None):
    """Télécharge et vérifie le modèle s'il manque ; renvoie son dossier (chargeable par faster-whisper).
    progress(fait, total, octets_par_seconde, note) ; cancel() lève une exception pour interrompre.
    Lève ModelDownloadError si le téléchargement échoue."""
    try:
        spec = model_specs()[name]
    except (OSError, ValueError, KeyError) as e:
        raise ModelDownloadError(f"modèle {name} non décrit dans deps.json ({e})")
    d = model_dir(name)
    if model_ready(name):
        return d
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        (d / MODEL_MARKER).unlink()
    total = sum(f["size"] for f in spec["files"])
    state = {"done": 0, "t": time.monotonic(), "ref_done": 0, "ref_t": time.monotonic(), "speed": 0.0}

    def report(note=None):
        if progress:
            progress(state["done"], total, state["speed"], note)

    def on_bytes(n):
        state["done"] += n
        now = time.monotonic()
        if now - state["ref_t"] >= 2:                          # débit mesuré sur environ 2 secondes
            inst = (state["done"] - state["ref_done"]) / (now - state["ref_t"])
            state["speed"] = inst if not state["speed"] else 0.5 * state["speed"] + 0.5 * inst
            state["ref_done"], state["ref_t"] = state["done"], now
        if now - state["t"] >= 0.5:
            state["t"] = now
            report()

    def note(msg):
        state["speed"] = 0.0
        state["ref_done"], state["ref_t"] = state["done"], time.monotonic()
        report(msg)

    size = f"{total / 1048576:,.0f}".replace(",", " ")
    log(f"Modèle Whisper {name} : {size} Mo à télécharger depuis Hugging Face ({spec['repo']}).")
    for f in spec["files"]:
        final = d / f["name"]
        if final.is_file() and final.stat().st_size == f["size"]:
            state["done"] += f["size"]                           # déjà vérifié lors d'un lancement précédent
            continue
        part = d / (f["name"] + ".partiel")
        if part.exists():
            state["done"] += min(part.stat().st_size, f["size"])
            state["ref_done"] = state["done"]
        url = f"{MODEL_URL_PREFIX}{spec['repo']}/resolve/{spec['revision']}/{f['name']}"
        _download_model_file(url, part, f["size"], on_bytes, note, cancel)
        actual = _file_sha256(part)
        if actual != f["sha256"]:
            part.unlink(missing_ok=True)
            raise ModelDownloadError(f"empreinte SHA-256 incorrecte pour {f['name']} : fichier supprimé")
        os.replace(part, final)
    (d / MODEL_MARKER).write_text(spec["revision"], encoding="ascii")
    state["done"] = total
    report()
    return d


# ---------------------------------------------------------------- reprise des anciens réglages
OLD_CONFIG_DIR = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")) / "ArchiveurYouTubeFR"


def migrate_old_config():
    """Versions 2.0 et antérieures : réglages, historique et journal dans %APPDATA%."""
    try:
        if not OLD_CONFIG_DIR.is_dir() or OLD_CONFIG_DIR.resolve() == APP_DIR.resolve():
            return
        APP_DIR.mkdir(parents=True, exist_ok=True)
        for name in ("config.json", "historique.json", "journal.txt"):
            src, dst = OLD_CONFIG_DIR / name, APP_DIR / name
            if src.is_file() and not dst.exists():
                shutil.move(str(src), str(dst))
        if not any(OLD_CONFIG_DIR.iterdir()):
            OLD_CONFIG_DIR.rmdir()
    except OSError:
        pass
