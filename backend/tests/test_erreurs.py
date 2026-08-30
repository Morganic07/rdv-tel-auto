"""Inventaire de la frontière « ce qui se dit au client » / « ce qui se corrige ».

Ce fichier est un garde-fou structurel, pas une vérification de comportement :
il parcourt les exceptions réellement déclarées dans `taxi` et exige que chacune
soit rangée d'un côté ou de l'autre. Une classe ajoutée sans être classée fait
échouer la suite.

Sans lui, `DicibleError` ne serait qu'une convention de plus — et le dépôt vient
précisément de montrer où mènent les conventions non tenues : quatre familles
d'échec sans ancêtre commun, toutes rédigées pour être prononcées, aucune
attrapable d'un seul `except`.
"""

import inspect
from importlib import import_module
from pathlib import Path

import pytest

import taxi
from taxi.adresses import (
    AdresseError,
    AdresseIntrouvableError,
    DemandeAdresseInvalideError,
    ServiceAdressesIndisponibleError,
)
from taxi.config import ConfigurationError
from taxi.erreurs import AppelantPartiError, DicibleError, FauteAppelantError
from taxi.google.appels import RessourceAbsenteError, RessourceExistanteError
from taxi.google.erreurs import (
    AgendaIntrouvableError,
    AutorisationIncompleteError,
    AutorisationRefuseeError,
    ChauffeurInconnuError,
    EtatInvalideError,
    GoogleError,
    GoogleNonConfigureError,
    JetonAbsentError,
    ServiceGoogleIndisponibleError,
)
from taxi.operations import (
    AppelRaccrocheError,
    CleReutiliseeError,
    CourseIntrouvableError,
    CourseNonAnnulableError,
    CourseNonDeplacableError,
    CreneauPrisError,
    HeurePasseeError,
    HorizonDepasseError,
    OperationError,
    PropositionInvalideError,
    RejeuPerimeError,
    TropDeDemandesError,
)
from taxi.planning import ChauffeurIndisponibleError, ConflitCreneauError
from taxi.trajets import (
    DemandeTrajetInvalideError,
    ItineraireIntrouvableError,
    ServiceTrajetsIndisponibleError,
    TrajetError,
)

# Ce que l'agent vocal peut lire au client, tel quel.
DICIBLES = (
    DicibleError,
    OperationError,
    HorizonDepasseError,
    HeurePasseeError,
    TropDeDemandesError,
    CourseIntrouvableError,
    CourseNonDeplacableError,
    CourseNonAnnulableError,
    PropositionInvalideError,
    CreneauPrisError,
    RejeuPerimeError,
    ConflitCreneauError,
    ChauffeurIndisponibleError,
    AdresseError,
    DemandeAdresseInvalideError,
    AdresseIntrouvableError,
    ServiceAdressesIndisponibleError,
    ItineraireIntrouvableError,
    ServiceTrajetsIndisponibleError,
)

