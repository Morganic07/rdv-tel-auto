"""Ce que `recreer.py` décide sans le réseau : remplacement et relectures.

Le remplacement d'identifiants d'abord : sur la machine où le graphe a été
construit, les identifiants du dépôt sont déjà les bons et le remplacement ne
change rien. Sa branche utile ne s'exécute qu'ailleurs — au déploiement de la
story 8.1 —, et elle échouerait alors en silence, par des nœuds arrivant sans
aucun outil.

Les relectures ensuite. Elles portent sur des réponses du service, mais ce
qu'elles font de ces réponses est du code ordinaire, qui se trompe comme le
reste : un verdict inversé rend « tout va bien » sur un agent hors service, et
c'est la panne muette que ce script existe pour écarter. Un double du client
suffit à les éprouver, sans qu'aucune pile ne tourne.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from recreer import (
    CHAMPS_OUTIL,
    Dograh,
    _relire_outil,
    _table_des_outils,
    credential,
    remplacer_les_outils,
    verifier_le_graphe_publie,
)

RACINE = Path(__file__).resolve().parent.parent


class FauxDograh(Dograh):
    """Le client, avec des réponses écrites d'avance et les appels retenus.

    Retenir les appels est nécessaire pour les points où l'absence d'écriture
    est le comportement voulu : sans `--ecrire`, rien ne doit partir.
    """

    def __init__(self, reponses: dict[tuple[str, str], Any]) -> None:
        super().__init__("http://faux", "cle-de-test")
        self.reponses = reponses
        self.appels: list[tuple[str, str, Any]] = []

    def appeler(self, chemin: str, methode: str = "GET", corps: Any = None) -> Any:
        self.appels.append((methode, chemin, corps))
        return self.reponses[(methode, chemin)]


def graphe(*noeuds: dict[str, Any]) -> dict[str, Any]:
    return {"nodes": list(noeuds)}


def noeud(nom: str, outils: list[str] | None = None) -> dict[str, Any]:
    donnees: dict[str, Any] = {"name": nom}
    if outils is not None:
        donnees["tool_uuids"] = outils
    return {"id": nom, "data": donnees}


def test_les_identifiants_du_depot_deviennent_ceux_de_l_installation() -> None:
    """Le cas nominal, et le seul qui compte au déploiement."""
    definition = graphe(noeud("Annulation", ["vieux-a", "vieux-b"]))

    obtenu = remplacer_les_outils(
        definition,
        {"vieux-a": "date_du_jour", "vieux-b": "annuler_course"},
        {"date_du_jour": "neuf-a", "annuler_course": "neuf-b"},
    )

    assert obtenu["nodes"][0]["data"]["tool_uuids"] == ["neuf-a", "neuf-b"]


def test_l_ordre_des_outils_est_conserve() -> None:
    """`date_du_jour` en premier conditionne tout le reste dans les prompts.

    Un `set` substitué à la liste rendrait les trois mêmes identifiants dans un
    ordre quelconque, et rien d'autre ne le verrait. Les deux noms ci-dessous
    sont choisis pour que l'ordre alphabétique soit l'inverse de l'ordre voulu :
    un tri accidentel tombe ici.
    """
    definition = graphe(noeud("Changement", ["vieux-z", "vieux-a"]))

    obtenu = remplacer_les_outils(
        definition,
        {"vieux-z": "date_du_jour", "vieux-a": "deplacer_course"},
        {"date_du_jour": "zzz", "deplacer_course": "aaa"},
    )

    assert obtenu["nodes"][0]["data"]["tool_uuids"] == ["zzz", "aaa"]


def test_un_noeud_sans_outil_reste_sans_outil() -> None:
    """Cinq nœuds sur huit n'en ont pas — accueil, global, fin, aiguillages."""
    definition = graphe(noeud("Global"), noeud("Vide", []))

    obtenu = remplacer_les_outils(definition, {}, {})

    assert "tool_uuids" not in obtenu["nodes"][0]["data"]
    assert obtenu["nodes"][1]["data"]["tool_uuids"] == []


def test_un_outil_absent_de_l_installation_arrete_tout() -> None:
    """Mieux vaut ne rien créer qu'un agent muet.

    Sans cette garde, le nœud recevrait une liste tronquée ou une `KeyError` au
    milieu de l'écriture, et l'agent publié tiendrait la conversation sans
    pouvoir rien faire — la panne silencieuse que ce fichier existe pour éviter.
    """
    definition = graphe(noeud("Annulation", ["vieux-a"]))

    with pytest.raises(SystemExit, match="annuler_course"):
        remplacer_les_outils(definition, {"vieux-a": "annuler_course"}, {})


