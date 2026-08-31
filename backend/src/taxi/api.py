"""Exposition REST des cinq opérations métier.

Ce module ne décide rien. Il traduit une requête HTTP en appel d'`operations`,
et rend le résultat en JSON. Toute règle qui apparaîtrait ici serait à écrire une
seconde fois dans `mcp_server.py` au lot 5 — ce que les conventions du projet
nomment un bug de conception.

**Ce qu'il porte en propre**, et qui n'est pas une règle de planning :

- *la frontière des heures*. Les instants circulent en UTC partout ailleurs ;
  ici on lit et on dit une heure. Une heure reçue sans fuseau est lue dans celui
  de la compagnie, une heure rendue y est convertie, offset compris. Sans cette
  lecture, « 16 h » envoyé par l'agent serait compris comme 16 h UTC, soit
  18 h à Paris en été — deux heures de décalage que rien dans la réponse ne
  trahirait, puisqu'elle redirait « 16 heures » ;
- *la traduction des adresses*, **pour la recherche seulement**.
  `chercher_disponibilite` prend des `Point` : la BAN est consultée ici pour les
  lui fournir, et `/disponibilites` rend au passage l'adresse normalisée que
  l'agent relira au client. `reserver`, lui, prend les libellés dictés et les
  résout lui-même, après avoir lu sa clé d'idempotence — les résoudre ici faisait
  payer la BAN à chaque rejeu et répondre « le service d'adresses ne répond pas »
  à propos d'une course déjà posée. Aucune coordonnée ne traverse le réseau dans
  un sens ni dans l'autre : aucun appelant ne peut poser une course ailleurs qu'à
  l'adresse qu'il nomme, et c'est maintenant la signature qui le tient ;
- *le classement des échecs*. Cette façade n'énumère que les **deux propriétés**
  d'`erreurs.py`, jamais une classe concrète : `DicibleError` se relaie tel quel
  en 409, `FauteAppelantError` devient un 422 muet, et tout le reste un 500 dont
  le corps ne dit rien de la panne. Les autres classes qu'elle nomme,
  `RequestValidationError` et `StarletteHTTPException`, sont des mécanismes du
  cadre et ne disent rien du métier.

  C'est ce qui rend la façade MCP du lot 5 sans risque de divergence : elle
  enregistrera les deux mêmes propriétés, et tout refus ajouté d'ici là y tombera
  de lui-même. Elle a longtemps énuméré `CleReutiliseeError` par son nom, faute
  d'une classe portant « faute de l'appelant » — c'était le bug de conception que
  `erreurs.py` existe pour supprimer, reproduit au niveau du dessous.

**Un seul code pour tous les refus dicibles : 409.** Répartir 404, 409 et 422
entre eux redonnerait à la façade la taxonomie que `erreurs.py` a refusé de
créer — dicible est une propriété, pas une famille. L'agent n'a besoin que de
distinguer « une phrase à lire au client » d'« une panne », et la frontière
4xx/5xx le dit déjà. Le message porte tout le reste.

**Le 422 des fautes d'appelant n'est pas une troisième taxonomie**, c'est la
seconde propriété du module d'erreurs. Un champ vide, un instant sans fuseau,
une clé d'idempotence qui désigne deux demandes : le refus doit remonter à
l'agent, qui a un bug, et non au client, qui n'y peut rien. Les laisser tomber
dans le 500 générique annoncerait un backend en panne alors que rien ne l'est —
inventer une cause. Le message est le même pour toutes : il ne nomme aucun
sous-système, et le détail part au journal.
"""

import json
import logging
from asyncio import CancelledError
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from secrets import compare_digest
from time import monotonic
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from taxi import operations
from taxi.adresses import Adresse, MotifDuDoute, resoudre_les_deux_bouts
from taxi.config import Settings, get_settings
from taxi.db import creer_sessionmaker, get_engine
from taxi.dependances import ClientHttp, Reglages, Sessions, reglages_de
from taxi.erreurs import AppelantPartiError, DicibleError, FauteAppelantError
from taxi.google import push, synchronisation
from taxi.google.auth import CHEMIN_RETOUR
from taxi.google.routes import routeur as routeur_google
from taxi.models import (
    LONGUEUR_CLE_IDEMPOTENCE,
    LONGUEUR_LIBELLE,
    LONGUEUR_NOM_CHAUFFEUR,
    LONGUEUR_PRENOM,
    LONGUEUR_TELEPHONE,
    EntreeJournal,
    maintenant,
)
from taxi.operations import (
    Annulation,
    CourseTrouvee,
    Deplacement,
    Disponibilites,
    Proposition,
    Reservation,
)
from taxi.trajets import Point

_journal = logging.getLogger(__name__)

# Ce que l'appelant lit quand le backend échoue sans savoir dire pourquoi.
# Volontairement muet sur la cause : la trace part au journal, à l'exploitant, et
# jamais dans la réponse. L'agent vocal n'a rien à en dire au client sinon qu'il
# ne peut pas répondre — et surtout rien à inventer, conformément à la règle
# « aucun repli qui invente une réponse ».
#
# Il a longtemps dit « je ne parviens pas à joindre le planning », ce qui
# contredisait cette phrase-ci : ce gestionnaire attrape **tout** ce qui n'est ni
# dicible ni faute d'appelant — une erreur SQLAlchemy, un bug de la façade, une
# panne de déploiement. Nommer le planning était inventer une cause dans les cas
# où le planning va parfaitement bien.
MESSAGE_PANNE = "Je ne peux pas traiter votre demande pour le moment."

# Une requête mal formée est un défaut de l'appelant, pas du client : le détail
# des champs fautifs part au journal, où le développeur de l'agent le lira.
MESSAGE_DEMANDE_ILLISIBLE = "Je n'ai pas compris la demande."

# Toute faute de l'appelant que la validation de la façade n'a pas pu attraper :
# une clé d'idempotence rejouée sur une autre demande, un instant sans fuseau, un
# champ vide venu d'ailleurs que d'ici. Rien n'a été écrit, et dans le cas de la
# clé le résultat mémorisé n'est surtout pas rendu — il décrirait la demande
# précédente. La phrase ne nomme aucune cause : le client n'y est pour rien, et
# le détail part au journal, où le développeur de l'agent le lira.
MESSAGE_DEMANDE_INEXPLOITABLE = (
    "Je n'ai pas réussi à enregistrer cette demande, pouvez-vous me la répéter ?"
)

# Ce que la façade met dans `Proposition.duree`, que `reserver` n'ouvre jamais :
# il mesure la sienne, après son contrôle de rejeu. Une valeur nommée plutôt
# qu'un zéro discret — `Proposition` accepterait l'un comme l'autre, et le jour
# où `reserver` relira ce champ, c'est ce nom qui dira que la valeur est fausse.
DUREE_IGNOREE = timedelta(seconds=1)

# Ce que lit un appelant sans jeton valable. Il ne dit ni « jeton absent », ni
# « jeton faux » : les deux se corrigent au même endroit — la configuration de
# l'agent — et les distinguer n'apprendrait rien à celui qui a le droit
# d'appeler, tout à celui qui essaie de deviner.
MESSAGE_NON_AUTHENTIFIE = "Je ne peux pas traiter cette demande."

# Un refus dicible n'est pas une panne : la requête était recevable, c'est l'état
# du planning qui la refuse. 409 est le seul code qui dise cela sans prétendre
# nommer laquelle des situations s'est produite.
REFUS_DICIBLE = status.HTTP_409_CONFLICT
DEMANDE_ILLISIBLE = status.HTTP_422_UNPROCESSABLE_CONTENT
NON_AUTHENTIFIE = status.HTTP_401_UNAUTHORIZED
PANNE = status.HTTP_500_INTERNAL_SERVER_ERROR
# Story 7.1. Écrit en clair parce que `http.HTTPStatus` ne le connaît pas : 499
# vient de nginx, pas de la RFC.
#
# **Personne ne le lit, et il faut le dire.** La connexion qu'il décrit est
# fermée : il ne franchit pas le fil, et uvicorn ne le journalise pas non plus —
# mesuré, les douze requêtes coupées n'ont pas laissé une seule ligne de journal
# d'accès. Il existe parce qu'un gestionnaire doit rendre un code, et que
# celui-ci est le moins faux de ceux qui existent : ni 500, qui annoncerait une
# panne, ni 4xx métier, qui annoncerait un refus. Le témoin réel du raccroché est
# la ligne de `_sur_appel_raccroche` et la trace en base, pas ce nombre.
APPELANT_PARTI = 499


