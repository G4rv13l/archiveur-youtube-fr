# Installe les outils externes de l'Archiveur YouTube FR (yt-dlp, Deno, ffmpeg, uv)
# décrits dans deps.json, pour l'utilisateur courant uniquement.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-deps.ps1
#
# - Destination : %LOCALAPPDATA%\ArchiveurYouTubeFR\bin. Rien d'autre n'est modifié :
#   ni le PATH, ni le registre, ni la politique d'exécution, aucun droit administrateur.
# - Chaque fichier téléchargé est vérifié par SHA-256 ; au moindre écart, rien n'est installé.
# - Le nouveau dossier bin est préparé à côté de l'ancien (même volume), puis remplace
#   l'ancien d'un seul coup ; en cas d'échec, l'ancien est restauré.
# Compatible Windows PowerShell 5.1.

[CmdletBinding()]
param(
    [string]$Manifest = "",
    [string]$InstallRoot = ""
)

Set-StrictMode -Version 3
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"     # sinon Invoke-WebRequest est très lent sous PowerShell 5.1
# TLS 1.2 pour ce processus seulement (PowerShell 5.1 peut ne proposer que TLS 1.0 par défaut)
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.IO.Compression.FileSystem

# Sources autorisées : une URL de deps.json qui n'y figure pas est refusée.
# Même liste dans ytfr_deps.py (ALLOWED_PREFIXES).
$AllowedPrefixes = @{
    "yt-dlp" = "https://github.com/yt-dlp/yt-dlp/releases/download/"
    "deno"   = "https://github.com/denoland/deno/releases/download/"
    "ffmpeg" = "https://github.com/GyanD/codexffmpeg/releases/download/"
    "uv"     = "https://github.com/astral-sh/uv/releases/download/"
}

# $PSScriptRoot n'est pas encore défini dans les valeurs par défaut de param() sous PowerShell 5.1
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $Manifest) { $Manifest = Join-Path (Split-Path -Parent $scriptDir) "deps.json" }
if (-not $InstallRoot) { $InstallRoot = Join-Path $env:LOCALAPPDATA "ArchiveurYouTubeFR" }
$Bin = Join-Path $InstallRoot "bin"

# Lecture tolérante d'une propriété JSON (le mode strict refuse les propriétés absentes).
function Get-Prop($obj, [string]$name) {
    if ($null -eq $obj) { return $null }
    $p = $obj.PSObject.Properties[$name]
    if ($p) { return $p.Value }
    return $null
}

function Get-Sha256([string]$Path) {
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
}

function Test-Manifest($deps) {
    if ((Get-Prop $deps "schema") -ne 1) { throw "deps.json : schéma non pris en charge." }
    foreach ($name in $AllowedPrefixes.Keys) {
        $c = Get-Prop (Get-Prop $deps "components") $name
        if (-not $c) { throw "deps.json : composant « $name » absent." }
        foreach ($k in "version", "url", "sha256", "archive", "files") {
            if ($null -eq (Get-Prop $c $k)) { throw "deps.json : champ « $k » absent pour $name." }
        }
        if ("$($c.version)" -notmatch '^[0-9A-Za-z][0-9A-Za-z.+-]*$') { throw "deps.json : version invalide pour $name." }
        if ("$($c.sha256)" -notmatch '^[0-9a-f]{64}$') { throw "deps.json : SHA-256 invalide pour $name." }
        if (-not "$($c.url)".StartsWith($AllowedPrefixes[$name], [StringComparison]::Ordinal)) {
            throw "deps.json : adresse non autorisée pour $name ($($c.url))."
        }
        if ($c.archive -notin @("none", "zip")) { throw "deps.json : type d'archive inconnu pour $name." }
        if (@($c.files).Count -lt 1) { throw "deps.json : aucun fichier listé pour $name." }
        foreach ($f in $c.files) {
            if ($null -eq (Get-Prop $f "path") -or $null -eq (Get-Prop $f "name")) { throw "deps.json : fichier incomplet pour $name." }
            if ("$($f.name)" -notmatch '^[A-Za-z0-9_-][A-Za-z0-9._-]*\.exe$') { throw "deps.json : nom de fichier invalide ($($f.name))." }
            if ("$($f.path)" -match '(^|[\\/])\.\.([\\/]|$)' -or "$($f.path)" -match '^([A-Za-z]:|[\\/])') {
                throw "deps.json : chemin d'archive invalide ($($f.path))."
            }
        }
    }
}

