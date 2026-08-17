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
    #   ↑ n'écrit RIEN : énumère ce qui serait fait. C'est ici qu'on lit l'URL.

    uv run python agent/recreer.py --nom "Standard de rdv - inbound" --ecrire

    # ne créer que le workflow, sans toucher aux objets du compte :
    uv run python agent/recreer.py --nom "essai" --sans-compte --ecrire

Il est idempotent sur les outils : un outil du même nom est mis à jour plutôt que
dupliqué. Il ne l'est pas sur le workflow, créé à chaque appel.

ATTENTION — `--nom` N'ISOLE QUE LE WORKFLOW. Les outils, le jeton de service et
la configuration sont à l'échelle du COMPTE : un passage avec `--ecrire` les
réécrit, quel que soit le nom donné au workflow. Lancer avec un
`DOGRAH_BACKEND_BASE_URL` faux — `localhost` au lieu de `host.docker.internal` —
réécrirait les outils de production avec une URL injoignable depuis le
conteneur, et l'agent publié appellerait dans le vide sans que rien le signale.

C'est pourquoi la passe sans écriture est le défaut. Le premier jet se contentait
d'afficher l'URL juste avant d'écrire, et disait que c'était « la ligne à lire
avant de valider » : il n'y avait rien à valider, rien ne s'arrêtait, et
`credential()` créait même un objet avant que la ligne soit émise. Une ligne
qu'on lit après coup ne protège de rien.

Tout ce qui est écrit est relu, et un écart arrête : les outils champ par champ,
la configuration champ par champ, le workflow sur son statut et sur les outils
de chaque nœud. Le jeton de service, lui, ne se relit pas — l'API ne le rend
jamais —, alors on le fait servir : `_verifier_le_catalogue` exige que Dograh
ait vu les outils que le filtre promet, ce qu'il ne peut faire qu'après avoir
joint le serveur MCP et présenté le jeton.

Depuis la story 5.2, les outils du compte sont **trois façades MCP** et non plus
six outils HTTP : chaque nœud en reçoit une, dont le `tools_filter` reproduit ce
qu'il voyait avant. Dograh expose alors les opérations distantes au modèle sous
le nom `mcp__<outil>__<operation>` — c'est pourquoi les prompts nomment
`mcp__courses_annulation__annuler_course` et non `annuler_course`.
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

# Ce que rend `credential()` quand le jeton manque et qu'on n'écrit pas. Nommé
# plutôt qu'un uuid inventé : substitué dans le gabarit des outils, il se lit
# dans le plan affiché au lieu de s'y confondre avec un identifiant réel.
CREDENTIAL_A_CREER = "<jeton de service à créer>"

# Ce que le dépôt impose à un outil, et donc ce qu'une mise à jour réaligne.
#
# `category` n'y est pas, et ce n'est pas un oubli : `UpdateToolRequest` ne la
# déclare pas. Le PUT l'accepte en rendant 200 et la jette — mesuré, catégorie
# posée à « essai_bidon », relue « http_api ». Le POST de création, lui, la
# prend : `CreateToolRequest` la déclare. Une divergence de catégorie ne se
# corrige donc pas en relançant ce script, et `_relire_outil` le dit au lieu de
# laisser croire le contraire. Le premier jet l'incluait dans le PUT en
# affirmant que cela réparait la divergence signalée par le contrôle du README.
CHAMPS_OUTIL = ("name", "description", "icon", "icon_color", "definition")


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


def credential(api: Dograh, jeton: str, *, ecrire: bool) -> str:
    """Rend l'identifiant du jeton de service, en réalignant sa valeur.

    Le jeton lui-même ne se versionne pas : il vient de `BACKEND_TOKEN`. Ce qui
    se versionne est le fait qu'il existe, son nom et son type.

    **Un jeton déjà présent est réécrit, sans comparaison préalable**, comme
    `outils()` réaligne les outils du compte sur le dépôt. Comparer est impossible :
    `CredentialResponse` ne rend jamais `credential_data` — « never includes
    sensitive data » dans le schéma, et vérifié sur le compte, où le GET rend
    six champs dont aucun n'est la valeur. Le premier jet sortait donc sur
    « déjà présent » : après rotation de `BACKEND_TOKEN`, l'opérateur exportait
    le nouveau, lisait que tout allait bien, et l'agent publié continuait
    d'authentifier avec l'ancien — 401 pendant un appel client.

    Que le jeton posé soit le bon, seul le catalogue MCP peut le dire, et
    seulement après coup : Dograh ne découvre les outils distants qu'après
    s'être authentifié — voir `_verifier_le_catalogue`.

    Sans `--ecrire`, un jeton absent n'est pas créé : on rend un identifiant
    factice, que la suite substituera dans le gabarit des outils sans l'écrire
    nulle part. Le plan reste lisible, et rien du compte n'a bougé.
    """
    for existant in api.appeler("/api/v1/credentials/"):
        if existant["name"] == CREDENTIAL_NOM:
            uuid = str(existant["uuid"])
            if ecrire:
                api.appeler(
                    f"/api/v1/credentials/{uuid}",
                    "PUT",
                    {"credential_data": {"token": jeton}},
                )
                print(f"  credential réaligné sur BACKEND_TOKEN : {uuid}")
            else:
                print(f"  credential présent, jeton à réaligner : {uuid}")
            return uuid
    if not ecrire:
        print(f"  credential à créer : « {CREDENTIAL_NOM} »")
        return CREDENTIAL_A_CREER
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


