#!/usr/bin/env python3
"""Réaligne sur la branche cible les fichiers .sql qu'une PR ne touche PAS
réellement, mais qui apparaissent modifiés dans le diff GitHub uniquement à
cause de l'état d'environnement (vEnv, préfixe NP_ du warehouse) hérité de
la branche d'origine du ticket (PRD) — voir list_changed_sql.py pour le
détail du pourquoi. Ce script va plus loin : il ne se contente pas d'exclure
ces fichiers du calcul interne, il réécrit leur contenu sur disque pour
qu'il redevienne identique à `base_ref`, afin que l'onglet "Files changed"
de la PR elle-même (que ce script ne contrôle pas directement) ne les
montre plus non plus comme modifiés. Le workflow committe et pousse ce
résultat sur la branche de la PR dès l'ouverture/mise à jour de la PR —
avant qu'un humain n'ait l'occasion de regarder le diff.

Usage: python normalize_collateral_files.py <base_ref> [fichier1.sql ...]
Affiche sur stdout les fichiers réellement réalignés (pour que l'appelant
sache lesquels committer).
"""
import subprocess
import sys

from ordering import normalize_env_fields


def git_show(ref: str, path: str) -> str | None:
    result = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        capture_output=True,
        text=True,
    )
    return result.stdout if result.returncode == 0 else None


def main(argv: list[str]) -> int:
    if not argv:
        return 0

    base_ref, *candidates = argv
    realigned: list[str] = []
    for path in candidates:
        path = path.strip()
        if not path:
            continue

        base_content = git_show(base_ref, path)
        if base_content is None:
            continue  # absent de la base : vrai ajout, rien à toucher

        try:
            with open(path, encoding="utf-8") as fh:
                head_content = fh.read()
        except OSError:
            continue  # fichier supprimé par la PR : rien à toucher

        if head_content == base_content:
            continue  # déjà identique

        if normalize_env_fields(head_content) != normalize_env_fields(base_content):
            continue  # vrai changement de contenu : ne pas y toucher

        with open(path, "w", encoding="utf-8") as fh:
            fh.write(base_content)
        realigned.append(path)

    print(" ".join(realigned))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
