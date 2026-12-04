# Archiveur YouTube FR

Outil Windows qui transforme une vidéo YouTube en archive personnelle sous-titrée en français : il suffit de coller le lien.

<img width="1000" height="780" alt="image" src="https://github.com/user-attachments/assets/8d1bcdf2-d2ab-469d-b052-efba978ba840" />

## Ce que fait l'outil

À partir d'un lien YouTube, l'outil crée un dossier contenant :

- la vidéo en **MP4 H.264** avec deux pistes de sous-titres intégrées : **français** (activée par défaut) et **anglais** ;
- une copie de la piste audio en **WAV** ;
- les sous-titres au format **SRT** (sous-dossier `srt`) ;
- un fichier `infos.txt` : chaîne, date de publication, lien d'origine, méthode utilisée.

Pour économiser le calcul, il choisit le chemin le plus court :

1. sous-titres français rédigés à la main sur YouTube : utilisés tels quels ;
2. sinon, sous-titres anglais rédigés à la main : traduits en français ;
3. sinon : transcription de l'audio avec Whisper, puis traduction.

Les sous-titres générés automatiquement par YouTube sont ignorés.

## Prérequis

- Windows 10 ou 11 (64 bits)
- [Claude Code](https://claude.com/claude-code), installé par vous-même, avec un abonnement Claude (Pro ou Max) pour la traduction. Après l'avoir installé, ouvrez un terminal et tapez `claude` une fois pour vous connecter.
- Facultatif : une carte graphique NVIDIA pour accélérer la transcription
- Environ 2 Go d'espace disque, ou 6 Go avec une carte NVIDIA (bibliothèques CUDA et modèle Whisper plus précis)

## Installation

1. Téléchargez le fichier zip de la dernière version dans Releases et décompressez-le.
2. Double-cliquez sur `installer.bat`. Il installe, dans un dossier réservé à l'outil, ses propres yt-dlp, ffmpeg, Deno et Python, puis les paquets de l'interface et de la transcription, et crée un raccourci sur le bureau.
3. À la fin, si Claude Code est présent, il s'ouvre : connectez-vous à votre compte Claude, puis tapez `/exit`.

Le dossier décompressé peut ensuite être supprimé : l'outil est copié dans son dossier d'installation.

L'installation ne demande aucun droit administrateur et ne modifie rien d'autre sur votre ordinateur : ni le PATH, ni le registre, ni la politique d'exécution de PowerShell, ni les installations Python existantes (projets IA, conda, venv…). Chaque fichier téléchargé est vérifié par son empreinte SHA-256 : les versions de yt-dlp, Deno, ffmpeg et uv sont fixées dans `deps.json`, celles des paquets Python dans `uv.lock`.

Mise à jour depuis une version précédente : décompressez la nouvelle version, puis relancez `installer.bat`. Les réglages, l'historique et le journal sont repris automatiquement depuis l'ancien emplacement (`%APPDATA%\ArchiveurYouTubeFR`). La version 2.0 avait installé Python 3.12, ffmpeg et Deno avec winget : ils ne sont plus utilisés par l'outil et n'ont pas été modifiés. Vous pouvez les garder ou les désinstaller vous-même s'ils ne servent à rien d'autre.

### Emplacement des fichiers

Tout ce que l'outil installe se trouve dans `%LOCALAPPDATA%\ArchiveurYouTubeFR` (collez ce chemin dans l'Explorateur de fichiers) :

| Dossier ou fichier | Contenu |
|---|---|
| `app` | Code de l'outil |
| `bin` | yt-dlp, ffmpeg, ffprobe, Deno et uv, avec `versions.json` (versions installées) |
| `python`, `venv` | Python privé de l'outil et ses paquets |
| `cache` | Caches de yt-dlp, Deno et uv ; modèles Whisper dans `cache\whisper` |
| `config.json`, `historique.json`, `journal.txt` | Réglages, historique et journal |

Les vidéos archivées restent dans le dossier d'archivage choisi dans les Paramètres (par défaut `Vidéos\Archives YouTube`).

### Désinstallation

1. Fermez l'Archiveur YouTube FR.
2. Supprimez le dossier `%LOCALAPPDATA%\ArchiveurYouTubeFR`.
3. Supprimez le raccourci « Archiveur YouTube FR » du bureau.

Rien d'autre n'a été installé. Vos vidéos archivées ne sont pas supprimées.

## Utilisation

1. Copiez le lien de la vidéo YouTube.
2. Ouvrez le raccourci « Archiveur YouTube FR » : le lien est repris automatiquement depuis le presse-papiers. Vous pouvez aussi le coller ou le glisser depuis le navigateur.
3. Un aperçu s'affiche (miniature, titre, chaîne, durée). Appuyez sur **Entrée** ou « Lancer l'archivage ».
4. Les étapes s'affichent au fur et à mesure. **Échap** ou « Annuler » arrête l'archivage et supprime les fichiers incomplets.
5. À la fin, une notification Windows apparaît, avec « Lire la vidéo » et « Ouvrir le dossier » dans la fenêtre.

Pendant un archivage, d'autres liens peuvent être ajoutés : ils rejoignent la **file d'attente** et sont traités l'un après l'autre. Chaque vidéo en attente peut être retirée.

La fenêtre compte trois pages :

- **Archiver** : lien, aperçu, avancement, file d'attente et journal (« Afficher les détails »).
- **Historique** : les vidéos déjà archivées, avec recherche et accès direct au fichier ou au dossier. Au premier lancement, les archives présentes dans le dossier d'archivage y sont reprises.
- **Paramètres** : dossier d'archivage, carte graphique, thème (clair, sombre ou comme Windows), mises à jour et version.