def test_la_table_couvre_tous_les_outils_du_graphe_versionne() -> None:
    """Montage, sur les vrais fichiers : `outils.json` doit suivre le graphe.

    C'est ce qui casse en premier si un nœud gagne un outil sans que la table
    soit complétée — et `_table_des_outils` le dit alors, au lieu de laisser
    passer un graphe amputé.
    """
    export = json.loads((RACINE / "workflow.json").read_text())

    table = _table_des_outils(export)

    utilises = {
        outil
        for n in export["workflow_definition"]["nodes"]
        for outil in (n["data"].get("tool_uuids") or [])
    }
    assert utilises <= set(table)
    declares = {o["name"] for o in json.loads((RACINE / "tools.json").read_text())}
    assert set(table.values()) <= declares


OUTIL_DECLARE: dict[str, Any] = {
    "name": "date_du_jour",
    "description": "Rend la date du jour.",
    "category": "http_api",
    "icon": "globe",
    "icon_color": "#3B82F6",
    "definition": {"type": "http_api", "url": "http://backend/maintenant"},
}


def outil_relu(**ecarts: Any) -> dict[str, Any]:
    """L'outil tel que le service le rend, conforme sauf mention contraire."""
    return {**OUTIL_DECLARE, "tool_uuid": "uuid-1", **ecarts}


def test_la_categorie_reste_hors_de_ce_qu_une_mise_a_jour_envoie() -> None:
    """`UpdateToolRequest` ne la déclare pas : le PUT rend 200 et la jette.

    Mesuré sur la pile — catégorie posée à « essai_bidon », relue « http_api ».
    L'ajouter à `CHAMPS_OUTIL` paraît logique et ne corrige rien ; ce test est
    là pour que le prochain à en avoir l'idée lise le motif.
    """
    assert "category" not in CHAMPS_OUTIL


def test_une_definition_jetee_par_le_service_arrete_tout() -> None:
    """Le cœur du point : écrire ne prouve rien, relire si.

    Une `definition` non prise donne un agent qui appelle dans le vide. Avant,
    « outil mis à jour » s'imprimait quand même.
    """
    api = FauxDograh({("GET", "/api/v1/tools/uuid-1"): outil_relu(definition={})})

    with pytest.raises(SystemExit, match="definition"):
        _relire_outil(api, "uuid-1", OUTIL_DECLARE)


def test_une_categorie_divergente_nomme_le_seul_remede() -> None:
    """Aucune mise à jour ne la change : le message ne peut pas dire « relancer ».

    C'est le piège de l'écart qu'on signale sans dire qu'il ne se corrige pas
    par le moyen habituel — l'opérateur relance le script en boucle.
    """
    api = FauxDograh(
        {("GET", "/api/v1/tools/uuid-1"): outil_relu(category="autre_chose")}
    )

    with pytest.raises(SystemExit, match="supprimer l'outil"):
        _relire_outil(api, "uuid-1", OUTIL_DECLARE)


def test_un_outil_conforme_ne_dit_rien() -> None:
    api = FauxDograh({("GET", "/api/v1/tools/uuid-1"): outil_relu()})

    _relire_outil(api, "uuid-1", OUTIL_DECLARE)


def test_un_jeton_present_est_reecrit_et_non_laisse_tel_quel() -> None:
    """Le point 8 : l'API ne rend jamais la valeur, donc on la repose.

    Sortir sur « déjà présent » laissait l'agent authentifier avec le jeton
    d'avant la rotation, et l'opérateur lisait que tout allait bien.
    """
    api = FauxDograh(
        {
            ("GET", "/api/v1/credentials/"): [
                {"uuid": "cred-1", "name": "Backend taxi — jeton de service"}
            ],
            ("PUT", "/api/v1/credentials/cred-1"): {"uuid": "cred-1"},
        }
    )

    obtenu = credential(api, "jeton-neuf", ecrire=True)

    assert obtenu == "cred-1"
    assert (
        "PUT",
        "/api/v1/credentials/cred-1",
        {"credential_data": {"token": "jeton-neuf"}},
    ) in api.appels


def test_sans_ecrire_le_jeton_present_n_est_pas_touche() -> None:
    api = FauxDograh(
        {
            ("GET", "/api/v1/credentials/"): [
                {"uuid": "cred-1", "name": "Backend taxi — jeton de service"}
            ]
        }
    )

    credential(api, "jeton-neuf", ecrire=False)

    assert [methode for methode, _, _ in api.appels] == ["GET"]


