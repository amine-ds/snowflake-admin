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
     égalités par zone (brz < slv < gld), puis par type d'objet, puis par
     ordre alphabétique du chemin — déterministe, donc reproductible d'un
     environnement à l'autre. Une boucle fait échouer le calcul avec le
     détail des fichiers en cause.

Ce module n'a aucune dépendance lourde (pas de snowflake-connector, pas de
cryptography) : il est importé tel quel par lint_sql.py (pour afficher
l'ordre et la justification de chaque dépendance dans le résumé de la PR,
AVANT toute validation manuelle) et par deploy_snowflake.py (pour
réellement ordonner l'exécution).
"""
import re
from pathlib import Path

# Préfixes d'environnement reconnus dans un nom d'objet en dur, à retirer
# pour comparer les noms indépendamment de l'environnement.
ENV_NAME_PREFIXES = ("DEV_", "QUA_", "PRD_", "NP_")

# Ordre de déploiement des zones, de la source vers les couches dérivées.
LAYER_ORDER = ["brz", "slv", "gld"]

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


def zone_of(path: str) -> str | None:
    """Extrait le nom de zone depuis sql/<zone>/... (insensible à la casse)."""
    parts = Path(path).parts
    if len(parts) >= 2 and parts[0].lower() == "sql":
        return parts[1].lower()
    return None


def _zone_rank(path: str) -> int:
    zone = zone_of(path)
    return LAYER_ORDER.index(zone) if zone in LAYER_ORDER else len(LAYER_ORDER)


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
            key=lambda f: (_zone_rank(f), file_info[f]["type"], f),
        )
        if not ready:
            cycle = ", ".join(sorted(remaining))
            raise ValueError(f"Dépendance circulaire détectée entre : {cycle}")
        picked = ready[0]
        ordered.append(picked)
        remaining.discard(picked)

    return OrderingResult(ordered, reasons)