function Read-InstalledVersions {
    $file = Join-Path $Bin "versions.json"
    if (-not (Test-Path -LiteralPath $file)) { return $null }
    try { return (Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return $null }
}

# Reprend un composant déjà installé (même version, même SHA-256, fichiers intacts) sans le retélécharger.
function Copy-IfUnchanged($name, $c, $installed, [string]$Stage) {
    if (-not $installed) { return $null }
    $old = Get-Prop $installed $name
    if (-not $old -or (Get-Prop $old "version") -ne $c.version -or (Get-Prop $old "sha256") -ne $c.sha256) { return $null }
    $hashes = @{}
    foreach ($f in $c.files) {
        $src = Join-Path $Bin $f.name
        $expected = Get-Prop (Get-Prop $old "files") $f.name
        if (-not $expected -or -not (Test-Path -LiteralPath $src)) { return $null }
        if ((Get-Sha256 $src) -ne $expected) { return $null }
        $hashes[$f.name] = $expected
    }
    foreach ($f in $c.files) { Copy-Item -LiteralPath (Join-Path $Bin $f.name) -Destination (Join-Path $Stage $f.name) }
    return $hashes
}

function Install-Component($name, $c, [string]$Stage, [string]$Tmp) {
    $download = Join-Path $Tmp ($name + "-download")
    Write-Host "  Téléchargement de $name $($c.version)..."
    Invoke-WebRequest -Uri $c.url -OutFile $download -UseBasicParsing
    $actual = Get-Sha256 $download
    if ($actual -ne $c.sha256) {
        throw "SHA-256 incorrect pour $name : attendu $($c.sha256), obtenu $actual. Installation annulée."
    }
    $hashes = @{}
    if ($c.archive -eq "none") {
        $f = @($c.files)[0]
        Copy-Item -LiteralPath $download -Destination (Join-Path $Stage $f.name)
        $hashes[$f.name] = $actual
    } else {
        $zip = [IO.Compression.ZipFile]::OpenRead($download)
        try {
            foreach ($f in $c.files) {
                $wanted = $f.path.Replace("\", "/")
                $entry = $zip.Entries | Where-Object { $_.FullName.Replace("\", "/") -eq $wanted } | Select-Object -First 1
                if (-not $entry) { throw "$($f.path) introuvable dans l'archive de $name." }
                $dest = Join-Path $Stage $f.name
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $dest, $true)
                $hashes[$f.name] = Get-Sha256 $dest
            }
        } finally {
            $zip.Dispose()
        }
    }
    return $hashes
}

# Un remplacement interrompu (coupure, fermeture brutale) a pu laisser bin absent et bin.old-* présent.
function Repair-PreviousRun {
    $olds = @(Get-ChildItem -LiteralPath $InstallRoot -Directory -Filter "bin.old-*" -ErrorAction SilentlyContinue |
              Sort-Object LastWriteTime -Descending)
    if (-not (Test-Path -LiteralPath $Bin) -and $olds.Count -gt 0) {
        Rename-Item -LiteralPath $olds[0].FullName -NewName "bin"
        $olds = @($olds | Select-Object -Skip 1)
    }
    $leftovers = @($olds) + @(Get-ChildItem -LiteralPath $InstallRoot -Directory -ErrorAction SilentlyContinue |
                              Where-Object { $_.Name -like "bin.new-*" -or $_.Name -like "tmp-*" })
    foreach ($d in $leftovers) { Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction SilentlyContinue }
}

$tag = [Guid]::NewGuid().ToString("N").Substring(0, 8)
$stage = Join-Path $InstallRoot "bin.new-$tag"
$tmp = Join-Path $InstallRoot "tmp-$tag"
$backup = Join-Path $InstallRoot "bin.old-$tag"
$exitCode = 0

try {
    Write-Host "Outils de l'Archiveur YouTube FR -> $Bin"
    $deps = Get-Content -LiteralPath $Manifest -Raw -Encoding UTF8 | ConvertFrom-Json
    Test-Manifest $deps

    New-Item -ItemType Directory -Force -Path $InstallRoot | Out-Null
    Repair-PreviousRun
    New-Item -ItemType Directory -Path $stage, $tmp | Out-Null

    $installed = Read-InstalledVersions
    $versions = [ordered]@{}
    foreach ($name in @("yt-dlp", "deno", "ffmpeg", "uv")) {
        $c = Get-Prop $deps.components $name
        $hashes = Copy-IfUnchanged $name $c $installed $stage
        if ($hashes) {
            Write-Host "  $name $($c.version) : déjà installé."
        } else {
            $hashes = Install-Component $name $c $stage $tmp
        }
        $versions[$name] = [ordered]@{ version = $c.version; sha256 = $c.sha256; url = $c.url; files = $hashes }
    }
    # PowerShell 5.1 écrit l'UTF-8 avec BOM : ytfr_deps.py lit ce fichier en utf-8-sig.
    $versions | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $stage "versions.json") -Encoding UTF8

    # Bascule d'un seul coup ; restauration de l'ancien dossier en cas d'échec.
    $hadBin = Test-Path -LiteralPath $Bin
    try {
        if ($hadBin) { Rename-Item -LiteralPath $Bin -NewName (Split-Path -Leaf $backup) }
        Rename-Item -LiteralPath $stage -NewName "bin"
    } catch {
        $why = $_.Exception.Message
        if (-not (Test-Path -LiteralPath $Bin) -and (Test-Path -LiteralPath $backup)) {
            Rename-Item -LiteralPath $backup -NewName "bin"
        }
        throw "remplacement du dossier bin impossible ; l'ancienne version est conservée. Fermez l'Archiveur YouTube FR et relancez. ($why)"
    }

    Write-Host ""
    Write-Host "Outils installés dans $Bin :" -ForegroundColor Green
    foreach ($name in $versions.Keys) { Write-Host ("  {0,-8} {1}" -f $name, $versions[$name].version) }
    Write-Host "Le PATH n'a pas été modifié : l'Archiveur utilise ces fichiers par leur chemin complet."
} catch {
    Write-Host ""
    Write-Host "ERREUR : $($_.Exception.Message)" -ForegroundColor Red
    $exitCode = 1
} finally {
    foreach ($d in @($tmp, $stage, $backup)) {
        # la sauvegarde n'est supprimée que si un dossier bin est bien en place
        if ($d -eq $backup -and -not (Test-Path -LiteralPath $Bin)) { continue }
        if (Test-Path -LiteralPath $d) { Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue }
    }
}
exit $exitCode