# Ce qui se corrige et ne s'énonce jamais. Chacune avec la raison de son
# classement : sans elle, la liste deviendrait un fourre-tout où l'on range ce
# qu'on ne veut pas traiter.
INDICIBLES = {
    # Son message nomme une coordonnée, à propos d'un point qui peut appartenir
    # à la course d'un autre client. `adresses.py` la convertit à l'entrée.
    DemandeTrajetInvalideError: "nomme une coordonnée, signale une donnée corrompue",
    # Famille technique : elle dit d'où vient l'échec, pas ce qu'on en fait.
    # Elle n'est jamais levée telle quelle.
    TrajetError: "famille technique, jamais levée directement",
    # Troisième propriété : indicible, mais pas une panne. L'appelant a mal formé
    # sa demande — champ vide, instant sans fuseau, clé réemployée. Le client n'y
    # peut rien, et annoncer un backend en panne inventerait une cause.
    FauteAppelantError: "faute de l'appelant, remonte à lui et non au client",
    # Réemploi d'une clé d'idempotence : le seul membre de la famille ci-dessus
    # que la façade REST rende atteignable, ses alias filtrant tout le reste.
    CleReutiliseeError: "bug de l'appelant, doit remonter jusqu'à lui",
    # Levée au démarrage, quand `BACKEND_TOKEN` manque ou qu'un réglage est
    # illisible. Aucun client n'est encore au bout du fil : elle s'adresse à
    # l'exploitant, et le processus ne doit pas démarrer.
    ConfigurationError: "erreur de déploiement, levée avant tout appel",
    # Le pont Google du lot 6, en entier. Aucune de ces classes ne peut être
    # dicible, et ce n'est pas un arbitrage : **personne n'est au téléphone**
    # quand elles surviennent. Le chauffeur autorise son agenda depuis son
    # navigateur, à froid, et les écritures vers Google partent en tâche de fond
    # une fois le client raccroché. Le corollaire est le critère de la story
    # 6.5 : ces erreurs ne doivent jamais faire échouer une opération de
    # planning, donc jamais atteindre la façade qui parle à l'agent.
    GoogleError: "famille technique du pont, jamais levée directement",
    GoogleNonConfigureError: "défaut de déploiement, se corrige dans le .env",
    ServiceGoogleIndisponibleError: "panne d'un service que le client ignore",
    AutorisationRefuseeError: "s'adresse à l'exploitant, qui renverra un lien",
    AutorisationIncompleteError: "défaut du flux d'autorisation, pas du client",
    JetonAbsentError: "état d'exploitation : ce chauffeur n'a pas encore autorisé",
    AgendaIntrouvableError: "état d'exploitation : le chauffeur a supprimé son agenda",
    # Les deux fautes de l'appelant du pont — l'exploitant qui nomme un
    # chauffeur inexistant, un retour d'autorisation qui ne correspond à rien.
    # Le client n'y est pour rien, et un 500 annoncerait une panne qui n'existe
    # pas : c'est exactement ce que `FauteAppelantError` désigne.
    ChauffeurInconnuError: "faute de l'appelant, remonte à lui et non au client",
    EtatInvalideError: "faute de l'appelant, remonte à lui et non au client",
    # Détail interne du pont, et volontairement hors de `GoogleError` : elle ne
    # sort pas des modules qui l'attrapent, où elle sert à distinguer « cet
    # objet n'est plus là » — une réponse — d'un échec. Elle est classée ici
    # parce que ce test découvre les exceptions par le disque, et qu'une classe
    # hors des deux listes ferait échouer la suite : ce qu'il faut, une
    # exception interne devant être vue et rangée comme les autres.
    RessourceAbsenteError: "détail interne du pont, ne traverse pas ses modules",
    # Même famille, symétrique : Google dit que l'objet existe déjà. Elle sert à
    # basculer une création en mise à jour, et ne sort pas non plus du pont.
    RessourceExistanteError: "détail interne du pont, ne traverse pas ses modules",
    # Quatrième propriété : ni dicible, ni faute, ni panne. Elle est le pendant
    # de `FauteAppelantError` pour le raccroché, et elle existe pour la même
    # raison — sans elle, les deux façades nommaient la classe du domaine,
    # chacune de son côté.
    AppelantPartiError: "personne pour entendre, le message va au journal",
    # Story 7.1, et le cas le plus littéral de la liste : il n'y a **personne**
    # au bout du fil. La rendre dicible serait un contresens — le message est
    # écrit pour un journal d'exploitation, et de toute façon la connexion sur
    # laquelle il partirait est fermée depuis un instant.
    AppelRaccrocheError: "l'appelant est parti : plus personne pour entendre",
}


def _modules_du_paquet() -> set[str]:
    """Tous les modules de `taxi`, découverts par le système de fichiers.

    Rend des noms pointés importables : `taxi/adresses.py` → `taxi.adresses`,
    `taxi/__init__.py` → `taxi`, `taxi/facade/api.py` → `taxi.facade.api`.
    """
    racine = Path(taxi.__path__[0])
    return {
        f"{taxi.__name__}."
        + ".".join(chemin.relative_to(racine).with_suffix("").parts).removesuffix(
            ".__init__"
        )
        for chemin in racine.rglob("*.py")
    } | {taxi.__name__}


