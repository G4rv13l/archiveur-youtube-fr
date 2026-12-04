# Installation de l'Archiveur YouTube FR (Windows 10/11), pour l'utilisateur courant.
#
# Tout est installé dans %LOCALAPPDATA%\ArchiveurYouTubeFR ; seul un raccourci est ajouté au bureau.
# Rien d'autre n'est modifié : ni le PATH, ni le registre, ni la politique d'exécution,
# ni les installations Python existantes. Aucun droit administrateur n'est nécessaire.
# Supprimer ce dossier et le raccourci désinstalle l'outil.
#
# Options : -Silencieux (aucune pause, Claude Code n'est pas lancé), -SansRaccourci.

param([switch]$Silencieux, [switch]$SansRaccourci)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Join-Path $env:LOCALAPPDATA "ArchiveurYouTubeFR"
$App = Join-Path $Root "app"
$Venv = Join-Path $Root "venv"
$PythonVersion = (Get-Content -LiteralPath (Join-Path $here ".python-version") -TotalCount 1).Trim()
$AppFiles = @("ytfr.pyw", "ytfr_core.py", "ytfr_gui.py", "ytfr_deps.py", "pyproject.toml", "uv.lock",
              ".python-version", "deps.json", "README.md", "LICENSE")

function Stop-Install($msg) {
    Write-Host "`nERREUR : $msg" -ForegroundColor Red
    if (-not $Silencieux) { Read-Host "Entrée pour quitter" }
    exit 1
}