def _avertir_sur_l_url(base_backend: str) -> None:
    """Dit ce que l'URL a d'inhabituel, sans deviner ce qu'elle devrait être.

    `localhost` désigne le conteneur Dograh lui-même, pas l'hôte : le backend
    tourne sur l'hôte, et `deploy/README.md` explique pourquoi
    `host.docker.internal` — déclaré par `extra_hosts` — est le nom qui marche en
    local. Un opérateur qui lance le script avec `localhost` réécrit les outils
    du compte avec une URL injoignable, et l'agent publié appelle dans le vide
    sans que rien le signale.

    On avertit, on ne refuse pas : sur un VPS où Dograh et le backend partagent
    la machine, `localhost` peut être exactement la bonne valeur. Refuser
    supposerait connaître le déploiement ; le dire laisse la décision à qui la
    connaît.
    """
    hote = base_backend.rstrip("/")
    if "localhost" in hote or "127.0.0.1" in hote:
        print(
            f"  ATTENTION : {hote} désigne le conteneur Dograh lui-même. Depuis la\n"
            "             pile locale, le backend se joint par host.docker.internal —\n"
            "             voir deploy/README.md. Sur un VPS partagé, c'est correct."
        )


def _sans_catalogue(definition: Any) -> Any:
    """La définition privée du catalogue que le serveur y dépose lui-même.

    `discovered_tools` est marqué « Do not author this field; the server fills
    it » : le dépôt ne le déclare pas, le service le remplit, et les comparer
    ferait échouer la relecture sur un champ que personne n'a écrit.
    """
    if not isinstance(definition, dict):
        return definition
    config = definition.get("config")
    if not isinstance(config, dict) or "discovered_tools" not in config:
        return definition
    return {
        **definition,
        "config": {c: v for c, v in config.items() if c != "discovered_tools"},
    }


def _verifier_le_catalogue(relu: dict[str, Any], declare: dict[str, Any]) -> None:
    """Vérifie qu'un outil MCP a bien découvert ce que son filtre promet.

    **C'est la sonde de la façade MCP**, et elle vaut mieux que celle qu'elle
    remplace : Dograh ne peuple `discovered_tools` qu'après avoir joint le
    serveur, présenté le jeton et lu son catalogue. Un catalogue vide dit donc
    d'un coup que l'URL est fausse, que le port est filtré ou que le jeton est
    refusé — les trois pannes de la bascule.

    L'ancienne sonde passait par `POST /tools/{uuid}/test`, qui rend désormais
    « Only HTTP API tools can be tested » : elle cherchait `date_du_jour` parmi
    les outils du compte, où il n'existe plus depuis que les six outils REST ont
    laissé place à trois outils MCP.

    Le silence est le danger : sans ce contrôle, un agent publié tiendrait la
    conversation sans aucun outil. Mesuré dans le code de Dograh — une session
    MCP qui échoue à s'ouvrir n'interrompt rien, elle journalise « call proceeds
    without MCP tools » et la conversation continue, désarmée.
    """
    if declare.get("category") != "mcp":
        return
    filtre = set(declare["definition"]["config"].get("tools_filter") or [])
    config = (relu.get("definition") or {}).get("config") or {}
    decouverts = {
        outil.get("name") for outil in config.get("discovered_tools") or [] if outil
    }
    manquants = filtre - decouverts
    if manquants:
        sys.exit(
            f"outil {declare['name']} : {sorted(manquants)} absent(s) du catalogue "
            f"rendu par {config.get('url')}. Dograh n'a pas pu lire le serveur MCP "
            "— vérifier qu'il tourne, que le port est joignable depuis le "
            "conteneur, et que le jeton est le bon."
        )
    print(f"  catalogue MCP de {declare['name']} : {len(decouverts)} outils vus")