def _chemin_demande(request: Request) -> str:
    """Chemin de la requête, tel que les routes le déclarent.

    Le middleware s'exécute avant le routage, donc il ne voit que ce que le
    serveur ASGI a mis dans le scope. Derrière un proxy inverse qui monte l'API
    sous un préfixe — `root_path`, prévu pour le déploiement de la story 8.1 —
    ce chemin peut porter ce préfixe alors que les routes, elles, sont déclarées
    sans lui. Une comparaison brute exempterait alors `/google/callback` en
    local et plus du tout en production : le chauffeur consentirait, et le
    retour de Google se ferait refuser par un 401 que rien n'expliquerait.

    Retirer le préfixe est sans effet quand le serveur l'a déjà retiré : la
    condition ne s'applique pas, faute de préfixe au début du chemin.
    """
    chemin = request.url.path
    racine = request.scope.get("root_path", "")
    if racine and chemin.startswith(racine):
        return chemin[len(racine) :] or "/"
    return chemin


def _jeton_presente(entete: str | None) -> str | None:
    """Extrait le jeton d'un en-tête `Authorization: Bearer <jeton>`.

    Rend `None` dès que l'en-tête manque, porte un autre schéma, ou ne fait
    suivre le schéma d'aucune valeur — trois absences que l'appelant corrige de
    la même façon, et qu'il n'y a donc aucune raison de distinguer.

    Le nom du schéma est comparé sans tenir compte de la casse : la RFC 7235 le
    déclare insensible, et `bearer` en minuscules est ce qu'envoient plusieurs
    clients HTTP. Le refuser rendrait 401 sur un appel correct.

    **Le jeton ne se lit que dans un en-tête, jamais dans l'URL.** Une chaîne de
    requête traverse les journaux d'accès, les intermédiaires et l'historique —
    c'est-à-dire exactement ce que la story interdit.
    """
    if not entete:
        return None
    schema, _, valeur = entete.partition(" ")
    if schema.lower() != "bearer":
        return None
    return valeur.strip() or None


def _texte(borne: int) -> StringConstraints:
    """Nettoie les bords, refuse le vide, puis borne — **dans cet ordre**.

    L'ordre est le correctif. Les aliases posaient `Field(max_length=…)` et un
    `AfterValidator` de nettoyage : en Pydantic v2 les contraintes de `Field`
    jugent la valeur **brute**, et l'`AfterValidator` ne passe qu'ensuite. Une
    clé de 80 caractères suivie d'un espace était donc refusée en 422 pour
    dépassement, alors qu'elle vaut 80 une fois nettoyée — et la docstring du
    nettoyage promettait pourtant que `"appel-42 "` et `"appel-42"` sont une
    seule et même clé. `StringConstraints` fait les trois dans le bon ordre.

    `min_length=1` **après** `strip_whitespace` : c'est ce qui refuse `" "`, qui
    n'est vide qu'une fois nettoyé. Sans lui, la valeur descendrait jusqu'aux
    opérations, dont trois lèvent une `FauteAppelantError` sur un champ vide — un
    422 aussi, mais sans le détail des champs que Pydantic met au journal.

    Les bornes hautes sont celles des colonnes, importées et non recopiées :
    SQLite ne fait rien respecter d'un `String(20)`, et sans elles un téléphone
    de mille caractères s'écrirait tel quel, rendant la ligne irretrouvable pour
    tous les appels suivants.
    """
    return StringConstraints(strip_whitespace=True, min_length=1, max_length=borne)


Telephone = Annotated[str, _texte(LONGUEUR_TELEPHONE)]
Prenom = Annotated[str, _texte(LONGUEUR_PRENOM)]
Libelle = Annotated[str, _texte(LONGUEUR_LIBELLE)]
NomChauffeur = Annotated[str, _texte(LONGUEUR_NOM_CHAUFFEUR)]
CleIdempotence = Annotated[str, _texte(LONGUEUR_CLE_IDEMPOTENCE)]


class Refus(BaseModel):
    """Le corps de toute réponse d'échec, quel que soit le code.

    Un seul champ, toujours le même nom : l'agent lit `message` sans avoir à
    savoir laquelle des cinq opérations a échoué ni à quel titre.
    """

    message: str


class AdresseNormalisee(BaseModel):
    """Ce que la BAN a compris, tel que l'agent le relit au client.

    Sans les coordonnées : l'agent n'en fait rien, et aucune route n'en accepte
    en retour — c'est le libellé qui revient à la réservation. Les publier
    n'ajouterait qu'une donnée à recopier de travers.

    `douteuse` est le champ qui compte pour l'agent : sous le score minimum, la
    story 4.3 lui demandait de réclamer le code postal plutôt que de faire
    répéter la même phrase.

    `motif_du_doute` dit **laquelle** des quatre causes a joué, et la story 7.2
    en fait la condition de sa borne : sans lui, l'agent pose la question qui lui
    vient — le numéro — y compris quand la BAN a rendu une voie qui n'a rien à
    voir avec ce qui a été dicté. La conversation tourne alors en rond sur une
    question qui ne peut pas aboutir, et les trois tentatives se consomment sans
    qu'aucune n'ait eu de chance.

    C'est aussi ce qui a **remplacé la question du code postal** dans le prompt,
    et la 4.3 avait raison sur le principe : ne pas faire répéter. Elle nommait
    seulement le mauvais remède, faute de savoir de quel doute il s'agissait. Le
    code postal ne répare que la voie homonyme ; il ne dit rien d'une voie que la
    BAN a inventée à partir de mots — mesuré, « chez ma soeur » rend un chemin
    de Haute-Savoie, où aucun code postal parisien n'a rien à corriger. Il reste
    ce que l'agent **relit** au client, là où il distingue deux arrondissements.
    """

    libelle: str
    code_postal: str
    ville: str
    score: float
    douteuse: bool
    motif_du_doute: MotifDuDoute | None = None

    @classmethod
    def depuis(cls, adresse: Adresse) -> "AdresseNormalisee":
        return cls(
            libelle=adresse.libelle,
            code_postal=adresse.code_postal,
            ville=adresse.ville,
            score=adresse.score,
            douteuse=adresse.douteuse,
            motif_du_doute=adresse.motif_du_doute,
        )


class CreneauPropose(BaseModel):
    """Un créneau tenable, et le chauffeur qui le tiendrait.

    C'est cet objet que l'agent recopie tel quel dans `creneau` pour réserver :
    la proposition ne survit pas autrement à l'aller-retour réseau, le backend ne
    gardant aucun état entre deux appels.
    """

    debut: datetime
    fin: datetime
    duree_s: int
    chauffeur_id: int
    chauffeur_nom: str

    @classmethod
    def depuis(cls, proposition: Proposition, reglages: Settings) -> "CreneauPropose":
        debut, fin, duree_s = _intervalle_dit(
            proposition.debut, proposition.duree, reglages
        )
        return cls(
            debut=debut,
            fin=fin,
            duree_s=duree_s,
            chauffeur_id=proposition.chauffeur_id,
            chauffeur_nom=proposition.chauffeur_nom,
        )


JOURS_SEMAINE = (
    "lundi",
    "mardi",
    "mercredi",
    "jeudi",
    "vendredi",
    "samedi",
    "dimanche",
)
"""Les jours en français, indexés comme `datetime.weekday()`.

Écrits à la main plutôt que tirés de `%A` : ce dernier dépend de la locale du
système, absente de l'image Docker aussi bien que d'une machine anglophone, et
rendrait « Tuesday » sans prévenir. Sept mots contre une dépendance à
l'environnement.
"""