function Find-Claude {
    foreach ($c in @((Join-Path $env:USERPROFILE ".local\bin\claude.exe"), (Join-Path $env:APPDATA "npm\claude.cmd"))) {
        if (Test-Path -LiteralPath $c) { return $c }
    }
    $cmd = Get-Command claude -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Find-NvidiaSmi {
    foreach ($c in @((Join-Path $env:SystemRoot "System32\nvidia-smi.exe"),
                     (Join-Path $env:ProgramFiles "NVIDIA Corporation\NVSMI\nvidia-smi.exe"))) {
        if (Test-Path -LiteralPath $c) { return $c }
    }
    return $null
}

# ---- L'outil ne doit pas tourner pendant l'installation (Windows verrouille les fichiers utilisés)
$running = @(Get-Process -Name python, pythonw -ErrorAction SilentlyContinue |
             Where-Object { $_.Path -and $_.Path.StartsWith($Root, [StringComparison]::OrdinalIgnoreCase) })
if ($running.Count -gt 0) { Stop-Install "l'Archiveur YouTube FR est ouvert. Fermez-le, puis relancez installer.bat." }

New-Item -ItemType Directory -Force -Path $Root, $App | Out-Null

# ---- 1. Code de l'outil
Write-Host "`n>> Copie de l'outil dans $App" -ForegroundColor Yellow
if ((Resolve-Path -LiteralPath $here).Path.TrimEnd("\") -ne (Resolve-Path -LiteralPath $App).Path.TrimEnd("\")) {
    foreach ($f in $AppFiles) {
        $src = Join-Path $here $f
        if (-not (Test-Path -LiteralPath $src)) { Stop-Install "fichier manquant dans le dossier décompressé : $f" }
        Copy-Item -LiteralPath $src -Destination (Join-Path $App $f) -Force
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $App "scripts") | Out-Null
    Copy-Item -LiteralPath (Join-Path $here "scripts\install-deps.ps1") -Destination (Join-Path $App "scripts\install-deps.ps1") -Force
}

# ---- 2. Outils externes (yt-dlp, Deno, ffmpeg, uv), versions et SHA-256 de deps.json
Write-Host "`n>> Outils externes" -ForegroundColor Yellow
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $here "scripts\install-deps.ps1") -InstallRoot $Root
if ($LASTEXITCODE -ne 0) { Stop-Install "l'installation des outils externes a échoué (voir les messages ci-dessus)." }
$uv = Join-Path $Root "bin\uv.exe"

# ---- 3. Python et paquets, isolés par uv dans le dossier de l'outil
# Aucune configuration uv, pip ou Python de l'utilisateur n'est prise en compte.
Get-ChildItem Env: | Where-Object { $_.Name -like "UV_*" -or $_.Name -like "PYTHON*" -or $_.Name -like "PIP_*" -or
                                    $_.Name -in @("VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV") } |
    ForEach-Object { Remove-Item -LiteralPath ("Env:" + $_.Name) }
$env:UV_NO_CONFIG = "1"
$env:UV_NO_ENV_FILE = "1"
$env:UV_CACHE_DIR = Join-Path $Root "cache\uv"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $Root "python"
$env:UV_PYTHON_BIN_DIR = Join-Path $Root "python\bin"     # par sécurité : --no-bin l'empêche déjà
$env:UV_PYTHON_INSTALL_BIN = "0"                          # aucun python.exe ajouté à ~\.local\bin
$env:UV_PYTHON_INSTALL_REGISTRY = "0"                     # aucune inscription dans le registre (PEP 514)
$env:UV_TOOL_DIR = Join-Path $Root "cache\uv-tools"
$env:UV_PROJECT_ENVIRONMENT = $Venv
$env:UV_MANAGED_PYTHON = "1"                              # jamais un Python déjà présent sur le poste

Write-Host "`n>> Python $PythonVersion (privé à l'outil)" -ForegroundColor Yellow
& $uv python install $PythonVersion --no-registry --no-bin
if ($LASTEXITCODE -ne 0) { Stop-Install "l'installation de Python $PythonVersion a échoué." }

$extras = @()
$smi = Find-NvidiaSmi
$vram = 0
if ($smi) {
    $gpu = (& $smi --query-gpu=name,memory.total --format=csv,noheader,nounits | Select-Object -First 1)
    Write-Host "`nCarte NVIDIA détectée : $gpu (bibliothèques CUDA : environ 1,3 Go à télécharger)"
    $extras = @("--extra", "gpu")
    try { $vram = [int](($gpu -split ",")[1].Trim()) } catch { $vram = 0 }
} else {
    Write-Host "`nPas de carte NVIDIA : la transcription se fera sur le processeur."
}

Write-Host "`n>> Paquets Python (versions et SHA-256 fixés par uv.lock)" -ForegroundColor Yellow
& $uv sync --project $App --locked --python $PythonVersion --no-python-downloads @extras
if ($LASTEXITCODE -ne 0) { Stop-Install "l'installation des paquets Python a échoué (voir les messages ci-dessus)." }
$py = Join-Path $Venv "Scripts\python.exe"
$pyw = Join-Path $Venv "Scripts\pythonw.exe"

# ---- 4. Modèles Whisper, dans le cache de l'outil
$env:HF_HOME = Join-Path $Root "cache\huggingface"
$env:HF_HUB_DISABLE_TELEMETRY = "1"
$env:HF_HUB_VERBOSITY = "error"                # sans cela, le serveur fait afficher « set a HF_TOKEN » : inutile, modèles publics
$env:HF_HUB_DISABLE_SYMLINKS_WARNING = "1"    # sans mode développeur, Windows refuse les liens : sans gravité
Remove-Item Env:HF_HUB_OFFLINE -ErrorAction SilentlyContinue
# Téléchargement HTTP classique (reprise possible), délai réseau de 60 s ; le transfert « Xet »
# de Hugging Face peut rester bloqué sans fin quand le serveur coupe la connexion.
$env:HF_HUB_DISABLE_XET = "1"
$env:HF_HUB_DOWNLOAD_TIMEOUT = "60"
$whisper = Join-Path $Root "cache\whisper"
$models = @("small.en")
if ($vram -ge 6000) { $models += "large-v3-turbo" }
$code = "import sys; from faster_whisper.utils import download_model; download_model(sys.argv[1], cache_dir=sys.argv[2]); print('OK')"

function Get-DirSize([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return 0 }
    $sum = (Get-ChildItem -LiteralPath $Path -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Sum Length).Sum
    if ($sum) { return [int64]$sum } else { return 0 }
}

# Lance le préchargement ; l'arrête seulement si plus rien n'arrive pendant 5 minutes
# (une connexion lente n'est pas interrompue tant que le téléchargement avance).
function Invoke-ModelDownload([string]$Model) {
    $p = Start-Process -FilePath $py -NoNewWindow -PassThru `
                       -ArgumentList @("-I", "-c", "`"$code`"", $Model, "`"$whisper`"")
    $null = $p.Handle          # sans cela, PowerShell 5.1 ne fournit pas le code de sortie
    $lastSize = Get-DirSize $whisper
    $lastProgress = Get-Date
    while (-not $p.WaitForExit(15000)) {
        $size = Get-DirSize $whisper
        if ($size -ne $lastSize) { $lastSize = $size; $lastProgress = Get-Date }
        elseif (((Get-Date) - $lastProgress).TotalMinutes -ge 5) {
            & (Join-Path $env:SystemRoot "System32\taskkill.exe") /T /F /PID $p.Id | Out-Null
            Write-Host "Téléchargement bloqué depuis 5 minutes, interrompu."
            return $false
        }
    }
    $p.WaitForExit()
    return ($p.ExitCode -eq 0)
}

