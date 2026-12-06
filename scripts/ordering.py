#!/usr/bin/env python3
"""Calcule l'ordre de déploiement des fichiers .sql d'une PR, par détection
automatique des dépendances entre eux.

Principe (volontairement naïf — pas un vrai parseur SQL) :
  1. Pour chaque fichier, on repère l'objet qu'il crée : on trouve la
     clause CREATE ... IDENTIFIER(:var), puis on résout la valeur littérale
     de `var` en remontant les concaténations (`||`) du DECLARE jusqu'à un
     littéral ('...'). Si ce littéral contient un ou plusieurs points
     (base.schéma.objet), on ne garde que le dernier segment ; si ce
     segment commence par un préfixe d'environnement connu (DEV_/QUA_/
     PRD_/NP_), on le retire — pour comparer les noms indépendamment de
     l'environnement et de la convention utilisée.
  2. Pour chaque paire de fichiers (A, B) de la PR : si le nom d'objet de A
     apparaît comme mot entier dans le texte de B (hors commentaires),
     alors A doit être déployé avant B. Un faux positif (contrainte en
     trop) est sans gravité ; seule une boucle est bloquante.
  3. Un script peut aussi déclarer une dépendance que la détection
     automatique ne peut pas voir (SQL dynamique, nom construit morceau
     par morceau) via un commentaire :
         -- depends-on: NOM_OBJET[, AUTRE_NOM, ...]
     Une dépendance vers un objet absent de la PR (donc déjà déployé par
     une PR précédente) est silencieusement ignorée : il n'y a pas
     d'ordre à gérer avec un objet qui existe déjà dans l'environnement
     cible.
  4. Tri topologique du graphe de dépendances obtenu, en départageant les
     égalités par zone, puis par type d'objet, puis par ordre alphabétique
     du chemin — déterministe, donc reproductible d'un environnement à
     l'autre. Une boucle fait échouer le calcul avec le détail des
     fichiers en cause.

Zones et convention de dossiers : ce module sert plusieurs dépôts
appelants, qui n'organisent pas forcément leur SQL de la même façon (ex.
`sql/brz/fichier.sql` chez l'un, `SILV/Dynamic_Tables/fichier.sql` chez un
autre, avec des noms de zone différents). Plutôt que de coder en dur une
seule convention, la zone d'un fichier est le premier segment de son
chemin (à n'importe quelle profondeur) qui correspond à une zone connue,
et "connue" se configure **par dépôt appelant** via un fichier
`pipeline-zones.json` à sa racine — voir `load_zone_ranks()`. Sans ce
fichier, la convention par défaut (`brz`/`slv`/`gld`) s'applique, donc les
dépôts existants qui l'utilisent déjà n'ont rien à changer.

Ce module n'a aucune dépendance lourde (pas de snowflake-connector, pas de
cryptography) : il est importé tel quel par lint_sql.py (pour afficher
l'ordre et la justification de chaque dépendance dans le résumé de la PR,
AVANT toute validation manuelle) et par deploy_snowflake.py (pour
réellement ordonner l'exécution).
"""
import json
import re
from pathlib import Path

# Préfixes d'environnement reconnus dans un nom d'objet en dur, à retirer
# pour comparer les noms indépendamment de l'environnement.
ENV_NAME_PREFIXES = ("DEV_", "QUA_", "PRD_", "NP_")

# Préfixe warehouse non-prod (voir deploy_snowflake.py:force_target_warehouse_env).
NON_PROD_WAREHOUSE_PREFIX = "NP_"

# Repèrent les deux champs que le déploiement réécrit automatiquement après
# coup (vEnv, préfixe NP_ du warehouse — voir rewrite_deployed_state.py) :
# utilisés par normalize_env_fields() pour neutraliser ces valeurs avant de
# comparer deux versions d'un même fichier venant de branches différentes.
VENV_LITERAL_PATTERN = re.compile(r"(vEnv\s+varchar\s*:=\s*)'[^']*'", re.IGNORECASE)
WAREHOUSE_FIELD_PATTERN = re.compile(r"(\bWAREHOUSE\s*=\s*)([A-Za-z0-9_:]+)", re.IGNORECASE)

# Convention par défaut (ex. Manitowoc : sql/brz/..., sql/slv/..., sql/gld/...),
# utilisée si le dépôt appelant ne fournit pas de pipeline-zones.json.
DEFAULT_ZONE_RANKS = {"brz": 0, "slv": 1, "gld": 2}