class MaintenantRendu(BaseModel):
    """L'horloge de la compagnie, telle que l'agent doit la lire.

    **Le seul but est de retirer une invention à l'agent.** Un modèle de langue
    ne sait pas quel jour on est : mesuré sur un appel réel, il annonçait
    « mercredi 11 août » un mardi, et résolvait « demain » sur sa mémoire
    d'entraînement. Toute date absolue qu'il produisait était une supposition, et
    une supposition qui tombe dans la fenêtre des sept jours pose la course le
    mauvais jour sans que rien ne le signale.

    `horizon_maximum` est rendu avec, parce que sans lui l'agent apprend la borne
    en se faisant refuser : il peut désormais le dire avant.

    **C'est un instant, et non une date, parce que la garde en est un.**
    `chercher_disponibilite` refuse dès que l'heure demandée dépasse
    `operations.horizon_de_reservation()` — que cette route appelle, plutôt que
    de refaire l'addition : elle l'a refaite, et les deux copies ont divergé au
    changement d'heure. Rendre la seule date promettait la
    journée entière : à 13 h 37 le 11, l'agent annonçait « jusqu'au 18 août » et
    la réservation du 18 à 18 h était refusée après avoir été dite possible —
    exactement la fausse promesse que ce champ existe pour empêcher. Le premier
    jet faisait cette faute.

    Tout est en heure de la compagnie, et sous forme de chaînes : ce sont des
    valeurs à énoncer, pas à recalculer. Un `datetime` inviterait l'agent à faire
    de l'arithmétique de fuseau, ce que cette route existe pour lui éviter.
    """

    date: str
    heure: str
    jour_semaine: str
    horizon_maximum: str
    horizon_maximum_heure: str

    @classmethod
    def depuis(cls, reglages: Settings) -> "MaintenantRendu":
        """Lit l'horloge une fois et en tire les cinq champs.

        Sur ce modèle et non dans la route, parce que la façade MCP rend la même
        horloge : assemblée deux fois, elle divergerait — c'est déjà arrivé sur
        `horizon_maximum`, recalculé par la façade jusqu'à ce que le domaine
        reprenne la règle.

        **Un seul appel à l'horloge pour les deux instants.** Deux lectures
        pourraient tomber de part et d'autre d'une seconde, et la réponse dirait
        alors une heure et une borne qui ne se correspondent pas.
        """
        instant = maintenant()
        ici = _a_dire(instant, reglages)
        # La borne vient du domaine, elle ne se recalcule pas ici : c'est une
        # règle commerciale, et la façade qui la refaisait l'avait fait diverger
        # — voir `operations.horizon_de_reservation`. Elle rentre en UTC, on la
        # dit à l'heure de la compagnie comme tout le reste.
        limite = _a_dire(
            operations.horizon_de_reservation(instant, settings=reglages), reglages
        )
        return cls(
            date=ici.date().isoformat(),
            heure=ici.strftime("%H:%M"),
            jour_semaine=JOURS_SEMAINE[ici.weekday()],
            horizon_maximum=limite.date().isoformat(),
            horizon_maximum_heure=limite.strftime("%H:%M"),
        )


class DemandeDisponibilite(BaseModel):
    depart: Libelle
    destination: Libelle
    heure_souhaitee: datetime


class DisponibilitesRendues(BaseModel):
    """Les créneaux trouvés, ou le motif qui explique qu'il n'y en ait aucun.

    Les deux adresses normalisées sont rendues avec : c'est à cet appel que
    l'agent les relit au client pour confirmation, et la story 4.3 en fait la
    condition de tout le reste de la conversation.

    **Les deux champs sont exclusifs, et le modèle le tient.** `Disponibilites`
    pose déjà l'invariant côté domaine — une liste vide sans motif est exactement
    ce que la story interdit, l'agent n'aurait rien à dire au client. Ce modèle
    en reproduisait la forme sans la règle : le schéma publié annonçait un couple
    `([], null)` que le backend ne produit jamais, et c'est ce schéma-là que les
    prompts de l'agent lisent. Le contrat publié était plus faible que le contrat
    tenu.

    Aucune divergence n'est possible aujourd'hui, ce modèle n'étant construit que
    depuis `Disponibilites` — mais c'est précisément l'argument qui laissait le
    schéma mentir.
    """

    depart: AdresseNormalisee
    destination: AdresseNormalisee
    propositions: list[CreneauPropose]
    motif: str | None

    @model_validator(mode="after")
    def _propositions_ou_motif(self) -> "DisponibilitesRendues":
        # Les deux conditions de `Disponibilites.__post_init__`, recopiées à la
        # lettre — et l'asymétrie entre elles est voulue là-bas : `is not None`
        # d'un côté, la véracité de l'autre. Toute forme condensée en diverge sur
        # un cas au moins : `bool(motif)` accepte `([creneau], "")` que le domaine
        # refuse, `motif is not None` accepte `([], "")` qu'il refuse aussi.
        # Mesuré sur les six couples. Un contrat publié qui diverge sur un seul
        # est exactement ce que ce validateur existe pour supprimer.
        if self.propositions and self.motif is not None:
            raise ValueError(
                "des propositions et un motif : le motif n'explique rien ici"
            )
        if not self.propositions and not self.motif:
            raise ValueError("aucune proposition et aucun motif à dire au client")
        return self


class CreneauRetenu(BaseModel):
    """La proposition que le client a acceptée, recopiée depuis la recherche.

    **Pas de `duree_s` ici, et c'est délibéré.** La durée est ce qui décide de
    l'occupation du chauffeur, donc de la règle de conflit : reprise de
    l'appelant, un « 60 » recopié à la place de « 600 » ferait écrire une course
    réputée finie à 16 h 01 alors que le chauffeur roule jusqu'à 16 h 10, et le
    créneau suivant serait accordé sans que rien ne le trahisse — le
    chevauchement même que la transaction en écriture immédiate et l'index unique
    existent pour empêcher. Elle est donc recalculée par OSRM à la réservation,
    au coût du cache de `trajets.py`, chaud depuis la recherche. Un `duree_s`
    envoyé quand même est ignoré, ce qui laisse l'agent recopier la proposition
    entière sans y penser.

    La borne sur `chauffeur_id` évite un aller-retour en base sur une valeur qui
    ne peut désigner personne.
    """

    debut: datetime
    chauffeur_id: Annotated[int, Field(ge=1)]
    chauffeur_nom: NomChauffeur


class DemandeReservation(BaseModel):
    telephone: Telephone
    prenom: Prenom
    depart: Libelle
    destination: Libelle
    creneau: CreneauRetenu
    cle_idempotence: CleIdempotence | None = None


class CourseReservee(BaseModel):
    """La course posée, telle que l'agent la confirme au client.

    Comme les quatre autres réponses porteuses d'un intervalle, elle se construit
    par `depuis` et jamais champ par champ dans une route : `_intervalle_dit` rend
    un triplet dont les deux premiers membres sont du même type, donc
    interchangeables sans que `mypy` ni Pydantic ne voient rien. Un début rendu à
    la place d'une fin, ou un instant UTC oublié à la frontière, se lit « 16 h »
    au lieu de « 18 h » — deux heures d'écart en été, invisibles dans la réponse.
    """

    course_id: int
    debut: datetime
    fin: datetime
    duree_s: int
    chauffeur_id: int
    chauffeur_nom: str

    @classmethod
    def depuis(cls, reservation: Reservation, reglages: Settings) -> "CourseReservee":
        debut, fin, duree_s = _intervalle_dit(
            reservation.debut, reservation.duree, reglages
        )
        return cls(
            course_id=reservation.course_id,
            debut=debut,
            fin=fin,
            duree_s=duree_s,
            chauffeur_id=reservation.chauffeur_id,
            chauffeur_nom=reservation.chauffeur_nom,
        )


class DemandeRecherche(BaseModel):
    telephone: Telephone


class CourseAVenir(BaseModel):
    course_id: int
    debut: datetime
    fin: datetime
    duree_s: int
    depart: str
    destination: str
    chauffeur_nom: str

    @classmethod
    def depuis(cls, course: CourseTrouvee, reglages: Settings) -> "CourseAVenir":
        debut, fin, duree_s = _intervalle_dit(course.debut, course.duree, reglages)
        return cls(
            course_id=course.course_id,
            debut=debut,
            fin=fin,
            duree_s=duree_s,
            depart=course.depart,
            destination=course.destination,
            chauffeur_nom=course.chauffeur_nom,
        )


class CoursesTrouvees(BaseModel):
    courses: list[CourseAVenir]


class DemandeDeplacement(BaseModel):
    """`telephone` désigne le propriétaire, pas l'appelant technique (4.0).

    Le jeton de la story 3.2 authentifie l'agent, pas le client : il ne dit rien
    de la personne au bout du fil. C'est ce numéro-là qui décide si la course est
    déplaçable, et son absence est un 422 — un champ optionnel rendrait la garde
    contournable en l'omettant.

    `course_id` est dans le corps et non dans le chemin, contre l'usage REST :
    un outil Dograh ne sait pas construire une URL. Son champ `url` est une
    chaîne fixe et ses `parameters` ne remplissent que le corps — mesuré le
    10 août 2026 avec une sonde, `{{course_id}}` comme `{course_id}` partent
    littéralement et le backend rend 422. La forme en chemin rendait donc les
    deux opérations de la story 4.4 et de la 4.6 inappelables par l'agent.
    """

    course_id: int
    telephone: Telephone
    nouvelle_heure: datetime
    cle_idempotence: CleIdempotence | None = None


