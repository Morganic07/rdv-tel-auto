"""Les prompts versionnés et le graphe disent-ils la même chose ?

`agent/prompts/*.md` est « la version qui fait foi » — chaque fichier le déclare
en tête — et `agent/workflow.json` « reflète le graphe réellement en service ».
Les deux portent donc **le même texte**, et rien ne le vérifiait : l'historique
montre que chaque story touchant un prompt a modifié les deux fichiers dans le
même commit, à la main, par discipline.

Une discipline sans garde finit par céder, et l'échec est silencieux dans les
deux sens. Un prompt corrigé dans le `.md` mais pas reporté dans le graphe est
une story qu'on croit faite et que l'agent n'applique pas. Un prompt corrigé
dans l'interface Dograh, exporté dans le graphe mais pas dans le `.md`, est une
correction que la prochaine relecture effacera sans le savoir.

Ce fichier ne juge pas le contenu des prompts : il n'a aucun moyen de dire si
une consigne est bonne. Il tient la seule propriété vérifiable — que les deux
copies soient une seule.
"""

import json
import re
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parents[1]
PROMPTS = RACINE / "prompts"
GRAPHE = RACINE / "workflow.json"

# Chaque prompt et le nœud qui le porte. La table est écrite à la main parce que
# le graphe ne dit nulle part de quel fichier vient un nœud : la relier par le
# nom de fichier supposerait une convention de nommage que rien n'impose, et un
# nœud renommé dans Dograh passerait alors pour un nœud sans prompt.
NOEUDS = {
    # Le nœud global est versionné depuis la story 7.3, qui y a mis une règle
    # valant pour toutes les étapes. Il ne l'était pas — seuls les cinq nœuds
    # d'étape l'étaient —, si bien qu'une modification faite dans l'interface
    # Dograh y serait passée sans témoin, et que ce test-ci ne l'aurait pas vue.
    "global.md": "Global Node",
    "nouvelle-course.md": "Nouvelle course",
    "changement-horaire.md": "Changement d'horaire",
    "annulation.md": "Annulation",
    "identification-appelant.md": "Identification de l'appelant",
    "autres-demandes.md": "Autres demandes",
}

# Le bloc encadré qui suit le titre « ## Prompt », et lui seul. Le reste du `.md`
# est la documentation qui dit pourquoi le prompt est écrit ainsi, et elle n'a
# rien à faire dans le graphe.
#
# Désigné par son titre plutôt que par sa position : `annulation.md` porte
# **deux** blocs encadrés — le prompt, puis un schéma du parcours —, et prendre
# le premier venu marcherait aujourd'hui pour une raison qui ne tiendrait qu'au
# hasard de l'ordre.
ENCADRE = re.compile(r"^## Prompt\s*\n+```\n(.*?)^```\s*$", re.S | re.M)


def prompts_du_graphe() -> dict[str, str]:
    graphe = json.loads(GRAPHE.read_text())
    return {
        noeud["data"]["name"]: noeud["data"].get("prompt", "")
        for noeud in graphe["workflow_definition"]["nodes"]
    }


def bloc_du_fichier(nom: str) -> str:
    """Le prompt tel que le fichier le porte, sans son saut de ligne final.

    Le graphe ne le garde pas — vérifié sur les cinq nœuds avant d'écrire ce
    test —, et l'exiger ferait échouer les cinq d'un coup sur une différence qui
    n'en est pas une.
    """
    encadres: list[str] = ENCADRE.findall((PROMPTS / nom).read_text())
    assert len(encadres) == 1, (
        f"{nom} porte {len(encadres)} bloc(s) encadré(s) sous « ## Prompt » ; "
        "il en faut exactement un, sans quoi on ne sait pas lequel est le prompt"
    )
    return encadres[0].rstrip("\n")


@pytest.mark.parametrize(("fichier", "noeud"), sorted(NOEUDS.items()))
def test_le_graphe_porte_le_prompt_versionne(fichier: str, noeud: str) -> None:
    """Le nœud en service dit mot pour mot ce que le fichier prescrit."""
    du_graphe = prompts_du_graphe()
    assert noeud in du_graphe, (
        f"le graphe n'a plus de nœud « {noeud} » ; s'il a été renommé, "
        f"corriger NOEUDS, s'il a disparu, retirer {fichier}"
    )
    assert du_graphe[noeud] == bloc_du_fichier(fichier), (
        f"« {noeud} » et {fichier} ont divergé : reporter le fichier dans le "
        "graphe, puis republier le graphe dans Dograh — un prompt corrigé ici "
        "et pas là est une consigne que l'agent n'applique pas"
    )


def test_aucun_prompt_versionne_n_est_orphelin() -> None:
    """Montage : un fichier ajouté sans entrée dans la table ne serait pas tenu.

    Sans cette assertion, la couverture de ce fichier se dégraderait par
    addition — le prompt suivant serait écrit, jamais comparé, et le test
    d'à côté continuerait de passer au vert sur les cinq précédents.
    """
    fichiers = {chemin.name for chemin in PROMPTS.glob("*.md")}
    assert fichiers == set(NOEUDS), (
        f"prompts sans nœud déclaré : {sorted(fichiers - set(NOEUDS))} ; "
        f"nœuds déclarés sans prompt : {sorted(set(NOEUDS) - fichiers)}"
    )