# Nom du fichier de configuration, à la racine du dépôt appelant : un objet
# JSON {"NOM_ZONE": rang, ...} (insensible à la casse). Deux zones avec le
# même rang sont déployées indifféremment l'une avant l'autre (ex. un bronze
# "restreint" au même niveau que le bronze normal). Exemple pour un dépôt
# organisé en <ZONE>/<TypeObjet>/fichier.sql plutôt que sql/<zone>/fichier.sql :
#   {"BROZ": 0, "BROZ_RESTRICTED": 0, "SILV": 1, "Gold": 2}
ZONE_CONFIG_FILENAME = "pipeline-zones.json"

COMMENT_PATTERN_BLOCK = re.compile(r"/\*.*?\*/", re.DOTALL)
COMMENT_PATTERN_LINE = re.compile(r"--[^\n]*")

DECLARE_VAR_PATTERN = re.compile(r"\b(v\w+)\s+varchar\s*:=\s*(.+?);", re.IGNORECASE | re.DOTALL)

CREATE_OBJECT_PATTERN = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:DYNAMIC\s+)?(TABLE|VIEW|TASK)\b"
    r"(?:(?!;).)*?IDENTIFIER\s*\(\s*:(\w+)\s*\)",
    re.IGNORECASE | re.DOTALL,
)

DEPENDS_ON_PATTERN = re.compile(r"--\s*depends-on\s*:\s*(.+)", re.IGNORECASE)


def strip_comments(sql: str) -> str:
    """Retire les commentaires -- et /* */ pour éviter les faux positifs."""
    sql = COMMENT_PATTERN_BLOCK.sub("", sql)
    sql = COMMENT_PATTERN_LINE.sub("", sql)
    return sql


def normalize_env_fields(sql: str) -> str:
    """Neutralise les deux champs que le déploiement réécrit automatiquement
    (valeur de vEnv, préfixe NP_ du warehouse), pour comparer deux versions
    d'un même fichier sans que cette réécriture ne les fasse paraître
    différentes. Sert à détecter les VRAIS changements d'une PR : une
    branche de ticket créée depuis PRD hérite de l'état « post-prod » de
    tous les fichiers déjà promus (pas seulement ceux qu'elle modifie), qui
    diffère de l'état « post-qual » resté sur QUAL — sans cette
    normalisation, ces fichiers non modifiés paraîtraient changés et
    seraient redéployés par erreur en même temps que le vrai contenu de la
    PR (voir list_changed_sql.py)."""
    sql = VENV_LITERAL_PATTERN.sub(r"\1'__ENV__'", sql)

    def repl(match: re.Match) -> str:
        clause, name = match.group(1), match.group(2)
        if name.startswith(":"):
            return match.group(0)  # variable de session, rien à neutraliser
        bare = name[len(NON_PROD_WAREHOUSE_PREFIX):] if name.upper().startswith(NON_PROD_WAREHOUSE_PREFIX) else name
        return f"{clause}__WAREHOUSE_{bare.upper()}__"

    return WAREHOUSE_FIELD_PATTERN.sub(repl, sql)


def load_zone_ranks() -> dict[str, int]:
    """Charge la configuration des zones depuis <racine du dépôt appelant>/
    pipeline-zones.json si présent, sinon renvoie la convention par défaut
    (brz/slv/gld). Les clés sont normalisées en minuscules."""
    config_path = Path(ZONE_CONFIG_FILENAME)
    if not config_path.is_file():
        return dict(DEFAULT_ZONE_RANKS)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        return {str(name).lower(): int(rank) for name, rank in raw.items()}
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ValueError(f"{ZONE_CONFIG_FILENAME} invalide : {exc}") from exc


def zone_of(path: str, zone_ranks: dict[str, int] | None = None) -> str | None:
    """Renvoie le premier segment du chemin (à n'importe quelle profondeur)
    qui correspond à une zone connue (insensible à la casse), ou None si
    aucun segment ne correspond."""
    ranks = zone_ranks if zone_ranks is not None else load_zone_ranks()
    for part in Path(path).parts:
        if part.lower() in ranks:
            return part.lower()
    return None


def _zone_rank(path: str, zone_ranks: dict[str, int]) -> int:
    zone = zone_of(path, zone_ranks)
    return zone_ranks[zone] if zone is not None else len(zone_ranks) + 1


def parse_declared_vars(sql_no_comments: str) -> dict[str, str]:
    """Renvoie {nom_variable: expression_brute} pour chaque `vXxx varchar :=
    <expr>;` déclaré (dernière déclaration gagne en cas de redéclaration)."""
    return {m.group(1): m.group(2).strip() for m in DECLARE_VAR_PATTERN.finditer(sql_no_comments)}