class CourseDeplacee(BaseModel):
    """Porte les deux débuts, parce que la phrase de confirmation les oppose.

    « Votre course de 16 heures est bien décalée à 17 heures » : `ancien_debut`
    est relu sous le verrou, et c'est lui qui dit d'où la course part vraiment —
    l'agent ne peut pas le reprendre de sa propre mémoire de la conversation.
    """

    course_id: int
    ancien_debut: datetime
    debut: datetime
    fin: datetime
    duree_s: int
    chauffeur_id: int
    chauffeur_nom: str

    @classmethod
    def depuis(cls, deplacement: Deplacement, reglages: Settings) -> "CourseDeplacee":
        debut, fin, duree_s = _intervalle_dit(
            deplacement.debut, deplacement.duree, reglages
        )
        return cls(
            course_id=deplacement.course_id,
            # Pas de durée, donc pas d'intervalle : `_a_dire` seul. C'est le champ
            # d'instant qui échappait entièrement au dispositif quand les routes
            # construisaient ce modèle à la main.
            ancien_debut=_a_dire(deplacement.ancien_debut, reglages),
            debut=debut,
            fin=fin,
            duree_s=duree_s,
            chauffeur_id=deplacement.chauffeur_id,
            chauffeur_nom=deplacement.chauffeur_nom,
        )


class DemandeAnnulation(BaseModel):
    """Voir `DemandeDeplacement` : le numéro décide, le jeton ne dit rien, et
    `course_id` voyage dans le corps pour la même raison."""

    course_id: int
    telephone: Telephone
    cle_idempotence: CleIdempotence | None = None


class CourseAnnulee(BaseModel):
    """`deja_annulee` distingue la première demande de la seconde.

    Les deux réussissent, mais le client qui rappelle après une ligne coupée doit
    entendre que son annulation d'il y a cinq minutes avait bien abouti, pas
    qu'on vient de l'enregistrer.
    """

    course_id: int
    debut: datetime
    fin: datetime
    duree_s: int
    chauffeur_id: int
    chauffeur_nom: str
    deja_annulee: bool

    @classmethod
    def depuis(cls, annulation: Annulation, reglages: Settings) -> "CourseAnnulee":
        debut, fin, duree_s = _intervalle_dit(
            annulation.debut, annulation.duree, reglages
        )
        return cls(
            course_id=annulation.course_id,
            debut=debut,
            fin=fin,
            duree_s=duree_s,
            chauffeur_id=annulation.chauffeur_id,
            chauffeur_nom=annulation.chauffeur_nom,
            deja_annulee=annulation.deja_annulee,
        )


def _en_utc(instant: datetime, reglages: Settings) -> datetime:
    """Lit une heure venue de l'extérieur et la ramène en UTC.

    Un instant sans fuseau est lu dans celui de la compagnie : c'est la seule
    lecture qui corresponde à ce qu'un client dit au téléphone, et un agent vocal
    n'a aucune raison de porter un offset. Un instant qui en porte un est
    respecté tel quel.
    """
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=reglages.fuseau_compagnie)
    return instant.astimezone(UTC)


def _a_dire(instant: datetime, reglages: Settings) -> datetime:
    """Convertit un instant UTC dans le fuseau de la compagnie.

    L'offset reste dans la chaîne ISO 8601 : il n'y a donc pas d'ambiguïté au
    changement d'heure, et l'agent lit l'heure locale sans avoir à la calculer.
    """
    return instant.astimezone(reglages.fuseau_compagnie)


def _secondes(duree: timedelta) -> int:
    return int(duree.total_seconds())


def _intervalle_dit(
    debut: datetime, duree: timedelta, reglages: Settings
) -> tuple[datetime, datetime, int]:
    """Début, fin et durée en secondes, et les trois s'accordent.

    La fin se recalcule sur la durée **tronquée**, jamais sur celle qu'on a
    reçue. OSRM rend des fractions de seconde — mesuré sur le service public :
    150,3 s pour un trajet parisien —, et rendre `duree_s: 150` avec une fin à
    `14:02:30.300000` fait une réponse qui se contredit. L'agent qui calcule
    l'heure d'arrivée depuis la durée et celui qui lit la fin n'annoncent alors
    pas la même chose au client, et les microsecondes n'ont rien à faire dans
    une heure qu'on lit à voix haute.

    Les cinq réponses passent par ici, bien que seule la recherche expose
    aujourd'hui une durée brute d'OSRM : les quatre autres la tirent d'une
    colonne entière, et se fier à cette propriété serait tenir la cohérence d'une
    réponse pour acquise d'un invariant écrit ailleurs. C'est ainsi que le défaut
    est né.

    **Et les cinq y passent par un `depuis`**, jamais depuis le corps d'une route.
    Trois d'entre elles déballaient ce triplet à la main, dont les deux premiers
    membres sont du même type : les intervertir ne réveille ni `mypy` ni Pydantic,
    et rend une fin là où l'agent lit un début. Le seul point de contrôle est la
    construction ; il était disponible et à moitié employé.
    """
    secondes = _secondes(duree)
    return (
        _a_dire(debut, reglages),
        _a_dire(debut + timedelta(seconds=secondes), reglages),
        secondes,
    )


@dataclass(slots=True)
class Trace:
    """Ce qu'une route ajoute à sa propre trace pendant qu'elle s'exécute.

    `course_id` ne se pose qu'une fois la course obtenue, jamais depuis la
    demande : la colonne porte une clé étrangère et les pragmas activent
    `foreign_keys`, si bien qu'un identifiant inventé ferait échouer l'écriture
    de la trace — c'est-à-dire perdre la trace de l'appel qui l'intéresse le
    plus. L'identifiant demandé, lui, figure dans les arguments, qui sont du
    texte libre.
    """

    reponse: BaseModel | None = None
    course_id: int | None = None


async def _consigner(
    sessions: async_sessionmaker[AsyncSession],
    operation: str,
    arguments: dict[str, Any],
    trace: Trace,
    *,
    debut: float,
    echec: BaseException | None,
) -> None:
    """Écrit une ligne de journal, et n'empêche jamais la réponse de partir.

    **Sa propre session, hors de la transaction métier.** Un refus annule celle
    de l'opération ; y attacher la trace la ferait disparaître avec, et le
    journal ne garderait que les appels qui ont réussi — soit l'inverse de ce
    qu'on relit après coup.

    **Un échec d'écriture ne remonte pas** — sauf l'annulation, qui n'est pas un
    échec mais un client qui a raccroché, et qui doit continuer de se propager.
    Pour tout le reste : le client a obtenu sa réponse, la lui retirer parce que
    le disque est plein serait aggraver une panne d'exploitation en panne de
    service. L'échec part au journal applicatif, jamais en silence : c'est
    l'exception que les conventions du projet tolèrent, et elle est nommée ici.

    **Un commit ordinaire, et surtout pas `transaction_ecriture`.** Ce dernier
    ouvre en `BEGIN IMMEDIATE`, c'est-à-dire qu'il prend le verrou exclusif dès
    l'entrée — utile aux séquences lire-décider-écrire, inutile à un seul INSERT
    qui n'a rien à re-vérifier. Le poser ici ferait passer `/disponibilites` et
    `/courses/recherche`, qui ne modifient rien, par le verrou d'écriture à
    chaque appel : sous rafale, un `reserver` concurrent y épuiserait son
    `busy_timeout` et le client s'entendrait dire « trop de demandes arrivent en
    même temps » à cause de la journalisation. La transaction différée prend le
    verrou au commit, le temps de l'insertion.
    """
    duree_ms = int((monotonic() - debut) * 1000)
    try:
        if echec is None:
            # `Trace` laisse représentable « réussi, et rien à dire » : rien
            # n'oblige une route à poser `trace.reponse`, et celle qui l'oublie
            # écrit une ligne réussie et muette, indistinguable d'une réponse
            # volontairement vide. C'est le seul silence que cette fonction ne
            # couvre pas — le type ne peut pas mieux, `Trace` se remplissant au
            # fur et à mesure. Un avertissement le nomme.
            if trace.reponse is None:
                _journal.warning(
                    "Trace de %s réussie mais sans réponse : la route n'a pas "
                    "posé `trace.reponse`",
                    operation,
                )
            # Sérialisé **dans** le `try`, au même titre que l'insertion : hors
            # de lui, un modèle que pydantic ne saurait pas rendre ferait tomber
            # un appel qui a réussi, et la promesse ci-dessus avec.
            rendu = trace.reponse.model_dump_json() if trace.reponse else None
        else:
            # La classe autant que le message : « ConflitCreneauError » dit d'où
            # vient le refus, là où sa phrase ne dit que ce que le client a
            # entendu.
            rendu = f"{type(echec).__name__}: {echec}"
        async with sessions() as session:
            session.add(
                EntreeJournal(
                    operation=operation,
                    arguments=json.dumps(arguments, ensure_ascii=False),
                    reponse=rendu,
                    duree_ms=duree_ms,
                    succes=echec is None,
                    course_id=trace.course_id,
                )
            )
            await session.commit()
    except CancelledError:
        # Le client a raccroché pendant l'insertion. La garde de `_tracer` ne
        # couvre que le corps de l'opération : les deux appels d'ici sont hors de
        # son `try`, et sans cette branche l'annulation traverserait le
        # `except Exception` ci-dessous — qui ne voit pas les `BaseException` —
        # pour repartir sans laisser ni ligne en base, ni ligne au journal. Le
        # même silence, à un `await` près.
        #
        # `exc_info=echec` parce que l'annulation **remplace** l'exception qu'on
        # était en train de tracer : elle repart à sa place, et l'échec d'origine
        # n'atteint alors ni la table, ni les gestionnaires de la façade. Sans
        # cette trace, un défaut du backend concomitant d'un raccroché ne
        # laisserait qu'une ligne disant qu'on a raccroché.
        _journal.warning(
            "Trace de %s abandonnée : appel annulé", operation, exc_info=echec
        )
        raise
    except Exception:
        # `echec` est nommé pour la même raison : la trace qui part ici est celle
        # de l'écriture ratée, et sans lui rien ne relierait cette ligne à
        # l'échec métier qu'elle devait consigner.
        _journal.exception(
            "Trace de %s non écrite (échec tracé : %r)", operation, echec
        )


