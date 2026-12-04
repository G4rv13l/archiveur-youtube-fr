# Archiveur YouTube FR

Outil Windows (Python, PySide6) qui archive une vidéo YouTube avec des sous-titres français.
Code : `ytfr.pyw` (point d'entrée), `ytfr_core.py` (moteur), `ytfr_gui.py` (interface),
`ytfr_deps.py` (emplacements et mise à jour des outils externes). Textes et messages en français.

## Dépendances et isolement

Beaucoup d'utilisateurs ont déjà des installations Python (conda, venv, torch avec CUDA). L'outil ne
doit rien perturber sur la machine et ne doit pas être perturbé par l'environnement de l'utilisateur.
Ces règles s'appliquent à toute modification :

- **Un seul dossier** : tout ce que l'outil installe ou écrit va dans `%LOCALAPPDATA%\ArchiveurYouTubeFR`
  (`bin\` outils, `cache\` caches, `python\` Python géré par uv, `venv\` paquets, `app\` code, plus
  `config.json`, `historique.json`, `journal.txt`). Supprimer ce dossier et le raccourci du bureau doit
  suffire à tout désinstaller. Pas de cache hors de `cache\` (yt-dlp, Deno, uv, Whisper, Hugging Face).
- **Jamais de winget**, jamais d'installation de Python ni de paquet pip global, jamais de `python` ou de
  `pip` sans chemin explicite. Python et les paquets passent par `bin\uv.exe` avec `UV_NO_CONFIG=1`,
  `--no-registry`, `--no-bin` et `UV_MANAGED_PYTHON=1` (voir `installer.ps1`).
- **Jamais de modification** du PATH utilisateur ou machine, du registre, ni de la politique d'exécution
  PowerShell (`-ExecutionPolicy Bypass` sur la ligne de commande seulement). Aucun droit administrateur.
  Modifier `os.environ` du processus de l'outil reste permis (ex. DLL CUDA).
- **Versions épinglées et SHA-256** :
  - `deps.json` est la seule source de vérité pour yt-dlp, Deno, ffmpeg et uv : version, URL de release
    versionnée, sha256, fichiers à extraire. Jamais de « latest » sans vérification.
  - Les paquets Python sont fixés par `pyproject.toml` + `uv.lock` (hashes) ; installation avec `uv sync --locked`.
    Après une modification de `pyproject.toml`, régénérer `uv.lock` avec `bin\uv.exe lock` (avec `UV_NO_CONFIG=1`).
  - Ne jamais inventer une version ou un hash : télécharger le fichier, calculer le SHA-256 et le comparer
    aux sommes publiées par l'éditeur (`SHA2-256SUMS` pour yt-dlp, `.sha256sum` pour Deno, `.sha256` de
    gyan.dev pour FFmpeg, `.sha256` pour uv). Si ce n'est pas vérifiable, laisser un marqueur explicite.
  - Les modèles Whisper sont décrits dans la section `models` de `deps.json` (dépôt Hugging Face, commit de
    40 caractères, taille et sha256 de chaque fichier). Pour la vérification, comparer le SHA-256 LFS publié
    (`model.bin`) ou l'empreinte git publiée (petits fichiers) via l'API `https://huggingface.co/api/models/<dépôt>/revision/<commit>`.
    Seul `ytfr_deps.ensure_model()` les télécharge (une connexion, reprise, vérification) dans
    `cache\whisper\<modèle>` ; faster-whisper les charge par leur chemin avec `HF_HUB_OFFLINE=1` et n'accède
    jamais au réseau. Le choix du modèle passe uniquement par `choose_model()`, y compris dans l'installateur
    (`ytfr_core.py --preparer-modeles`).
  - Les sources autorisées sont listées deux fois, à garder identiques : `ALLOWED_PREFIXES` dans
    `ytfr_deps.py` et `$AllowedPrefixes` dans `scripts/install-deps.ps1`.
- **Appels aux outils** : toujours par chemin complet (`ytfr_deps.YTDLP`, `FFMPEG`, `FFPROBE`, `DENO`), avec
  une liste d'arguments, jamais `shell=True` ni une chaîne construite à partir d'une entrée utilisateur.
  yt-dlp passe toujours par `ytdlp_cmd()` (`--ignore-config`, `--no-plugin-dirs`, `--cache-dir`,
  `--ffmpeg-location`, `--js-runtimes deno:<chemin>`) et l'environnement `ytfr_deps.tool_env()` (`DENO_DIR`).
  Les URL sont validées par `checked_url()` (http/https) et placées après `--`. **Jamais `yt-dlp -U`.**
- **Mises à jour des outils** : uniquement par `ytfr_deps.check_for_updates()` (deps.json de la branche main,
  une fois par jour au plus, désactivable dans Paramètres). Elle ne lève jamais d'exception et ne tourne jamais
  pendant qu'un outil est utilisé (`ytfr_deps.GATE`) : tout appel à un outil de `bin` passe par `GATE.use()`.
- **Veille yt-dlp** : `.github/workflows/maj-yt-dlp.yml` (chaque jour) lance `scripts/update_ytdlp_pin.py`, qui retient
  la version stable publiée depuis au moins 7 jours, vérifie le SHA-256 contre `SHA2-256SUMS` et l'empreinte GitHub,
  puis ouvre une issue contenant la modification de l'entrée yt-dlp de `deps.json` (le workflow ne modifie
  jamais le dépôt). Actions épinglées par SHA de commit.
- **Processus Python enfants** : lancés avec `-I` et `ytfr_deps.python_env()` (ni `PYTHONPATH` ni site-packages
  de l'utilisateur). Le raccourci lance `venv\Scripts\pythonw.exe -I app\ytfr.pyw`.
- **Prérequis de l'utilisateur** : Claude Code, installé par l'utilisateur lui-même ; l'outil le cherche dans
  `~\.local\bin\claude.exe`, `%APPDATA%\npm\claude.cmd`, puis le PATH, sans jamais l'installer.
- **Scripts PowerShell** : compatibles Windows PowerShell 5.1, enregistrés en UTF-8 **avec BOM** et fins de
  ligne CRLF (sans BOM, PowerShell 5.1 lit mal les accents). Les fichiers JSON écrits par PowerShell 5.1 ont
  un BOM : les lire en `utf-8-sig`.
