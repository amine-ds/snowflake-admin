#!/usr/bin/env python3
"""Déploie des scripts SQL Snowflake (blocs anonymes DECLARE/BEGIN/END) sur
l'environnement cible, en forçant la variable vEnv du script, ainsi que le
préfixe NP_ (non-prod) de tout warehouse référencé en dur (tables
dynamiques, tasks...), pour éviter toute erreur humaine (oubli de repasser
le script en PRD avant merge, warehouse resté sur le mauvais environnement,
etc.).

Modèle de promotion par branches (dev → qual → prod) :
  - Une branche de ticket est créée depuis prod, mergée dans dev (aucune
    pipeline : le développeur a déjà testé manuellement sur son
    environnement DEV), puis dans qual (ce script, TARGET_ENV=QUA, sans
    validation manuelle), puis dans prod (ce script, TARGET_ENV=PRD, avec
    validation manuelle via l'Environment GitHub 'prod').
  - Ce script ne déploie donc jamais sur DEV lui-même (ALLOWED_ENVS ne
    contient que QUA et PRD).
  - Un fichier committé contient toujours vEnv='QUA' ou vEnv='DEV' (jamais
    'PRD') et un warehouse préfixé NP_ (lint no-prod-venv-in-file /
    no-prod-warehouse-in-file) : le développeur committe la valeur sur
    laquelle il a testé localement, peu importe laquelle des deux. Ce
    script remplace vEnv en mémoire par la cible réelle (QUA ou PRD) **à
    chaque déploiement**, quelle que soit la valeur de départ dans le
    fichier — y compris quand elle vaut 'DEV', jamais une cible de
    déploiement elle-même. Le remplacement n'est un no-op que dans le cas
    particulier où la valeur du fichier est déjà strictement identique à
    TARGET_ENV (ex. fichier committé en 'QUA', déploiement vers QUA). Même
    logique pour le préfixe NP_ du warehouse : retiré en mémoire seulement
    pour TARGET_ENV=PRD.

Chaque fichier .sql est envoyé tel quel en UNE seule instruction : les scripts
du client sont des blocs anonymes (DECLARE ... BEGIN ... END;) qui doivent
être exécutés d'un bloc, pas découpés sur les ';' internes.

Authentification : clé RSA (key-pair auth), pas de mot de passe stocké.

Variables d'environnement attendues :
  SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PRIVATE_KEY,
  SNOWFLAKE_PRIVATE_KEY_PASSPHRASE (optionnel), SNOWFLAKE_ROLE,
  SNOWFLAKE_WAREHOUSE, TARGET_ENV (QUA ou PRD)

Ordre de déploiement : calculé par détection automatique des dépendances
entre les fichiers de la PR (nom d'objet créé par l'un détecté comme
référencé par l'autre), avec dérogation manuelle possible via un
commentaire `-- depends-on: NOM_OBJET` — voir ordering.py pour le détail
de l'algorithme. Le lint affiche déjà cet ordre (et sa justification) dans
le résumé de la PR avant toute validation manuelle ; ce script refait le
même calcul pour l'utiliser réellement à l'exécution.

Mode aperçu (--dry-run) : calcule l'ordre de déploiement et applique les
mêmes substitutions vEnv/warehouse que pour un déploiement réel, écrit le
même fichier de déploiement regroupé (tous les fichiers marqués PLANIFIÉ),
mais ne requiert aucun secret Snowflake et ne contacte jamais Snowflake.
Sert à publier l'aperçu exact de ce qui sera envoyé AVANT que
l'approbateur ne valide le déploiement PRD (voir le job `preview` du
workflow, qui tourne sans Environment GitHub donc sans attendre de
validation manuelle, contrairement au job `deploy`).

Usage: python deploy_snowflake.py [--dry-run] fichier1.sql fichier2.sql ...
"""
import os
import re
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

from datetime import datetime, timezone

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
import snowflake.connector

from ordering import compute_deployment_order

# Environnements sur lesquels ce script est autorisé à déployer. DEV n'y
# figure pas : la promotion vers dev ne passe pas par la pipeline.
ALLOWED_ENVS = {"QUA", "PRD"}

ENVIRONMENT_NAME = {"QUA": "qua", "PRD": "prd"}

REQUIRED_SECRETS = [
    "SNOWFLAKE_ACCOUNT",
    "SNOWFLAKE_USER",
    "SNOWFLAKE_PRIVATE_KEY",
    "SNOWFLAKE_ROLE",
    "SNOWFLAKE_WAREHOUSE",
]