def resolve_var_literal(name: str, declared: dict[str, str], _seen: set[str] | None = None) -> str | None:
    """Résout la valeur littérale d'une variable, en remontant les
    concaténations `a || b || c` jusqu'au dernier morceau qui référence une
    autre variable, récursivement, jusqu'à un littéral '...'. Renvoie None
    si la variable n'est pas déclarée ou si on ne peut rien résoudre
    (expression dynamique, boucle de variables, etc.)."""
    seen = _seen if _seen is not None else set()
    if name in seen or name not in declared:
        return None
    seen.add(name)

    expr = declared[name].strip()
    literal = re.fullmatch(r"'([^']*)'", expr)
    if literal:
        return literal.group(1)

    tokens = [t.strip() for t in expr.split("||")]
    var_refs = [t[1:] for t in tokens if re.fullmatch(r":\w+", t)]
    if not var_refs:
        return None
    return resolve_var_literal(var_refs[-1], declared, seen)


def detect_object_name(sql_no_comments: str) -> tuple[str, str] | None:
    """Renvoie (type_objet, nom_objet_sans_prefixe_env) créé par ce script,
    ou None si aucun CREATE ... IDENTIFIER(:var) résoluble n'a été trouvé."""
    match = CREATE_OBJECT_PATTERN.search(sql_no_comments)
    if not match:
        return None

    obj_type, var_name = match.group(1).upper(), match.group(2)
    literal = resolve_var_literal(var_name, parse_declared_vars(sql_no_comments))
    if not literal:
        return None

    bare = literal.rsplit(".", 1)[-1]
    for prefix in ENV_NAME_PREFIXES:
        if bare.upper().startswith(prefix):
            bare = bare[len(prefix):]
            break
    return obj_type, bare


def read_depends_on_names(sql_raw: str) -> list[str]:
    """Lit les dépendances `-- depends-on: NOM[, NOM...]` déclarées dans le
    fichier (dérogation manuelle pour les cas hors de portée de la
    détection automatique, ex. SQL dynamique)."""
    names: list[str] = []
    for match in DEPENDS_ON_PATTERN.finditer(sql_raw):
        names += [n.strip() for n in match.group(1).split(",") if n.strip()]
    return names


class OrderingResult:
    def __init__(self, order: list[str], reasons: list[str]):
        self.order = order
        self.reasons = reasons


def compute_deployment_order(files: list[str]) -> OrderingResult:
    """Calcule l'ordre de déploiement des `files` (chemins), en ne
    considérant que les dépendances ENTRE ces fichiers (un objet utilisé
    mais absent de `files` existe déjà dans l'environnement cible, donc
    n'a pas besoin d'ordre). Lève ValueError en cas de dépendance
    circulaire, avec le détail des fichiers impliqués."""
    zone_ranks = load_zone_ranks()

    file_info: dict[str, dict] = {}
    for f in files:
        raw = Path(f).read_text(encoding="utf-8")
        clean = strip_comments(raw)
        detected = detect_object_name(clean)
        file_info[f] = {
            "clean": clean,
            "type": detected[0] if detected else "",
            "object": detected[1] if detected else None,
            "depends_on_names": read_depends_on_names(raw),
        }

    object_to_file = {
        data["object"]: f for f, data in file_info.items() if data["object"]
    }

    deps: dict[str, set[str]] = {f: set() for f in files}
    reasons: list[str] = []

    for f in files:
        for other_f, other_data in file_info.items():
            if other_f == f or not other_data["object"]:
                continue
            pattern = re.compile(rf"\b{re.escape(other_data['object'])}\b")
            if pattern.search(file_info[f]["clean"]) and other_f not in deps[f]:
                deps[f].add(other_f)
                reasons.append(f"{f} après {other_f} (référence détectée à '{other_data['object']}')")

        for name in file_info[f]["depends_on_names"]:
            target = object_to_file.get(name)
            if target and target != f and target not in deps[f]:
                deps[f].add(target)
                reasons.append(f"{f} après {target} (dérogation --depends-on: '{name}')")

    ordered: list[str] = []
    remaining = set(files)
    while remaining:
        ready = sorted(
            (f for f in remaining if deps[f] <= set(ordered)),
            key=lambda f: (_zone_rank(f, zone_ranks), file_info[f]["type"], f),
        )
        if not ready:
            cycle = ", ".join(sorted(remaining))
            raise ValueError(f"Dépendance circulaire détectée entre : {cycle}")
        picked = ready[0]
        ordered.append(picked)
        remaining.discard(picked)

    return OrderingResult(ordered, reasons)
