#!/usr/bin/env python3
"""Filtre la liste des fichiers .sql « candidats » (déjà repérés par un
`git diff --name-only` large, voir le workflow) pour ne garder que ceux
réellement modifiés par la PR.

Pourquoi un filtre supplémentaire : une branche de ticket est créée depuis
PRD, qui porte l'état « post-prod » (vEnv, préfixe NP_ du warehouse déjà
réécrits par rewrite_deployed_state.py) de TOUS les fichiers déjà promus —
pas seulement ceux que le ticket modifie. Comparée à QUAL, restée à l'état
« post-qual », ces fichiers non touchés par le ticket paraissent pourtant
modifiés : un simple `git diff --name-only` les inclurait, et ils
seraient relintés/redéployés sur QUA pour rien (et sans danger réel pour
une table dynamique en CREATE OR REPLACE, mais avec un effet de bord bien
réel pour une table simple en INSERT, par exemple). Ce script neutralise
ces deux champs avant de comparer le contenu des deux côtés, pour ne
garder que les fichiers dont le reste du contenu diffère réellement.

Usage: python list_changed_sql.py <base_ref> <head_ref> [fichier1.sql ...]
Affiche sur stdout les fichiers retenus, séparés par des espaces (même
format qu'en entrée, pour être réinjecté tel quel dans GITHUB_OUTPUT).
"""
import subprocess
import sys

from ordering import normalize_env_fields


def git_show(ref: str, path: str) -> str | None:
    """Renvoie le contenu de `path` sur `ref`, ou None si absent de cette
    ref (fichier ajouté ou supprimé par la PR : toujours un vrai changement)."""
    result = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        capture_output=True,
        text=True,
    )
    return result.stdout if result.returncode == 0 else None


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: list_changed_sql.py <base_ref> <head_ref> [fichiers...]", file=sys.stderr)
        return 1

    base_ref, head_ref, *candidates = argv
    kept: list[str] = []
    for path in candidates:
        path = path.strip()
        if not path:
            continue
        base_content = git_show(base_ref, path)
        head_content = git_show(head_ref, path)
        if base_content is None or head_content is None:
            kept.append(path)
            continue
        if normalize_env_fields(base_content) != normalize_env_fields(head_content):
            kept.append(path)

    print(" ".join(kept))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
