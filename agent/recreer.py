"""Recrée l'agent Dograh à partir des seuls fichiers de ce répertoire.

Le graphe versionné ne suffit pas à lui seul : ses nœuds désignent des outils par
identifiant, et ces identifiants n'existent pas sur une installation neuve. Ce
script recrée les outils, les relie au jeton de service, remplace les
identifiants dans le graphe, pose la configuration de langue et de voix, puis
publie le workflow.

Usage :

    export DOGRAH_API_KEY=...        # clé de compte Dograh
    export BACKEND_TOKEN=...         # jeton du backend de courses
    export DOGRAH_BACKEND_BASE_URL=http://host.docker.internal:8080
    uv run python agent/recreer.py --nom "Standard de rdv - inbound"

    # ne créer que le workflow, sans toucher aux objets du compte :
    uv run python agent/recreer.py --nom "essai" --sans-compte

Il est idempotent sur les outils : un outil du même nom est mis à jour plutôt que
dupliqué. Il ne l'est pas sur le workflow, créé à chaque appel.

ATTENTION — `--nom` N'ISOLE QUE LE WORKFLOW. Les outils, le jeton de service et
la configuration sont à l'échelle du COMPTE : un passage les réécrit, quel que
soit le nom donné au workflow. Lancer avec un `DOGRAH_BACKEND_BASE_URL` faux —
`localhost` au lieu de `host.docker.internal` — réécrit les six outils de
production avec une URL injoignable depuis le conteneur, et l'agent publié
appelle dans le vide sans que rien le signale. L'URL substituée est affichée
avant toute écriture : c'est la ligne à lire. Pour vérifier un graphe sans
risquer le reste, employer `--sans-compte`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

RACINE = Path(__file__).resolve().parent
CREDENTIAL_NOM = "Backend taxi — jeton de service"

# Ce que le dépôt impose à un outil, et donc ce qu'une mise à jour réaligne.
# `category` en fait partie : le contrôle du README le compare, et l'omettre du
# PUT rendait sa divergence permanente — signalée à chaque contrôle, corrigée
# par aucun passage du script.
CHAMPS_OUTIL = ("name", "description", "category", "icon", "icon_color", "definition")


def _reglage(nom: str) -> str:
    valeur = os.environ.get(nom)
    if not valeur:
        sys.exit(f"{nom} manque dans l'environnement")
    return valeur


class Dograh:
    """Le strict nécessaire de l'API, avec l'en-tête qui va bien.

    `X-API-Key` et non `Authorization: Bearer` : ce dernier rend « 401 Invalid or
    expired token », un message qui accuse la clé alors que c'est l'en-tête qui
    est faux. Mesuré, et le README de `deploy/` le raconte.
    """

    def __init__(self, base: str, cle: str) -> None:
        self.base = base.rstrip("/")
        self.cle = cle

    def appeler(self, chemin: str, methode: str = "GET", corps: Any = None) -> Any:
        donnees = json.dumps(corps).encode() if corps is not None else None
        requete = urllib.request.Request(
            f"{self.base}{chemin}",
            data=donnees,
            method=methode,
            headers={"X-API-Key": self.cle, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(requete) as reponse:
                return json.loads(reponse.read())
        except urllib.error.HTTPError as erreur:
            detail = erreur.read().decode("utf-8", "replace")[:400]
            sys.exit(f"{methode} {chemin} → {erreur.code} : {detail}")


def credential(api: Dograh, jeton: str) -> str:
    """Rend l'identifiant du jeton de service, en le créant s'il manque.

    Le jeton lui-même ne se versionne pas : il vient de `BACKEND_TOKEN`. Ce qui
    se versionne est le fait qu'il existe, son nom et son type.
    """
    for existant in api.appeler("/api/v1/credentials/"):
        if existant["name"] == CREDENTIAL_NOM:
            print(f"  credential déjà présent : {existant['uuid']}")
            return str(existant["uuid"])
    cree = api.appeler(
        "/api/v1/credentials/",
        "POST",
        {
            "name": CREDENTIAL_NOM,
            "description": "BACKEND_TOKEN du backend de courses, présenté en Bearer.",
            "credential_type": "bearer_token",
            "credential_data": {"token": jeton},
        },
    )
    print(f"  credential créé : {cree['uuid']}")
    return str(cree["uuid"])


def outils(api: Dograh, credential_uuid: str, base_backend: str) -> dict[str, str]:
    """Crée ou met à jour les six outils, et rend leurs identifiants par nom.

    **Ces outils sont à l'échelle du compte, pas du workflow.** Un `--nom`
    distinct n'isole donc rien ici : les six de production sont réécrits. La
    conséquence à surveiller est l'URL, qu'on affiche avant toute écriture — un
    `DOGRAH_BACKEND_BASE_URL` faux, `localhost` au lieu de
    `host.docker.internal`, la rend injoignable depuis le conteneur et l'agent
    publié appelle dans le vide, sans que rien le signale.
    """
    gabarit = (RACINE / "tools.json").read_text()
    declares = json.loads(
        gabarit.replace("${CREDENTIAL_BACKEND}", credential_uuid).replace(
            "${BACKEND_BASE_URL}", base_backend.rstrip("/")
        )
    )
    print(f"  outils du COMPTE réécrits, URL du backend : {base_backend.rstrip('/')}")
    presents = {o["name"]: o["tool_uuid"] for o in api.appeler("/api/v1/tools/")}
    par_nom: dict[str, str] = {}
    for outil in declares:
        nom = outil["name"]
        if nom in presents:
            # Tout, et pas seulement la définition : une description ou une icône
            # modifiée dans l'interface se réaligne sur le dépôt, qui fait foi.
            api.appeler(
                f"/api/v1/tools/{presents[nom]}",
                "PUT",
                {cle: outil[cle] for cle in CHAMPS_OUTIL},
            )
            par_nom[nom] = presents[nom]
            print(f"  outil mis à jour : {nom}")
        else:
            cree = api.appeler("/api/v1/tools/", "POST", outil)
            par_nom[nom] = cree["tool_uuid"]
            print(f"  outil créé : {nom}")
    return par_nom


def _est_masquee(valeur: object) -> bool:
    """Une valeur que l'API a caviardée avant de la rendre.

    Les clés de service reviennent en `***********************…DdQG`. Les
    renvoyer telles quelles écraserait la vraie clé par des astérisques — le
    premier jet de ce script faisait exactement ce que sa propre docstring
    décrivait comme destructeur.
    """
    return isinstance(valeur, str) and "*" in valeur


def configuration(api: Dograh) -> None:
    """Pose la langue d'écoute et la voix, sans toucher aux clés de service.

    **Un champ omis est laissé inchangé, et c'est mesuré** : la configuration a
    été réécrite sans `tts.speed`, et `tts.speed` valait toujours 1.0 ensuite.
    C'est ce qui autorise à retirer les valeurs masquées du corps envoyé plutôt
    qu'à les recopier.

    **La relecture est ce qui garantit quelque chose**, et elle seule : afficher
    ce que le fichier demandait — ce que faisait le premier jet — dit
    « configuration posée » aussi bien quand le service a tout ignoré. Ici chaque
    champ déclaré est relu et comparé, et un écart arrête tout.

    `/validate` s'y ajoute, mais ne prouve rien à lui seul : sur ce compte il
    rend `{"status": []}` de façon stable, et une garde « aucun message n'est en
    erreur » passe alors à vide. On l'affiche donc brut plutôt que de le
    présenter comme un feu vert, et on n'arrête que sur un message explicitement
    autre qu'« ok ».
    """
    declaree = json.loads((RACINE / "configuration.json").read_text())
    actuelle = api.appeler("/api/v1/user/configurations/user")

    corps = {
        service: {
            champ: valeur
            for champ, valeur in (contenu or {}).items()
            if not _est_masquee(valeur)
        }
        for service, contenu in actuelle.items()
        if isinstance(contenu, dict)
    }
    for service, champs in declaree.items():
        if not service.startswith("_"):
            corps.setdefault(service, {}).update(champs)

    api.appeler("/api/v1/user/configurations/user", "PUT", corps)

    relue = api.appeler("/api/v1/user/configurations/user")
    for service, champs in declaree.items():
        if service.startswith("_"):
            continue
        for champ, attendu in champs.items():
            obtenu = (relue.get(service) or {}).get(champ)
            if obtenu != attendu:
                sys.exit(
                    f"configuration : {service}.{champ} vaut {obtenu!r} "
                    f"après écriture, {attendu!r} était demandé"
                )
    verdict = api.appeler("/api/v1/user/configurations/user/validate")
    fautifs = [e for e in verdict.get("status", []) if e.get("message") != "ok"]
    if fautifs:
        sys.exit(f"configuration refusée par le service : {fautifs}")
    print(
        "  configuration relue et conforme : "
        f"stt={(relue.get('stt') or {}).get('language')} "
        f"voix={(relue.get('tts') or {}).get('voice')}"
    )
    print(f"  validate rend {verdict.get('status')} — vide ne veut pas dire bon")


def graphe(api: Dograh, nom: str, par_nom: dict[str, str]) -> int:
    """Crée le workflow avec les identifiants d'outils de CETTE installation.

    C'est le cœur du problème que cette story ferme : `workflow.json` désigne ses
    outils par identifiant, et ceux du dépôt sont ceux de la machine où le graphe
    a été construit. Sans remplacement, les nœuds arrivent sans aucun outil et
    l'agent ne sait plus rien faire — sans rien signaler.
    """
    export = json.loads((RACINE / "workflow.json").read_text())
    definition = remplacer_les_outils(
        export["workflow_definition"], _table_des_outils(export), par_nom
    )

    cree = api.appeler(
        "/api/v1/workflow/create/definition",
        "POST",
        {"name": nom, "workflow_definition": definition},
    )
    identifiant = int(cree["id"])

    # `create/definition` publie déjà ce qu'il crée : republier rend « No draft
    # to publish », un 400 qui arrêterait le script sur une réussite. On ne
    # publie donc que s'il reste un brouillon, ce qui couvre les deux cas sans
    # supposer lequel se présente.
    etat = api.appeler(f"/api/v1/workflow/fetch/{identifiant}")
    if etat.get("version_status") != "published":
        api.appeler(f"/api/v1/workflow/{identifiant}/publish", "POST", {})
        etat = api.appeler(f"/api/v1/workflow/fetch/{identifiant}")
    print(
        f"  workflow créé : id {identifiant}, "
        f"version {etat['version_number']} {etat['version_status']}"
    )
    return identifiant


def remplacer_les_outils(
    definition: dict[str, Any],
    ancien_vers_nom: dict[str, str],
    par_nom: dict[str, str],
) -> dict[str, Any]:
    """Réécrit les `tool_uuids` du graphe avec ceux de l'installation visée.

    Fonction à part, et pure, parce que c'est **la seule chose que cette story
    ajoute et que rien d'autre ne peut vérifier** : sur l'installation où le
    graphe a été construit, les identifiants du dépôt sont déjà les bons et le
    remplacement ne change rien. Elle s'éprouve donc à vide, avec une table
    d'identifiants fabriquée — `agent/tests/test_recreer.py`, qui tue l'inversion
    de la table comme le tri accidentel de la liste.
    """
    manquants = set(ancien_vers_nom.values()) - set(par_nom)
    if manquants:
        # Côté installation, et non côté dépôt : en `--sans-compte`, `par_nom`
        # vient de ce qui est en place, et accuser `tools.json` enverrait
        # l'opérateur chercher dans un fichier qui les contient tous les six.
        sys.exit(
            f"outils absents de l'installation visée : {sorted(manquants)} — "
            "lancer sans --sans-compte pour les créer"
        )

    for noeud in definition["nodes"]:
        anciens = noeud["data"].get("tool_uuids")
        if anciens:
            # L'ordre est significatif — `date_du_jour` en premier conditionne
            # tout le reste dans les prompts — donc une liste, jamais un set.
            noeud["data"]["tool_uuids"] = [
                par_nom[ancien_vers_nom[ancien]] for ancien in anciens
            ]
    return definition


def _table_des_outils(export: dict[str, Any]) -> dict[str, str]:
    """Associe chaque identifiant d'outil du dépôt au nom de l'outil.

    Le graphe ne porte que des identifiants ; c'est `outils.json` — la table
    versionnée à côté — qui dit lequel est lequel. L'ordre des `tool_uuids` d'un
    nœud est significatif et se conserve.
    """
    brut: dict[str, str] = json.loads((RACINE / "outils.json").read_text())
    inconnus = [
        u
        for n in export["workflow_definition"]["nodes"]
        for u in (n["data"].get("tool_uuids") or [])
        if u not in brut
    ]
    if inconnus:
        sys.exit(
            f"identifiants d'outils absents de outils.json : {sorted(set(inconnus))}"
        )
    return brut


def outils_existants(api: Dograh) -> dict[str, str]:
    """Les identifiants des outils déjà en place, sans rien écrire.

    Le pendant de `outils()` pour `--sans-compte` : le graphe a quand même besoin
    de la correspondance nom → identifiant, mais rien du compte ne bouge.
    """
    par_nom = {o["name"]: o["tool_uuid"] for o in api.appeler("/api/v1/tools/")}
    print(f"  outils du compte laissés tels quels : {len(par_nom)} présents")
    return par_nom


def main() -> None:
    # `RawDescriptionHelpFormatter` parce que la docstring contient un bloc de
    # commandes : le formateur par défaut recolle les lignes, et « export
    # DOGRAH_API_KEY=... # clé de compte Dograh export BACKEND_TOKEN=... »
    # devient une phrase que personne ne peut copier.
    arguments = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    arguments.add_argument(
        "--nom",
        default="Standard de rdv - inbound",
        help="nom du workflow créé. N'isole que lui : voir l'avertissement.",
    )
    arguments.add_argument(
        "--dograh",
        default="http://localhost:8000",
        help="racine de l'API Dograh.",
    )
    arguments.add_argument(
        "--sans-compte",
        action="store_true",
        help="ne créer que le workflow ; laisser outils, jeton et configuration "
        "intacts. Suppose que les outils existent déjà.",
    )
    choix = arguments.parse_args()

    api = Dograh(choix.dograh, _reglage("DOGRAH_API_KEY"))
    print("recréation de l'agent :")
    if choix.sans_compte:
        par_nom = outils_existants(api)
    else:
        uuid_credential = credential(api, _reglage("BACKEND_TOKEN"))
        par_nom = outils(api, uuid_credential, _reglage("DOGRAH_BACKEND_BASE_URL"))
        configuration(api)
    graphe(api, choix.nom, par_nom)


if __name__ == "__main__":
    main()
