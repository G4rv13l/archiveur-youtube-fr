# Installation de l'Archiveur YouTube FR (Windows 10/11)
$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

function Refresh-Path {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User") + ";" +
                "$env:LOCALAPPDATA\Microsoft\WinGet\Links;$env:USERPROFILE\.local\bin;$env:USERPROFILE\.deno\bin"
}

function Stop-Install($msg) {
    Write-Host "`nERREUR : $msg" -ForegroundColor Red
    Read-Host "Entrée pour quitter"; exit 1
}

# --source winget : évite la source « msstore » (erreurs de certificat fréquentes)
function Install-Winget($id, $label, $extra = @()) {
    Write-Host "`n>> $label" -ForegroundColor Yellow
    winget install -e --id $id --source winget --accept-source-agreements --accept-package-agreements --silent @extra
}

function Find-Python {
    $cands = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        try {
            $p = & py -3.12 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $p) { $cands += "$p".Trim() }
        } catch {}
    }
    $cands += "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
              "$env:ProgramFiles\Python312\python.exe",
              "$env:LOCALAPPDATA\Python\pythoncore-3.12-64\python.exe"
    foreach ($c in $cands) { if ($c -and (Test-Path $c)) { return $c } }
    return $null
}

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Stop-Install "winget est introuvable. Installez « App Installer » depuis le Microsoft Store puis relancez."
}

# ---- Python 3.12
$py = Find-Python
if (-not $py) {
    Install-Winget "Python.Python.3.12" "Python 3.12" @("--scope", "user")
    Refresh-Path
    $py = Find-Python
}
if (-not $py -and (Get-Command py -ErrorAction SilentlyContinue)) {
    Write-Host "Nouvel essai avec le gestionnaire Python (py install 3.12)..."
    py install 3.12
    $py = Find-Python
}
if (-not $py) { Stop-Install "Python 3.12 n'a pas pu être installé. Installez-le depuis python.org puis relancez." }
Write-Host "Python : $py" -ForegroundColor Green
Set-Content -Path "$here\python.txt" -Value $py -Encoding ASCII

# ---- ffmpeg et Deno
Install-Winget "Gyan.FFmpeg"   "ffmpeg"
Install-Winget "DenoLand.Deno" "Deno (moteur JavaScript requis par yt-dlp)"
Refresh-Path

# ---- Paquets Python
Write-Host "`n>> Paquets Python (yt-dlp, faster-whisper, interface PySide6)" -ForegroundColor Yellow
& $py -m pip install --upgrade pip
# ctranslate2 et cuDNN doivent rester appariés : ctranslate2 4.9.1 embarque cuDNN 9.10.2.21
& $py -m pip install --upgrade "yt-dlp[default]" faster-whisper "ctranslate2==4.9.1"
if ($LASTEXITCODE -ne 0) { Stop-Install "l'installation des paquets Python a échoué (voir les messages ci-dessus)." }
# Interface : seul PySide6-Essentials est utile. PySide6-Fluent-Widgets réclame le PySide6 complet
# (WebEngine, Addons : environ 460 Mo de plus), d'où l'installation sans dépendances automatiques.
& $py -m pip install --upgrade "PySide6-Essentials==6.12.*" darkdetect pywin32
if ($LASTEXITCODE -eq 0) {
    & $py -m pip install --upgrade --no-deps "PySide6-Fluent-Widgets==1.11.*" "PySideSix-Frameless-Window==0.8.*"
}
if ($LASTEXITCODE -ne 0) { Stop-Install "l'installation de l'interface (PySide6) a échoué (voir les messages ci-dessus)." }

$vram = 0
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    $gpu = (& nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits | Select-Object -First 1)
    Write-Host "`n>> Carte NVIDIA détectée : $gpu" -ForegroundColor Yellow
    Write-Host "Installation des bibliothèques CUDA (environ 1,3 Go à télécharger)..."
    & $py -m pip install "nvidia-cublas-cu12==12.*" "nvidia-cudnn-cu12==9.10.2.21"
    try { $vram = [int](($gpu -split ",")[1].Trim()) } catch { $vram = 0 }
} else {
    Write-Host "`nPas de carte NVIDIA : la transcription se fera sur le processeur."
}

# ---- Claude Code
Write-Host "`n>> Claude Code" -ForegroundColor Yellow
if (Get-Command claude -ErrorAction SilentlyContinue) {
    Write-Host "Déjà installé."
} else {
    Invoke-RestMethod https://claude.ai/install.ps1 | Invoke-Expression
    Refresh-Path
}

# ---- Modèles Whisper
Write-Host "`n>> Préchargement du modèle Whisper small.en (environ 480 Mo)" -ForegroundColor Yellow
& $py -c "from faster_whisper.utils import download_model; download_model('small.en'); print('OK')"
if ($vram -ge 6000) {
    Write-Host "`n>> Préchargement du modèle Whisper large-v3-turbo (environ 1,6 Go)" -ForegroundColor Yellow
    & $py -c "from faster_whisper.utils import download_model; download_model('large-v3-turbo'); print('OK')"
}

# ---- Raccourci
Write-Host "`n>> Raccourci sur le bureau" -ForegroundColor Yellow
$pyw = Join-Path (Split-Path $py) "pythonw.exe"
if (-not (Test-Path $pyw)) { Stop-Install "pythonw.exe introuvable à côté de $py." }
$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut("$([Environment]::GetFolderPath('Desktop'))\Archiveur YouTube FR.lnk")
$lnk.TargetPath = $pyw
$lnk.Arguments = "`"$here\ytfr.pyw`""
$lnk.WorkingDirectory = $here
$lnk.IconLocation = "$env:SystemRoot\System32\imageres.dll,18"
$lnk.Save()
Write-Host "Raccourci créé : Archiveur YouTube FR"

# ---- Vérifications
Write-Host "`n>> Vérifications" -ForegroundColor Yellow
$ok = $true
foreach ($c in "ffmpeg","ffprobe","deno","claude") {
    if (Get-Command $c -ErrorAction SilentlyContinue) { Write-Host "  OK        $c" -ForegroundColor Green }
    else { Write-Host "  MANQUANT  $c" -ForegroundColor Red; $ok = $false }
}
foreach ($m in "yt_dlp","faster_whisper","PySide6","qfluentwidgets") {
    & $py -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('$m') else 1)"
    if ($LASTEXITCODE -eq 0) { Write-Host "  OK        $m" -ForegroundColor Green }
    else { Write-Host "  MANQUANT  $m" -ForegroundColor Red; $ok = $false }
}
if (-not $ok) { Stop-Install "des composants manquent. Relancez installer.bat ; si le problème persiste, copiez ces messages." }

Write-Host "`nDERNIÈRE ÉTAPE : connexion à votre compte Claude." -ForegroundColor Cyan
Write-Host "Si Claude Code est déjà connecté sur ce poste, tapez simplement /exit."
Write-Host "Sinon, choisissez la connexion avec votre abonnement Claude, validez dans le navigateur, puis /exit."
Read-Host "Entrée pour lancer Claude Code"
claude
Write-Host "`nInstallation terminée. Utilisez le raccourci « Archiveur YouTube FR » du bureau." -ForegroundColor Green
Read-Host "Entrée pour fermer"