def log(message: str) -> None:
    """Log horodaté : utile pour situer où un déploiement multi-fichiers a
    échoué quand les logs du job GitHub Actions défilent vite."""
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {message}")


def write_step_summary(markdown: str) -> None:
    """Ajoute `markdown` au résumé du job (onglet Summary du run GitHub
    Actions). No-op hors CI (GITHUB_STEP_SUMMARY non défini)."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(markdown)


def describe_snowflake_error(exc: Exception) -> str:
    """Extrait les champs utiles d'une erreur snowflake-connector (code
    d'erreur, sqlstate, query ID) pour retrouver la cause exacte dans
    l'historique Snowflake (Query History), sans avoir à aller chercher
    dans les logs applicatifs."""
    parts = [f"{exc.__class__.__name__}: {exc}"]
    errno = getattr(exc, "errno", None)
    sqlstate = getattr(exc, "sqlstate", None)
    sfqid = getattr(exc, "sfqid", None)
    if errno is not None:
        parts.append(f"errno={errno}")
    if sqlstate:
        parts.append(f"sqlstate={sqlstate}")
    if sfqid:
        parts.append(f"query_id={sfqid} (cf. Snowflake > Query History)")
    return " | ".join(parts)

def load_private_key(pem: str, passphrase: str | None) -> bytes:
    key = serialization.load_pem_private_key(
        pem.encode("utf-8"),
        password=passphrase.encode("utf-8") if passphrase else None,
        backend=default_backend(),
    )
    return key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def force_target_env(sql: str, target_env: str) -> str:
    """Remplace la valeur de vEnv par l'environnement cible du job, quelle
    que soit la valeur laissée dans le fichier par le développeur."""
    pattern = re.compile(r"(vEnv\s+varchar\s*:=\s*)'[^']*'", re.IGNORECASE)
    new_sql, count = pattern.subn(rf"\1'{target_env}'", sql, count=1)
    if count == 0:
        raise ValueError("Variable vEnv introuvable dans le script : déploiement refusé.")
    return new_sql


# WAREHOUSE = ..., utilisé par ex. par les tables dynamiques et les tasks.
# Cette clause attend un identifiant littéral : on ne peut pas y mettre une
# variable de session (:vWarehouse), contrairement à la base
# (IDENTIFIER(:vEnv)). Convention des warehouses : un seul nom par usage
# (ex. COMPUTE_WH), décliné en deux variantes --
#   - NP_<nom>  : warehouse non-prod, partagé par DEV et QUA
#   - <nom>     : warehouse prod, sans préfixe
# On réécrit donc le préfixe NP_ (ajouté ou retiré selon la cible), quel que
# soit l'état laissé dans le fichier par le développeur.
NON_PROD_PREFIX = "NP_"

WAREHOUSE_PATTERN = re.compile(r"(\bWAREHOUSE\s*=\s*)([A-Za-z0-9_:]+)", re.IGNORECASE)


def force_target_warehouse_env(sql: str, target_env: str) -> str:
    """Ajoute ou retire le préfixe NP_ de chaque warehouse référencé dans
    une clause WAREHOUSE = ..., selon que la cible est prod ou non."""

    def repl(match: re.Match) -> str:
        clause, name = match.group(1), match.group(2)
        if name.startswith(":"):
            return match.group(0)  # variable de session, rien à réécrire
        bare = name[len(NON_PROD_PREFIX):] if name.upper().startswith(NON_PROD_PREFIX) else name
        new_name = bare if target_env == "PRD" else f"{NON_PROD_PREFIX}{bare}"
        return f"{clause}{new_name}"

    return WAREHOUSE_PATTERN.sub(repl, sql)


ARTIFACT_DIR = os.environ.get("DEPLOYMENT_ARTIFACT_DIR", "deployment_artifact")


def write_combined_deployment_file(
    target_env: str,
    order: list[str],
    reasons: list[str],
    sql_by_file: dict[str, str],
    results: list[tuple[str, bool, str]],
) -> str:
    """Regroupe le SQL qui sera (ou a été) envoyé à Snowflake pour chaque
    fichier (déjà substitué vEnv/warehouse) en un seul fichier de
    déploiement, dans l'ordre calculé par compute_deployment_order.

    Appelé une première fois AVANT toute exécution (`results` vide : tous les
    fichiers sont marqués PLANIFIÉ) afin que l'artefact existe même si
    Snowflake n'est jamais contacté (échec de connexion, job annulé...), puis
    une seconde fois APRÈS la boucle de déploiement pour remplacer ce statut
    par le résultat réel (OK / ÉCHEC) de chaque fichier. Sert de preuve
    d'audit — ce fichier est ensuite zippé et publié sur la PR (voir le
    workflow) : c'est l'exact contenu envoyé, pas le contenu du dépôt."""
    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    status_by_file = {f: ok for f, ok, _ in results}

    def status_label(f: str) -> str:
        if f not in status_by_file:
            return "PLANIFIÉ (pas encore exécuté)"
        return "OK" if status_by_file[f] else "ÉCHEC"

    banner_width = 70
    blocks = [
        f"-- Fichier de déploiement regroupé — cible {target_env}",
        f"-- Généré le {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"-- {len(order)} fichier(s), dans l'ordre de déploiement calculé "
        "(voir manifest.md pour le détail des dépendances).",
        "",
    ]
    for i, f in enumerate(order, start=1):
        blocks.append("-" * banner_width)
        blocks.append(f"-- [{i}/{len(order)}] {f}  ({status_label(f)})")
        blocks.append("-" * banner_width)
        blocks.append(sql_by_file.get(f, "-- (non généré : échec avant substitution)"))
        blocks.append("")

    out_path = os.path.join(ARTIFACT_DIR, f"deployment_{target_env}.sql")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(blocks))

    manifest_lines = [
        f"# Déploiement {target_env}",
        "",
        "## Ordre de déploiement",
        "",
    ]
    mark_by_label = {"OK": "✅", "ÉCHEC": "❌", "PLANIFIÉ (pas encore exécuté)": "⏳"}
    for i, f in enumerate(order, start=1):
        mark = mark_by_label[status_label(f)]
        manifest_lines.append(f"{i}. {mark} `{f}`")
    manifest_lines += ["", "## Dépendances détectées", ""]
    manifest_lines += [f"- {r}" for r in reasons] or ["- (aucune)"]
    manifest_path = os.path.join(ARTIFACT_DIR, "manifest.md")
    with open(manifest_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(manifest_lines) + "\n")

    log(f"📦 Fichier de déploiement regroupé écrit : {out_path}")
    return out_path


def connect() -> snowflake.connector.SnowflakeConnection:
    private_key_der = load_private_key(
        os.environ["SNOWFLAKE_PRIVATE_KEY"],
        os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"),
    )
    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        private_key=private_key_der,
        role=os.environ["SNOWFLAKE_ROLE"],
        warehouse=os.environ["SNOWFLAKE_WAREHOUSE"],
    )


def main(argv: list[str]) -> int:
    dry_run = "--dry-run" in argv
    argv = [a for a in argv if a != "--dry-run"]

    target_env = os.environ.get("TARGET_ENV", "")
    if target_env not in ALLOWED_ENVS:
        print(f"::error::TARGET_ENV invalide ou absent : '{target_env}' (attendu QUA ou PRD).")
        return 1

    if not dry_run:
        missing_secrets = [name for name in REQUIRED_SECRETS if not os.environ.get(name)]
        if missing_secrets:
            names = ", ".join(missing_secrets)
            env_name = ENVIRONMENT_NAME[target_env]
            log(f"❌ Secret(s) manquant(s) pour l'environnement {target_env} : {names}")
            print(
                f"::error title=Secrets manquants::L'Environment GitHub '{env_name}' n'a pas "
                f"(encore) ces secrets configurés : {names}. Voir README.md section 3.1 "
                "(Environment secrets)."
            )
            write_step_summary(
                f"### Déploiement {target_env}\n\n"
                f"❌ Secret(s) manquant(s) : {names}\n\n"
                f"À configurer dans Settings > Environments > {env_name} > Environment secrets.\n"
            )
            return 1

    files = [f for f in argv if f.strip()]
    if not files:
        log("Aucun fichier SQL à déployer.")
        return 0

    log(f"Déploiement demandé sur {target_env} pour {len(files)} fichier(s) : {', '.join(files)}")

    try:
        result = compute_deployment_order(files)
    except ValueError as exc:
        log(f"❌ Ordonnancement impossible : {exc}")
        print(f"::error title=Ordonnancement des dépendances::{exc}")
        write_step_summary(f"### Déploiement {target_env}\n\n❌ Ordonnancement impossible : {exc}\n")
        return 1

    files = result.order
    log("Ordre de déploiement retenu :")
    for f in files:
        log(f"  - {f}")
    for r in result.reasons:
        log(f"  (raison : {r})")

    results: list[tuple[str, bool, str]] = []  # (fichier, succès, détail)
    sql_by_file: dict[str, str] = {}  # SQL qui sera envoyé, après substitution

    # On calcule et on écrit le fichier de déploiement regroupé AVANT de
    # contacter Snowflake : l'artefact (et son zip, voir le workflow) existe
    # donc même si la connexion échoue ou si le job est annulé — tous les
    # fichiers y apparaissent marqués PLANIFIÉ (`results` encore vide).
    for file_path in files:
        try:
            with open(file_path, encoding="utf-8") as fh:
                sql = fh.read()
            sql = force_target_env(sql, target_env)
            sql = force_target_warehouse_env(sql, target_env)
            sql_by_file[file_path] = sql
        except Exception as exc:  # noqa: BLE001
            log(f"❌ Substitution impossible sur {file_path} : {exc}")
            print(f"::error file={file_path},title=Substitution vEnv/warehouse::{exc}")
            write_step_summary(f"### Déploiement {target_env}\n\n❌ Substitution impossible sur `{file_path}` : {exc}\n")
            write_combined_deployment_file(target_env, files, result.reasons, sql_by_file, results)
            return 1

    write_combined_deployment_file(target_env, files, result.reasons, sql_by_file, results)

    if dry_run:
        log(f"🔍 --dry-run : aperçu écrit, Snowflake non contacté ({len(files)} fichier(s)).")
        write_step_summary(
            f"### Aperçu du déploiement {target_env} (avant validation)\n\n"
            f"🔍 {len(files)} fichier(s), aucune exécution réelle. Voir l'artefact joint pour "
            "le SQL exact qui sera envoyé si ce déploiement est validé.\n"
        )
        return 0

    try:
        conn = connect()
    except Exception as exc:  # noqa: BLE001
        cause = describe_snowflake_error(exc)
        log(f"❌ Connexion à Snowflake impossible : {cause}")
        print(f"::error title=Connexion Snowflake::{cause}")
        write_step_summary(f"### Déploiement {target_env}\n\n❌ Connexion à Snowflake impossible : {cause}\n")
        return 1

    log(f"Connecté à Snowflake (account={os.environ['SNOWFLAKE_ACCOUNT']}, role={os.environ['SNOWFLAKE_ROLE']}, warehouse={os.environ['SNOWFLAKE_WAREHOUSE']})")
    try:
        cur = conn.cursor()
        for file_path in files:
            start = time.monotonic()
            log(f"--- Déploiement de {file_path} sur {target_env} ---")
            try:
                sql = sql_by_file[file_path]
                cur.execute(sql)
                rows = list(cur)
                for row in rows:
                    log(f"  résultat : {row}")

                elapsed = time.monotonic() - start
                log(f"✅ {file_path} déployé en {elapsed:.1f}s")
                results.append((file_path, True, rows[0][0] if rows else "OK"))
            except Exception as exc:  # noqa: BLE001
                elapsed = time.monotonic() - start
                cause = describe_snowflake_error(exc)
                log(f"❌ Échec sur {file_path} après {elapsed:.1f}s : {cause}")
                print(f"::error file={file_path},title=Échec du déploiement {target_env}::{cause}")
                results.append((file_path, False, cause))
                raise
    except Exception as exc:  # noqa: BLE001
        log(f"❌ Déploiement {target_env} interrompu : {exc.__class__.__name__}: {exc}")
        write_step_summary(_summary(target_env, results, interrupted=True))
        write_combined_deployment_file(target_env, files, result.reasons, sql_by_file, results)
        return 1
    finally:
        conn.close()

    log(f"✅ {len(files)} script(s) déployé(s) sur {target_env}.")
    write_step_summary(_summary(target_env, results, interrupted=False))
    write_combined_deployment_file(target_env, files, result.reasons, sql_by_file, results)
    return 0


def _summary(target_env: str, results: list[tuple[str, bool, str]], interrupted: bool) -> str:
    rows = "\n".join(
        f"| `{f}` | {'✅' if ok else '❌'} | {detail} |" for f, ok, detail in results
    )
    status = "❌ Interrompu (voir la cause ci-dessous)" if interrupted else "✅ Terminé"
    return (
        f"### Déploiement {target_env}\n\n"
        f"{status}\n\n"
        "| Fichier | Statut | Détail |\n"
        "|---|---|---|\n"
        f"{rows}\n"
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
