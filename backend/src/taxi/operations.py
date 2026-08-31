"""Les opérations métier que l'agent vocal appelle pendant l'appel.

Les cinq opérations que le PLAN.md annonce sont là : `chercher_disponibilite`,
`reserver`, `retrouver_courses`, `deplacer` et `annuler`.

Ce module traduit une demande formulée au téléphone en décisions de planning. Il
ne porte aucune règle de conflit : `verifier_creneau` la porte, et ce module
l'appelle autant de fois qu'il propose de créneaux. Une seconde implémentation,
fût-elle identique le jour où on l'écrit, divergerait.

Ce qu'il porte en propre, ce sont les règles que le transport et le planning ne
peuvent pas trancher parce qu'elles relèvent du commerce : jusqu'à quand on
accepte une réservation, et ce qu'on répond quand on n'a rien à proposer.
"""

import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import Any, get_type_hints
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from taxi.adresses import resoudre_les_deux_bouts
from taxi.config import Settings, get_settings
from taxi.db import transaction_ecriture
from taxi.erreurs import AppelantPartiError, DicibleError, FauteAppelantError
from taxi.google import push
from taxi.models import (
    Chauffeur,
    Client,
    Course,
    OperationIdempotente,
    StatutCourse,
    maintenant,
)
from taxi.planning import (
    ConflitCreneauError,
    Creneau,
    heure_parlee,
    verifier_creneau,
)
from taxi.trajets import ItineraireIntrouvableError, Point, duree_trajet

_journal = logging.getLogger(__name__)

# Pas entre deux créneaux proposés. Un quart d'heure est la granularité à
# laquelle un client raisonne au téléphone : proposer 14 h 07 puis 14 h 14
# obligerait l'agent à énoncer des horaires que personne ne retient.
PAS_PROPOSITION = timedelta(minutes=15)

# Jusqu'où chercher après l'heure demandée. Au-delà, ce n'est plus la même
# demande : un client qui voulait partir à 14 h n'accepte pas 19 h sans qu'on lui
# repose la question, et c'est à l'agent de la reposer, pas au backend de décider
# à sa place.
FENETRE_RECHERCHE = timedelta(hours=2)

# Trois propositions, pas davantage. L'agent les lit à voix haute : au-delà, le
# client ne retient plus, et chaque proposition supplémentaire coûte une
# vérification de plus pendant qu'il patiente.
PROPOSITIONS_MAX = 3

# Au-delà, la recherche s'arrête là où elle en est et le motif nomme la plage
# réellement balayée.
#
# Mesuré : un planning saturé où chaque candidat échoue sur la marge — et non sur
# un chevauchement, qui court-circuite avant tout appel — coûte 28 appels à OSRM,
# sur 28 couples de points tous distincts. C'est un cas particulier, pas le pire :
# `verifier_creneau` peut demander deux durées par candidat, ce qui porte le
# plafond à une cinquantaine. À 0,07 s l'appel, latence relevée sur le service
# public, les vingt-huit font deux secondes : sans conséquence. À une seconde
# l'appel, service dégradé mais sous le délai de garde, cela fait vingt-huit
# secondes, et le client a raccroché.
#
# Aucun test ne tient ces chiffres : ils bougeront si `PAS_PROPOSITION`,
# `FENETRE_RECHERCHE` ou la taille de la flotte changent, et rien ne le dira.
#
# Huit secondes laissent quatre fois la marge du cas nominal. Le dépassement se
# contrôle entre deux candidats et jamais au milieu de l'un d'eux : abandonner en
# cours de candidat rendrait « aucun chauffeur n'est libre » sans avoir regardé
# tous les chauffeurs — une réponse inventée, et la plus grave, puisqu'elle
# refuse une course disponible.
BUDGET_RECHERCHE = timedelta(seconds=8)

# Retard toléré sur une heure demandée avant de la déclarer passée.
#
# Sans lui, « je voudrais un taxi tout de suite » était refusé : l'agent passe
# `maintenant()`, quelques microsecondes s'écoulent avant que la garde ne relise
# l'horloge, et l'heure demandée est déjà derrière. Mesuré — la recherche levait
# `HeurePasseeError` sur le cas d'usage le plus courant d'une compagnie de taxi.
#
# Le même retard vaut pour `reserver` et `deplacer`, via `_verifier_bornes`, où
# il couvre autre chose : le temps que l'agent lise la proposition et que le
# client dise oui. Cinq minutes laissent tenir une confirmation téléphonique et
# restent très loin d'une course d'hier.
RETARD_TOLERE = timedelta(minutes=5)

# Ces phrases sont lues à voix haute au client.
MESSAGE_MEME_ENDROIT = "Le départ et la destination sont au même endroit."
MESSAGE_TRAJET_INCALCULABLE = (
    "Je n'arrive pas à calculer le trajet entre ces deux adresses."
)
MESSAGE_AUCUN_CHAUFFEUR = "Aucun chauffeur n'est en service en ce moment."
MESSAGE_HEURE_PASSEE = (
    "Cette heure est déjà passée, je ne peux pas y placer une course."
)
MESSAGE_CRENEAU_PRIS = "Ce créneau vient d'être pris à l'instant."
MESSAGE_TROP_DE_DEMANDES = (
    "Je n'ai pas réussi à enregistrer votre course, trop de demandes arrivent "
    "en même temps."
)
MESSAGE_COURSE_INTROUVABLE = "Je ne retrouve pas cette course dans le planning."
# « Je ne retrouve pas » et non « n'est plus » : l'identifiant peut n'avoir
# jamais désigné personne, et affirmer une présence passée serait inventer une
# cause. « N'est plus » empiétait en outre sur `ChauffeurIndisponibleError`, où
# il y a quelqu'un de bien réel à désigner.
MESSAGE_CHAUFFEUR_INCONNU = (
    "Je ne retrouve pas ce chauffeur au planning, je vais chercher une autre "
    "disponibilité."
)
MESSAGE_PROPOSITION_INCOHERENTE = (
    "Cette proposition ne correspond pas au planning, je vais en rechercher une autre."
)
MESSAGE_COURSE_ANNULEE = "Cette course a été annulée, il faut en réserver une nouvelle."
# Ne nomme aucune cause : la garde se déclenche sur quatre états — course
# absente, annulée, terminée, ou déplacée depuis. Dire « elle a été annulée »
# serait juste aujourd'hui et faux le jour où le lot 6 marque les courses
# terminées, ou dès qu'un déplacement intercalaire survient.
MESSAGE_REJEU_PERIME = (
    "Cette course n'est plus au planning telle que je vous l'avais confirmée."
)
# Le même état, deux phrases : le client entend ce qu'il ne peut plus faire, pas
# une constatation générale sur sa course. Une formule commune coûterait le seul
# mot qui rend la réponse utile.
MESSAGE_COURSE_TERMINEE_DEPLACEMENT = (
    "Cette course est déjà terminée, je ne peux plus la déplacer."
)
MESSAGE_COURSE_TERMINEE_ANNULATION = (
    "Cette course est déjà terminée, je ne peux plus l'annuler."
)


class OperationError(DicibleError):
    """Refus métier d'une opération, rédigé pour être lu au client.

    Même frontière que dans `planning.py` : ce qui dérive d'ici se dit au
    téléphone, une `ValueError` se corrige et ne doit jamais y parvenir.
    """


# Ce que la façade sait de son appelant, réduit à la seule question qui intéresse
# le domaine : est-il encore là ? Une fonction plutôt qu'un booléen, parce que la
# réponse change pendant l'opération — c'est tout l'intérêt — et qu'elle se lit
# au dernier moment utile.
Raccroche = Callable[[], Awaitable[bool]]


class AppelRaccrocheError(AppelantPartiError):
    """L'appelant a disparu avant l'écriture : l'appel refusé n'a rien écrit.

    « L'appel refusé », et non « rien n'est écrit » : sur un rejeu concurrent, un
    appel précédent de même clé a très bien pu poser la course entre-temps. Cette
    classe ne dit que ce dont elle est sûre — voir la fenêtre nommée dans
    `_refuser_si_raccroche`.

    **Ni dicible, ni faute de l'appelant, ni panne** — la quatrième propriété du
    dépôt, et la seule où il n'y a personne pour entendre la réponse. Elle porte
    son nom, `AppelantPartiError`, et c'est par lui que les deux façades
    l'attrapent : elles n'ont pas à connaître cette classe-ci, qui appartient au
    domaine. Le message ne s'adresse qu'à l'exploitant, dans un journal.

    Elle existe parce que le raccroché est **invisible** au backend. Mesuré sur
    ce dépôt, uvicorn 0.52 et Starlette 1.5 : douze `POST /courses` dont la
    connexion est coupée en cours de route ont posé douze courses, sans une
    ligne de journal d'accès et sans la moindre annulation de tâche. Le corps de
    la requête va au bout et écrit dans une prise fermée. Le client, lui, a
    raccroché en croyant n'avoir rien réservé — et un chauffeur part le lendemain
    pour personne. C'est la course fantôme de la story 7.1.
    """


class HorizonDepasseError(OperationError):
    """La demande porte au-delà de la limite de réservation de la compagnie."""


class HeurePasseeError(OperationError):
    """L'heure demandée est derrière nous."""


class TropDeDemandesError(OperationError):
    """Le verrou d'écriture n'a pas pu être obtenu dans le délai imparti.

    Rien n'a été écrit, et la course n'est pas posée. C'est une saturation, pas
    un refus métier : rappeler dans la minute a toutes les chances d'aboutir.

    Elle existe parce que la seconde passe peut, dans un cas étroit, appeler OSRM
    sous le verrou — voir `reserver`. Sans elle, `OperationalError: database is
    locked` remonterait telle quelle jusqu'à l'agent, qui la lirait au client.
    """


class PropositionInvalideError(OperationError):
    """La proposition ne décrit pas un chauffeur de la flotte.

    Sœur de `CourseIntrouvableError`, et pour la même raison : depuis le lot 3,
    la proposition ne survit pas à l'aller-retour réseau et se reconstruit depuis
    du JSON. Son contenu est alors une donnée d'appelant, pas une valeur que ce
    module vient de produire — une proposition fausse est une réponse à
    formuler, pas un bug à corriger.

    Deux refus, un seul effet pour le client : l'identifiant ne désigne personne,
    ou il désigne quelqu'un d'autre que le nom qui l'accompagne. Le second n'est
    pas cosmétique — l'agent vient d'annoncer « ce sera Karim » au client, et une
    proposition recopiée de travers poserait la course chez Sonia sans que rien
    ne l'arrête.

    **Les deux sont dicibles, et le second l'est autant que le premier.** La
    contradiction entre l'identifiant et le nom a l'air d'une faute d'appelant,
    donc d'une `FauteAppelantError` rendue en 422 muet, comme
    `CleReutiliseeError`. Trois raisons de ne pas l'y ranger. Le site du refus ne
    distingue pas la recopie de travers d'un renommage en base survenu entre la
    recherche et l'accord du client, où personne n'a fauté. L'autre refus porte
    la même ambiguïté en sens inverse : un chauffeur ne se supprime pas, il se
    désactive — `planning.py` en fait une règle —, donc un identifiant qui ne
    désigne personne est plus sûrement inventé que ranci, et classer sur la faute
    supposée les échangerait plutôt qu'il ne les séparerait. Surtout, la
    frontière du dépôt n'est pas « d'où vient la donnée » mais « le client
    peut-il y faire quelque chose » : les deux messages annoncent une nouvelle
    recherche, que l'agent enchaîne pendant l'appel. Un 422 muet la lui
    retirerait dans les deux cas où il n'y avait rien à corriger.

    Distincte de `ChauffeurIndisponibleError`, qui nomme un chauffeur bien réel
    mais retiré du service : là il y a quelqu'un à désigner, ici la proposition
    elle-même ne tient pas.
    """


class CourseIntrouvableError(OperationError):
    """Aucune course ne porte cet identifiant.

    Un refus **dicible**, parce qu'un `course_id` vient de l'extérieur : l'agent
    le tient de `retrouver_courses`, et la façade REST le reçoit d'un appelant qui
    n'a rien à prouver. Un identifiant faux est donc une réponse à formuler, pas
    un bug à corriger, et le client peut l'entendre.

    Sœur de `PropositionInvalideError`, qui dit la même chose du chauffeur d'une
    proposition — et non de `FauteAppelantError`, qui range ce dont le client n'a
    rien à savoir. La frontière n'est pas « d'où vient la donnée » mais « le
    client peut-il y faire quelque chose » : une course qu'il ne retrouve pas,
    oui ; un instant sans fuseau, non.
    """


class CourseNonDeplacableError(OperationError):
    """La course existe, mais son état interdit de la déplacer.

    Annulée, elle a rendu son créneau : il n'y a plus rien à décaler, il faut
    réserver. Terminée, elle est derrière — et « terminée » se lit sur l'heure
    autant que sur le statut, rien ne faisant encore basculer celui-ci.
    """


class CourseNonAnnulableError(OperationError):
    """La course existe, mais son état interdit de l'annuler.

    Sœur de `CourseNonDeplacableError` plutôt que confondue avec elle : les deux
    refus n'ont pas les mêmes causes. Une course annulée n'est pas déplaçable
    mais reste annulable — c'est même le cas nominal de la seconde demande, et
    `annuler` le traite en réussite, pas en refus. Il ne reste donc ici que la
    course terminée.
    """


class RejeuPerimeError(OperationError):
    """La clé est connue, mais la course qu'elle décrit n'est plus au planning.

    Le rejeu d'une écriture rend le résultat mémorisé sans refaire le travail —
    c'est tout l'objet de la clé d'idempotence. Encore faut-il que ce résultat
    décrive encore la réalité : entre l'appel d'origine et son rejeu, la course
    a pu être annulée, par le client lui-même ou par le pont Google.

    Sans ce refus, l'agent confirmait « votre course est bien réservée » à propos
    d'une ligne `ANNULEE`. Reproduit — c'est nommément ce que les conventions du
    projet interdisent : il ne confirme jamais une course qu'il n'a pas obtenue.

    D9 dit « un second appel identique rend le même résultat », pas « quel que
    soit l'état du planning ». Rendre le cache périmé serait respecter la lettre
    de la règle contre son objet.
    """


class CreneauPrisError(OperationError):
    """Le créneau a été pris entre la vérification et l'écriture.

    Distincte de `ConflitCreneauError`, qui nomme la course en cause : ici la
    collision est détectée par l'index unique, au moment de l'insertion, et
    l'appelant n'a pas de quoi désigner la course gagnante sans relire. Le
    message reste dicible, et c'est ce qui compte au téléphone.
    """


class _Intervalle:
    """Ce qui a un début et une durée sait dire sa fin.

    Les résultats du module portent tous le même couple d'instants, et
    écrivaient la même propriété à l'identique. Celle de `Deplacement` est la
    seule où une divergence de sémantique serait passée inaperçue : la classe
    porte deux instants de début, dont un seul compte pour la fin. Les champs
    restent déclarés dans chaque classe — une base sans `@dataclass` ne
    contribue pas ses annotations, ce qui préserve l'ordre des paramètres.

    `Course.fin` reste à part : elle se calcule depuis `duree_trajet_s`, un
    entier de secondes, et n'a pas de `duree`.
    """

    __slots__ = ()

    debut: datetime
    duree: timedelta

    @property
    def fin(self) -> datetime:
        """Instant d'arrivée à destination, repositionnement non compris."""
        return self.debut + self.duree


