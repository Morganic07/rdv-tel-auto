"""Les opérations métier que l'agent vocal appelle pendant l'appel.

`chercher_disponibilite` pour l'instant. `reserver`, `retrouver_courses`,
`deplacer` et `annuler` viennent avec les stories 2.2 à 2.5 — le PLAN.md en
annonce cinq, ce module n'en porte qu'une, et c'est une story non faite, pas une
régression.

Ce module traduit une demande formulée au téléphone en décisions de planning. Il
ne porte aucune règle de conflit : `verifier_creneau` la porte, et ce module
l'appelle autant de fois qu'il propose de créneaux. Une seconde implémentation,
fût-elle identique le jour où on l'écrit, divergerait.

Ce qu'il porte en propre, ce sont les règles que le transport et le planning ne
peuvent pas trancher parce qu'elles relèvent du commerce : jusqu'à quand on
accepte une réservation, et ce qu'on répond quand on n'a rien à proposer.
"""

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.config import Settings, get_settings
from taxi.models import Chauffeur, maintenant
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
# sur 28 couples de points tous distincts. À 0,07 s l'appel, latence relevée sur
# le service public, cela fait deux secondes : sans conséquence. À une seconde
# l'appel, service dégradé mais sous le délai de garde, cela fait vingt-huit
# secondes, et le client a raccroché.
#
# Huit secondes laissent quatre fois la marge du cas nominal. Le dépassement se
# contrôle entre deux candidats et jamais au milieu de l'un d'eux : abandonner en
# cours de candidat rendrait « aucun chauffeur n'est libre » sans avoir regardé
# tous les chauffeurs — une réponse inventée, et la plus grave, puisqu'elle
# refuse une course disponible.
BUDGET_RECHERCHE = timedelta(seconds=8)

# Ces phrases sont lues à voix haute au client.
MESSAGE_MEME_ENDROIT = "Le départ et la destination sont au même endroit."
MESSAGE_AUCUN_CHAUFFEUR = "Aucun chauffeur n'est en service en ce moment."
MESSAGE_HEURE_PASSEE = (
    "Cette heure est déjà passée, je ne peux pas y placer une course."
)


class OperationError(RuntimeError):
    """Refus métier d'une opération, rédigé pour être lu au client.

    Même frontière que dans `planning.py` : ce qui dérive d'ici se dit au
    téléphone, une `ValueError` se corrige et ne doit jamais y parvenir.
    """


class HorizonDepasseError(OperationError):
    """La demande porte au-delà de la limite de réservation de la compagnie."""


class HeurePasseeError(OperationError):
    """L'heure demandée est derrière nous."""


@dataclass(frozen=True, slots=True)
class Proposition:
    """Un créneau tenable, et le chauffeur qui le tiendrait.

    Le chauffeur est rendu par identifiant et par nom, pas par son objet ORM :
    l'agent vocal a besoin du nom pour le dire, `reserver` de l'identifiant pour
    écrire, et un objet détaché de sa session ne survit ni à l'un ni à l'autre.
    """

    debut: datetime
    duree: timedelta
    chauffeur_id: int
    chauffeur_nom: str

    @property
    def fin(self) -> datetime:
        """Instant d'arrivée à destination, repositionnement non compris."""
        return self.debut + self.duree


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
        if self.propositions and self.motif is not None:
            raise ValueError(
                "des propositions et un motif : le motif n'explique rien ici"
            )
        if not self.propositions and not self.motif:
            raise ValueError("aucune proposition et aucun motif à dire au client")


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

    **Trois refus, qui se disent au téléphone.** `HorizonDepasseError` au-delà de
    la limite de réservation, `HeurePasseeError` en arrière, et `OperationError`
    si les deux points sont confondus — une course de durée nulle n'existe pas.
    Cette dernière règle est ici et pas dans `trajets.py`, qui rend zéro sans
    broncher : zéro y est le cas nominal du repositionnement, quand le chauffeur
    dépose un client et le reprend au même endroit. La refuser là-bas a été
    essayée, et refusait les allers-retours.

    `budget` borne le temps passé dans cet appel — l'appel à OSRM pour la durée
    de la course y compris, parce que c'est là qu'un service lent se signale en
    premier ; à défaut, `BUDGET_RECHERCHE`. Le contrôle se fait entre deux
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

    **Ce que coûte un appel, mesuré.** Jusqu'à neuf créneaux candidats fois le
    nombre de chauffeurs. Sur un planning saturé, cela fait **28 appels à OSRM
    sur 28 couples de points tous distincts** : le cache de `trajets.py` ne sert
    rien d'un candidat à l'autre, contrairement à ce que ce commentaire affirmait
    avant d'être mesuré. La raison est que la course voisine précédente change
    quand le candidat glisse, donc le couple de points aussi — seul le départ
    demandé est fixe, et il ne fait qu'une moitié du couple.

    À 0,07 s l'appel — latence relevée sur le service public — le balayage complet
    coûte deux secondes. À une seconde l'appel, service dégradé mais sous le délai
    de garde, il en coûte vingt-huit et le client a raccroché. D'où `budget`, qui
    arrête la recherche là où elle en est ; le motif ne nomme alors que la plage
    réellement balayée, jamais celle qu'on avait prévu de balayer.
    """
    if heure_souhaitee.tzinfo is None:
        raise ValueError(
            f"instant naïf refusé : {heure_souhaitee!r} ; "
            "fournir un datetime avec fuseau"
        )
    if instant_reference is not None and instant_reference.tzinfo is None:
        raise ValueError(
            f"instant naïf refusé : {instant_reference!r} ; "
            "fournir un datetime avec fuseau"
        )

    # Ramenés en UTC tout de suite, et pas seulement « avec fuseau ». Ajouter un
    # timedelta à un instant porté par un fuseau à heure d'été fait de
    # l'arithmétique en heure MURALE : dans la nuit du 29 mars 2026, les candidats
    # partaient de 01 h 45 +01:00 et arrivaient à 03 h 00 +02:00, qui vaut
    # 01 h 00 UTC — un recul d'une heure, et quatre candidats rejouant des
    # instants déjà proposés. Mesuré. En UTC, où aucun décalage ne change, le pas
    # de quinze minutes est absolu.
    heure_souhaitee = heure_souhaitee.astimezone(UTC)

    reglages = settings or get_settings()
    fuseau = reglages.fuseau_compagnie
    instant = (instant_reference or maintenant()).astimezone(UTC)

    if heure_souhaitee < instant:
        raise HeurePasseeError(MESSAGE_HEURE_PASSEE)

    limite = instant + reglages.horizon_reservation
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
    duree = await duree_trajet(depart, destination, settings=reglages, client=client)
    if duree < timedelta(seconds=1):
        raise OperationError(MESSAGE_MEME_ENDROIT)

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

    candidats = _candidats(heure_souhaitee, limite)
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
        except ConflitCreneauError:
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
            # Les avertissements ci-dessous en gardent la trace.
            _journal.warning(
                "Repositionnement impossible pour %s vers le créneau de %s (%s)",
                chauffeur.nom,
                creneau.debut.isoformat(),
                erreur,
            )
            continue
        return chauffeur
    return None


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
