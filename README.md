# Archiveur YouTube FR

Outil Windows qui transforme une vidéo YouTube en archive personnelle sous-titrée en français : il suffit de coller le lien.

<img width="952" height="560" alt="image" src="https://github.com/user-attachments/assets/c4ca05ed-6e79-41dd-9cbb-8a210f176cb8" />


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

- Windows 10 ou 11 avec `winget` (« App Installer » du Microsoft Store)
- Un abonnement Claude (Pro ou Max) pour la traduction via Claude Code
- Facultatif : une carte graphique NVIDIA pour accélérer la transcription

## Installation

1. Téléchargez le fichier zip de la dernière version dans Releases et décompressez-le à son emplacement définitif, par exemple `Documents\ArchiveurYouTubeFR`.
2. Double-cliquez sur `installer.bat`. Il installe Python 3.12, ffmpeg, Deno, yt-dlp, faster-whisper, l'interface (PySide6) et Claude Code, puis crée un raccourci sur le bureau.
3. À la fin, Claude Code s'ouvre : connectez-vous à votre compte Claude, puis tapez `/exit`.

Mise à jour depuis la version 1 : décompressez la nouvelle version au même endroit, puis relancez `installer.bat` pour ajouter l'interface. Les réglages sont repris.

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

## Mises à jour

- yt-dlp est vérifié une fois par jour, ffmpeg et Deno une fois par semaine, au lancement.
- « Rechercher » dans **Paramètres › Mises à jour** force une vérification, utile si YouTube refuse un téléchargement.
- Claude Code se met à jour tout seul.

## Dépannage

| Symptôme | Solution |
|---|---|
| YouTube refuse le téléchargement | **Paramètres › Mises à jour › Rechercher**, puis réessayer |
| Message « PySide6 » au lancement | Relancer `installer.bat` |
| Erreur de connexion à Claude | Ouvrir un terminal, taper `claude` et se reconnecter |
| Erreur de certificat avec winget | Déjà contournée : l'installateur n'utilise que la source `winget` |
| Pistes de sous-titres en double dans VLC | Ne pas placer de fichiers `.srt` à côté du `.mp4` |

Journal des opérations : `%APPDATA%\ArchiveurYouTubeFR\journal.txt` (aussi accessible depuis **Paramètres › À propos**). L'historique est enregistré dans `historique.json`, au même endroit.

## Usage responsable

Cet outil est destiné à l'archivage **privé**, par exemple pour rendre une vidéo accessible à des proches qui ne parlent pas anglais. Les conditions d'utilisation de YouTube encadrent le téléchargement, et le droit d'auteur s'applique aux vidéos archivées : ne rediffusez pas les fichiers produits.

## Composants utilisés

[yt-dlp](https://github.com/yt-dlp/yt-dlp), [PySide6](https://doc.qt.io/qtforpython-6/), [PySide6-Fluent-Widgets](https://github.com/zhiyiYo/PyQt-Fluent-Widgets/tree/PySide6), [FFmpeg](https://ffmpeg.org), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [Deno](https://deno.com), [Claude Code](https://www.anthropic.com/claude-code). Ces composants sont installés depuis leurs sources officielles et ne sont pas redistribués ici.

## Organisation du code

| Fichier | Rôle |
|---|---|
| `ytfr.pyw` | Point d'entrée (raccourci du bureau) |
| `ytfr_core.py` | Moteur d'archivage, indépendant de l'interface |
| `ytfr_gui.py` | Interface Fluent (PySide6 + PySide6-Fluent-Widgets) |

L'archive d'une version doit contenir ces trois fichiers, en plus de `installer.bat`, `installer.ps1`, `mettre-a-jour-yt-dlp.bat`, `README.md` et `LICENSE`.

## Licence

MIT, voir [LICENSE](LICENSE).