@asynccontextmanager
async def _tracer(
    sessions: async_sessionmaker[AsyncSession],
    operation: str,
    arguments: dict[str, Any],
) -> AsyncIterator[Trace]:
    """Mesure un appel d'opération et en consigne l'issue, réussie ou non.

    L'opération est nommée du vocabulaire métier — `reserver`, `deplacer` — et
    non du chemin HTTP : c'est ce nom que la façade MCP du lot 5 emploiera pour
    les mêmes appels, et un journal qui mélangerait `POST /courses` et
    `reserver` ne se relirait pas d'une traite.

    **Le journal en base commence donc au routage, et pas avant.** Un 401, un
    404, un 405 ou un 422 de validation n'y laissent aucune ligne : ils tombent
    avant qu'une opération soit nommée, et la colonne `operation` ne saurait pas
    quoi porter. Les quatre chemins journalisent en `warning` sur `_journal`,
    donc rien n'est silencieux — mais le journal en base, celui qui sert à
    rejouer une conversation après coup, ne les contient pas. C'est une limite
    connue, et le cas le plus utile à déboguer y échappe : l'agent qui envoie une
    réservation mal formée. La lever demanderait un middleware traçant la requête
    HTTP plutôt que l'opération, c'est-à-dire un second journal d'une autre
    nature ; il n'est pas au périmètre du lot 3.

    La durée est prise au monotone : l'horloge murale peut reculer, et une durée
    négative dans un journal est pire qu'une durée absente.
    """
    trace = Trace()
    debut = monotonic()
    try:
        yield trace
    except CancelledError:
        # **Le seul échec qu'on ne tente pas de tracer, et c'est délibéré.** Le
        # client a raccroché : anyio re-livre l'annulation à chaque point
        # d'attente tant que le scope n'est pas quitté, donc le premier `await`
        # d'une écriture en base la relèverait aussitôt. Elle passerait alors à
        # travers le `except Exception` de `_consigner`, qui ne voit pas les
        # `BaseException` — ni trace, ni ligne d'échec, c'est-à-dire le silence
        # que sa docstring promet de ne jamais produire. Le silence est ici un
        # choix nommé, et il laisse quand même une ligne.
        _journal.warning("Appel de %s annulé : aucune trace écrite", operation)
        raise
    except BaseException as echec:
        await _consigner(
            sessions, operation, arguments, trace, debut=debut, echec=echec
        )
        raise
    await _consigner(sessions, operation, arguments, trace, debut=debut, echec=None)


REPONSES_REFUS: dict[int | str, dict[str, object]] = {
    NON_AUTHENTIFIE: {"model": Refus, "description": "Jeton absent ou invalide"},
    REFUS_DICIBLE: {"model": Refus, "description": "Refus à lire au client"},
    DEMANDE_ILLISIBLE: {"model": Refus, "description": "Demande illisible"},
    PANNE: {"model": Refus, "description": "Panne du backend"},
}

# Nom du schéma de sécurité dans le document OpenAPI.
JETON_PORTEUR = "jetonCompagnie"


