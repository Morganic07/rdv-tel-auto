"""Le remplacement d'identifiants d'outils, seule logique de `recreer.py`.

Tout le reste du script est de l'appel réseau, et se vérifie en le lançant.
Cette fonction-là, non : sur la machine où le graphe a été construit, les
identifiants du dépôt sont déjà les bons et le remplacement ne change rien. Sa
branche utile ne s'exécute qu'ailleurs — au déploiement de la story 8.1 —, et
elle échouerait alors en silence, par des nœuds arrivant sans aucun outil.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from recreer import _table_des_outils, remplacer_les_outils

RACINE = Path(__file__).resolve().parent.parent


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