@pytest.mark.parametrize("classe", DICIBLES, ids=lambda c: c.__name__)
def test_une_erreur_dicible_est_attrapable_d_un_seul_except(
    classe: type[Exception],
) -> None:
    """C'est la propriété que le lot 3 utilisera pour écrire sa façade.

    Sans elle, `api.py` et `mcp_server.py` énuméreraient la même liste de
    classes, chacun de son côté — la règle en double que les conventions du
    projet interdisent.
    """
    assert issubclass(classe, DicibleError), (
        f"{classe.__name__} est rédigée pour être lue au client mais n'hérite "
        "pas de DicibleError : une façade ne pourra pas la relayer"
    )


@pytest.mark.parametrize("classe", INDICIBLES, ids=lambda c: c.__name__)
def test_une_erreur_indicible_ne_se_lit_jamais_au_client(
    classe: type[Exception],
) -> None:
    """L'autre bord, et il compte autant.

    Une classe rangée ici par confort — parce qu'on ne sait pas quoi en dire —
    serait un 500 déguisé. Le dictionnaire porte le motif de chaque classement.
    """
    assert not issubclass(classe, DicibleError), (
        f"{classe.__name__} hériterait de DicibleError, mais {INDICIBLES[classe]}"
    )


def test_une_faute_d_appelant_reste_une_valeur_inacceptable() -> None:
    """`FauteAppelantError` dérive de `ValueError`, et ce n'est pas décoratif.

    C'est ce que ces gardes étaient avant d'avoir un nom — un téléphone vide, un
    instant sans fuseau —, et une douzaine d'appelants les attrapent encore par
    ce nom-là. Mesuré : la faire dériver de `RuntimeError` laissait les 486 tests
    verts, parce que chaque `pytest.raises` nomme désormais la classe fille. Le
    jour où quelqu'un « range » la famille sous `RuntimeError` pour la
    rapprocher de `DicibleError`, ce test est le seul à tomber.
    """
    assert issubclass(FauteAppelantError, ValueError)


def test_toute_exception_du_depot_est_classee() -> None:
    """Le garde-fou qui empêche la hiérarchie de se dégrader en silence.

    Les deux tests précédents ne valent que sur ce qu'on a pensé à y inscrire.
    Celui-ci découvre les classes au lieu de les lire : une exception ajoutée
    dans n'importe quel module de `taxi` et oubliée des deux listes fait échouer
    la suite, avec son nom.

    C'est exactement le défaut qu'il prévient qui a produit les quatre familles
    d'origine : chacune était juste chez elle, aucune ne savait que les autres
    existaient.
    """
    classees = set(DICIBLES) | set(INDICIBLES)
    trouvees: dict[type[Exception], str] = {}
    # La découverte se fonde sur le DISQUE, pas sur l'importeur. `iter_modules`
    # ne descend pas dans les sous-paquets ; `walk_packages` y descend mais
    # ignore les paquets-espaces-de-noms — un répertoire sans `__init__.py` est
    # sauté en entier. Vérifié : un `taxi/facade/api.py` sans `__init__.py`
    # portant une exception non classée laissait la suite verte, et la garde de
    # montage ne rattrapait rien, les modules déjà présents suffisant à la
    # satisfaire. C'est le mode de défaillance même que ce test doit empêcher.
    #
    # `rglob` ne connaît pas ces subtilités : il voit les fichiers.
    for nom_module in sorted(_modules_du_paquet()):
        module = import_module(nom_module)
        for _, objet in inspect.getmembers(module, inspect.isclass):
            # Déclarée ici, et non importée d'ailleurs : sans ce filtre, chaque
            # module recompterait les exceptions de ceux dont il dépend.
            if issubclass(objet, Exception) and objet.__module__ == module.__name__:
                trouvees[objet] = module.__name__

    # Le montage doit voir quelque chose, sinon ce test passe sur un paquet
    # renommé ou une découverte cassée sans que rien ne le signale.
    assert len(trouvees) >= len(DICIBLES), (
        f"découverte suspecte : {len(trouvees)} exception(s) trouvée(s) dans "
        f"taxi, au moins {len(DICIBLES)} attendues"
    )

    oubliees = {
        classe.__name__: origine
        for classe, origine in trouvees.items()
        if classe not in classees
    }
    assert not oubliees, (
        f"exception(s) non classée(s) : {oubliees}. Ajouter chacune à DICIBLES "
        "ou à INDICIBLES avec le motif — la frontière ne se maintient pas seule"
    )