def _declarer_le_jeton(originel: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Document OpenAPI, augmenté du schéma de sécurité que le middleware impose.

    Sans cela le document décrirait une API ouverte, alors que toute requête sans
    `Authorization: Bearer` rend 401 : un schéma qui ment sur ce qu'il faut pour
    appeler est pire qu'un schéma absent, puisqu'on le croit.

    La déclaration est ajoutée à la main parce que la garde est un middleware et
    non une dépendance — FastAPI ne déduit la sécurité que de ces dernières, et
    une dépendance ne couvrirait pas `/openapi.json` lui-même. Les deux mécanismes
    restent donc à tenir alignés : c'est le prix de la couverture totale, et
    `test_api.py` le vérifie plutôt que d'y faire confiance.

    **On enveloppe `app.openapi`, on ne le réécrit pas.** Rappeler `get_openapi`
    à la main oblige à reproduire la liste d'arguments que FastAPI lui passe, et
    tout ce qu'on oublie disparaît du document — à commencer par `routes`, dont
    l'oubli vide `paths` sans rien dire.

    `servers` est l'autre perte, et elle ne se rattrape pas. Deux mécanismes s'y
    croisent, qu'il ne faut pas confondre : `FastAPI.openapi()` passe
    `servers=self.servers` à `get_openapi`, tandis que la route `/openapi.json`
    **ajoute** le `root_path` à ce qu'elle reçoit. Le second ne restaure jamais
    ce que le premier a laissé tomber. Mesuré, wrapper amputant et
    `app.servers = [{"url": "https://prod.example.com"}]` : la réponse sous
    `root_path=/api` rend `[{"url": "/api"}]` seul, et l'adresse de production a
    disparu du document dont un client se génère.

    `test_declarer_le_jeton_n_ampute_pas_le_reste_du_schema` tient cette
    garantie, et `test_les_cinq_operations_ont_un_schema_declare` celle de
    `paths` : les deux tombent sur un wrapper qui reconstruit au lieu d'envelopper.

    La mise en cache reste celle de FastAPI, et le dict rendu est celui qu'il a
    mis en cache — les appels suivants réécrivent les deux mêmes clés sur le même
    objet.
    """
    schema = originel()
    composants = schema.setdefault("components", {})
    composants["securitySchemes"] = {
        JETON_PORTEUR: {"type": "http", "scheme": "bearer"}
    }
    schema["security"] = [{JETON_PORTEUR: []}]
    return schema


async def _sur_refus_dicible(request: Request, exc: Exception) -> JSONResponse:
    """Relaie la phrase telle quelle : elle a été rédigée pour être prononcée."""
    _journal.info("Refus sur %s : %s", request.url.path, exc)
    return JSONResponse(
        status_code=REFUS_DICIBLE, content=Refus(message=str(exc)).model_dump()
    )


async def _sur_demande_illisible(request: Request, exc: Exception) -> JSONResponse:
    """Le détail des champs fautifs part au journal, pas dans la réponse.

    Le rapport de pydantic cite les valeurs reçues — un téléphone, un prénom.
    Les renvoyer les ferait ressortir par une route qui vient de les refuser.
    """
    _journal.warning("Demande illisible sur %s : %s", request.url.path, exc)
    return JSONResponse(
        status_code=DEMANDE_ILLISIBLE,
        content=Refus(message=MESSAGE_DEMANDE_ILLISIBLE).model_dump(),
    )


async def _sur_faute_appelant(request: Request, exc: Exception) -> JSONResponse:
    """L'appelant a mal formé sa demande : indicible, et pourtant pas une panne.

    Enregistré sur `FauteAppelantError`, la classe d'`erreurs.py` qui porte cette
    troisième propriété. Il nommait auparavant `CleReutiliseeError`, seule
    atteignable à travers la façade REST parce que les alias Pydantic filtrent
    tout le reste — un instant naïf, un champ vide. La façade MCP du lot 5 n'aura
    pas ces alias : elle ouvrira les onze autres cas d'un coup, et sans classe
    commune elle aurait dû réénumérer la même liste à la main.

    Les laisser tomber dans le 500 générique ferait annoncer un backend en panne
    alors que rien ne l'est. Le détail — la clé, l'opération, la valeur refusée —
    part au journal et non dans la réponse.
    """
    _journal.warning("Faute de l'appelant sur %s : %s", request.url.path, exc)
    return JSONResponse(
        status_code=DEMANDE_ILLISIBLE,
        content=Refus(message=MESSAGE_DEMANDE_INEXPLOITABLE).model_dump(),
    )


async def _sur_erreur_http(request: Request, exc: Exception) -> JSONResponse:
    """Uniformise ce que Starlette rend de lui-même : une URL ou une méthode.

    404 et 405, et rien d'autre aujourd'hui. Un corps JSON invalide **ne passe
    pas ici** : FastAPI en fait une `RequestValidationError` de type
    `json_invalid`, que `_sur_demande_illisible` traite. Les deux gestionnaires
    rendent le même message mais pas le même code, et confondre leurs domaines
    envoie chercher au mauvais endroit.

    Sans lui, une URL ou une méthode fautive rend `{"detail": "Not Found"}` —
    anglais, et sous un autre nom de champ que toutes les autres réponses
    d'échec. L'agent lit `message`, et il doit le lire quel que soit le code :
    c'est ce que la classe `Refus` promet.

    Le code, lui, est conservé : il n'apprend rien au client mais tout au
    développeur de l'agent, qui saura si l'URL ou la méthode est en cause.
    """
    code = getattr(exc, "status_code", PANNE)
    # Le message suit le code, il ne le contredit pas. Un `HTTPException` en 5xx
    # — aucun chemin du dépôt n'en lève aujourd'hui, un middleware ou une
    # dépendance ajoutée demain le pourrait — reprocherait sa demande à
    # l'appelant pour une faute du backend. C'est le repli qui invente une
    # réponse, et la garde coûte une ligne.
    if code >= PANNE:
        _journal.error(
            "Échec serveur relayé par HTTPException sur %s",
            request.url.path,
            exc_info=exc,
        )
        return JSONResponse(
            status_code=code, content=Refus(message=MESSAGE_PANNE).model_dump()
        )
    _journal.warning("Requête hors contrat sur %s : %s", request.url.path, exc)
    return JSONResponse(
        status_code=code, content=Refus(message=MESSAGE_DEMANDE_ILLISIBLE).model_dump()
    )


class GardeDuJeton:
    """Aucune requête n'atteint le routage sans le jeton de la compagnie.

    **Un middleware et non une dépendance**, parce que la story dit « toute
    route ». Une dépendance globale ne couvre que les routes déclarées :
    `/openapi.json` et `/docs`, que FastAPI monte de son côté, resteraient
    ouverts et publieraient la surface entière de l'API. Posé ici, le contrôle
    précède le routage, donc une URL inconnue rend 401 et non 404 — un attaquant
    sans jeton n'apprend même pas quelles routes existent.

    **Un middleware ASGI et non un `BaseHTTPMiddleware`**, et ce n'est pas un
    goût de style : celui-ci **aveugle `Request.is_disconnected`**, dont la story
    7.1 dépend entièrement. Mesuré sur un uvicorn réel, avec une requête coupée
    en cours de route — sans `BaseHTTPMiddleware`, la sonde bascule à vrai au
    troisième sondage ; avec un `BaseHTTPMiddleware` qui ne fait *rien d'autre*
    que relayer, elle répond « toujours là » indéfiniment. Il réenveloppe le
    canal de réception dans une tâche à lui, et le message `http.disconnect`
    n'atteint plus la requête que la route tient. La conversion était donc la
    condition du critère « aucune course fantôme », pas un embellissement.

    **La comparaison est à temps constant.** Un `==` sur des chaînes s'arrête au
    premier octet qui diffère : la durée de la réponse trahit alors la longueur
    du préfixe correct, et le jeton se devine caractère par caractère.
    `compare_digest` est écrit pour ne pas avoir cette fuite.

    **Et elle porte sur des octets, pas sur des chaînes.** `compare_digest` lève
    `TypeError` dès qu'une chaîne sort de l'ASCII : un `Authorization: Bearer é`
    rendait alors 500, c'est-à-dire une panne annoncée à quiconque frappe à la
    porte avec un accent — sans jeton, et sans rien connaître. Encoder d'abord
    referme ce chemin, et ne change rien au cas nominal.

    **En latin-1, et c'est le seul encodage juste.** Starlette décode les
    en-têtes en latin-1 : chaque caractère de `presente` est donc un octet reçu
    sur le fil, et le ré-encoder en latin-1 restitue ces octets à l'identique. En
    UTF-8 — le défaut de `str.encode` —, un jeton configuré `clé` produisait
    `b'cl\\xc3\\xa9'` côté attendu et `b'cl\\xc3\\x83\\xc2\\xa9'` côté présenté, à
    partir des mêmes octets : un client parfaitement correct se voyait refuser
    pour toujours, et le message étant muet par construction, l'exploitant
    n'avait rien pour comprendre. Le miroir exact du trou fermé juste au-dessus,
    du côté du jeton configuré cette fois.

    `presente` venant d'un décodage latin-1, tous ses points de code tiennent sur
    un octet : ce ré-encodage ne peut pas lever, donc il ne rouvre pas le chemin
    du 500.

    **Rien de ce qui est journalisé ne contient le jeton** — ni celui qui est
    attendu, ni celui qui est présenté. La ligne d'avertissement nomme le chemin,
    et c'est tout ce dont l'exploitant a besoin pour voir qu'on frappe à la
    porte.

    **Une seule exemption, et elle est nommée** : le retour d'autorisation Google
    du lot 6. Ce n'est pas l'agent qui frappe alors, mais le navigateur d'un
    chauffeur renvoyé par Google, qui ne portera jamais le jeton de service —
    l'y mettre supposerait de le confier au chauffeur, c'est-à-dire de le
    publier. L'adresse de retour est en outre figée dans la console Google, donc
    ni devinable ni déplaçable vers une route protégée. Sa garde est ailleurs et
    n'est pas plus faible : un état tiré au sort, à usage unique, périssable,
    sans lequel le retour est écarté avant que quoi que ce soit ne soit lu — voir
    `taxi.google.routes`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # `lifespan` et d'éventuels `websocket` passent sans contrôle : ils ne
        # portent pas d'en-tête `Authorization`, et refuser le démarrage de
        # l'application faute de jeton empêcherait le processus de monter.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Construite sans `receive` : cette garde ne lit que des en-têtes et un
        # chemin. Lui donner le canal l'exposerait à consommer un message que la
        # route attend — c'est précisément le défaut du `BaseHTTPMiddleware`
        # qu'elle remplace.
        request = Request(scope)
        if _chemin_demande(request) == CHEMIN_RETOUR:
            await self.app(scope, receive, send)
            return
        attendu = reglages_de(request).backend_token.get_secret_value().encode()
        presente = _jeton_presente(request.headers.get("authorization"))
        if presente is None or not compare_digest(presente.encode("latin-1"), attendu):
            _journal.warning("Appel sans jeton valable sur %s", request.url.path)
            refus = JSONResponse(
                status_code=NON_AUTHENTIFIE,
                content=Refus(message=MESSAGE_NON_AUTHENTIFIE).model_dump(),
                # Exigé par la RFC 7235 sur tout 401 : il dit au client comment
                # s'authentifier plutôt que de le laisser deviner.
                headers={"WWW-Authenticate": "Bearer"},
            )
            await refus(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def _sur_appel_raccroche(request: Request, exc: Exception) -> JSONResponse:
    """L'appelant est parti avant l'écriture : personne ne lira cette réponse.

    Elle est construite quand même, parce qu'une route doit rendre quelque chose,
    et elle part dans une prise fermée. **Ce qui compte ici est le code et la
    ligne de journal**, pas le corps : sans ce gestionnaire, un appelant parti
    tomberait dans `_sur_panne`, qui écrirait une trace complète en `error` et
    annoncerait un backend en panne à chaque client qui raccroche. L'exploitant
    chercherait un défaut là où il n'y a qu'un appel interrompu.

    Il est enregistré sur `AppelantPartiError`, la propriété, et non sur la
    classe du domaine qui la porte aujourd'hui : cette façade n'a pas à savoir
    d'où l'échec vient, seulement ce qu'on en fait.

    499 est le code de nginx pour « le client a fermé la connexion ». Il ne
    circule pas, et rien ne le lit : voir `APPELANT_PARTI`. C'est la ligne
    ci-dessous qui porte l'information, avec la trace en base que `_tracer` écrit
    juste avant — et c'est sur elles deux, jamais sur le code, que les tests de
    cette story s'appuient.
    """
    _journal.warning("Appel raccroché sur %s : %s", request.url.path, exc)
    return JSONResponse(
        status_code=APPELANT_PARTI, content=Refus(message=MESSAGE_PANNE).model_dump()
    )


async def _sur_panne(request: Request, exc: Exception) -> JSONResponse:
    """Journalise la trace et rend une phrase qui n'invente rien.

    Tout ce qui n'est pas `DicibleError` passe ici : `ValueError`, erreur
    SQLAlchemy, panne de déploiement. Aucune ne doit atteindre le téléphone —
    c'est l'exploitant qu'elles concernent, et le journal qu'elles remplissent.
    """
    _journal.error("Échec non dicible sur %s", request.url.path, exc_info=exc)
    return JSONResponse(
        status_code=PANNE, content=Refus(message=MESSAGE_PANNE).model_dump()
    )


def creer_app(
    *,
    fabrique: async_sessionmaker[AsyncSession] | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    """Construit l'application, sans rien lire de l'environnement à l'import.

    Les deux arguments existent pour les tests, qui fournissent leur base et
    leurs réglages. À vide, tout est construit au démarrage — jamais ici : ce
    module est importé par `test_erreurs.py`, qui parcourt le paquet sans
    configuration, et `get_settings()` y échouerait faute de `BACKEND_TOKEN`. En
    exploitation, la même règle fait déclarer la panne de configuration au
    démarrage, là où le message de `ConfigurationError` est lisible.

    Pas de client HTTP injectable : `respx` intercepte tous les clients `httpx`
    du processus, donc les tests simulent la BAN et OSRM sans avoir à en fournir
    un. Le paramètre a existé, personne ne l'a jamais passé, et il masquait celui
    des routes.
    """

    # Importé ici et non en tête de module : `mcp_server` importe d'`api` les
    # modèles, la conversion de fuseau et le journal, donc un import croisé au
    # premier niveau boucle. La dépendance est orientée dans ce sens-là parce que
    # la façade MCP est celle qui vient par-dessus — décision D4 du PLAN.
    from taxi import mcp_server

    # La façade MCP est construite dans le cycle de vie, jamais ici : la
    # construire maintenant demanderait les réglages, donc lirait
    # l'environnement, ce que cette fonction s'interdit — `test_erreurs.py`
    # parcourt le paquet sans configuration. Le montage ci-dessous délègue donc
    # à ce que le cycle de vie aura posé.
    monte: dict[str, ASGIApp] = {}

    async def relais_mcp(scope: Scope, receive: Receive, send: Send) -> None:
        transport = monte.get("mcp")
        # Inatteignable par une requête, et mesuré : hors du cycle de vie, le
        # middleware du jeton tombe d'abord sur `app.state.reglages` absent, donc
        # aucune requête n'arrive jamais jusqu'ici. La garde reste parce que ce
        # qui la rend inatteignable est l'ordre du middleware, pas une propriété
        # de cette fonction — et parce qu'un `None` appelé donnerait une trace
        # qui ne désigne pas la cause.
        if transport is None:  # pragma: no cover - voir ci-dessus
            raise RuntimeError(
                "façade MCP appelée hors du cycle de vie de l'application"
            )
        await transport(scope, receive, send)

    @asynccontextmanager
    async def cycle(app: FastAPI) -> AsyncIterator[None]:
        reglages = settings or get_settings()
        app.state.reglages = reglages
        app.state.fabrique = fabrique or creer_sessionmaker(get_engine())
        serveur_mcp = mcp_server.creer_serveur(
            client_http=lambda: app.state.client_http,
            fabrique=app.state.fabrique,
            settings=reglages,
        )
        monte["mcp"] = mcp_server.app_du_transport(serveur_mcp, reglages)
        # Un client partagé par tout le processus : les connexions vers la BAN et
        # OSRM restent ouvertes d'un appel à l'autre, là où un client par requête
        # repaierait la poignée de main TLS pendant que le client patiente. Le
        # délai de garde n'est pas posé ici : `adresses.py` et `trajets.py` le
        # passent à chaque appel, chacun le sien. La façade MCP le reçoit et n'en
        # ouvre pas un second.
        try:
            async with httpx.AsyncClient() as propre:
                app.state.client_http = propre
                # Monté dans une application hôte, le SDK désactive son propre
                # cycle de vie : sans ce `run()`, toute requête MCP échoue.
                async with serveur_mcp.session_manager.run():
                    # La relecture périodique des agendas (story 6.3). Elle
                    # attend un premier intervalle avant de partir : au
                    # démarrage il n'y a rien de neuf à lire, et l'application
                    # finit de se monter.
                    synchronisation.demarrer_la_boucle(
                        app.state.fabrique, settings=reglages, client=propre
                    )
                    try:
                        yield
                    finally:
                        # Arrêtée en premier : elle ne pousse rien aujourd'hui
                        # — la story 6.3 se contente de détecter —, mais la 6.4
                        # lui fera déclencher des écritures, et l'attente qui
                        # suit devra les voir plutôt que de se terminer juste
                        # avant qu'elles naissent. L'ordre est déjà le bon ; il
                        # le restera.
                        await synchronisation.arreter_la_boucle()
                        # Les poussées vers Google partent en tâche de fond et
                        # se servent de ce client-ci. Sortir d'abord le
                        # fermerait sous leurs pieds : la course resterait
                        # absente de l'agenda du chauffeur, et la trace ne
                        # dirait qu'un client fermé, sans rapport apparent avec
                        # l'arrêt du processus. On les attend, elles durent le
                        # temps d'un aller-retour.
                        await push.attendre_les_poussees()
        finally:
            # Retiré à l'arrêt, sinon une requête tardive atteindrait un
            # transport dont le gestionnaire de sessions est déjà fermé, et
            # échouerait de l'intérieur du SDK plutôt que sur la faute claire
            # que `relais_mcp` sait dire.
            monte.pop("mcp", None)

    app = FastAPI(
        title="Backend courses",
        summary="Les cinq opérations de planning que l'agent vocal appelle.",
        version="0.1.0",
        lifespan=cycle,
    )

    app.add_middleware(GardeDuJeton)

    app.openapi = partial(_declarer_le_jeton, app.openapi)  # type: ignore[method-assign]
    app.add_exception_handler(DicibleError, _sur_refus_dicible)
    app.add_exception_handler(RequestValidationError, _sur_demande_illisible)
    app.add_exception_handler(FauteAppelantError, _sur_faute_appelant)
    app.add_exception_handler(StarletteHTTPException, _sur_erreur_http)
    app.add_exception_handler(AppelantPartiError, _sur_appel_raccroche)
    app.add_exception_handler(Exception, _sur_panne)

    @app.get(
        "/maintenant",
        response_model=MaintenantRendu,
        summary="Dire la date et l'heure de la compagnie",
    )
    async def dire_maintenant(reglages: Reglages) -> MaintenantRendu:
        """Rend l'horloge, et rien d'autre.

        **Ce n'est pas une sixième opération métier** : rien n'est lu en base,
        rien n'est écrit, et la réponse ne dépend d'aucun client. C'est un
        service rendu à l'agent vocal, qui n'a aucun autre moyen de savoir quel
        jour on est — voir `MaintenantRendu`.

        Pas de trace au journal, à la différence des cinq opérations : le journal
        existe pour rejouer une conversation, et savoir que l'agent a lu
        l'horloge n'aide à rejouer rien du tout. L'y écrire noierait les
        invocations qui comptent.
        """
        return MaintenantRendu.depuis(reglages)

    @app.post(
        "/disponibilites",
        response_model=DisponibilitesRendues,
        responses=REPONSES_REFUS,
        summary="Chercher les créneaux tenables autour d'une heure",
    )
    async def chercher(
        demande: DemandeDisponibilite,
        reglages: Reglages,
        sessions: Sessions,
        client_http: ClientHttp,
    ) -> DisponibilitesRendues:
        async with _tracer(
            sessions, "chercher_disponibilite", demande.model_dump(mode="json")
        ) as trace:
            # En parallèle, et c'est la story 7.3 : à la file, une BAN
            # ralentie sous son délai de garde faisait attendre le client deux
            # fois ce délai. Mesuré sur cette route, cache froid : 16,06 s à la
            # file contre 12,06 s ensemble — quatre secondes gagnées, soit un
            # délai de garde ; le reste est le calcul d'itinéraire, qui suit.
            # Le départ et sa prise en charge sont posés là-bas, une fois pour
            # les trois appelants.
            depart, destination = await resoudre_les_deux_bouts(
                demande.depart,
                demande.destination,
                settings=reglages,
                client=client_http,
            )
            # La session ressort en transaction ouverte —
            # `chercher_disponibilite` le dit. La refermer est le rôle du bloc,
            # et il n'y a rien à commiter.
            async with sessions() as session:
                trouvees: Disponibilites = await operations.chercher_disponibilite(
                    session,
                    Point(latitude=depart.latitude, longitude=depart.longitude),
                    Point(
                        latitude=destination.latitude, longitude=destination.longitude
                    ),
                    _en_utc(demande.heure_souhaitee, reglages),
                    settings=reglages,
                    client=client_http,
                )
            rendu = DisponibilitesRendues(
                depart=AdresseNormalisee.depuis(depart),
                destination=AdresseNormalisee.depuis(destination),
                propositions=[
                    CreneauPropose.depuis(proposition, reglages)
                    for proposition in trouvees.propositions
                ],
                motif=trouvees.motif,
            )
            trace.reponse = rendu
            return rendu

    @app.post(
        "/courses",
        response_model=CourseReservee,
        status_code=status.HTTP_201_CREATED,
        responses=REPONSES_REFUS,
        summary="Poser la course d'un créneau proposé",
    )
    async def reserver(
        demande: DemandeReservation,
        requete: Request,
        reglages: Reglages,
        sessions: Sessions,
        client_http: ClientHttp,
    ) -> CourseReservee:
        async with _tracer(
            sessions, "reserver", demande.model_dump(mode="json")
        ) as trace:
            # Les libellés partent tels que le client les a confirmés :
            # `operations.reserver` les résout lui-même, **après** avoir lu la
            # clé d'idempotence. Les résoudre ici faisait payer la BAN à chaque
            # rejeu et, sur une panne d'adresses, répondre « le service d'adresses
            # ne répond pas » à propos d'une course déjà au planning. La façade ne
            # sait pas où vit ce contrôle, et n'a pas à le savoir : c'est la
            # signature qui le lui interdit désormais.
            reservation: Reservation = await operations.reserver(
                sessions,
                demande.telephone,
                demande.prenom,
                demande.depart,
                demande.destination,
                # `duree` est la seule valeur que la façade fabrique : `reserver`
                # l'ignore et mesure la sienne, après son contrôle de rejeu. La
                # `Proposition` l'exige parce qu'elle sert aussi de résultat à la
                # recherche, où la durée est ce que l'agent annonce au client.
                Proposition(
                    debut=_en_utc(demande.creneau.debut, reglages),
                    duree=DUREE_IGNOREE,
                    chauffeur_id=demande.creneau.chauffeur_id,
                    chauffeur_nom=demande.creneau.chauffeur_nom,
                ),
                settings=reglages,
                client=client_http,
                cle_idempotence=demande.cle_idempotence,
                # Story 7.1. Starlette la rend vraie dès que l'ASGI a livré
                # `http.disconnect` ; le domaine la consulte juste avant
                # d'écrire. Elle est passée en méthode liée et non appelée ici :
                # ce qui compte est la réponse au moment de l'écriture, pas au
                # moment du routage — l'appelant est évidemment encore là quand
                # la requête entre.
                raccroche=requete.is_disconnected,
            )
            rendu = CourseReservee.depuis(reservation, reglages)
            trace.reponse = rendu
            trace.course_id = reservation.course_id
            return rendu

    @app.post(
        "/courses/recherche",
        response_model=CoursesTrouvees,
        responses=REPONSES_REFUS,
        summary="Retrouver les courses à venir d'un numéro",
    )
    async def retrouver(
        demande: DemandeRecherche,
        reglages: Reglages,
        sessions: Sessions,
    ) -> CoursesTrouvees:
        async with _tracer(
            sessions, "retrouver_courses", demande.model_dump(mode="json")
        ) as trace:
            # Le numéro est dans le corps et non dans l'URL : une chaîne de
            # requête se retrouve dans les journaux d'accès, chez les
            # intermédiaires et dans l'historique, ce qu'un numéro de téléphone
            # n'a pas à faire. La route est donc un POST bien qu'elle ne modifie
            # rien.
            async with sessions() as session:
                courses: tuple[CourseTrouvee, ...] = await operations.retrouver_courses(
                    session, demande.telephone
                )
            rendu = CoursesTrouvees(
                courses=[CourseAVenir.depuis(course, reglages) for course in courses]
            )
            trace.reponse = rendu
            return rendu

    @app.post(
        "/courses/deplacement",
        response_model=CourseDeplacee,
        responses=REPONSES_REFUS,
        summary="Décaler une course déjà posée",
    )
    async def deplacer(
        demande: DemandeDeplacement,
        requete: Request,
        reglages: Reglages,
        sessions: Sessions,
        client_http: ClientHttp,
    ) -> CourseDeplacee:
        async with _tracer(
            sessions, "deplacer", demande.model_dump(mode="json")
        ) as trace:
            deplacement: Deplacement = await operations.deplacer(
                sessions,
                demande.course_id,
                _en_utc(demande.nouvelle_heure, reglages),
                telephone=demande.telephone,
                settings=reglages,
                client=client_http,
                cle_idempotence=demande.cle_idempotence,
                # Voir `reserver` : story 7.1.
                raccroche=requete.is_disconnected,
            )
            rendu = CourseDeplacee.depuis(deplacement, reglages)
            trace.reponse = rendu
            trace.course_id = deplacement.course_id
            return rendu

    @app.post(
        "/courses/annulation",
        response_model=CourseAnnulee,
        responses=REPONSES_REFUS,
        summary="Retirer une course du planning",
    )
    async def annuler(
        demande: DemandeAnnulation,
        requete: Request,
        reglages: Reglages,
        sessions: Sessions,
        client_http: ClientHttp,
    ) -> CourseAnnulee:
        async with _tracer(
            sessions, "annuler", demande.model_dump(mode="json")
        ) as trace:
            annulation: Annulation = await operations.annuler(
                sessions,
                demande.course_id,
                telephone=demande.telephone,
                # L'annulation ne parle à aucun service : ces deux-là ne
                # servent qu'au miroir Google, qui doit retirer l'événement de
                # l'agenda du chauffeur. Sans eux, la course disparaît du
                # planning et reste affichée sur son téléphone.
                settings=reglages,
                client=client_http,
                cle_idempotence=demande.cle_idempotence,
                # Voir `reserver` : story 7.1.
                raccroche=requete.is_disconnected,
            )
            rendu = CourseAnnulee.depuis(annulation, reglages)
            trace.reponse = rendu
            trace.course_id = annulation.course_id
            return rendu

    # Les deux routes du pont Google (lot 6) : émettre le lien d'autorisation,
    # et recueillir le retour du chauffeur. Elles ne portent aucune règle — le
    # flux entier vit dans `taxi.google.auth`, comme les cinq opérations vivent
    # dans `operations.py`.
    app.include_router(routeur_google)

    # Monté **après** les routes, comme le SDK le demande : Starlette les essaie
    # dans l'ordre, donc un `Mount` posé plus tôt happerait les chemins déclarés
    # ensuite. Sur `/mcp` et non à la racine : un montage racine happe tout ce
    # que les routes n'ont pas pris, et rendait alors 404 là où l'API répondait
    # 405 — mesuré, trois tests du lot 3 sont tombés dessus.
    #
    # Le middleware du jeton s'applique aussi à cette route, puisqu'il précède
    # le routage : le jeton est donc vérifié deux fois, ici et par le
    # `TokenVerifier` du SDK. C'est voulu — la story du lot 3 dit « toute
    # route », et la seconde vérification est celle qui porte la portée MCP.
    app.mount(mcp_server.CHEMIN_MCP, relais_mcp)
    return app


app = creer_app()
