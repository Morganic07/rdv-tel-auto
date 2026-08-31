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
une consigne est bonne. Il tient les propriétés vérifiables, et il y en a deux.

**La première est que les deux copies soient une seule** — le `.md` et le nœud
du graphe, octet pour octet. C'est celle qui a fait ce fichier.

**La seconde relie les prompts au backend** : les branches d'aiguillage qu'ils
ouvrent sur `motif_du_doute` doivent couvrir exactement `MotifDuDoute`, le
domaine fermé que `taxi.adresses` publie. Elle ne dit toujours rien de la
qualité d'une consigne — seulement qu'aucun des deux côtés ne nomme un cas que
l'autre ignore. Sans elle, le domaine vivait à trois endroits et deux seulement
étaient reliés : renommer une valeur du `Literal` passait `ruff`, `mypy` et la
suite entière en tuant l'aiguillage de l'agent.
"""

import json
import re
from pathlib import Path
from typing import get_args

import pytest

from taxi.adresses import MotifDuDoute

RACINE = Path(__file__).resolve().parents[1]
PROMPTS = RACINE / "prompts"
GRAPHE = RACINE / "workflow.json"

# Une branche d'aiguillage du prompt : « - `voie_incertaine` — la voie est… ».
#
# **Ce qui écarte la prose est la puce en tête de ligne**, et elle seule. Le bloc
# nomme un motif six fois hors branche, et ni le rétro-apostrophe ni le tiret
# cadratin ne les distinguent : « `sans_rapport` — une tentative dépensée pour
# une réponse nette est un bon échange » porte les deux sans ouvrir de branche.
# Le tiret cadratin ne sépare qu'une branche d'une puce ordinaire.
#
# **Espaces horizontaux seulement**, sans quoi la phrase ci-dessus serait plus
# forte que ce que l'expression tient : `\s` englobe le saut de ligne, donc
# `^\s*-\s+` franchit les lignes et reconnaît une branche là où il n'y en a pas.
# Mesuré sur deux montages — une puce seule dont le motif est à la ligne
# suivante, et une branche coupée entre le motif et son tiret : `\s` les prend,
# `[ \t]` non. Aucun prompt ne s'écrit ainsi aujourd'hui, et les quatre branches
# trouvées sont les mêmes avec l'une ou l'autre.
BRANCHE = re.compile(r"^[ \t]*-[ \t]+`(\w+)`[ \t]+—", re.M)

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


def test_l_aiguillage_des_prompts_couvre_exactement_les_motifs_du_backend() -> None:
    """Le domaine fermé des motifs vivait à trois endroits, reliés par deux.

    `MotifDuDoute` dans `taxi.adresses`, les branches des prompts, le graphe. Le
    test d'à côté relie les deux derniers — octet pour octet —, et **rien** ne
    reliait le premier. Renommer une valeur du `Literal` passait alors `ruff`,
    `mypy` et la suite entière : le backend envoyait `voie_douteuse`, le prompt
    attendait `voie_incertaine`, aucune branche ne s'ouvrait. L'agent retombe
    dans ce cas sur la seule question que le prompt nomme par défaut — le
    numéro —, celle qui ne peut pas aboutir, et les trois tentatives se
    consomment sur une conversation en rond. C'est le défaut que le lot 7 existe
    pour supprimer, réintroductible sans qu'un test bronche.

    **L'égalité, et non l'inclusion**, parce que les deux sens font mal :
    un motif du backend sans branche arrive chez un agent qui ne sait qu'en
    faire ; une branche sans motif est du prompt mort qui occupe la fenêtre de
    contexte et décrit une réponse que le backend ne produit jamais.

    **Tous les prompts, et non le seul qui aiguille aujourd'hui.** Les quatre
    branches vivent dans `nouvelle-course.md` — c'est là que le client dicte une
    adresse — et l'expression n'en trouve aucune dans les cinq autres, mesuré.
    Nommer ce fichier en dur aurait fait de ce constat une promesse que rien ne
    tient : une branche ajoutée ailleurs avec une faute de frappe serait passée
    inaperçue, et l'aiguillage déplacé vers un autre nœud aurait laissé ce test
    vert sur un fichier vide. En balayant, le test suit les branches où elles
    sont.

    La comparaison porte sur le **bloc `## Prompt`**, celui qui part dans le
    graphe, et non sur le fichier entier : les motifs sont aussi nommés dans la
    documentation qui l'entoure, et s'y fier laisserait passer un prompt qui
    aurait perdu ses branches.
    """
    par_prompt = {nom: set(BRANCHE.findall(bloc_du_fichier(nom))) for nom in NOEUDS}
    branches: set[str] = set().union(*par_prompt.values())
    attendus = set(get_args(MotifDuDoute))

    # Deux gardes de montage, une par source. Sans elles, une source devenue
    # muette rendrait un ensemble vide et l'assertion finale accuserait l'autre :
    # « il manque les quatre motifs » se lit comme un prompt cassé, alors que
    # c'est le test qui l'est.
    assert attendus, (
        "get_args(MotifDuDoute) est vide : ce n'est plus un Literal, et ce test "
        "ne compare plus rien au backend"
    )
    assert branches, (
        "aucune branche extraite des prompts : l'expression BRANCHE ne "
        "reconnaît plus la mise en forme, ce test ne tient rien"
    )
    assert branches == attendus, (
        f"motifs sans branche dans les prompts : {sorted(attendus - branches)} ; "
        f"branches sans motif au backend : {sorted(branches - attendus)} ; "
        f"branches trouvées : "
        f"{ {nom: sorted(vues) for nom, vues in par_prompt.items() if vues} }"
    )