OUTIL_MCP: dict[str, Any] = {
    "name": "courses_annulation",
    "description": "Planning de la compagnie.",
    "category": "mcp",
    "icon": "x-circle",
    "icon_color": "#3B82F6",
    "definition": {
        "type": "mcp",
        "schema_version": 1,
        "config": {
            "transport": "streamable_http",
            "url": "http://backend:8080/mcp/",
            "credential_uuid": "cred-1",
            "tools_filter": ["date_du_jour", "retrouver_courses", "annuler_course"],
        },
    },
}


def mcp_relu(*decouverts: str) -> dict[str, Any]:
    """L'outil MCP tel que le service le rend, catalogue compris."""
    config = {
        **OUTIL_MCP["definition"]["config"],
        "discovered_tools": [{"name": nom} for nom in decouverts],
    }
    return {
        **OUTIL_MCP,
        "tool_uuid": "uuid-1",
        "definition": {**OUTIL_MCP["definition"], "config": config},
    }


def test_un_catalogue_vide_arrete_tout() -> None:
    """La sonde de la façade MCP, et la seule qui éprouve le jeton.

    Dograh ne peuple `discovered_tools` qu'après avoir joint le serveur et s'y
    être authentifié. Un catalogue vide dit donc d'un coup URL fausse, port
    filtré ou jeton refusé — et le taire donnerait un agent qui tient la
    conversation sans aucun outil, ce que Dograh journalise sans interrompre.
    """
    api = FauxDograh({("GET", "/api/v1/tools/uuid-1"): mcp_relu()})

    with pytest.raises(SystemExit, match="absent"):
        _relire_outil(api, "uuid-1", OUTIL_MCP)


def test_un_catalogue_amput_arrete_aussi() -> None:
    """Le filtre promet trois opérations : deux ne suffisent pas.

    C'est le cas qui distingue cette garde d'un simple « non vide » : un
    serveur qui aurait perdu une opération passerait sans elle.
    """
    api = FauxDograh(
        {("GET", "/api/v1/tools/uuid-1"): mcp_relu("date_du_jour", "annuler_course")}
    )

    with pytest.raises(SystemExit, match="retrouver_courses"):
        _relire_outil(api, "uuid-1", OUTIL_MCP)


def test_un_catalogue_complet_passe() -> None:
    """Et le catalogue rendu par le service n'est pas comparé au dépôt.

    `discovered_tools` est marqué « le serveur le remplit » : le dépôt ne le
    déclare pas, donc une comparaison stricte de `definition` ferait échouer la
    relecture sur un champ que personne n'a écrit.
    """
    api = FauxDograh(
        {
            ("GET", "/api/v1/tools/uuid-1"): mcp_relu(
                "date_du_jour", "retrouver_courses", "annuler_course"
            )
        }
    )

    _relire_outil(api, "uuid-1", OUTIL_MCP)


def publie(statut: str, noeuds: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version_status": statut, "workflow_definition": {"nodes": noeuds}}


def test_un_workflow_reste_en_brouillon_arrete_tout() -> None:
    """Il était imprimé, puis le script sortait en 0 : `draft` se lisait comme
    une réussite."""
    vise = graphe(noeud("Annulation", ["a"]))

    with pytest.raises(SystemExit, match="draft"):
        verifier_le_graphe_publie(
            publie("draft", [{"id": "Annulation", "data": {"tool_uuids": ["a"]}}]),
            vise,
            7,
        )


def test_des_noeuds_arrives_sans_outils_arretent_tout() -> None:
    """La panne que ce script existe pour écarter, et la plus silencieuse.

    L'agent tient la conversation et ne sait plus rien faire.
    """
    vise = graphe(noeud("Annulation", ["a", "b"]))

    with pytest.raises(SystemExit, match="Annulation"):
        verifier_le_graphe_publie(
            publie("published", [{"id": "Annulation", "data": {}}]), vise, 7
        )


def test_l_ordre_des_outils_relus_est_compare_aussi() -> None:
    """Deux identifiants intervertis passent tous les comptes et cassent les
    prompts : `date_du_jour` en premier conditionne le reste."""
    vise = graphe(noeud("Annulation", ["a", "b"]))

    with pytest.raises(SystemExit, match="Annulation"):
        verifier_le_graphe_publie(
            publie(
                "published", [{"id": "Annulation", "data": {"tool_uuids": ["b", "a"]}}]
            ),
            vise,
            7,
        )


def test_un_graphe_publie_conforme_ne_dit_rien() -> None:
    vise = graphe(noeud("Annulation", ["a", "b"]), noeud("Accueil"))

    verifier_le_graphe_publie(
        publie(
            "published",
            [
                {"id": "Annulation", "data": {"tool_uuids": ["a", "b"]}},
                {"id": "Accueil", "data": {}},
            ],
        ),
        vise,
        7,
    )