@dataclass(frozen=True, slots=True)
class Proposition(_Intervalle):
    """Un créneau tenable, et le chauffeur qui le tiendrait.

    Le chauffeur est rendu par identifiant et par nom, pas par son objet ORM :
    l'agent vocal a besoin du nom pour le dire, `reserver` de l'identifiant pour
    écrire, et un objet détaché de sa session ne survit ni à l'un ni à l'autre.

    **C'est aussi un type d'entrée**, et c'est ce qui justifie les gardes
    ci-dessous. Elle sert de résultat à `chercher_disponibilite`, mais depuis le
    lot 3 elle ne survit pas à l'aller-retour réseau : la façade la reconstruit
    depuis du JSON avant de la tendre à `reserver`. Son contenu est donc une
    donnée d'appelant, et les invariants qui la rendent utilisable vivaient
    ailleurs — un dans `reserver`, un dans un `Field` de la façade REST. Le lot 5
    aurait dû redéclarer le second.

    Ce que ces gardes ne remplacent pas : « ce chauffeur existe » demande la base
    et reste dans `_chauffeur_propose`. Un `__post_init__` n'a pas de session, et
    l'existence n'est pas un invariant du type mais un fait du monde.
    """

    debut: datetime
    duree: timedelta
    chauffeur_id: int
    chauffeur_nom: str

    def __post_init__(self) -> None:
        # Même idiome que `Disponibilites` et `Point`, autre classement : ces
        # deux-là ne sont construits que par le dépôt, celle-ci l'est par un
        # appelant. D'où `FauteAppelantError` — indicible, mais pas une panne.
        if self.debut.tzinfo is None:
            raise FauteAppelantError(
                f"instant naïf refusé : {self.debut!r} ; "
                "fournir un datetime avec fuseau"
            )
        # `Field(ge=1)` de la façade REST dit déjà la même chose et doit rester :
        # il rend 422 sur une demande mal formée, là où cette garde-ci rend le
        # même code par la famille d'erreurs. Le doublon n'en est pas un — l'un
        # protège une route, l'autre le type, et le lot 5 n'aura que le second.
        if self.chauffeur_id < 1:
            raise FauteAppelantError(
                f"identifiant de chauffeur absurde : {self.chauffeur_id!r}"
            )


@dataclass(frozen=True, slots=True)
class Disponibilites:
    """Ce que la recherche a trouvé — et, si elle n'a rien trouvé, pourquoi.

    Les deux champs sont exclusifs, et l'invariant est tenu ici plutôt que laissé
    à la bonne volonté des appelants : une liste vide sans motif est exactement
    ce que la story interdit, puisque l'agent n'aurait alors rien à dire au
    client. Le refuser à la construction rend le cas irreprésentable au lieu de
    le rendre improbable.
    """

    propositions: tuple[Proposition, ...]
    motif: str | None = None

    def __post_init__(self) -> None:
        # Une `ValueError` nue, et non une `FauteAppelantError` : personne ne
        # construit ce type depuis l'extérieur, il est rendu par ce module. Un
        # couple incohérent est un bug du dépôt, et le 500 est la bonne réponse.
        if self.propositions and self.motif is not None:
            raise ValueError(
                "des propositions et un motif : le motif n'explique rien ici"
            )
        if not self.propositions and not self.motif:
            raise ValueError("aucune proposition et aucun motif à dire au client")


@dataclass(frozen=True, slots=True)
class Reservation(_Intervalle):
    """Une course posée : ce que l'agent confirme au client.

    Rendue plutôt que l'objet `Course` lui-même, qui sort de la transaction
    détaché de sa session : lire une de ses relations lèverait `MissingGreenlet`
    dans le dos de l'appelant, et `reserver` n'a aucune raison de faire porter ce
    piège à son résultat.
    """

    course_id: int
    debut: datetime
    duree: timedelta
    chauffeur_id: int
    chauffeur_nom: str


@dataclass(frozen=True, slots=True)
class Deplacement(_Intervalle):
    """Une course décalée : ce que l'agent confirme au client.

    Porte l'ancien début autant que le nouveau, parce que la phrase de
    confirmation oppose les deux — « votre course de 14 heures est bien décalée
    à 15 heures ». L'agent ne peut pas le reprendre de sa propre mémoire de la
    conversation : entre le moment où il a énoncé la course et celui où il
    confirme, le pont Google du lot 6 peut l'avoir déplacée. C'est l'ancien
    début **relu sous le verrou** qui dit d'où elle part vraiment.

    `fin` porte sur le nouveau créneau : `debut` est le champ que `_Intervalle`
    lit, et c'est le seul des deux instants dont une fin ait un sens ici.

    Détachée de l'ORM pour la même raison que `Reservation` : lire une relation
    hors session lèverait `MissingGreenlet` chez l'appelant.
    """

    course_id: int
    ancien_debut: datetime
    debut: datetime
    duree: timedelta
    chauffeur_id: int
    chauffeur_nom: str


@dataclass(frozen=True, slots=True)
class Annulation(_Intervalle):
    """Une course retirée du planning : ce que l'agent confirme au client.

    `deja_annulee` distingue la première demande de la seconde. Les deux
    réussissent — voir `annuler` —, mais l'agent ne doit pas répondre « c'est
    fait » sur le même ton dans les deux cas : le client qui rappelle après une
    ligne coupée a besoin d'entendre que son annulation d'il y a cinq minutes
    avait bien abouti, pas qu'on vient de l'enregistrer.

    Porte le créneau qu'elle libère, et non la seule confirmation : c'est ce que
    l'agent redit pour que le client sache laquelle de ses courses vient de
    disparaître.
    """

    course_id: int
    debut: datetime
    duree: timedelta
    chauffeur_id: int
    chauffeur_nom: str
    deja_annulee: bool = False


@dataclass(frozen=True, slots=True)
class CourseTrouvee(_Intervalle):
    """Une course encore devant le client, telle que l'agent la lui décrira.

    Porte les libellés d'adresse et non des coordonnées : quand le client a
    plusieurs courses, c'est là-dessus que l'agent lui fait désigner la bonne —
    « celle de 14 heures vers la gare de Lyon ». Détachée de l'ORM pour la même
    raison que `Reservation` : lire une relation hors session lèverait
    `MissingGreenlet` chez l'appelant.
    """

    course_id: int
    debut: datetime
    duree: timedelta
    depart: str
    destination: str
    chauffeur_nom: str