## Carte graphique

L'outil détecte la carte au démarrage et choisit le modèle Whisper adapté, sans réglage :

| Configuration | Modèle Whisper |
|---|---|
| Carte NVIDIA avec 6 Go de mémoire vidéo ou plus | `large-v3-turbo` (plus précis) |
| Carte NVIDIA avec moins de 6 Go | `small.en` |
| Pas de carte NVIDIA | `small.en` sur le processeur |

La transcription sur carte graphique tourne dans un processus séparé : en cas d'échec, l'outil bascule automatiquement sur le processeur.

L'installateur applique le même choix : il télécharge `small.en` (464 Mo), teste la carte, puis télécharge `large-v3-turbo` (1,5 Go) seulement si la carte convient. Les modèles sont épinglés dans `deps.json` (dépôt Hugging Face, commit, SHA-256 de chaque fichier). Chaque fichier est vérifié avant usage. Le téléchargement affiche sa progression et reprend là où il s'était arrêté s'il est interrompu, y compris au lancement suivant. Un modèle manquant est téléchargé au premier archivage qui en a besoin.

## Mises à jour

- Au lancement, l'outil vérifie au plus une fois par jour si de nouvelles versions de yt-dlp, Deno ou ffmpeg sont publiées dans le fichier `deps.json` de ce dépôt. Seuls les outils modifiés sont téléchargés, puis vérifiés par SHA-256 avant de remplacer les anciens. Hors ligne ou en cas d'erreur, l'outil continue avec les versions déjà installées.
- La vérification n'a jamais lieu pendant un archivage.
- « Rechercher » dans **Paramètres › Mises à jour** force une vérification, utile si YouTube refuse un téléchargement.
- Pour désactiver la vérification automatique : **Paramètres › Mises à jour › Vérifier automatiquement au démarrage**. Le bouton « Rechercher » reste disponible.
- Côté dépôt, une GitHub Action surveille chaque jour les versions de yt-dlp : une version publiée depuis au moins 7 jours, dont l'empreinte SHA-256 est vérifiée, fait l'objet d'une issue indiquant la modification à apporter à `deps.json`.
- Les mises à jour de l'outil lui-même (et de ses paquets Python) passent par une nouvelle version dans Releases, à installer avec `installer.bat`.
- Claude Code se met à jour tout seul.

## Dépannage

| Symptôme | Solution |
|---|---|
| YouTube refuse le téléchargement | **Paramètres › Mises à jour › Rechercher**, puis réessayer |
| Message « PySide6 » ou « Composants manquants » au lancement | Relancer `installer.bat` |
| « Claude Code est introuvable » | Installer [Claude Code](https://claude.com/claude-code), puis taper `claude` dans un terminal pour se connecter |
| Erreur de connexion à Claude | Ouvrir un terminal, taper `claude` et se reconnecter |
| « remplacement du dossier bin impossible » à l'installation | Fermer l'Archiveur YouTube FR, puis relancer `installer.bat` |
| Téléchargement d'un modèle Whisper interrompu | Relancer l'archivage ou `installer.bat` : le téléchargement reprend où il s'était arrêté |
| Pistes de sous-titres en double dans VLC | Ne pas placer de fichiers `.srt` à côté du `.mp4` |

Journal des opérations : `%LOCALAPPDATA%\ArchiveurYouTubeFR\journal.txt` (aussi accessible depuis **Paramètres › À propos**). L'historique est enregistré dans `historique.json`, au même endroit.

## Usage responsable

Cet outil est destiné à l'archivage **privé**, par exemple pour rendre une vidéo accessible à des proches qui ne parlent pas anglais. Les conditions d'utilisation de YouTube encadrent le téléchargement, et le droit d'auteur s'applique aux vidéos archivées : ne rediffusez pas les fichiers produits.

## Composants utilisés

[yt-dlp](https://github.com/yt-dlp/yt-dlp), [PySide6](https://doc.qt.io/qtforpython-6/), [PySide6-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets/tree/PySide6), [FFmpeg](https://ffmpeg.org) ([builds de Gyan Doshi](https://github.com/GyanD/codexffmpeg)), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [Deno](https://deno.com), [uv](https://github.com/astral-sh/uv), [Claude Code](https://www.anthropic.com/claude-code). Ces composants sont téléchargés depuis leurs sources officielles, vérifiés par SHA-256, et ne sont pas redistribués ici.

## Organisation du code

| Fichier | Rôle |
|---|---|
| `ytfr.pyw` | Point d'entrée (raccourci du bureau) |
| `ytfr_core.py` | Moteur d'archivage, indépendant de l'interface |
| `ytfr_gui.py` | Interface Fluent (PySide6 + PySide6-Fluent-Widgets) |
| `ytfr_deps.py` | Emplacements des fichiers et mise à jour des outils externes |
| `deps.json` | Versions, adresses et SHA-256 de yt-dlp, Deno, ffmpeg et uv |
| `pyproject.toml`, `uv.lock`, `.python-version` | Python et paquets Python, versions et SHA-256 fixés |
| `installer.bat`, `installer.ps1` | Installation complète |
| `scripts/install-deps.ps1` | Installation des seuls outils externes, à partir de `deps.json` |

Les règles d'isolement à respecter pour toute modification sont résumées dans [CLAUDE.md](CLAUDE.md).

L'archive d'une version doit contenir tous ces fichiers, en plus de `README.md` et `LICENSE`.

Pour réinstaller uniquement les outils externes :

```
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-deps.ps1
```

## Licence

MIT, voir [LICENSE](LICENSE).