def _relire_outil(api: Dograh, uuid: str, declare: dict[str, Any]) -> None:
    """Relit l'outil écrit et le compare au dépôt, champ par champ.

    Écrire ne prouve rien : cette API rend 200 sur des champs qu'elle ignore —
    `category` en est un, mesuré. « outil mis à jour » s'imprimait pourtant
    inconditionnellement, ce qui dit la même chose d'une définition posée et
    d'une définition jetée. Une `definition` non prise donne un agent qui
    appelle dans le vide, exactement ce que ce script existe pour empêcher.

    C'est le principe que `configuration()` pose déjà : la relecture est ce qui
    garantit quelque chose, et elle seule.
    """
    relu = api.appeler(f"/api/v1/tools/{uuid}")
    for champ in CHAMPS_OUTIL:
        obtenu, attendu = relu.get(champ), declare[champ]
        if champ == "definition":
            obtenu, attendu = _sans_catalogue(obtenu), _sans_catalogue(attendu)
        if obtenu != attendu:
            sys.exit(
                f"outil {declare['name']} : {champ} vaut {obtenu!r} "
                f"après écriture, {attendu!r} était déclaré"
            )
    _verifier_le_catalogue(relu, declare)
    # À part, parce que le remède l'est aussi : la mise à jour ne peut pas la
    # corriger, seule une création la prend.
    if relu.get("category") != declare.get("category"):
        sys.exit(
            f"outil {declare['name']} : catégorie {relu.get('category')!r} en "
            f"place, {declare.get('category')!r} déclarée. Aucune mise à jour "
            "ne la change — supprimer l'outil dans l'interface et relancer, ce "
            "qui lui donnera un identifiant neuf et impose de republier le "
            "workflow, ce que ce script fait ensuite."
        )


def outils(
    api: Dograh, credential_uuid: str, base_backend: str, *, ecrire: bool
) -> dict[str, str]:
    """Crée ou met à jour les outils du compte, et rend leurs identifiants par nom.

    **Ces outils sont à l'échelle du compte, pas du workflow.** Un `--nom`
    distinct n'isole donc rien ici : ceux de production sont réécrits.

    D'où la passe sans écriture, qui est le défaut. Le premier jet se contentait
    d'un `print` de l'URL suivi immédiatement de la boucle de PUT, et trois
    textes le présentaient comme une garde — « c'est la ligne à lire avant de
    valider » — alors que rien ne s'arrêtait et qu'il n'y avait rien à valider.
    Une ligne qu'on lit après coup n'a jamais protégé de rien. Sans `--ecrire`,
    le script énumère ce qu'il ferait et ne touche à rien ; la ligne se lit alors
    vraiment avant, parce qu'il n'y a pas eu d'après.
    """
    hote = base_backend.rstrip("/")
    gabarit = (RACINE / "tools.json").read_text()
    declares = json.loads(
        gabarit.replace("${CREDENTIAL_BACKEND}", credential_uuid).replace(
            "${BACKEND_BASE_URL}", hote
        )
    )
    verbe = "réécrits" if ecrire else "à réécrire"
    print(f"  outils du COMPTE {verbe}, URL du backend : {hote}")
    _avertir_sur_l_url(base_backend)

    presents = {o["name"]: o["tool_uuid"] for o in api.appeler("/api/v1/tools/")}
    par_nom: dict[str, str] = {}
    for outil in declares:
        nom = outil["name"]
        if nom in presents:
            # Tout, et pas seulement la définition : une description ou une icône
            # modifiée dans l'interface se réaligne sur le dépôt, qui fait foi.
            if ecrire:
                api.appeler(
                    f"/api/v1/tools/{presents[nom]}",
                    "PUT",
                    {cle: outil[cle] for cle in CHAMPS_OUTIL},
                )
                _relire_outil(api, presents[nom], outil)
            par_nom[nom] = presents[nom]
            print(
                f"  outil {'mis à jour et relu' if ecrire else 'à mettre à jour'}"
                f" : {nom}"
            )
        elif ecrire:
            cree = api.appeler("/api/v1/tools/", "POST", outil)
            par_nom[nom] = cree["tool_uuid"]
            _relire_outil(api, cree["tool_uuid"], outil)
            print(f"  outil créé et relu : {nom}")
        else:
            par_nom[nom] = f"<{nom} à créer>"
            print(f"  outil à créer : {nom}")
    return par_nom


def _est_masquee(valeur: object) -> bool:
    """Une valeur que l'API a caviardée avant de la rendre.

    Les clés de service reviennent en `***********************…DdQG`. Les
    renvoyer telles quelles écraserait la vraie clé par des astérisques — le
    premier jet de ce script faisait exactement ce que sa propre docstring
    décrivait comme destructeur.
    """
    return isinstance(valeur, str) and "*" in valeur