foreach ($m in $models) {
    Write-Host "`n>> Préchargement du modèle Whisper $m" -ForegroundColor Yellow
    $done = Invoke-ModelDownload $m
    if (-not $done) {
        Write-Host "Nouvel essai (le téléchargement reprend là où il s'était arrêté)..."
        $done = Invoke-ModelDownload $m
    }
    if (-not $done) { Write-Host "Préchargement impossible : le modèle sera téléchargé au premier usage." }
}

# ---- 5. Raccourci sur le bureau
if (-not $SansRaccourci) {
    Write-Host "`n>> Raccourci sur le bureau" -ForegroundColor Yellow
    $shell = New-Object -ComObject WScript.Shell
    $lnk = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath("Desktop")) "Archiveur YouTube FR.lnk"))
    $lnk.TargetPath = $pyw
    $lnk.Arguments = "-I `"$(Join-Path $App 'ytfr.pyw')`""
    $lnk.WorkingDirectory = $App
    $lnk.IconLocation = "$env:SystemRoot\System32\imageres.dll,18"
    $lnk.Save()
    Write-Host "Raccourci créé : Archiveur YouTube FR"
}

# ---- 6. Vérifications
Write-Host "`n>> Vérifications" -ForegroundColor Yellow
$ok = $true
foreach ($exe in "yt-dlp.exe", "deno.exe", "ffmpeg.exe", "ffprobe.exe", "uv.exe") {
    if (Test-Path -LiteralPath (Join-Path $Root "bin\$exe")) { Write-Host "  OK        $exe" -ForegroundColor Green }
    else { Write-Host "  MANQUANT  $exe" -ForegroundColor Red; $ok = $false }
}
foreach ($m in "faster_whisper", "PySide6", "qfluentwidgets") {
    & $py -I -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 1)" $m
    if ($LASTEXITCODE -eq 0) { Write-Host "  OK        $m" -ForegroundColor Green }
    else { Write-Host "  MANQUANT  $m" -ForegroundColor Red; $ok = $false }
}
if (-not $ok) { Stop-Install "des composants manquent. Relancez installer.bat ; si le problème persiste, copiez ces messages." }

# ---- Ancienne installation (version 2.0 et antérieures)
if (Test-Path -LiteralPath (Join-Path $here "python.txt")) {
    Write-Host "`nNote : la version précédente avait installé Python 3.12, ffmpeg et Deno avec winget, et ses paquets" -ForegroundColor Cyan
    Write-Host "dans ce Python. Ils ne sont plus utilisés par l'Archiveur ; ils n'ont pas été modifiés. Vous pouvez"
    Write-Host "les garder ou les désinstaller vous-même s'ils ne servent à rien d'autre."
}

# ---- Claude Code : prérequis installé par l'utilisateur
$claude = Find-Claude
if (-not $claude) {
    Write-Host "`nClaude Code est introuvable : il est nécessaire pour la traduction." -ForegroundColor Cyan
    Write-Host "Installez-le depuis https://claude.com/claude-code, ouvrez un terminal et tapez « claude »"
    Write-Host "une fois pour vous connecter à votre compte Claude."
} elseif (-not $Silencieux) {
    Write-Host "`nDERNIÈRE ÉTAPE : connexion à votre compte Claude ($claude)." -ForegroundColor Cyan
    Write-Host "Si Claude Code est déjà connecté sur ce poste, tapez simplement /exit."
    Write-Host "Sinon, choisissez la connexion avec votre abonnement Claude, validez dans le navigateur, puis /exit."
    Read-Host "Entrée pour lancer Claude Code"
    & $claude
}
Write-Host "`nInstallation terminée. Utilisez le raccourci « Archiveur YouTube FR » du bureau." -ForegroundColor Green
if (-not $Silencieux) { Read-Host "Entrée pour fermer" }
