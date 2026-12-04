#!/usr/bin/env python3
"""
Met à jour l'entrée yt-dlp de deps.json (utilisé par .github/workflows/maj-yt-dlp.yml).

Retient la version stable la plus récente publiée depuis au moins MIN_AGE_DAYS jours,
télécharge yt-dlp.exe, vérifie son SHA-256 contre le fichier SHA2-256SUMS de la même
release (et contre l'empreinte affichée par GitHub), puis modifie deps.json.
Rien n'est modifié si la vérification échoue. Bibliothèque standard uniquement.

Sortie pour GitHub Actions (GITHUB_OUTPUT) : version=<nouvelle version>, vide si rien à faire.
"""

import datetime
import hashlib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

REPO = "yt-dlp/yt-dlp"
ASSET = "yt-dlp.exe"
MIN_AGE_DAYS = 7
DEPS = Path(__file__).resolve().parent.parent / "deps.json"
VERSION_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}(?:\.\d+)?$")


def fetch(url, accept=None):
    headers = {"User-Agent": "archiveur-youtube-fr-maj"}
    if accept:
        headers["Accept"] = accept
    token = os.environ.get("GH_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as r:
        return r.read()


def as_tuple(version):
    return tuple(int(x) for x in version.split("."))


def output(version):
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"version={version}\n")


def main():
    deps_text = DEPS.read_text(encoding="utf-8")
    current = json.loads(deps_text)["components"]["yt-dlp"]
    limit = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=MIN_AGE_DAYS)

    releases = json.loads(fetch(f"https://api.github.com/repos/{REPO}/releases?per_page=30",
                                "application/vnd.github+json"))
    candidates = []
    for r in releases:
        tag = r.get("tag_name", "")
        published = r.get("published_at")
        if r.get("draft") or r.get("prerelease") or not published or not VERSION_RE.match(tag):
            continue
        when = datetime.datetime.fromisoformat(published.replace("Z", "+00:00"))
        if when <= limit:
            candidates.append((as_tuple(tag), tag, r))
    if not candidates:
        print(f"Aucune version publiée depuis au moins {MIN_AGE_DAYS} jours.")
        return output("")
    _, tag, release = max(candidates)
    if as_tuple(tag) <= as_tuple(current["version"]):
        print(f"yt-dlp {current['version']} est à jour (dernière version éligible : {tag}).")
        return output("")

    base = f"https://github.com/{REPO}/releases/download/{tag}/"
    print(f"Nouvelle version éligible : {tag} (publiée le {release['published_at']}).")
    exe = fetch(base + ASSET)
    actual = hashlib.sha256(exe).hexdigest()

    sums = fetch(base + "SHA2-256SUMS").decode("utf-8")
    published_sum = next((line.split()[0].lower() for line in sums.splitlines()
                          if len(line.split()) == 2 and line.split()[1].lstrip("*") == ASSET), None)
    if published_sum != actual:
        sys.exit(f"ÉCHEC : SHA-256 de {ASSET} ({actual}) différent de SHA2-256SUMS ({published_sum}).")
    digest = next((a.get("digest") for a in release.get("assets", []) if a.get("name") == ASSET), None)
    if digest and digest.lower() != f"sha256:{actual}":
        sys.exit(f"ÉCHEC : SHA-256 de {ASSET} ({actual}) différent de l'empreinte GitHub ({digest}).")
    print(f"SHA-256 vérifié : {actual}")

    # remplacement textuel : le reste de deps.json garde sa mise en forme
    new_text = deps_text
    for old, new in ((current["url"], base + ASSET), (current["sha256"], actual),
                     (f'"version": "{current["version"]}"', f'"version": "{tag}"')):
        if new_text.count(old) != 1:
            sys.exit(f"ÉCHEC : « {old} » introuvable ou ambigu dans deps.json.")
        new_text = new_text.replace(old, new)
    entry = json.loads(new_text)["components"]["yt-dlp"]
    assert (entry["version"], entry["url"], entry["sha256"]) == (tag, base + ASSET, actual)
    DEPS.write_text(new_text, encoding="utf-8")
    print(f"deps.json : yt-dlp {current['version']} -> {tag}")
    output(tag)


if __name__ == "__main__":
    main()