def configuration(api: Dograh, *, ecrire: bool) -> None:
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

    if not ecrire:
        ecarts = [
            f"{service}.{champ} : "
            f"{(actuelle.get(service) or {}).get(champ)!r} -> {attendu!r}"
            for service, champs in declaree.items()
            if not service.startswith("_")
            for champ, attendu in champs.items()
            if (actuelle.get(service) or {}).get(champ) != attendu
        ]
        for ecart in ecarts:
            print(f"  configuration à poser : {ecart}")
        if not ecarts:
            print("  configuration déjà conforme")
        return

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


def graphe(
    api: Dograh, nom: str, par_nom: dict[str, str], *, ecrire: bool
) -> int | None:
    """Crée le workflow avec les identifiants d'outils de CETTE installation.

    C'est le cœur du problème que cette story ferme : `workflow.json` désigne ses
    outils par identifiant, et ceux du dépôt sont ceux de la machine où le graphe
    a été construit. Sans remplacement, les nœuds arrivent sans aucun outil et
    l'agent ne sait plus rien faire — sans rien signaler.

    Rend `None` sans `--ecrire` : le remplacement d'identifiants est quand même
    joué, parce que c'est lui qui peut échouer — un outil absent de la table
    arrête là, avant que rien n'ait été créé.
    """
    export = json.loads((RACINE / "workflow.json").read_text())
    definition = remplacer_les_outils(
        export["workflow_definition"], _table_des_outils(export), par_nom
    )
    if not ecrire:
        noeuds = len(definition["nodes"])
        outilles = sum(1 for n in definition["nodes"] if n["data"].get("tool_uuids"))
        print(
            f"  workflow à créer : « {nom} », {noeuds} nœuds dont {outilles} outillés"
        )
        return None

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
    verifier_le_graphe_publie(etat, definition, identifiant)
    print(
        f"  workflow créé, relu et publié : id {identifiant}, "
        f"version {etat['version_number']} {etat['version_status']}"
    )
    return identifiant


def verifier_le_graphe_publie(
    etat: dict[str, Any], vise: dict[str, Any], identifiant: int
) -> None:
    """Vérifie ce que la relecture du workflow rapporte, au lieu de l'imprimer.

    L'état était déjà relu, puis affiché, puis le script sortait en 0 : un
    workflow resté `draft` se lisait comme une réussite, et des nœuds arrivés
    sans `tool_uuids` aussi. Ce dernier cas est celui que ce script existe pour
    écarter — l'agent tient alors la conversation sans pouvoir rien faire, et
    rien ne le signale.

    On compare les `tool_uuids` nœud par nœud, dans l'ordre, parce que c'est
    l'ordre qui est significatif : `date_du_jour` en premier conditionne tout le
    reste dans les prompts.
    """
    statut = etat.get("version_status")
    if statut != "published":
        sys.exit(
            f"workflow {identifiant} : version_status {statut!r} après "
            "publication. Il est créé, mais rien n'est en service."
        )

    relus = {
        noeud["id"]: noeud["data"].get("tool_uuids") or []
        for noeud in (etat.get("workflow_definition") or {}).get("nodes", [])
    }
    for noeud in vise["nodes"]:
        attendus = noeud["data"].get("tool_uuids") or []
        obtenus = relus.get(noeud["id"], [])
        if obtenus != attendus:
            sys.exit(
                f"workflow {identifiant}, nœud « {noeud['data'].get('name')} » : "
                f"{len(obtenus)} outil(s) relu(s), {len(attendus)} envoyé(s). "
                f"{obtenus} contre {attendus}."
            )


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
        # l'opérateur chercher dans un fichier qui les contient tous.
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
    arguments.add_argument(
        "--ecrire",
        action="store_true",
        help="appliquer. Sans ce drapeau, le script énumère ce qu'il ferait et "
        "n'écrit rien — c'est là qu'on lit l'URL du backend.",
    )
    choix = arguments.parse_args()

    api = Dograh(choix.dograh, _reglage("DOGRAH_API_KEY"))
    print(
        "recréation de l'agent"
        if choix.ecrire
        else "plan de recréation (rien n'est écrit)"
    )
    if choix.sans_compte:
        par_nom = outils_existants(api)
    else:
        uuid_credential = credential(
            api, _reglage("BACKEND_TOKEN"), ecrire=choix.ecrire
        )
        par_nom = outils(
            api,
            uuid_credential,
            _reglage("DOGRAH_BACKEND_BASE_URL"),
            ecrire=choix.ecrire,
        )
        configuration(api, ecrire=choix.ecrire)
    graphe(api, choix.nom, par_nom, ecrire=choix.ecrire)
    if not choix.ecrire:
        print("\nrelancer avec --ecrire pour appliquer.")


if __name__ == "__main__":
    main()