async def duree_de_course(
    depart: Point,
    destination: Point,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> timedelta:
    """Combien de temps dure la course entre ces deux points, ou pourquoi non.

    Extraite parce que `reserver` en a besoin autant que `chercher_disponibilite`
    — et il en a besoin parce qu'il ne reprend pas la durée de son appelant : elle
    décide de l'occupation du chauffeur, donc de la règle de conflit, et reprise
    d'un appelant elle ferait écrire une course qui ment sur sa propre durée. Les
    deux refus ci-dessous étaient écrits dans `chercher_disponibilite` ; les y
    laisser en aurait fait une seconde version dans `reserver`.

    Aucune façade ne l'appelle, ni ne devrait : elles n'ont pas de durée à
    mesurer, seulement une demande à transmettre. Le nom reste sans souligné
    parce qu'il nomme une opération du domaine et non un détail d'implémentation
    — mais il n'a, à ce jour, aucun appelant hors de ce module.

    **« Même endroit » se tranche sur les coordonnées, jamais sur la durée.**
    OSRM rattache chaque point au nœud routier le plus proche : deux adresses
    distinctes de la même rue peuvent s'y confondre et rendre zéro. `trajets.py`
    documente ce faux positif comme déjà observé — « le client qui rappelait pour
    son retour s'entendait dire "le départ et la destination sont au même
    endroit", à propos d'une course dont les deux bouts sont distants de
    900 mètres ».

    Points distincts et durée nulle, c'est donc l'autre cause : OSRM ne sait pas
    répondre, et ce n'est pas la faute du client. Deux phrases, et un
    avertissement au journal sans quoi l'exploitant ne verrait jamais passer le
    cas.
    """
    if depart == destination:
        raise OperationError(MESSAGE_MEME_ENDROIT)

    duree = await duree_trajet(depart, destination, settings=settings, client=client)
    if duree < timedelta(seconds=1):
        _journal.warning(
            "OSRM rend une durée nulle entre deux points distincts (%r → %r)",
            depart,
            destination,
        )
        raise OperationError(MESSAGE_TRAJET_INCALCULABLE)
    return duree


async def chercher_disponibilite(
    session: AsyncSession,
    depart: Point,
    destination: Point,
    heure_souhaitee: datetime,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    instant_reference: datetime | None = None,
    budget: timedelta | None = None,
) -> Disponibilites:
    """Cherche les créneaux tenables autour de l'heure demandée.

    Si l'heure demandée tient, elle est rendue seule : le client l'a demandée et
    il l'obtient, lui énumérer deux replis par-dessus ne l'aide pas. Sinon, et
    seulement sinon, la fenêtre est balayée vers l'avant et jusqu'à
    `PROPOSITIONS_MAX` créneaux de repli sont proposés, du plus proche au plus
    tardif. Chacun porte le chauffeur qui le tiendrait. Si rien n'est tenable,
    rend une liste vide **et** un motif dicible : « aucun chauffeur en service »,
    ou « personne n'est libre sur cette plage ».

    Les points sont déjà résolus : la BAN se consulte avant, parce que l'agent
    doit relire au client l'adresse normalisée pour qu'il la confirme, et qu'il
    serait absurde de chercher un créneau vers une adresse qu'on s'apprête à
    faire corriger.

    **Les refus, qui se disent au téléphone.** `HorizonDepasseError` au-delà de
    la limite de réservation, `HeurePasseeError` en arrière, et deux
    `OperationError` qu'il ne faut pas confondre : `MESSAGE_MEME_ENDROIT` quand
    les deux points sont identiques — une course de durée nulle n'existe pas —,
    `MESSAGE_TRAJET_INCALCULABLE` quand ils sont au contraire **distincts** et
    qu'OSRM rend zéro, ce qui n'est pas la faute du client et se journalise.

    La règle du même endroit est ici et pas dans `trajets.py`, qui rend zéro sans
    broncher : zéro y est le cas nominal du repositionnement, quand le chauffeur
    dépose un client et le reprend au même endroit. La refuser là-bas a été
    essayée, et refusait les allers-retours.

    `budget` **compte** le temps passé dans cet appel — l'appel à OSRM pour la
    durée de la course y compris, parce que c'est là qu'un service lent se
    signale en premier ; à défaut, `BUDGET_RECHERCHE`. Il ne le borne pas : le
    contrôle ne se déclenche jamais avant le premier candidat, et rien
    n'interrompt un appel en cours. Un OSRM à cinq secondes dépasse donc un
    budget d'une seconde, à chaque fois. Ce qui est borné, c'est le nombre de
    candidats essayés après le premier. Le contrôle se fait entre deux
    candidats, jamais au milieu de l'un d'eux :
    s'arrêter après avoir vérifié deux chauffeurs sur trois ferait répondre
    « aucun chauffeur n'est libre » sans les avoir tous regardés, soit un refus
    inventé — le pire des résultats, puisqu'il écarte une course disponible.
    L'heure demandée s'essaie toujours, même avec un budget nul.

    **Une panne ne devient jamais une absence de disponibilité.** Si OSRM ne
    répond pas, `ServiceTrajetsIndisponibleError` traverse : rendre une liste
    vide ferait entendre au client « je n'ai personne » là où la vérité est
    « je ne sais pas ». `ItineraireIntrouvableError` sur un repositionnement est
    autre chose — elle ne condamne que ce chauffeur-là, qui est écarté, et la
    recherche continue avec les autres.

    **La session ressort en transaction ouverte.** Cette fonction ne fait que
    lire, mais SQLAlchemy 2 ouvre une transaction dès la première lecture, et
    elle n'est pas refermée ici — la refermer commiterait ou annulerait ce que
    l'appelant y avait peut-être commencé. Conséquence pour `reserver` : la passe
    d'écriture ne peut pas réutiliser cette session, `db.transaction_ecriture`
    l'exigeant vierge. Vérifié — sans session neuve, l'appel lève
    `InvalidRequestError`, une trace technique là où le client attend une phrase.
    C'est la traduction, ici, de la séquence en deux passes du contrat de
    concurrence : chercher sur une session, écrire sur une autre.

    **Ce que coûte un appel.** Jusqu'à neuf créneaux candidats fois le nombre de
    chauffeurs, et `verifier_creneau` peut demander deux durées par candidat —
    celle du repositionnement d'avant et celle d'après. Le pire cas est donc de
    l'ordre de la cinquantaine d'appels, pas de la trentaine. Le cas mesuré ci-
    dessus, vingt-huit, est celui où seule la marge sur la course précédente
    échoue.

    Le cache de `trajets.py` n'y sert à rien d'un candidat à l'autre : la course
    voisine précédente change quand le candidat glisse, donc le couple de points
    aussi — seul le départ
    demandé est fixe, et il ne fait qu'une moitié du couple.

    À 0,07 s l'appel — latence relevée sur le service public — le balayage complet
    coûte deux secondes. À une seconde l'appel, service dégradé mais sous le délai
    de garde, il en coûte vingt-huit et le client a raccroché. D'où `budget`, qui
    arrête la recherche là où elle en est ; le motif ne nomme alors que la plage
    réellement balayée, jamais celle qu'on avait prévu de balayer.
    """
    if heure_souhaitee.tzinfo is None:
        raise FauteAppelantError(
            f"instant naïf refusé : {heure_souhaitee!r} ; "
            "fournir un datetime avec fuseau"
        )
    if instant_reference is not None and instant_reference.tzinfo is None:
        raise FauteAppelantError(
            f"instant naïf refusé : {instant_reference!r} ; "
            "fournir un datetime avec fuseau"
        )

    # Ramenés en UTC tout de suite, et pas seulement « avec fuseau ». Ajouter un
    # timedelta à un instant porté par un fuseau à heure d'été fait de
    # l'arithmétique en heure MURALE : dans la nuit du 29 mars 2026, le candidat
    # 02 h 45 +01:00 valait 01 h 45 UTC et le suivant, 03 h 00 +02:00, valait
    # 01 h 00 UTC — un recul de 45 minutes, et quatre candidats rejouant des
    # instants déjà proposés. Mesuré. En UTC, où aucun décalage ne change, le pas
    # de quinze minutes est absolu.
    heure_souhaitee = heure_souhaitee.astimezone(UTC)

    reglages = settings or get_settings()
    fuseau = reglages.fuseau_compagnie
    instant = (instant_reference or maintenant()).astimezone(UTC)

    if heure_souhaitee < instant - RETARD_TOLERE:
        raise HeurePasseeError(MESSAGE_HEURE_PASSEE)

    limite = horizon_de_reservation(instant, settings=reglages)
    if heure_souhaitee > limite:
        raise HorizonDepasseError(_message_horizon(reglages.horizon_reservation_jours))

    # Le chronomètre part d'ici, et non à l'entrée de la boucle : l'appel qui suit
    # est un appel réseau, borné à `DELAI_REPONSE_S`, et c'est le premier signe
    # qu'OSRM est lent. Le compter dans le budget fait renoncer au balayage
    # précisément quand il aurait coûté le plus cher. Ce que le client attend,
    # c'est la somme, pas la boucle seule.
    chrono = time.monotonic()

    # Avant toute lecture du planning : sans durée de course, aucun créneau ne se
    # construit, et une panne d'OSRM ici doit se dire tout de suite plutôt qu'au
    # bout de trois chauffeurs vérifiés.
    duree = await duree_de_course(depart, destination, settings=reglages, client=client)

    chauffeurs = list(
        (
            await session.scalars(
                select(Chauffeur).where(Chauffeur.actif).order_by(Chauffeur.id)
            )
        ).all()
    )
    if not chauffeurs:
        return Disponibilites(propositions=(), motif=MESSAGE_AUCUN_CHAUFFEUR)

    # `or` serait faux ici : `timedelta(0)` est falsy, et un budget nul —
    # parfaitement légitime pour n'essayer que l'heure demandée — retomberait
    # silencieusement sur les huit secondes par défaut.
    plafond = BUDGET_RECHERCHE if budget is None else budget

    # Le retard toléré laisse entrer une heure demandée légèrement passée ; il ne
    # doit pas faire proposer un créneau déjà terminé, que `reserver` refuserait
    # ensuite. Les candidats étant croissants, écarter ceux dont la fin est
    # derrière revient à démarrer le balayage au premier encore tenable.
    candidats = [
        debut
        for debut in _candidats(heure_souhaitee, limite)
        if debut + duree > instant
    ]
    # Le filtre ci-dessus ne peut pas tout emporter — le dernier candidat est à
    # deux heures de l'heure demandée, elle-même à cinq minutes du présent au
    # plus. La garde est là quand même : `_message_plage_pleine` lit `explores[0]`
    # et un `IndexError` ne se dit pas au téléphone.
    if not candidats:
        raise HeurePasseeError(MESSAGE_HEURE_PASSEE)

    # Ceux réellement essayés, et non ceux prévus : c'est cette liste que le motif
    # nomme, sans quoi il annoncerait une plage balayée qui ne l'a pas été.
    explores: list[datetime] = []
    propositions: list[Proposition] = []
    for debut in candidats:
        ecoule = timedelta(seconds=time.monotonic() - chrono)
        # Jamais avant le premier : l'heure demandée s'essaie quel que soit le
        # budget, sinon un budget nul rendrait un refus sans avoir rien regardé.
        if explores and ecoule > plafond:
            # Averti et non informé : le client peut s'entendre répondre « rien
            # de libre » sur une plage plus courte que celle qu'il a demandée.
            # C'est un contrôle auquel on renonce, et aucun ne se renonce en
            # silence.
            _journal.warning(
                "Recherche arrêtée après %s : budget de %s dépassé, "
                "%d candidat(s) essayé(s) sur %d",
                ecoule,
                plafond,
                len(explores),
                len(candidats),
            )
            break
        explores.append(debut)
        creneau = Creneau(
            debut=debut, duree=duree, depart=depart, destination=destination
        )
        pressenti = await _premier_disponible(
            session, chauffeurs, creneau, reglages, client
        )
        if pressenti is not None:
            propositions.append(
                Proposition(
                    debut=debut,
                    duree=duree,
                    chauffeur_id=pressenti.id,
                    chauffeur_nom=pressenti.nom,
                )
            )
            # L'heure demandée tient : c'est la réponse, pas la première d'une
            # liste. Y ajouter deux replis ferait lire au client « 16 heures,
            # 16 h 15 ou 16 h 30 » alors qu'il a demandé 16 heures et les a. Les
            # candidats suivants ne servent qu'à rattraper un refus.
            if debut == heure_souhaitee or len(propositions) == PROPOSITIONS_MAX:
                break

    if not propositions:
        return Disponibilites(
            propositions=(), motif=_message_plage_pleine(explores, fuseau)
        )
    return Disponibilites(propositions=tuple(propositions))


def _candidats(heure_souhaitee: datetime, limite: datetime) -> list[datetime]:
    """Instants de départ à essayer, de l'heure demandée vers l'avant.

    Jamais vers l'arrière : un client qui dit « 14 heures » a organisé sa journée
    autour de ce départ, et lui proposer 13 h 30 suppose une disponibilité qu'il
    n'a pas annoncée. Le retard, lui, se subit.

    L'horizon borne la liste au même titre que la fenêtre : un client qui appelle
    pour le dernier jour réservable ne doit pas s'entendre proposer un créneau
    au-delà, que `reserver` refuserait ensuite. La liste n'est jamais vide,
    l'heure demandée ayant déjà été vérifiée sous la limite.
    """
    instants: list[datetime] = []
    decalage = timedelta()
    while decalage <= FENETRE_RECHERCHE:
        candidat = heure_souhaitee + decalage
        if candidat > limite:
            break
        instants.append(candidat)
        decalage += PAS_PROPOSITION
    return instants


async def _premier_disponible(
    session: AsyncSession,
    chauffeurs: list[Chauffeur],
    creneau: Creneau,
    reglages: Settings,
    client: httpx.AsyncClient | None,
) -> Chauffeur | None:
    """Premier chauffeur de la liste capable de tenir ce créneau, ou None.

    « Premier », et non « le mieux placé » : la compagnie compte deux à trois
    chauffeurs, et répartir la charge demanderait de comparer les
    repositionnements de chacun — donc d'interroger OSRM pour tous, y compris
    ceux qu'on n'a pas retenus, pendant que le client patiente. L'ordre est
    stable pour que deux appels identiques rendent la même réponse.

    **Cette stabilité-là n'est tenue par aucun test, et elle ne peut pas
    l'être.** `retrouver_courses` a rencontré le même piège — un `ORDER BY`
    retiré par mutation sans qu'un seul test bronche — et l'a fermé en triant en
    Python. Ici la parade ne s'applique pas : `Chauffeur.id` est un
    `INTEGER PRIMARY KEY`, donc un alias de `rowid`, et l'ordre naturel de SQLite
    est déjà celui des identifiants. Vérifié en insérant trois chauffeurs dans le
    désordre : avec ou sans `order_by`, la requête rend la même liste.

    Un test écrit ici passerait donc quoi qu'il arrive, y compris sur un code qui
    aurait perdu sa garantie — le faux test que ce projet traque ailleurs.
    L'`order_by` reste, parce qu'il documente l'intention et protège d'un moteur
    qui ne se comporterait pas comme SQLite.

    `ChauffeurIndisponibleError` n'est délibérément pas rattrapée. Elle ne peut
    pas survenir ici — la liste vient d'une requête filtrée sur `actif`, et rien
    ne modifie la colonne entre les deux —, donc l'attraper serait écrire une
    branche morte. Le jour où elle surviendrait, elle dirait que la sélection et
    la règle de conflit ne s'accordent plus sur qui est en service : un `continue`
    l'aurait masquée en écartant silencieusement un chauffeur, là où remonter la
    fait voir.
    """
    for chauffeur in chauffeurs:
        try:
            await verifier_creneau(
                session, chauffeur, creneau, settings=reglages, client=client
            )
        except ConflitCreneauError as refus:
            # Chemin nominal, donc `debug` et non `warning` : un chauffeur occupé
            # n'est pas une anomalie. Mais sans cette trace, c'est le seul refus
            # du module dont la cause est détruite — quand « aucun chauffeur
            # n'est libre entre 16 h et 18 h » remonte, rien ne distingue un
            # planning saturé d'une `MARGE_REPOSITIONNEMENT_MIN` mal réglée à
            # quatre heures, qui refuserait tous les candidats pour tous les
            # chauffeurs avec exactement la même sortie visible.
            _journal.debug(
                "Créneau de %s refusé pour %s : course %d, manque %s",
                creneau.debut.isoformat(),
                chauffeur.nom,
                refus.course_id,
                refus.manque,
            )
            continue
        except ItineraireIntrouvableError as erreur:
            # Aucune route entre la course précédente de ce chauffeur et le
            # départ demandé. Cela ne dit rien des autres, qui partent d'ailleurs.
            # Journalisé parce qu'une adresse qu'aucune route ne dessert est une
            # anomalie de données, pas un aléa d'exploitation.
            #
            # Limite connue, mesurée : si TOUS les chauffeurs sortent par ici, le
            # client s'entend dire « aucun chauffeur n'est libre entre X et Y ».
            # La phrase reste vraie — aucun ne peut prendre la course — mais la
            # cause qu'elle suggère est fausse : le planning n'est pas plein, ce
            # sont les routes qui manquent. Non corrigé parce que le cas exige que
            # chaque chauffeur ait une course précédente à destination injoignable,
            # ce que `reserver` ne pourra pas écrire puisqu'il validera par le même
            # OSRM ; il y faudrait une donnée corrompue ou le pont Google du lot 6.
            # L'avertissement ci-dessous en garde la trace.
            _journal.warning(
                "Repositionnement impossible pour %s vers le créneau de %s (%s)",
                chauffeur.nom,
                creneau.debut.isoformat(),
                erreur,
            )
            continue
        return chauffeur
    return None


async def reserver(
    fabrique: async_sessionmaker[AsyncSession],
    telephone: str,
    prenom: str,
    depart: str,
    destination: str,
    proposition: Proposition,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    instant_reference: datetime | None = None,
    cle_idempotence: str | None = None,
    raccroche: Raccroche | None = None,
) -> Reservation:
    """Pose la course d'une proposition, ou refuse si le créneau vient d'être pris.

    **Une fabrique de sessions, et non une session.** C'est la seule signature qui
    permette de tenir la séquence en deux passes : la vérification ouvre une
    transaction en lecture dès sa première requête, et `db.transaction_ecriture`
    exige une session vierge. Réutiliser la session de l'appelant obligerait à la
    rembobiner, ce qui annulerait ce qu'il y aurait commencé.

    **Les libellés dictés, et non des adresses résolues.** La course stocke un
    libellé — celui que l'agent relira au client, « votre course du 8 août, 12 rue
    du Faubourg Saint-Antoine » — et `chercher_disponibilite`, qui n'a besoin que
    de la géométrie, prend des `Point`. Ici il faut aussi ce qui sera dit, donc
    l'adresse entière ; mais c'est **cette fonction** qui la demande à la BAN, et
    non son appelant.

    Deux raisons, et la première seule suffirait. La clé d'idempotence est lue
    ci-dessous, avant tout appel réseau : une façade qui résoudrait les adresses
    avant d'entrer ici ferait payer la BAN à chaque rejeu, et surtout ferait
    répondre « le service d'adresses ne répond pas » à propos d'une course déjà au
    planning le jour où la BAN est en panne — la réponse trompeuse que la clé
    existe pour supprimer. Vérifié : c'était le cas jusqu'au lot 3.

    Et l'empreinte doit porter ce que le client a demandé, jamais ce qu'un service
    en a dérivé. Le libellé normalisé par la BAN change dès qu'elle révise son
    référentiel, et l'empreinte refuserait alors un rejeu légitime avec un message
    qui accuse l'appelant. C'est le libellé dicté qui identifie la demande.

    Corollaire : aucune coordonnée ne franchit cette signature. Un appelant ne
    peut plus poser une course ailleurs qu'à l'adresse qu'il nomme, et la garantie
    ne repose plus sur la discipline de la façade mais sur le type.

    **La durée est mesurée ici, pas reprise de la proposition.** Depuis le lot 3,
    celle-ci revient d'un aller-retour réseau : sa durée est une donnée
    d'appelant, et c'est elle qui décide de l'occupation du chauffeur. La mesure
    a lieu **après** le contrôle de rejeu, pour qu'un rejeu ne paie jamais OSRM
    ni ne se voie refuser sur une panne d'itinéraire — la course est posée depuis
    le premier appel, il n'y a rien à mesurer. `proposition.duree` reste
    l'information rendue à l'appelant par la recherche ; elle n'écrit rien.

    Elle est tronquée à la seconde : `duree_trajet_s` est un entier, et garder
    les microsecondes rendues par OSRM ferait vérifier une durée et en écrire une
    autre. La troncature raccourcit la course, donc elle ne peut pas créer un
    conflit que la vérification aurait manqué.

    **Les refus, tous dicibles.** `RejeuPerimeError` si la clé est connue mais
    que la course a changé depuis, `PropositionInvalideError` si la proposition
    nomme un chauffeur qui n'existe pas ou que son nom contredit son identifiant
    — elle vient de l'extérieur depuis le lot 3 —, `ConflitCreneauError` si le
    créneau n'est plus tenable — c'est le cas nominal quand un autre appel a
    gagné la course —,
    `ChauffeurIndisponibleError` si le chauffeur a été retiré du service entre la
    recherche et l'accord du client, `CreneauPrisError` quand la collision est
    rattrapée par l'index unique plutôt que par la règle, et
    `TropDeDemandesError` quand le verrou d'écriture reste inaccessible.

    **Ce qui reste dans le verrou.** La vérification rejouée retrouve d'ordinaire
    ses durées dans le cache de `trajets.py`, posées par la première passe, et ne
    fait plus que du SQL. Une exception : la course qu'un concurrent vient
    d'insérer est une voisine que la première passe n'a jamais vue, et calculer le
    repositionnement vers elle demande un appel réseau à l'intérieur du verrou.
    Le cas qui compte — deux appels sur le même créneau — n'y tombe pas : le
    chevauchement est testé avant toute marge et refuse sans rien demander à
    OSRM. Un créneau seulement adjacent, lui, paiera cet appel.

    Et un troisième appelant, pendant ce temps, épuise son `busy_timeout` : c'est
    le `database is locked` que `db.transaction_ecriture` dit avoir mesuré. Il est
    traduit en `TropDeDemandesError`, ce qui garantit qu'aucune erreur SQLAlchemy
    n'atteint le téléphone. Cela borne la conséquence, pas la cause : supprimer
    l'appel réseau sous le verrou demanderait à `trajets.py` un mode « cache
    seul », et une reprise hors transaction quand le cache manque. Non fait ici.

    **`cle_idempotence` rend le rejeu inoffensif (D9).** Un second appel portant
    la même clé rend la réservation d'origine sans rien réécrire. Sans elle, le
    rejeu ne créait pas seulement un doublon : il se voyait refuser le créneau
    que le premier appel venait de lui accorder, et l'agent lisait « ce créneau
    vient d'être pris » à propos de la course du client lui-même.

    La clé est consultée **avant la passe 1**, donc avant tout appel à OSRM :
    reconnaître un rejeu ne doit pas coûter le réseau qu'on cherchait à ne pas
    repayer. Elle est relue sous le verrou, où l'unicité de la table tranche
    entre deux rejeux simultanés.

    **`raccroche` referme la course fantôme de la story 7.1**, sauf sur la
    poignée de millisecondes que `_refuser_si_raccroche` nomme. La façade y met
    ce qu'elle sait de son appelant ; le domaine s'en sert juste avant d'écrire.
    Sans elle, une connexion coupée pendant l'appel laisse la course posée sans
    que personne l'apprenne — mesuré, douze fois sur douze. Elle est facultative,
    et l'omettre rend l'ancien comportement : une façade qui n'a pas ce
    renseignement ne doit pas être obligée d'en inventer un.
    """
    reglages = settings or get_settings()
    cle_idempotence = _cle_valide(cle_idempotence)

    numero = _numero_valide(telephone)
    nom = prenom.strip()
    if not numero:
        raise FauteAppelantError("téléphone vide : la course serait irretrouvable")
    if not nom:
        raise FauteAppelantError("prénom vide : l'agent n'aurait personne à nommer")

    # Nettoyés comme le téléphone et le prénom, et pour la même raison : ils
    # entrent dans l'empreinte. Sans cela, `" Bastille "` et `"Bastille"` feraient
    # deux empreintes pour une seule demande, et le rejeu du second se verrait
    # refuser sa propre course — le défaut que cette fonction vient de fermer,
    # rouvert par la porte d'à côté. La façade REST nettoie déjà par son alias
    # Pydantic ; c'est un `strip` de la couche HTTP, et le domaine ne s'y fie pas.
    # Le vide n'est pas refusé ici : `rechercher_adresse` le fait plus bas, et son
    # refus est dicible là où une `ValueError` serait une panne annoncée.
    depart_dit = depart.strip()
    destination_dit = destination.strip()

    # Le fuseau de `proposition.debut` était vérifié ici, parce que le créneau se
    # construit après le contrôle de rejeu et laisserait `_empreinte` puis un
    # appel à OSRM s'exécuter sur un instant naïf. La garde est montée dans
    # `Proposition.__post_init__` : elle porte sur le type, donc sur toutes les
    # façades, et une proposition naïve ne se construit plus du tout.

    # Les bornes de `chercher_disponibilite`, rejouées ici parce qu'une
    # proposition rancit : l'agent en propose une à 14 h 10, le client hésite six
    # minutes, et la course partirait dans le passé. Vérifié — sans ces gardes,
    # une course d'hier et une à J+30 étaient acceptées. `reserver` est aussi la
    # frontière publique qu'appellera l'API du lot 3, et une frontière ne fait
    # pas confiance à ce qu'on lui tend.
    # Même garde que dans `chercher_disponibilite`, et pour la même raison :
    # `astimezone` sur un instant naïf suppose silencieusement l'heure locale de
    # la machine, ce qui décalerait les deux bornes de deux heures en été.
    if instant_reference is not None and instant_reference.tzinfo is None:
        raise FauteAppelantError(
            f"instant naïf refusé : {instant_reference!r} ; "
            "fournir un datetime avec fuseau"
        )
    instant = (instant_reference or maintenant()).astimezone(UTC)

    # Avant les bornes, et pas seulement avant OSRM. Les bornes jugent une demande
    # qu'on s'apprête à écrire ; sur un rejeu il n'y a rien à écrire, la course
    # est posée depuis le premier appel. Les appliquer quand même refuserait
    # `HeurePasseeError` dès que le créneau est passé entre les deux appels — un
    # refus portant sur une course qui existe au nom du client, c'est-à-dire
    # exactement la réponse trompeuse que la clé existe pour supprimer.
    #
    # Les `ValueError` au-dessus restent en amont : téléphone vide, prénom vide,
    # instant naïf sont des fautes de l'appelant, et un rejeu ne doit pas les
    # masquer.
    #
    # C'est aussi ce qui évite tout appel à OSRM — la mesure de durée juste en
    # dessous, et les deux de la passe 1 — mais ce n'est que le bénéfice
    # secondaire, pas la raison de l'ordre.
    # Calculée sans condition, comme dans `deplacer` et `annuler`. Une garde
    # évitait un sha256 sur les appels sans clé, au prix d'une chaîne vide qui ne
    # voulait rien dire et d'une structure différente des deux autres opérations
    # — pour un coût invisible à côté des deux appels à OSRM qui suivent.
    empreinte = _empreinte(
        {
            "telephone": numero,
            "prenom": nom,
            # Les libellés **dictés**, pas ceux que la BAN en dérive : elle peut
            # réviser son avis entre deux appels sans que la demande ait changé
            # d'un mot, et l'empreinte refuserait alors un rejeu légitime en
            # accusant l'appelant. C'est aussi pourquoi elle est calculée avant
            # toute résolution — un rejeu ne doit rien coûter au réseau.
            "depart": depart_dit,
            "destination": destination_dit,
            "debut": proposition.debut,
            "chauffeur_id": proposition.chauffeur_id,
        }
    )
    if cle_idempotence is not None:
        async with fabrique() as relecture:
            connu = await _resultat_memorise(
                relecture, cle_idempotence, "reserver", empreinte, Reservation
            )
            if connu is not None:
                await _refuser_si_rejeu_perime(relecture, connu)
                return connu

    # **Les deux bornes qui ne demandent que l'heure de départ, avant OSRM.**
    # Une course d'hier ou à J+40 se refuse sans rien mesurer. Les juger après la
    # durée ferait entendre « le service de calcul d'itinéraire ne répond pas » à
    # un client dont la demande n'était de toute façon pas recevable — une cause
    # inventée, lue à voix haute — et paierait un aller-retour réseau à chaque
    # demande absurde. La troisième borne, celle qui compare la **fin** à
    # maintenant, a besoin de la durée et reste plus bas.
    _verifier_bornes_du_depart(proposition.debut, instant, reglages)

    # Passe 1, hors transaction : c'est celle qui parle à OSRM. Elle refuse tôt,
    # avant d'avoir pris le moindre verrou, et remplit le cache pour la seconde.
    #
    # Le chauffeur se lit **avant** la mesure, pour la même raison que les bornes
    # : une proposition qui ne désigne personne n'a pas à coûter un appel réseau,
    # ni à se voir répondre une panne d'itinéraire à la place de son vrai motif.
    async with fabrique() as lecture:
        chauffeur = await _chauffeur_propose(lecture, proposition)

        # **Les adresses sont résolues ici**, après la clé, après les bornes et
        # après le chauffeur — un rejeu, une course d'hier ou une proposition qui
        # ne désigne personne ne coûtent aucun appel à la BAN, et surtout ne
        # peuvent plus se voir répondre « le service d'adresses ne répond pas » à
        # la place de leur vrai motif.
        #
        # Dans la session de lecture, comme la mesure d'OSRM juste en dessous, et
        # ce que le bloc retient pendant ce temps a été mesuré : une connexion du
        # pool — cinq, plus dix de débordement —, et rien d'autre. Aucune
        # transaction SQLite n'est ouverte ici, le pilote n'en démarrant une
        # qu'avant une écriture : vérifié, une course annulée par un appel
        # concurrent pendant que la BAN répond est vue par la vérification qui
        # suit, et l'écrivain n'a rien attendu. Les sortir du bloc obligerait à
        # relire `chauffeur` dans une seconde session — le porter détaché n'étant
        # pas une option — pour ne rendre qu'une connexion sur quinze.
        # En parallèle depuis la story 7.3 : à la file, les deux adresses
        # s'attendaient, et le client patiente ici pendant qu'on lui pose sa
        # course. Le gain mesuré est un délai de garde — quatre secondes sur les
        # seize que prenait une recherche à cache froid, service dégradé.
        depart_adresse, destination_adresse = await resoudre_les_deux_bouts(
            depart_dit, destination_dit, settings=reglages, client=client
        )
        # Les bornes de `Point` valent validation des coordonnées. Elles portaient
        # sur ce que l'appelant fournissait ; elles portent maintenant sur ce que
        # la BAN rend, qui est le seul chemin par lequel une coordonnée entre.
        depart_point = Point(
            latitude=depart_adresse.latitude, longitude=depart_adresse.longitude
        )
        destination_point = Point(
            latitude=destination_adresse.latitude,
            longitude=destination_adresse.longitude,
        )

        # **La durée est mesurée ici, et `proposition.duree` est ignorée.** Elle
        # décide de l'occupation du chauffeur, donc de la règle de conflit :
        # reprise de l'appelant, un « 60 » recopié à la place de « 600 » ferait
        # écrire une course réputée finie à 16 h 01 quand le chauffeur roule
        # jusqu'à 16 h 10, et le créneau suivant serait accordé sans que rien ne
        # le trahisse — le chevauchement même que `transaction_ecriture` et
        # l'index unique existent pour empêcher, et qu'aucun des deux ne voit
        # puisque la ligne écrite ment sur sa propre durée. Depuis le lot 3, la
        # proposition revient d'un aller-retour réseau : sa durée est une donnée
        # d'appelant.
        #
        # **Après le contrôle de rejeu**, qui reste plus haut : posée dans la
        # façade, la mesure payait un appel à OSRM sur chaque rejeu, cache froid
        # compris — et rendait « le service d'itinéraire ne répond pas » à propos
        # d'une course déjà au planning.
        #
        # Une révision d'OSRM entre la recherche et la réservation est admise
        # sans rien refuser : le créneau est vérifié sur la durée mesurée, et la
        # `Reservation` rendue la porte. La proposition dit ce qui a été proposé,
        # cette ligne écrit ce qui est vrai au moment d'écrire.
        duree = await duree_de_course(
            depart_point, destination_point, settings=reglages, client=client
        )
        # Tronquée à la seconde avant tout : `duree_trajet_s` est un entier, et
        # garder les microsecondes d'OSRM ferait vérifier une durée puis en
        # écrire une autre. La troncature raccourcit la course, donc elle ne peut
        # pas créer un conflit que la vérification aurait manqué.
        creneau = Creneau(
            debut=proposition.debut,
            duree=timedelta(seconds=int(duree.total_seconds())),
            depart=depart_point,
            destination=destination_point,
        )
        verifier_bornes(creneau, instant, reglages)
        await verifier_creneau(
            lecture, chauffeur, creneau, settings=reglages, client=client
        )

    # Dernier instant utile : tout ce qui précède est lecture et mesure, tout ce
    # qui suit est écriture. Voir `_refuser_si_raccroche`.
    await _refuser_si_raccroche(raccroche, "reserver")

    # Passe 2 : le verrou est pris dès l'ouverture, la vérification est
    # rejouée dessous, et l'écriture suit sans rien relâcher.
    #
    # Le `try` couvre le verrou lui-même. `transaction_ecriture` interdit ce
    # qui est lent dans son bloc, et cette passe le respecte d'ordinaire — le
    # cache de la passe 1 la réduit à du SQL. Un cas y échappe : une course
    # concurrente commitée pendant l'attente du verrou devient une voisine
    # que la passe 1 n'a jamais vue, et son repositionnement part en réseau
    # sous le verrou. Un troisième appelant épuise alors son `busy_timeout`
    # et récolte `OperationalError: database is locked` — ni un conflit, ni
    # un refus métier, une trace technique lue au client. Traduite ici.
    try:
        async with fabrique() as ecriture, transaction_ecriture(ecriture):
            # Relue sous le verrou : entre la lecture d'avant-passe et ici, un
            # rejeu concurrent a pu poser la course. Le second appel doit rendre
            # la première réservation, pas se heurter au créneau qu'elle occupe.
            if cle_idempotence is not None:
                connu = await _resultat_memorise(
                    ecriture, cle_idempotence, "reserver", empreinte, Reservation
                )
                if connu is not None:
                    await _refuser_si_rejeu_perime(ecriture, connu)
                    return connu
            chauffeur = await _chauffeur_propose(ecriture, proposition)
            await verifier_creneau(
                ecriture, chauffeur, creneau, settings=reglages, client=client
            )
            # Relevés avant l'écriture, et relus nulle part après. Un `flush` en échec
            # annule la transaction et expire les objets : lire `chauffeur.nom`
            # ensuite déclenche un rechargement SQL sur une transaction morte, et
            # c'est `InvalidRequestError` qui remonte au lieu du refus rédigé.
            # Vérifié — le client entendait la trace technique.
            chauffeur_id, chauffeur_nom = chauffeur.id, chauffeur.nom
            demandeur = await _client(ecriture, numero, nom)
            course = Course(
                client_id=demandeur.id,
                chauffeur_id=chauffeur_id,
                # Le libellé écrit est celui de la BAN, pas le dicté : c'est
                # l'adresse normalisée que l'agent relira et que le chauffeur
                # lira. Le dicté ne sert qu'à identifier la demande, dans
                # l'empreinte.
                depart=depart_adresse.libelle,
                depart_latitude=depart_adresse.latitude,
                depart_longitude=depart_adresse.longitude,
                destination=destination_adresse.libelle,
                destination_latitude=destination_adresse.latitude,
                destination_longitude=destination_adresse.longitude,
                debut=creneau.debut,
                duree_trajet_s=int(creneau.duree.total_seconds()),
            )
            ecriture.add(course)
            try:
                await ecriture.flush()
            except IntegrityError as erreur:
                # `ux_course_chauffeur_debut_prevue` : le filet de dernier
                # recours a servi. Il ne couvre que deux courses commençant à la
                # même seconde, mais c'est exactement ce que deux appels sur un
                # même créneau proposé produisent.
                _journal.warning(
                    "Collision rattrapée par l'index unique pour %s à %s (%s)",
                    chauffeur_nom,
                    creneau.debut.isoformat(),
                    erreur.orig,
                )
                raise CreneauPrisError(MESSAGE_CRENEAU_PRIS) from erreur
            reservation = Reservation(
                course_id=course.id,
                debut=creneau.debut,
                duree=creneau.duree,
                chauffeur_id=chauffeur_id,
                chauffeur_nom=chauffeur_nom,
            )
            if cle_idempotence is not None:
                await _memoriser(
                    ecriture, cle_idempotence, "reserver", empreinte, reservation
                )
    except OperationalError as erreur:
        # Seulement le verrou. `OperationalError` couvre aussi une table absente
        # ou un disque plein : les traduire tous en « trop de demandes » dirait
        # une saturation là où il y a une erreur de déploiement, et l'exploitant
        # n'aurait qu'une phrase rassurante pour la trouver.
        if not _verrou_occupe(erreur):
            raise
        _journal.warning(
            "Verrou d'écriture inaccessible pour le créneau de %s (%s)",
            creneau.debut.isoformat(),
            erreur.orig,
        )
        raise TropDeDemandesError(MESSAGE_TROP_DE_DEMANDES) from erreur

    # Après la transaction, et pas au moment de l'écriture : entre le `flush` et
    # le commit il reste `_memoriser`, qui peut échouer et tout annuler. La ligne
    # dirait alors « Course 7 posée » d'une course qui n'existe pas. Ici la
    # transaction a tenu, et `reservation.course_id` est un entier déjà détaché —
    # aucun accès ORM hors transaction, qui rechargerait sur une session fermée.
    #
    # `adresses.py` journalise déjà le doute, mais en `info` et sans rien qui le
    # rattache à une course : personne ne peut relier après coup « la BAN a rendu
    # le centre de la commune » à « le taxi n'a trouvé personne ». C'est la seule
    # ligne du dépôt qui les nomme ensemble.
    #
    # Un avertissement, pas un refus : `douteuse` n'est pas un oracle. La story
    # 7.6 a mesuré « gare de lyon paris » à `douteuse=False` sur une adresse
    # fausse, et « gare du nord » à 0,45 sur une adresse juste. Refuser ici
    # écarterait des demandes correctes mal dictées, sans que l'agent ait de quoi
    # rattraper — la branche est au lot 4, story 4.3.
    #
    # Le rejeu d'idempotence sort plus haut par `return connu` : il ne repose
    # aucune course, il n'a donc rien à signaler.
    for role, adresse in (
        ("départ", depart_adresse),
        ("destination", destination_adresse),
    ):
        if adresse.douteuse:
            _journal.warning(
                "Course %s posée sur une adresse douteuse (%s) : %r, score %.2f",
                reservation.course_id,
                role,
                adresse.libelle,
                adresse.score,
            )
    # Le miroir Google (lot 6), en tâche de fond. Déclenché ici et non dans les
    # façades : elles sont deux, la règle serait donc écrite deux fois, et c'est
    # la définition du bug de conception que les conventions du projet
    # interdisent. Après la transaction pour la même raison que l'avertissement
    # ci-dessus — une poussée programmée avant le commit décrirait une course
    # que `_memoriser` peut encore faire disparaître.
    push.programmer(fabrique, reservation.course_id, settings=settings, client=client)
    return reservation


async def deplacer(
    fabrique: async_sessionmaker[AsyncSession],
    course_id: int,
    nouvelle_heure: datetime,
    *,
    telephone: str,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    instant_reference: datetime | None = None,
    cle_idempotence: str | None = None,
    raccroche: Raccroche | None = None,
) -> Deplacement:
    """Décale une course déjà posée, ou refuse en disant ce qui l'en empêche.

    **Le chauffeur ne change pas.** Le client appelle pour décaler sa course, pas
    pour en changer le titulaire : lui annoncer que ce sera Sonia parce que Karim
    ne peut plus rendrait le refus invisible, alors que c'est précisément
    l'information que la story demande d'énoncer. Si le chauffeur ne peut pas
    tenir la nouvelle heure, c'est un refus.

    **Et surtout pas un renvoi vers `chercher_disponibilite`**, que cette
    docstring a conseillé jusqu'à la story 4.5. Mesuré : cette fonction balaye les
    heures et rend le *premier chauffeur libre*, pas celui de la course, et
    s'arrête dès que l'heure demandée tient — Karim occupé, elle rend Sonia à
    l'heure demandée et rien d'autre. La suivre après un refus mène à un second
    refus, provoqué par l'appelant :
    `test_la_recherche_ne_dit_pas_quand_le_chauffeur_d_une_course_est_libre`.
    Elle ignore de plus `course_ignoree`, donc elle compte comme obstacle la
    course même qu'on veut libérer, et se trompe alors dans l'autre sens —
    `test_la_recherche_compte_comme_obstacle_la_course_qu_on_veut_deplacer`
    l'écarte à 15 h là où celle-ci l'accepte. Deux raisons, deux tests : le
    premier ne tient pas la seconde, sa course étant à cinq heures du créneau
    cherché.
    Ce qui se propose après un refus se tire du motif lui-même, et le
    prompt du nœud « changement d'horaire » dit, pour chacune de ses trois
    formes, quelle heure demander — une seule des trois en fournit une.

    **Le trajet ne change pas non plus, donc la durée est reprise telle quelle.**
    Départ et destination sont ceux de la course, et OSRM ne modélise pas le
    trafic : sa durée ne dépend pas de l'heure du départ. La recalculer coûterait
    un appel réseau pour retrouver la même valeur, et ferait pire — la course
    vérifiée cesserait d'être celle qui est en base le jour où la carte change.

    **Le refus que la story décrit vient de `planning.py` et traverse tel quel.**
    « Karim doit prendre en charge un autre client à 14 h 55, il lui manque
    7 minutes » : c'est `ConflitCreneauError`, rédigée là où la règle est, et
    reformuler ici la phrase qu'elle porte déjà ferait deux endroits à corriger
    pour un mot.

    `course_ignoree` est ce qui rend l'opération possible : sans elle, la course
    qu'on déplace se déclare en conflit avec elle-même dès que le nouveau créneau
    croise l'ancien — un décalage de dix minutes sur une course d'une heure
    serait refusé au motif que le chauffeur conduit déjà, à savoir cette
    course-là.

    **Les refus, tous dicibles.** `RejeuPerimeError` si la clé est connue mais
    que la course a changé depuis ; `CourseIntrouvableError`,
    `CourseNonDeplacableError`, `HeurePasseeError` et `HorizonDepasseError` avant
    toute lecture du planning ; puis `ConflitCreneauError` ou
    `ChauffeurIndisponibleError`, `CreneauPrisError` si la collision est
    rattrapée par l'index unique, et `TropDeDemandesError` si le verrou reste
    inaccessible. Rien d'autre n'atteint le téléphone.

    **Même séquence en deux passes que `reserver`**, et pour la même raison : la
    vérification parle à OSRM, jusqu'à deux appels de cinq secondes, et le
    `busy_timeout` du verrou vaut cinq secondes. Passe 1 hors transaction, qui
    refuse tôt et remplit le cache ; passe 2 sous `transaction_ecriture`, qui
    relit tout — la course y comprise, parce qu'elle a pu être annulée ou
    déplacée entre les deux — et écrit sans rien relâcher.

    D'où la fabrique de sessions plutôt qu'une session : `db.transaction_ecriture`
    exige une session vierge, et la passe 1 en ouvre une transaction dès sa
    première lecture.

    **`cle_idempotence` rend le rejeu inoffensif (D9).** Un déplacement rejoué
    est déjà accepté sans elle — la course est à l'heure demandée, donc le
    créneau tient —, mais `ancien_debut` vaudrait alors la nouvelle heure, et
    l'agent lirait « votre course de 15 heures est décalée à 15 heures ». La clé
    rend le résultat d'origine, celui qui oppose les deux horaires.

    **`telephone` est ce qui autorise le déplacement (4.0).** Une course qui
    n'appartient pas au numéro présenté est introuvable, du même refus et du même
    message qu'un identifiant qui ne désigne rien — voir `_course`. Le paramètre
    est nommé et sans valeur par défaut : un défaut ferait de l'oubli une garde
    silencieusement désarmée, là où l'absence lève un `TypeError` au premier
    appel.
    """
    reglages = settings or get_settings()
    cle_idempotence = _cle_valide(cle_idempotence)

    # Comme dans `reserver`, et pas seulement par symétrie : sans cette garde le
    # numéro vide descend jusqu'à la requête, n'y trouve aucun client, et
    # ressort en `CourseIntrouvableError` — dicible, donc lue au client, à qui
    # l'agent annoncerait la disparition d'une course bien présente.
    numero = _numero_valide(telephone)
    if not numero:
        raise FauteAppelantError(
            "téléphone vide : aucune course ne peut lui être rattachée"
        )

    # Avant tout `astimezone`, qui sur un instant naïf suppose silencieusement
    # l'heure locale de la machine — deux heures d'écart en été, sur les deux
    # bornes comme sur le créneau écrit.
    if nouvelle_heure.tzinfo is None:
        raise FauteAppelantError(
            f"instant naïf refusé : {nouvelle_heure!r} ; "
            "fournir un datetime avec fuseau"
        )
    if instant_reference is not None and instant_reference.tzinfo is None:
        raise FauteAppelantError(
            f"instant naïf refusé : {instant_reference!r} ; "
            "fournir un datetime avec fuseau"
        )
    nouvelle_heure = nouvelle_heure.astimezone(UTC)
    instant = (instant_reference or maintenant()).astimezone(UTC)

    # Avant la passe 1, donc avant OSRM : reconnaître un rejeu ne doit pas coûter
    # les appels réseau que la clé sert justement à ne pas repayer. Et avant
    # `_verifier_bornes`, qui vit dans la passe 1 : sur un rejeu il n'y a rien à
    # écrire, donc rien à borner — voir `reserver` pour le détail.
    # `telephone` entre dans l'empreinte : sans lui, un rejeu sous la même clé
    # avec un autre numéro rendrait le résultat mémorisé d'autrui. C'est bien ce
    # que le client a présenté, pas ce qu'un service en a dérivé.
    empreinte = _empreinte(
        {
            "course_id": course_id,
            "nouvelle_heure": nouvelle_heure,
            "telephone": numero,
        }
    )
    if cle_idempotence is not None:
        async with fabrique() as relecture:
            connu = await _resultat_memorise(
                relecture, cle_idempotence, "deplacer", empreinte, Deplacement
            )
            if connu is not None:
                await _refuser_si_rejeu_perime(relecture, connu)
                return connu

    # Passe 1, hors transaction : c'est celle qui parle à OSRM. Elle refuse tôt,
    # avant d'avoir pris le moindre verrou, et remplit le cache pour la seconde.
    async with fabrique() as lecture:
        course = await _course_deplacable(lecture, course_id, numero, instant)
        creneau = _creneau_de(course, nouvelle_heure)
        verifier_bornes(creneau, instant, reglages)
        chauffeur = await _chauffeur(lecture, course.chauffeur_id)
        await verifier_creneau(
            lecture,
            chauffeur,
            creneau,
            settings=reglages,
            client=client,
            course_ignoree=course.id,
        )

    # Voir `reserver` : dernier instant où renoncer ne coûte rien.
    await _refuser_si_raccroche(raccroche, "deplacer")

    # Passe 2 : le verrou est pris dès l'ouverture, tout est rejoué dessous, et
    # l'écriture suit sans rien relâcher. Le `try` couvre le verrou lui-même,
    # comme dans `reserver` et pour le même cas étroit — une voisine apparue
    # pendant l'attente oblige à un appel réseau sous le verrou, et un troisième
    # appelant épuise alors son `busy_timeout`.
    try:
        async with fabrique() as ecriture, transaction_ecriture(ecriture):
            # Relue sous le verrou, comme dans `reserver` : un rejeu concurrent a
            # pu déplacer la course entre la lecture d'avant-passe et ici.
            if cle_idempotence is not None:
                connu = await _resultat_memorise(
                    ecriture, cle_idempotence, "deplacer", empreinte, Deplacement
                )
                if connu is not None:
                    await _refuser_si_rejeu_perime(ecriture, connu)
                    return connu
            # Relue et non transportée depuis la passe 1 : entre les deux, elle a
            # pu être annulée, ou déplacée par le pont Google du lot 6. Un objet
            # ORM détaché de sa session dirait l'état d'avant.
            course = await _course_deplacable(ecriture, course_id, numero, instant)
            creneau = _creneau_de(course, nouvelle_heure)
            verifier_bornes(creneau, instant, reglages)
            chauffeur = await _chauffeur(ecriture, course.chauffeur_id)
            await verifier_creneau(
                ecriture,
                chauffeur,
                creneau,
                settings=reglages,
                client=client,
                course_ignoree=course.id,
            )
            # Relevés avant l'écriture, et relus nulle part après : un `flush` en
            # échec annule la transaction et expire les objets, si bien que lire
            # `chauffeur.nom` ou `course.debut` ensuite déclencherait un
            # rechargement SQL sur une transaction morte. Même piège que dans
            # `reserver`, et `ancien_debut` doit de toute façon être relevé avant
            # d'être écrasé.
            chauffeur_id, chauffeur_nom = chauffeur.id, chauffeur.nom
            ancien_debut = course.debut
            course.debut = creneau.debut
            try:
                await ecriture.flush()
            except IntegrityError as erreur:
                # `ux_course_chauffeur_debut_prevue` : deux courses du même
                # chauffeur à la même seconde. La règle a laissé passer parce
                # qu'un concurrent a commité entre sa lecture et ce flush.
                _journal.warning(
                    "Collision rattrapée par l'index unique en déplaçant la "
                    "course %d vers %s (%s)",
                    course_id,
                    creneau.debut.isoformat(),
                    erreur.orig,
                )
                raise CreneauPrisError(MESSAGE_CRENEAU_PRIS) from erreur
            deplacement = Deplacement(
                course_id=course_id,
                ancien_debut=ancien_debut,
                debut=creneau.debut,
                duree=creneau.duree,
                chauffeur_id=chauffeur_id,
                chauffeur_nom=chauffeur_nom,
            )
            if cle_idempotence is not None:
                await _memoriser(
                    ecriture, cle_idempotence, "deplacer", empreinte, deplacement
                )
    except OperationalError as erreur:
        # Seulement le verrou : une table absente ou un disque plein portent la
        # même classe, et les dire « trop de demandes » priverait l'exploitant de
        # la seule trace qui les désigne.
        if not _verrou_occupe(erreur):
            raise
        _journal.warning(
            "Verrou d'écriture inaccessible pour le déplacement de la course "
            "%d vers %s (%s)",
            course_id,
            nouvelle_heure.isoformat(),
            erreur.orig,
        )
        raise TropDeDemandesError(MESSAGE_TROP_DE_DEMANDES) from erreur
    # Le miroir suit le déplacement, faute de quoi l'agenda du chauffeur
    # annoncerait l'ancienne heure — et c'est sur son agenda qu'il se règle.
    push.programmer(fabrique, deplacement.course_id, settings=settings, client=client)
    return deplacement


async def annuler(
    fabrique: async_sessionmaker[AsyncSession],
    course_id: int,
    *,
    telephone: str,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    instant_reference: datetime | None = None,
    cle_idempotence: str | None = None,
    raccroche: Raccroche | None = None,
) -> Annulation:
    """Retire une course du planning et libère son créneau sur-le-champ.

    **Une seule passe, et c'est la différence avec `reserver` et `deplacer`.**
    Ces deux-là séparent vérification et écriture parce que la vérification parle
    à OSRM, et qu'un appel réseau sous le verrou fait expirer le concurrent sur
    un `database is locked`. Annuler ne demande rien à personne : il n'y a pas de
    créneau à juger tenable, seulement un statut à faire basculer. Le bloc ne
    contient que du SQL, ce que `db.transaction_ecriture` exige, et une passe
    préalable ne ferait que relire deux fois la même ligne — en offrant à un
    concurrent la fenêtre entre les deux lectures que la transaction existe pour
    fermer.

    **Le créneau se libère sans qu'on l'écrive nulle part.** La règle de conflit
    ne lit que les courses `PREVUE` : basculer le statut suffit à ce que
    `chercher_disponibilite` propose de nouveau l'horaire, à l'appel suivant. Il
    n'y a pas de cache de planning à invalider, et c'est délibéré — un créneau
    libéré qui resterait pris cinq minutes est exactement le genre de mensonge
    que l'agent répéterait au client.

    **Annuler deux fois réussit deux fois.** Le second appel rend le même
    créneau, avec `deja_annulee` à vrai. Le cas est celui d'une ligne coupée : le
    client rappelle et redemande la même chose, et lui répondre par une erreur
    ferait traiter à l'agent un faux échec là où le monde est déjà dans l'état
    voulu. C'est l'idempotence naturelle de l'opération, distincte de celle de
    `cle_idempotence`, qui porte sur une clé fournie par l'appelant et couvre les
    écritures qui, elles, créeraient un doublon.

    **Les refus, tous dicibles.** `CourseIntrouvableError` sur un
    identifiant inconnu, `CourseNonAnnulableError` sur une course déjà terminée —
    l'annuler ne rendrait aucun créneau, le trajet ayant eu lieu. Et
    `TropDeDemandesError` si le verrou reste inaccessible, ce qui peut arriver
    même ici : c'est un `reserver` concurrent, et non cette fonction, qui tient le
    verrou trop longtemps.

    **Aucun `IntegrityError` à rattraper**, contrairement à `reserver` et
    `deplacer` : `ux_course_chauffeur_debut_prevue` est partiel sur `prevue`, et
    cette écriture fait sortir la ligne de l'index au lieu de l'y déplacer. Deux
    courses annulées à la même seconde ne sont pas une anomalie — c'est ce que
    dit le commentaire de l'index dans `models.py`.

    **`cle_idempotence` distingue le rejeu du second appel (D9).** Sans elle,
    rejouer une annulation rend `deja_annulee` à vrai, et l'agent répond « c'était
    déjà annulé » à un appelant qui n'a jamais reçu la première réponse — il
    croira que quelqu'un d'autre s'en est chargé. Avec la clé, le rejeu rend le
    résultat d'origine, `deja_annulee` à faux compris.

    La distinction reste utile : `deja_annulee` sans clé décrit une **seconde
    demande**, celle du client qui rappelle ; avec clé, c'est le **même appel**
    qui revient. Les deux méritent des phrases différentes.

    Pas de `settings` ni de `client` dans la signature : cette opération ne lit
    aucun réglage et n'ouvre aucune connexion sortante. Les porter pour aligner
    les cinq signatures ferait deux paramètres morts, que le lot 3 croirait
    utiles.

    **`telephone` est ce qui autorise l'annulation (4.0).** Même garde et même
    refus que dans `deplacer` : une course qui n'appartient pas au numéro
    présenté est introuvable, mot pour mot. La garde porte ici plus loin que le
    refus — annuler la course d'autrui la retire du planning pour de bon, là où
    la déplacer laisse au moins une trace déplaçable.
    """
    cle_idempotence = _cle_valide(cle_idempotence)

    # Voir `deplacer` : un numéro vide ressortirait en refus dicible, et l'agent
    # annoncerait au client la disparition d'une course qui n'a pas bougé.
    numero = _numero_valide(telephone)
    if not numero:
        raise FauteAppelantError(
            "téléphone vide : aucune course ne peut lui être rattachée"
        )

    # Avant tout `astimezone`, qui sur un naïf suppose l'heure locale de la
    # machine : la garde « déjà terminée » porterait deux heures à côté en été.
    if instant_reference is not None and instant_reference.tzinfo is None:
        raise FauteAppelantError(
            f"instant naïf refusé : {instant_reference!r} ; "
            "fournir un datetime avec fuseau"
        )
    instant = (instant_reference or maintenant()).astimezone(UTC)
    # Voir `deplacer` : le numéro entre dans l'empreinte, sans quoi un rejeu sous
    # la même clé avec un autre numéro rendrait l'annulation d'autrui.
    empreinte = _empreinte({"course_id": course_id, "telephone": numero})

    # **Sans clé, on refuse avant de demander le verrou.** Il n'y a alors aucun
    # rejeu à reconnaître, donc aucune raison d'attendre la lecture qui vit sous
    # le verrou — et une bonne raison de ne pas attendre : entrer dans
    # `transaction_ecriture` demande le verrou exclusif, que `busy_timeout` fait
    # attendre jusqu'à cinq secondes. Un appelant qu'on s'apprête à refuser
    # tiendrait ce temps-là sur les appelants encore en ligne, et ressortirait
    # sur `TropDeDemandesError` plutôt que sur le raccroché — un motif faux, et
    # pas une ligne au journal pour dire que le client avait raccroché.
    #
    # C'est le cas courant : l'agent vocal n'envoie aucune clé aujourd'hui.
    if cle_idempotence is None:
        await _refuser_si_raccroche(raccroche, "annuler")

    try:
        async with fabrique() as ecriture, transaction_ecriture(ecriture):
            # Sous le verrou, et pas avant : annuler ne parle à personne, il n'y a
            # pas d'appel réseau à épargner en reconnaissant le rejeu plus tôt.
            # Une lecture de plus hors transaction ne ferait qu'ouvrir une fenêtre
            # entre elle et l'écriture.
            if cle_idempotence is not None:
                connu = await _resultat_memorise(
                    ecriture, cle_idempotence, "annuler", empreinte, Annulation
                )
                if connu is not None:
                    return connu
            # Le second emplacement, pour le seul chemin où la garde ne pouvait
            # pas tomber plus tôt : avec une clé, c'est ici — et nulle part avant
            # — qu'un rejeu se reconnaît. Placée en amont, la garde refusait ce
            # rejeu, qui n'écrit rien et rend le résultat mémorisé ; le journal
            # annonçait un appel perdu à propos d'une course annulée depuis le
            # premier appel.
            #
            # Rien de lent n'entre ainsi dans le verrou : la sonde lit un canal
            # déjà rempli et ne suspend jamais — c'est même sa propriété
            # essentielle, `Request.is_disconnected` l'interrogeant dans un
            # `CancelScope` annulé d'avance.
            if cle_idempotence is not None:
                await _refuser_si_raccroche(raccroche, "annuler")
            course = await _course(ecriture, course_id, numero)
            # Avant la garde sur l'heure, et non après : une course annulée le
            # reste quoi qu'il arrive, et le client qui rappelle le lendemain
            # doit s'entendre confirmer son annulation — pas « cette course est
            # déjà terminée », qui serait faux d'un trajet n'ayant jamais eu lieu.
            deja_annulee = course.statut is StatutCourse.ANNULEE
            if not deja_annulee and (
                course.statut is StatutCourse.TERMINEE or course.fin <= instant
            ):
                raise CourseNonAnnulableError(MESSAGE_COURSE_TERMINEE_ANNULATION)
            chauffeur = await _chauffeur(ecriture, course.chauffeur_id)
            course.statut = StatutCourse.ANNULEE
            annulation = Annulation(
                course_id=course.id,
                debut=course.debut,
                duree=timedelta(seconds=course.duree_trajet_s),
                chauffeur_id=chauffeur.id,
                chauffeur_nom=chauffeur.nom,
                deja_annulee=deja_annulee,
            )
            if cle_idempotence is not None:
                await _memoriser(
                    ecriture, cle_idempotence, "annuler", empreinte, annulation
                )
    except OperationalError as erreur:
        # Seulement le verrou : une table absente ou un disque plein portent la
        # même classe, et les dire « trop de demandes » priverait l'exploitant de
        # la seule trace qui les désigne.
        if not _verrou_occupe(erreur):
            raise
        _journal.warning(
            "Verrou d'écriture inaccessible pour l'annulation de la course %d (%s)",
            course_id,
            erreur.orig,
        )
        raise TropDeDemandesError(MESSAGE_TROP_DE_DEMANDES) from erreur
    # Le miroir retire l'événement. Un créneau libéré en base qui reste affiché
    # chez le chauffeur est pire qu'un agenda vide : il l'envoie chercher
    # quelqu'un qui a annulé.
    #
    # `settings` et `client` sont arrivés ici pour cette ligne, et pour elle
    # seule : l'annulation ne parle à aucun service. Les deux restent
    # facultatifs, si bien qu'un appelant qui n'a pas de réglages — la moitié
    # des tests du lot 2 — annule sans miroir, ce qui est la bonne conduite
    # quand il n'y a pas de pont.
    push.programmer(fabrique, annulation.course_id, settings=settings, client=client)
    return annulation


async def retrouver_courses(
    session: AsyncSession,
    telephone: str,
    *,
    instant_reference: datetime | None = None,
) -> tuple[CourseTrouvee, ...]:
    """Rend les courses encore devant ce client, de la plus proche à la plus loin.

    Un numéro inconnu rend un tuple vide, sans erreur : c'est une réponse, pas un
    incident. L'agent dira « je ne trouve aucune réservation à ce numéro », et il
    n'y a rien à distinguer entre un client jamais venu et un client dont toutes
    les courses sont derrière — dans les deux cas il n'a rien à déplacer.

    **« À venir » se lit « pas encore terminée », et non « pas encore partie ».**
    Un client qui rappelle à 14 h 05 au sujet de sa course de 14 h doit la
    retrouver ; filtrer sur le départ lui répondrait qu'il n'a aucune course,
    à l'instant précis où il en a une. C'est la même frontière que `reserver`
    refuse de franchir en sens inverse : une course finie est finie.

    Seules les courses prévues comptent. Une course annulée a rendu son créneau,
    et une course terminée n'est plus à déplacer.

    Le chauffeur est chargé d'avance : les relations du modèle sont en
    `lazy="raise_on_sql"`, et le lire après coup lèverait au moment où l'agent
    formule sa phrase.

    **La session ressort en transaction ouverte**, comme après
    `chercher_disponibilite` : SQLAlchemy 2 en ouvre une dès la première lecture,
    et la refermer ici annulerait ou commiterait ce que l'appelant y aurait
    commencé. Conséquence pour `deplacer`, qui retrouvera la course puis
    l'écrira : la passe d'écriture ne peut pas réutiliser cette session,
    `db.transaction_ecriture` l'exigeant vierge. Vérifié — sans session neuve,
    l'appel lève `InvalidRequestError`.
    """
    numero = _numero_valide(telephone)
    if not numero:
        raise FauteAppelantError("téléphone vide : il n'y a personne à retrouver")

    # La garde avant la conversion : `astimezone` sur un naïf suppose l'heure
    # locale de la machine sans rien dire, et le filtre porterait deux heures à
    # côté en été.
    if instant_reference is not None and instant_reference.tzinfo is None:
        raise FauteAppelantError(
            f"instant naïf refusé : {instant_reference!r} ; "
            "fournir un datetime avec fuseau"
        )
    instant = (instant_reference or maintenant()).astimezone(UTC)

    requete = (
        select(Course)
        .join(Client)
        .where(Client.telephone == numero, Course.statut == StatutCourse.PREVUE)
        .options(selectinload(Course.chauffeur))
    )
    courses = (await session.scalars(requete)).all()

    # Le filtre sur la fin se fait ici parce que `fin` est calculée et non
    # stockée. Un client compte quelques courses, pas des milliers : les
    # rapatrier toutes coûte moins qu'une expression SQL qui reconstruirait
    # l'instant d'arrivée à coups de concaténation.
    #
    # Le tri aussi, et c'est délibéré. Il tenait dans un `ORDER BY` jusqu'à ce
    # qu'une mutation le retire sans qu'aucun test ne bronche : mesuré, SQLite
    # rendait les lignes triées de toute façon, par le plan qu'il avait choisi.
    # Une garantie du contrat — « triées » est le critère de la story — ne peut
    # pas reposer sur ce qu'un planificateur décide un jour donné.
    return tuple(
        sorted(
            (
                CourseTrouvee(
                    course_id=course.id,
                    debut=course.debut,
                    duree=timedelta(seconds=course.duree_trajet_s),
                    depart=course.depart,
                    destination=course.destination,
                    chauffeur_nom=course.chauffeur.nom,
                )
                for course in courses
                if course.fin > instant
            ),
            # L'identifiant départage. Sans lui, `sorted` étant stable, deux
            # courses du même client à la même seconde — deux taxis commandés
            # pour deux personnes, ce que l'index unique autorise puisqu'il porte
            # sur (chauffeur, début) — ressortiraient dans l'ordre rendu par la
            # base. C'est-à-dire dans celui du plan de requête, dont on vient
            # justement de sortir le tri.
            key=lambda course: (course.debut, course.course_id),
        )
    )


def _verrou_occupe(erreur: OperationalError) -> bool:
    """Vrai si l'échec vient du verrou, et non d'une base mal en point.

    SQLite dit « database is locked » ou « database table is locked » ; les deux
    portent le mot. Une base absente, un schéma manquant ou un disque plein
    donnent la même classe d'erreur avec un tout autre motif, et doivent
    continuer de remonter — un exploitant a besoin de les voir.
    """
    return "locked" in str(erreur.orig).lower()


async def _chauffeur(session: AsyncSession, chauffeur_id: int) -> Chauffeur:
    """Charge le chauffeur d'une course déjà en base, ou dit que la base ment.

    Un identifiant inconnu est ici une faute de programmation, pas un refus
    métier : `deplacer` et `annuler` sont les seuls appelants, et le
    `chauffeur_id` qu'ils passent vient de la course qu'ils viennent de lire.
    S'il ne désigne personne, c'est la base qui est incohérente — un client n'a
    rien à en entendre, et l'exploitant tout.

    `reserver` est dans l'autre cas et passe par `_chauffeur_propose` : depuis le
    lot 3, sa `Proposition` est reconstruite depuis du JSON, et son
    `chauffeur_id` est une donnée d'appelant.
    """
    chauffeur = await session.get(Chauffeur, chauffeur_id)
    if chauffeur is None:
        # `ValueError` nue, et c'est le sens de la séparation d'avec
        # `_chauffeur_propose` : l'identifiant vient d'une `Proposition` que ce
        # module vient de construire, pas d'un appelant. S'il ne désigne
        # personne, c'est un bug d'ici.
        raise ValueError(f"chauffeur {chauffeur_id} introuvable")
    return chauffeur


async def _chauffeur_propose(
    session: AsyncSession, proposition: Proposition
) -> Chauffeur:
    """Charge le chauffeur d'une proposition venue de l'extérieur, et la vérifie.

    Même lecture que `_chauffeur`, autre classement de l'échec — et c'est le
    premier objet de la séparation. La `Proposition` ne survit pas à un
    aller-retour réseau : l'API du lot 3 la reconstruit depuis du JSON, et son
    contenu peut donc être inventé, périmé, ou simplement recopié de travers par
    un agent vocal. Une `ValueError` en ferait un 500, c'est-à-dire une panne
    annoncée là où le planning va très bien. C'est le raisonnement qui fait déjà
    de `CourseIntrouvableError` un refus : l'identifiant vient de quelqu'un qui
    n'a rien à prouver.

    Le second objet est le nom. `reserver` ne s'en sert pas — il relit celui de
    la base pour son résultat —, ce qui en faisait un champ décoratif : une
    proposition portant l'identifiant de Sonia et le nom de Karim était acceptée
    telle quelle, et la course partait chez Sonia après que l'agent eut annoncé
    Karim au client. Le confronter ferme le seul chemin par lequel une
    proposition recopiée d'une autre recherche pouvait aboutir.
    """
    chauffeur = await session.get(Chauffeur, proposition.chauffeur_id)
    if chauffeur is None:
        raise PropositionInvalideError(MESSAGE_CHAUFFEUR_INCONNU)
    # Les deux côtés normalisés, et pas seulement celui de l'appelant. La façade
    # REST nettoie déjà `chauffeur_nom` par son alias Pydantic, mais c'est un
    # `strip` posé dans la couche HTTP dont dépend une comparaison du domaine :
    # une seconde façade qui l'oublie ferait entendre « cette proposition ne
    # correspond pas au planning » sur des appels corrects. Et un chauffeur
    # enregistré `" Karim "` était irréservable — la recherche rendait le nom
    # brut, l'agent le recopiait, la façade le nettoyait, l'égalité échouait, et
    # le client s'entendait refuser sur une donnée saine.
    #
    # `reserver` normalise déjà de la même façon ce qui vient de l'appelant —
    # `telephone`, `prenom`, `cle_idempotence`. `chauffeur_nom` était le seul
    # champ que le domaine avait oublié.
    if chauffeur.nom.strip() != proposition.chauffeur_nom.strip():
        raise PropositionInvalideError(MESSAGE_PROPOSITION_INCOHERENTE)
    return chauffeur


async def _course_deplacable(
    session: AsyncSession, course_id: int, numero: str, instant: datetime
) -> Course:
    """Charge la course à déplacer, ou dit au client pourquoi elle ne l'est pas.

    « Déplaçable » se lit ici comme « à venir » dans `retrouver_courses`, et il
    faut que les deux s'accordent : ce que la première rend, la seconde doit
    l'accepter. Une course commencée mais pas finie se déplace donc encore —
    c'est le client qui rappelle parce qu'il est en retard —, une course dont la
    dernière seconde est derrière ne se déplace plus.

    Le statut ne suffit pas : rien ne fait encore basculer une course en
    `TERMINEE`, et s'y fier laisserait déplacer une course d'avant-hier restée
    `PREVUE`. C'est l'heure qui tranche, le statut qui distingue le motif.
    """
    course = await _course(session, course_id, numero)
    if course.statut is StatutCourse.ANNULEE:
        raise CourseNonDeplacableError(MESSAGE_COURSE_ANNULEE)
    if course.statut is StatutCourse.TERMINEE or course.fin <= instant:
        raise CourseNonDeplacableError(MESSAGE_COURSE_TERMINEE_DEPLACEMENT)
    return course


async def _refuser_si_raccroche(raccroche: Raccroche | None, operation: str) -> None:
    """Interdit d'écrire quand l'appelant n'est plus là pour l'apprendre.

    **La règle en une phrase : le backend n'applique pas une écriture dont il ne
    peut plus remettre la réponse.** L'état de la base reste alors exactement
    celui que le client connaît — ni une course qu'il ignore, ni un déplacement
    dont il n'a pas entendu parler.

    **Après la reconnaissance d'un rejeu, et pas avant** — un second appel
    portant la même clé n'écrit rien, il rend le résultat mémorisé, et le refuser
    serait refuser une lecture. C'est ce qui décide de l'emplacement, différent
    d'une opération à l'autre : `reserver` et `deplacer` lisent leur clé hors
    transaction, la garde y suit cette lecture ; `annuler` la lit sous le verrou,
    la garde l'y suit aussi — mais seulement quand il y a une clé. Sans clé, elle
    y refuse **avant** d'entrer dans la transaction, faute de quoi un appelant
    déjà parti attendrait le verrou d'écriture jusqu'à cinq secondes pour
    ressortir sur `TropDeDemandesError`, sans qu'une seule ligne dise qu'il avait
    raccroché.

    **Une fenêtre y échappe, et elle n'est pas fermée.** `reserver` et `deplacer`
    relisent leur clé une seconde fois sous le verrou — c'est ce qui départage
    deux rejeux simultanés —, et la garde ne précède que cette relecture-là. Deux
    appels de même clé menés de front, dont le premier écrit pendant que le
    second attend, et un raccroché entre les deux : le second est refusé alors
    que sa course est posée depuis le premier. Rien de faux n'est écrit — c'est
    une ligne de journal de trop, pas une course de trop. La refermer
    demanderait de descendre la garde sous le verrou, donc de faire attendre le
    verrou d'écriture à un appelant qu'on s'apprête à refuser : cinq secondes de
    `busy_timeout` prises sur les appelants encore en ligne, pour corriger le
    motif d'un refus. Le marché n'en vaut pas la peine, et le taire serait pire
    que la fenêtre elle-même.

    Appelée au plus tard juste avant l'écriture, et pas plus tôt : c'est le
    dernier instant où renoncer ne coûte rien. Tout ce qui précède — la BAN,
    OSRM, la vérification du créneau — n'écrit rien, et c'est aussi ce qui dure :
    mesuré à 250 ms pour une réservation, contre quelques millisecondes de SQL
    ensuite. La garde ne ferme donc pas la fenêtre, elle la réduit à la seule
    transaction, dont `db.transaction_ecriture` garantit par ailleurs qu'elle ne
    contient aucun appel réseau. Un raccroché tombant à l'intérieur de ces
    quelques millisecondes pose encore une course fantôme ; c'est le résidu
    assumé, et il n'est pas refermable sans une écriture en deux temps.

    **Elle laisse passer plutôt que de refuser quand la sonde échoue.** Une sonde
    en panne dit qu'on ne sait pas, pas que l'appelant est parti : refuser sur ce
    doute annulerait des réservations que le client attend, ce qui est le
    contraire du but. L'échec part au journal, jamais en silence.

    `annuler` en est traitée comme les deux autres, et cela se discute : ne pas
    annuler laisse un chauffeur partir pour un client qui voulait décommander.
    L'invariant tranche quand même — après l'appel, le client sait toujours
    exactement où en est sa course, et il peut rappeler. Une annulation appliquée
    sans témoin lui laisserait, elle, un doute que rien ne lève.
    """
    if raccroche is None:
        return
    try:
        parti = await raccroche()
    except Exception:
        _journal.exception(
            "Sonde de raccroché en échec avant %s : l'écriture suit malgré tout",
            operation,
        )
        return
    if parti:
        # « cet appel n'a rien écrit », et non « rien n'est posé » : sur un rejeu
        # concurrent, un appel précédent de même clé a très bien pu poser la
        # course entre-temps. La ligne ne parle donc que de l'appel qu'elle
        # refuse, seule chose dont elle soit sûre.
        _journal.warning(
            "Appel raccroché avant l'écriture de %s : cet appel n'a rien écrit",
            operation,
        )
        raise AppelRaccrocheError(
            f"L'appelant a raccroché avant l'écriture : cet appel de {operation} "
            "n'a rien écrit."
        )


def _cle_valide(cle_idempotence: str | None) -> str | None:
    """Refuse une clé vide et rend la clé nettoyée, jamais la brute.

    Deux défauts fermés d'un coup, et le second est le plus vicieux :

    1. la chaîne vide n'est pas une absence de clé. Les trois opérations testent
       `is not None`, donc `""` passait et devenait clé primaire — deux appels
       sans rapport l'auraient partagée ;
    2. `"appel-42"` et `"appel-42 "` sont deux clés distinctes. Rendre la valeur
       nettoyée au lieu de la seule décision évite qu'un espace de bord pose la
       deuxième course que la clé existe pour empêcher. `reserver` nettoie déjà
       `prenom` et les deux libellés d'adresse de la même façon ; `telephone`,
       lui, passe par `_numero_valide`, qui va plus loin — la story 4.4 en a fait
       une clé de propriété, et un espace de bord n'était plus le seul écart à
       craindre.

    La clé voyage dans le **corps** de la demande, pas dans un en-tête : les
    façades la reçoivent comme un champ ordinaire, et c'est aussi bien — un
    en-tête recopié à la main est précisément ce qui produit les espaces de bord
    du point 2.

    `FauteAppelantError` et non refus dicible : c'est l'appelant qui a un bug, et
    le client n'a rien à entendre là-dessus.
    """
    if cle_idempotence is None:
        return None
    nettoyee = cle_idempotence.strip()
    if not nettoyee:
        raise FauteAppelantError(
            "clé d'idempotence vide : elle deviendrait une clé partagée entre "
            "deux demandes sans rapport"
        )
    return nettoyee


# Ce qui orne un numéro sans le composer. `\s` plutôt qu'une liste d'espaces :
# il couvre l'insécable et l'espace fine, que produisent les numéros recopiés
# depuis une page web — et aucune de ces trois-là ne se distingue d'une espace
# ordinaire dans le source, ce qui rend la liste explicite illisible autant
# qu'incomplète.
_ORNEMENTS = re.compile(r"[\s.\-/()]")

# Les écritures d'un même numéro français.
#
# Les trois variantes en « …0 » sont le zéro de départ conservé derrière
# l'indicatif, l'écriture « +33 (0)6 39 … » des papiers à en-tête. Sans elles,
# les parenthèses tombent avec les autres ornements et il reste `+330639987654`,
# soit dix chiffres après l'indicatif : le numéro ressortirait tel quel, donc
# distinct de lui-même écrit autrement — précisément ce que cette fonction
# existe pour empêcher.
#
# **L'ordre des alternatives ne veut rien dire ici**, et le premier jet de ce
# commentaire affirmait le contraire — que « 0033 » devait précéder « 0 », sans
# quoi le préfixe court gagnerait et laisserait douze chiffres. C'est vrai d'un
# modèle qui applique la règle une fois ; c'est faux d'un moteur d'expressions
# régulières, qui revient en arrière jusqu'à ce que le motif entier s'accorde.
# Mesuré : les sept alternatives remises dans l'ordre inverse laissent les neuf
# cas de test verts. Ce qui tranche est la longueur totale, pas le préfixe
# essayé d'abord.
_NUMERO_FRANCAIS = re.compile(r"(?:\+330|00330|330|\+33|0033|33|0)(\d{9})")

# Ce qui **s'annonce** français, quelle que soit la suite.
#
# Trois formes, et l'annonce seule est testée — pas la forme entière. Le premier
# jet exigeait `(\+33|0033)(\d*)` en `fullmatch`, ce qui laissait passer tout ce
# qui n'était pas fait de chiffres : `+33abc` et `+33639987654z` — un O pour un
# zéro, sortie ordinaire d'une transcription vocale — n'accordaient ni ici ni sur
# `_NUMERO_FRANCAIS`, ressortaient tels quels, et redevenaient le
# `CourseIntrouvableError` **dicible** que cette garde existe pour empêcher.
#
# `0[1-9]` est ajouté pour la même raison, et il est sans ambiguïté : `00` est le
# préfixe international, donc un zéro suivi d'un chiffre non nul ne peut être
# qu'un national français. C'est ce que le premier jet avait écarté à tort — son
# commentaire disait « `0` ouvre aussi bien un national qu'un `00` », vrai du
# seul caractère `0`, faux dès qu'on regarde le suivant. Sans lui, la faute
# mesurée le 12 août — un chiffre de trop — passait au travers dès qu'elle était
# dictée en national plutôt qu'en international.
#
# `33` nu reste hors de la liste, lui : sans `+` ni `00` devant, il peut ouvrir
# un numéro local ailleurs. `_NUMERO_FRANCAIS` l'accepte quand la forme est
# complète, et c'est tout ce qu'on peut en dire sans deviner.
_ANNONCE_FRANCAISE = re.compile(r"\+33|0033|0[1-9]")


def _numero_valide(telephone: str) -> str:
    """Ramène un numéro français à `+33` suivi de neuf chiffres.

    **La normalisation appartient au domaine, pas au prompt de l'agent.** Depuis
    la story 4.0 le numéro est la clé de propriété d'une course, et la
    comparaison se fait par égalité exacte de chaîne : un client qui réserve en
    `0639987654` puis rappelle depuis son téléphone, qui transmettra
    `+33639987654` (story 8.2), serait un autre client — ses courses
    introuvables, et l'agent lui dirait qu'il n'a rien réservé.

    Tant que la règle vivait dans le prompt, elle reposait sur le modèle et
    n'était pas testable. C'est la décision que la story 4.2 laissait ouverte
    « avant la 4.4 », première story à retrouver une course par le numéro ; elle
    est tranchée ici, où elle vaut aussi pour la façade MCP du lot 5.

    Ce qui n'est pas un numéro français ressort **débarrassé de ses ornements et
    rien de plus** : lui inventer un indicatif serait pire que de laisser deux
    écritures distinctes. Le vide ressort vide — chaque opération a son propre
    refus à formuler, et il n'a pas à être uniformisé ici.

    **Sauf ce qui s'annonce français sans l'être.** Un numéro qui commence par
    `+33`, `0033` ou par un zéro suivi d'un chiffre non nul, et qui n'a pas la
    forme complète, est une faute de l'appelant — pas un fait sur le client.
    Laissé passer, il ne correspond à personne et ressort en
    `CourseIntrouvableError` — un refus **dicible**, donc lu à voix haute : « je
    ne retrouve pas cette course dans le planning », sur une course qui existe.
    C'est la même raison que la garde du numéro vide de la story 4.0, et le cas
    est arrivé : mesuré le 12 août 2026 sur un appel réel, l'agent avait
    correctement extrait le numéro puis l'avait retapé avec un chiffre de trop en
    composant l'appel à `deplacer`. Le client s'est entendu dire que sa course
    n'existait pas.

    **Le premier jet de cette garde ne fermait que la moitié la moins probable**,
    et c'est le point 2 du carnet E1 : il n'attrapait que `+33`/`0033` suivis de
    chiffres, si bien que la même faute dictée en national, et tout numéro
    portant une lettre, passaient au travers pour revenir par la porte que la
    garde ferme. Ce qui décide est **l'annonce**, pas la forme du reste : dès
    qu'un numéro se présente comme français, ne pas lui trouver ses dix chiffres
    est une faute, quelle qu'en soit la cause.
    """
    nettoye = _ORNEMENTS.sub("", telephone)
    francais = _NUMERO_FRANCAIS.fullmatch(nettoye)
    if francais is not None:
        return f"+33{francais.group(1)}"
    annonce = _ANNONCE_FRANCAISE.match(nettoye)
    if annonce is not None:
        # Le numéro lui-même ne va pas au message : celui-ci part au journal, et
        # y verser une donnée personnelle de plus n'aide personne à corriger. Le
        # compte de chiffres suffit à distinguer « un de trop » de « une lettre
        # au milieu », qui sont les deux fautes observées.
        chiffres = sum(caractere.isdigit() for caractere in nettoye)
        raise FauteAppelantError(
            f"numéro annoncé français par « {annonce.group(0)} » mais malformé : "
            f"{chiffres} chiffres sur {len(nettoye)} caractères"
        )
    return nettoye


async def _refuser_si_rejeu_perime(
    session: AsyncSession, memorise: Reservation | Deplacement
) -> None:
    """Vérifie que le résultat mémorisé décrit encore la course qu'il nomme.

    Pas seulement qu'elle existe : **qu'elle est toujours celle qu'on a
    confirmée**. Le premier jet ne contrôlait que le statut, et laissait donc
    passer le cas mesuré suivant — course réservée à 14 h avec la clé, décalée à
    16 h par un appel ultérieur, puis rejeu de la réservation : la course est
    bien `PREVUE`, la garde passait, et l'agent lisait « votre course de
    14 heures est bien réservée » sur un planning qui disait 16 h. La fausse
    confirmation revenait par la porte que la garde était censée fermer.

    Le créneau est donc comparé lui aussi. `deplacer` et le pont Google du lot 6
    écrivent tous deux sur ces colonnes ; ce sont les deux seules qui décident de
    ce que l'agent prononce.

    Appelée aux deux endroits où `reserver` et `deplacer` rendent leur cache :
    avant la passe 1, et de nouveau sous le verrou. La seconde n'est pas une
    redite — c'est la seule qui exclut qu'une écriture concurrente se glisse
    entre la lecture de clé et la réponse.

    `annuler` n'en a pas besoin : son résultat mémorisé décrit une course
    annulée, et elle le reste. Le rejeu y est vrai par nature.
    """
    course = await session.get(Course, memorise.course_id)
    if (
        course is None
        or course.statut is not StatutCourse.PREVUE
        or course.debut != memorise.debut
        or course.duree_trajet_s != int(memorise.duree.total_seconds())
    ):
        raise RejeuPerimeError(MESSAGE_REJEU_PERIME)


async def _course(session: AsyncSession, course_id: int, numero: str) -> Course:
    """Charge la course de ce numéro, ou dit au client qu'elle n'existe pas.

    Séparé de `_course_deplacable` parce qu'`annuler` a besoin du chargement et
    de ce refus-là, mais pas des deux gardes qui suivent : une course annulée lui
    est un succès, pas une impasse.

    **La propriété se filtre dans la requête, pas après le chargement.** Charger
    par clé primaire puis comparer `client_id` donnerait le même refus, mais deux
    états y sont confondus : la course d'autrui et la course inexistante. Le
    prédicat les rend indistinguables jusque dans le plan d'exécution — il n'y a
    pas de branche où la ligne d'autrui a été lue.

    **Le refus est celui de « course introuvable », mot pour mot.** Un refus
    propre — « cette course n'est pas la vôtre » — confirmerait à l'appelant que
    l'identifiant désigne une course réelle, et les identifiants sont des entiers
    séquentiels : il suffirait de compter pour cartographier le planning. Ce que
    l'agent dit du numéro qu'on lui a présenté ne doit pas dépendre de ce qui
    existe derrière.
    """
    course = await session.scalar(
        select(Course)
        .join(Client, Course.client_id == Client.id)
        .where(Course.id == course_id, Client.telephone == numero)
    )
    if course is None:
        raise CourseIntrouvableError(MESSAGE_COURSE_INTROUVABLE)
    return course


def _creneau_de(course: Course, debut: datetime) -> Creneau:
    """Le créneau qu'occuperait cette course si elle partait à `debut`.

    Trajet et durée sont ceux de la course : déplacer ne change ni l'un ni
    l'autre. Voir `deplacer` pour ce qui a été écarté — recalculer la durée.
    """
    return Creneau(
        debut=debut,
        duree=timedelta(seconds=course.duree_trajet_s),
        depart=Point(
            latitude=course.depart_latitude, longitude=course.depart_longitude
        ),
        destination=Point(
            latitude=course.destination_latitude,
            longitude=course.destination_longitude,
        ),
    )


class CleReutiliseeError(FauteAppelantError):
    """La même clé a déjà servi à une autre demande.

    Jamais lue au client : c'est l'appelant qui a un bug, et le refus doit
    remonter jusqu'à lui. `FauteAppelantError` porte ce classement — indicible,
    mais pas une panne — pour toute la famille ; cette classe n'était le seul
    membre nommé que parce qu'elle était la seule atteignable.

    Rendre malgré tout le résultat
    mémorisé serait le pire des choix — l'agent confirmerait une réservation à
    quelqu'un qui demandait une annulation, ou la première destination à un
    client qui vient d'en donner une autre.

    Deux réemplois sont refusés : d'une opération à l'autre, et de la même
    opération avec des arguments différents. Le second est le plus insidieux, car
    la réponse rendue reste plausible — voir `OperationIdempotente.empreinte`.
    """


async def _resultat_memorise[Resultat](
    session: AsyncSession,
    cle: str,
    operation: str,
    empreinte: str,
    classe: type[Resultat],
) -> Resultat | None:
    """Ce que cette clé a déjà rendu, ou None si elle est neuve."""
    trace = await session.get(OperationIdempotente, cle)
    if trace is None:
        return None
    if trace.operation != operation:
        raise CleReutiliseeError(
            f"clé d'idempotence {cle!r} déjà employée par {trace.operation!r}, "
            f"réemployée par {operation!r}"
        )
    if trace.empreinte != empreinte:
        raise CleReutiliseeError(
            f"clé d'idempotence {cle!r} déjà employée par {operation!r} avec "
            "d'autres arguments : une clé vaut par demande, pas par appel"
        )
    return _decoder(classe, trace.resultat)


async def _memoriser(
    session: AsyncSession, cle: str, operation: str, empreinte: str, resultat: Any
) -> None:
    """Retient le résultat rendu, pour que le rejeu n'écrive rien de plus.

    Dans la même transaction que l'écriture qu'elle protège, faute de quoi la
    trace pourrait manquer là où la course existe : le rejeu créerait alors le
    doublon que tout ceci empêche.
    """
    session.add(
        OperationIdempotente(
            cle=cle,
            operation=operation,
            empreinte=empreinte,
            resultat=_encoder(resultat),
        )
    )


def _empreinte(charge: dict[str, Any]) -> str:
    """Résume les arguments d'une demande, pour reconnaître qu'elle a changé.

    `sort_keys` ne change rien aujourd'hui — les trois charges sont des
    littéraux, donc d'ordre fixe — et n'est donc tenu par aucun test. Il reste
    parce qu'une charge construite dynamiquement le jour où une opération
    d'écriture s'ajoute cesserait sinon de produire la même empreinte d'un appel
    à l'autre, sans que rien ne le signale. Les instants
    sont ramenés en UTC avant d'être écrits, sans quoi la même heure exprimée
    dans deux fuseaux donnerait deux empreintes et ferait passer un rejeu
    légitime pour un réemploi.

    **Ce qui entre dans une charge : ce que le client a demandé. Rien de ce que
    les services externes en ont dérivé.** La règle n'est pas cosmétique, c'est
    elle qui décide si un rejeu est reconnu.

    Une adresse y entre par son libellé — celui qu'on relit au client — et non
    par `asdict`, qui embarquait aussi `score`, `motif_du_doute`, `code_postal`
    et `ville`. Mesuré en conditions réelles : le score n'est pas « 0,98 » mais
    `0.9806390909090908`, un flottant à seize décimales que rien n'oblige à
    rester le même d'une version du service public à l'autre. Les coordonnées
    sont écartées pour la même raison — la BAN peut affiner un géocodage de
    quelques mètres —, et la durée du créneau aussi, puisqu'elle vient d'OSRM.

    Le jour où l'une de ces valeurs bouge entre l'appel et son rejeu, une
    empreinte trop large diverge, et le client s'entend refuser sa propre demande
    par un message qui accuse l'appelant d'avoir réemployé sa clé. Ce qui reste —
    numéro, prénom, libellés, heure de départ, chauffeur — suffit à distinguer
    deux demandes : deux courses différentes diffèrent forcément par l'un d'eux.

    **`instant_reference` n'entre jamais dans une charge, et ce n'est pas un
    oubli.** C'est l'heure qu'il est au moment de l'appel, pas un argument de la
    demande : elle diffère forcément entre l'appel d'origine et son rejeu. L'y
    mettre par souci d'exhaustivité ferait échouer tout rejeu tardif — le défaut
    même que la lecture de clé avant `_verifier_bornes` vient corriger.
    """
    return hashlib.sha256(
        json.dumps(charge, sort_keys=True, default=_texte_stable).encode()
    ).hexdigest()


def _texte_stable(valeur: Any) -> str:
    """Encodage des types que JSON ignore, pour l'empreinte seulement.

    Voisin de ce que fait `_encoder`, et délibérément séparé : celui-ci sert à
    relire un résultat, celui-là à comparer deux demandes. D'où la remise en UTC,
    qui n'a de sens que pour l'empreinte — la fusionner avec `_encoder` la ferait
    disparaître, et deux écritures du même instant dans deux fuseaux cesseraient
    de se reconnaître.
    """
    if isinstance(valeur, datetime):
        return valeur.astimezone(UTC).isoformat()
    # Pas de branche `timedelta` : aucune charge n'en porte, la durée ayant été
    # délibérément écartée de l'empreinte. En ajouter une « au cas où » serait du
    # code que rien n'exécute — et qui masquerait, le jour où une durée entrerait
    # dans une charge, la question de savoir si elle doit y entrer.
    raise TypeError(f"valeur non sérialisable dans une empreinte : {valeur!r}")


def _encoder(resultat: Any) -> str:
    """Sérialise un résultat d'opération en JSON.

    `datetime` en ISO 8601 avec son décalage, `timedelta` en secondes : JSON ne
    connaît ni l'un ni l'autre, et les laisser passer léverait à l'écriture
    plutôt qu'à la relecture — trop tard pour comprendre pourquoi.
    """
    charge: dict[str, Any] = {}
    for champ in fields(resultat):
        valeur = getattr(resultat, champ.name)
        if isinstance(valeur, datetime):
            charge[champ.name] = valeur.isoformat()
        elif isinstance(valeur, timedelta):
            charge[champ.name] = valeur.total_seconds()
        else:
            charge[champ.name] = valeur
    return json.dumps(charge)


def _decoder[Resultat](classe: type[Resultat], brut: str) -> Resultat:
    """Reconstruit le résultat mémorisé, avec ses types d'origine.

    Les annotations sont résolues par `get_type_hints` et non lues sur
    `field.type` : celui-ci rend la chaîne « datetime » dès qu'un module active
    les annotations différées, et la comparaison de types échouerait en silence —
    l'appelant recevrait des chaînes là où il attend des instants.
    """
    types = get_type_hints(classe)
    charge = json.loads(brut)
    arguments: dict[str, Any] = {}
    for nom, valeur in charge.items():
        attendu = types[nom]
        if attendu is datetime:
            arguments[nom] = datetime.fromisoformat(valeur)
        elif attendu is timedelta:
            arguments[nom] = timedelta(seconds=valeur)
        else:
            arguments[nom] = valeur
    return classe(**arguments)


def _verifier_bornes_du_depart(
    debut: datetime, instant: datetime, reglages: Settings
) -> None:
    """Les deux bornes qui ne regardent que l'heure de départ.

    Extraites pour qu'elles puissent se poser **avant** toute mesure de durée.
    Une course d'hier ou à J+40 est refusable sans rien demander à OSRM : la
    juger après ferait dire « le service de calcul d'itinéraire ne répond pas »
    à un client dont la demande n'a jamais été recevable, c'est-à-dire inventer
    une cause — et ferait payer un aller-retour réseau à chaque demande absurde.

    Elles restent appelées par `_verifier_bornes`, qui garde la garde entière :
    les rejouer ne coûte rien et évite d'avoir deux endroits où la règle vit.
    """
    if debut < instant - RETARD_TOLERE:
        raise HeurePasseeError(MESSAGE_HEURE_PASSEE)
    if debut > horizon_de_reservation(instant, settings=reglages):
        raise HorizonDepasseError(_message_horizon(reglages.horizon_reservation_jours))


def verifier_bornes(creneau: Creneau, instant: datetime, reglages: Settings) -> None:
    """Les bornes commerciales d'un créneau qu'on s'apprête à écrire.

    Communes à `reserver` et à `deplacer`, et tenues à un seul endroit : ce sont
    trois décisions de la compagnie, et les écrire deux fois ferait deux endroits
    à changer le jour où l'une d'elles bouge.

    **Publique depuis la story 6.4**, où l'arbitrage des modifications faites
    par le chauffeur en a eu besoin. Il ne posait que la règle de conflit, si
    bien qu'un chauffeur pouvait glisser sa course dans le passé ou au-delà de
    l'horizon depuis son agenda : le planning y voyait un créneau libre, faute
    de voisine à cette heure-là, et acceptait un horaire que le téléphone
    refuse. Deux vérités pour un seul planning — exactement ce que cette
    fonction existe pour empêcher, à un appelant près.

    Le retard toléré couvre un départ un peu en retard — le temps que le client
    dise oui —, jamais une course entièrement derrière. Mesuré : une course de
    deux minutes partie il y a quatre était acceptée, et le client s'entendait
    confirmer un trajet achevé avant qu'il ne l'ait demandé. La borne de fin ne
    se règle donc pas : une course finie est finie, quel que soit le retard qu'on
    accepte par ailleurs.

    La borne de fin est la seule des trois qui ait besoin de la durée ; les deux
    autres vivent dans `_verifier_bornes_du_depart`, que `reserver` pose plus tôt.
    """
    _verifier_bornes_du_depart(creneau.debut, instant, reglages)
    if creneau.fin <= instant:
        raise HeurePasseeError(MESSAGE_HEURE_PASSEE)


async def _client(session: AsyncSession, telephone: str, prenom: str) -> Client:
    """Retrouve le client par son numéro, ou le crée.

    Sous le verrou d'écriture : deux appels du même numéro ne peuvent pas créer
    deux clients, le second voyant le premier. Le prénom d'un client connu n'est
    pas écrasé — un appelant qui se présente autrement d'une fois sur l'autre ne
    doit pas renommer sa fiche à chaque course.
    """
    connu = await session.scalar(select(Client).where(Client.telephone == telephone))
    if connu is not None:
        return connu
    nouveau = Client(telephone=telephone, prenom=prenom)
    session.add(nouveau)
    await session.flush()
    return nouveau


def horizon_de_reservation(
    instant: datetime | None = None, *, settings: Settings | None = None
) -> datetime:
    """L'instant au-delà duquel aucune réservation n'est acceptée.

    Publique, et c'est tout son intérêt : la règle « jusqu'à quand on accepte une
    réservation » relève du commerce, donc de ce module, et une façade qui la
    recalculerait en ferait une seconde version — ce que les conventions du
    projet nomment un bug de conception. `api.py` la lisait pour son
    `/maintenant` ; il l'appelle désormais.

    **L'addition se fait en UTC, et c'est le fond du problème.** Ajouter un
    `timedelta` à un instant porté par un fuseau à heure d'été fait de
    l'arithmétique en heure MURALE : les deux copies avaient divergé exactement
    là, la façade additionnant sur un instant déjà converti en heure de la
    compagnie. Mesuré — le 20 octobre 2026 à 12 h UTC, `/maintenant` annonçait
    une borne à 14 h quand la garde refusait au-delà de 13 h, une heure de fausse
    promesse au passage à l'heure d'hiver ; et une heure de pessimisme au
    printemps, dans l'autre sens. C'est la faute que `chercher_disponibilite`
    documente comme mesurée sur ses candidats, reproduite à la frontière.

    L'instant rendu est en UTC comme tout ce qui circule ici. La conversion vers
    l'heure de la compagnie appartient à la façade, au moment de le dire.
    """
    reglages = settings or get_settings()
    depuis = (instant or maintenant()).astimezone(UTC)
    return depuis + reglages.horizon_reservation


def _message_horizon(jours: int) -> str:
    unite = "jour" if jours == 1 else "jours"
    return f"Je ne prends les réservations que jusqu'à {jours} {unite} à l'avance."


def _message_plage_pleine(candidats: list[datetime], fuseau: ZoneInfo) -> str:
    """Motif d'une recherche restée vide, nommant la plage réellement balayée.

    La plage annoncée est celle des candidats, pas `FENETRE_RECHERCHE` : quand
    l'horizon a tronqué la recherche, dire « ni dans les deux heures qui
    suivent » promettrait un balayage qui n'a pas eu lieu.
    """
    debut = heure_parlee(candidats[0], fuseau)
    if len(candidats) == 1:
        return f"Aucun chauffeur n'est libre à {debut}."
    fin = heure_parlee(candidats[-1], fuseau)
    return f"Aucun chauffeur n'est libre entre {debut} et {fin}."
