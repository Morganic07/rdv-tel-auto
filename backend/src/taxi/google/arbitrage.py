"""Ce qu'on fait d'une modification faite par le chauffeur : l'adopter, ou pas.

Le chauffeur déplace une course depuis son téléphone. Deux issues, et la
décision D3 du PLAN les tranche : si le planning peut tenir ce nouvel horaire,
on l'adopte ; sinon **le backend repose l'événement à sa place d'origine** et
journalise le rejet. C'est brutal, et c'est la seule lecture cohérente de « le
backend est la source de vérité » — la tolérance à ce comportement est à
réévaluer au contact d'un vrai chauffeur, le PLAN le dit déjà.

**La règle de conflit n'est pas réécrite ici.** Elle vit dans `planning.py` et
nulle part ailleurs : ce module lui pose la question et traduit sa réponse. Un
second exemplaire, même approchant, ferait accepter par l'agenda ce que le
téléphone refuse — deux vérités pour un seul planning.

**Une seule action de sortie**, quelle que soit l'issue : `push.pousser_une_course`.
Adoptée, la course part avec son nouvel horaire ; rejetée, avec l'ancien. Dans
les deux cas l'événement finit conforme à la base, et l'empreinte notée au
passage fait que la relecture suivante y reconnaîtra notre écriture au lieu de
redécouvrir la même modification. Sans cette poussée systématique, un rejet
laisserait l'agenda sur l'horaire refusé : le chauffeur croirait sa modification
acceptée, et la relecture la redétecterait indéfiniment.
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.db import transaction_ecriture
from taxi.erreurs import DicibleError
from taxi.google import pull, push
from taxi.google.erreurs import ChauffeurInconnuError, GoogleError
from taxi.models import Chauffeur, Course, EntreeJournal, StatutCourse, maintenant
from taxi.operations import verifier_bornes
from taxi.planning import Creneau, verifier_creneau
from taxi.trajets import Point, ServiceTrajetsIndisponibleError, TrajetError

_journal = logging.getLogger(__name__)

# Nom porté par les traces d'arbitrage dans la table `journal`. Distinct des
# cinq opérations de l'agent vocal : ce n'est pas une conversation qu'on
# rejoue, c'est l'historique des synchronisations, que la docstring
# d'`EntreeJournal` annonce depuis le lot 1.
OPERATION = "arbitrage"


class Issue(StrEnum):
    """Ce qu'une modification du chauffeur est devenue."""

    ADOPTEE = "adoptee"
    REJETEE = "rejetee"
    # Ni l'un ni l'autre : on n'a pas pu décider. OSRM muet, planning déplacé
    # entre-temps. **Rien n'est fait**, ni en base ni chez Google, et la
    # modification sera redétectée à la passe suivante — l'empreinte n'ayant
    # pas bougé. Décider sans savoir serait pire : adopter poserait une course
    # que personne ne peut assurer, rejeter effacerait une modification
    # peut-être légitime.
    REPORTEE = "reportee"


@dataclass(frozen=True, slots=True)
class Arbitrage:
    """L'issue d'une modification, et le motif qui l'explique."""

    course_id: int
    issue: Issue
    motif: str


async def arbitrer_les_modifications(
    fabrique: async_sessionmaker[AsyncSession],
    modifications: list[pull.Modification],
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> list[Arbitrage]:
    """Arbitre les modifications d'un agenda, l'échec de l'une n'arrêtant rien.

    **Le filet attrape tout**, et pas seulement les familles du pont et des
    trajets. L'arbitrage écrit sous `transaction_ecriture` : il peut donc lever
    `OperationalError` — le verrou d'écriture tenu plus de cinq secondes par
    une réservation téléphonique, cas que `deplacer` documente —, ou
    `IntegrityError`, ou `ChauffeurInconnuError`. Aucune n'est une
    `GoogleError` ni une `TrajetError` : elles traversaient la garde, tuaient
    la passe entière, et les modifications suivantes n'étaient jamais
    arbitrées.

    `CancelledError` n'est pas attrapée — elle dérive de `BaseException` —, si
    bien que l'arrêt du processus continue de traverser.

    Rendre la liste des arbitrages **conclus** est ce qui permet à l'appelant de
    voir qu'il en manque : c'est cette comparaison qui décide de faire avancer
    ou non le jeton de synchronisation.
    """
    arbitrages: list[Arbitrage] = []
    for modification in modifications:
        try:
            arbitrages.append(
                await arbitrer(fabrique, modification, settings=settings, client=client)
            )
        except (GoogleError, TrajetError) as echec:
            _journal.warning(
                "Google : course %s non arbitrée (%s)", modification.course_id, echec
            )
        except Exception:
            _journal.exception(
                "Google : échec imprévu en arbitrant la course %s",
                modification.course_id,
            )
    return arbitrages


async def arbitrer(
    fabrique: async_sessionmaker[AsyncSession],
    modification: pull.Modification,
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> Arbitrage:
    """Adopte la modification du chauffeur, ou remet l'événement d'équerre.

    **Aucun appel réseau dans une transaction** : on lit, on ferme, on demande
    à OSRM par l'intermédiaire de la règle de conflit, puis on rouvre pour
    écrire. Les deux passes du dépôt — le verrou d'écriture de SQLite tient
    cinq secondes, et un aller-retour vers OSRM tenu à l'intérieur ferait
    expirer une réservation concurrente.
    """
    course = await _relire(fabrique, modification.course_id)
    if course is None:
        return await _conclure(
            fabrique,
            modification,
            Issue.REPORTEE,
            "la course a disparu du planning",
            settings=settings,
            client=client,
        )

    if course.statut is not StatutCourse.PREVUE:
        # Annulée entre la relecture et l'arbitrage. Le planning fait foi : la
        # poussée retirera l'événement, ce que le chauffeur verra.
        return await _conclure(
            fabrique,
            modification,
            Issue.REJETEE,
            "la course n'est plus au planning",
            settings=settings,
            client=client,
        )

    if course.debut != modification.ancien_debut:
        # Le planning a bougé de son côté — un déplacement demandé par le
        # client pendant que le chauffeur touchait son agenda. Ce qu'on a lu
        # chez Google ne décrit plus rien de comparable : on ne tranche pas sur
        # une photo périmée, et la passe suivante rejouera la question.
        return await _conclure(
            fabrique,
            modification,
            Issue.REPORTEE,
            "le planning a changé depuis la relecture",
            settings=settings,
            client=client,
        )

    if modification.genre is not pull.Genre.DEPLACEE:
        return await _conclure(
            fabrique,
            modification,
            Issue.REJETEE,
            _motif_du_genre(modification.genre),
            settings=settings,
            client=client,
        )

    nouveau_debut = modification.debut
    if nouveau_debut is None:
        # `Genre.DEPLACEE` porte toujours ses deux horaires — c'est ce qui le
        # distingue d'`ILLISIBLE`. La garde est là pour le type, pas pour un
        # cas observé : sans elle, `mypy` refuserait le `Creneau` ci-dessous.
        return await _conclure(
            fabrique,
            modification,
            Issue.REPORTEE,
            "déplacement sans horaire exploitable",
            settings=settings,
            client=client,
        )

    if nouveau_debut == course.debut:
        # Le début n'a pas bougé. Deux causes, et le journal ne doit pas les
        # confondre — c'est un exploitant qui le relira pour comprendre ce
        # qu'un chauffeur a fait.
        return await _conclure(
            fabrique,
            modification,
            Issue.REJETEE,
            _motif_du_meme_debut(modification, course),
            settings=settings,
            client=client,
        )

    try:
        async with fabrique() as session:
            await _verifier(
                session,
                course,
                _creneau_de(course, nouveau_debut),
                settings,
                client,
            )
    except ServiceTrajetsIndisponibleError:
        # **Avant `DicibleError`, et l'ordre est le correctif.** OSRM muet lève
        # une erreur qui est à la fois `TrajetError` et `DicibleError` — elle se
        # dit au client quand elle survient au téléphone. Attrapée plus bas avec
        # les refus de la règle de conflit, elle faisait **rejeter** le
        # déplacement du chauffeur : une panne de service annulait sa
        # modification et remettait l'événement en place, comme si le planning
        # avait tranché. Il n'avait rien tranché du tout.
        #
        # `ItineraireIntrouvableError`, elle, reste plus bas : elle ne se
        # réparera pas d'elle-même, et la reporter ferait redemander la même
        # chose à chaque passe, indéfiniment.
        return await _conclure(
            fabrique,
            modification,
            Issue.REPORTEE,
            "le service de trajets ne répond pas",
            settings=settings,
            client=client,
        )
    except DicibleError as refus:
        # Le message est rédigé pour être lu au téléphone ; ici il part au
        # journal, où il dit à l'exploitant pourquoi le chauffeur a vu sa
        # modification annulée.
        return await _conclure(
            fabrique,
            modification,
            Issue.REJETEE,
            str(refus),
            settings=settings,
            client=client,
        )

    issue, motif = await _adopter(
        fabrique,
        course.id,
        modification.ancien_debut,
        nouveau_debut,
        settings=settings,
        client=client,
    )
    return await _conclure(
        fabrique, modification, issue, motif, settings=settings, client=client
    )


def _motif_du_meme_debut(modification: pull.Modification, course: Course) -> str:
    """Pourquoi cet événement diffère du planning alors que l'heure est la même.

    **Deux causes, et une seule vient du chauffeur.** S'il a étiré l'événement,
    la fin ne correspond plus : la durée est mesurée par OSRM et protège la
    course suivante, elle ne lui appartient pas. Mais si la fin correspond
    aussi, il n'a rien touché du tout — c'est **notre** poussée précédente qui a
    échoué avant de noter son empreinte, et la relecture redécouvre un
    événement que nous avons écrit nous-mêmes.

    Sans cette distinction, le journal accusait le chauffeur d'avoir changé une
    durée dans le cas où il n'avait rien fait, et l'exploitant qui relit une
    panne de poussée y lisait une manœuvre. Les deux issues restent un rejet —
    rien n'est adopté — et la poussée qui suit remet l'empreinte d'équerre, ce
    qui referme le cas dans les deux sens.

    C'est aussi le seul lecteur de `Modification.fin`, que `pull` remplissait
    sans que personne ne s'en serve.
    """
    if modification.fin == course.fin:
        return "l'agenda et le planning disent déjà la même heure"
    return "la durée d'une course est mesurée, pas choisie"


def _motif_du_genre(genre: pull.Genre) -> str:
    if genre is pull.Genre.SUPPRIMEE:
        return "une course ne se supprime pas depuis l'agenda"
    return "l'événement ne dit plus d'horaire exploitable"


async def _relire(
    fabrique: async_sessionmaker[AsyncSession], course_id: int
) -> Course | None:
    """La course, telle que le planning la tient à cet instant."""
    async with fabrique() as session:
        return await session.get(Course, course_id)


def _creneau_de(course: Course, debut: datetime) -> Creneau:
    """Le créneau qu'occuperait la course si l'on adoptait cet horaire.

    La durée vient du planning, jamais de l'agenda : c'est OSRM qui la mesure,
    et elle protège la course suivante du chauffeur.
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


async def _verifier(
    session: AsyncSession,
    course: Course,
    creneau: Creneau,
    settings: Settings,
    client: httpx.AsyncClient | None,
) -> None:
    """Pose les deux questions du planning, et laisse leurs refus remonter.

    **Les bornes commerciales d'abord**, la règle de conflit ensuite — le même
    ordre que `reserver` et `deplacer`, et pour la même raison : une course
    glissée dans le passé n'a pas de voisine à cette heure-là, donc aucun
    conflit à trouver. Sans `verifier_bornes`, un chauffeur pouvait faire
    remonter l'événement d'un jour sur son téléphone et le planning acceptait
    une course d'hier ; le même horaire demandé au téléphone était refusé.

    `course_ignoree` est indispensable : sans lui, la course qu'on déplace se
    déclarerait en conflit avec elle-même, et **aucun** déplacement ne serait
    jamais adopté — un rejet systématique qui aurait l'air d'une règle stricte.
    """
    verifier_bornes(creneau, maintenant(), settings)
    chauffeur = await session.get(Chauffeur, course.chauffeur_id)
    if chauffeur is None:
        raise ChauffeurInconnuError(
            f"Aucun chauffeur d'identifiant {course.chauffeur_id}."
        )
    await verifier_creneau(
        session,
        chauffeur,
        creneau,
        settings=settings,
        client=client,
        course_ignoree=course.id,
    )


async def _adopter(
    fabrique: async_sessionmaker[AsyncSession],
    course_id: int,
    ancien_debut: datetime,
    nouveau_debut: datetime,
    *,
    settings: Settings,
    client: httpx.AsyncClient | None,
) -> tuple[Issue, str]:
    """Rejoue la vérification sous le verrou, puis écrit — ou renonce.

    **La seconde passe n'est pas une précaution de style**, c'est le protocole
    que `reserver` et `deplacer` appliquent déjà. Entre la première
    vérification — qui parle à OSRM, donc qui dure — et cette écriture, une
    réservation téléphonique peut avoir pris le créneau qu'on s'apprête à
    occuper : elle a relu le planning pendant que notre course y figurait
    encore à son ancienne heure, n'y a vu aucun conflit, et a commité. Vérifier
    seulement que `debut` n'a pas bougé ne voit rien de cette course-là — elle
    est neuve, la nôtre est intacte — et les deux se chevauchent ensuite chez
    le même chauffeur, sous un index unique qui ne couvre que l'égalité stricte
    des débuts.

    La vérification rejouée ici retrouve **en général** ses durées dans le cache
    de `trajets.py`, chaud depuis la première passe, et ne fait alors que du
    SQL — c'est ce qui permet de la tenir sous un verrou où rien de lent n'a le
    droit d'entrer. Le mot « en général » est exact et pesé : une voisine
    apparue entre les deux passes, à une adresse jamais interrogée, oblige à
    mesurer un couple neuf, donc à appeler OSRM sous le verrou. `deplacer` a
    exactement la même faille, avec le même protocole ; la fermer demanderait de
    connaître d'avance les voisines de la seconde passe, ce que la concurrence
    interdit par définition. Ce qui est fermé, en revanche, c'est la
    conséquence : une panne d'OSRM à ce moment-là rend un report, pas un rejet.
    """
    try:
        async with fabrique() as session, transaction_ecriture(session):
            course = await session.get(Course, course_id)
            if course is None or course.debut != ancien_debut:
                return Issue.REPORTEE, "le planning a changé pendant l'arbitrage"
            if course.statut is not StatutCourse.PREVUE:
                return Issue.REJETEE, "la course n'est plus au planning"
            try:
                await _verifier(
                    session,
                    course,
                    _creneau_de(course, nouveau_debut),
                    settings,
                    client,
                )
            except ServiceTrajetsIndisponibleError:
                # **Le même ordre qu'en première passe, et pour la même raison.**
                # Il manquait ici : une panne d'OSRM survenue pendant cette
                # seconde vérification tombait dans le `except` ci-dessous et
                # faisait *rejeter* le déplacement. L'événement repartait à son
                # ancienne heure **avec son empreinte notée**, si bien que la
                # relecture suivante n'y voyait plus qu'un écho : la
                # modification du chauffeur était effacée pour de bon par une
                # panne transitoire. Le même 503 trente secondes plus tôt,
                # en première passe, aurait rendu un report et rejoué la
                # question au tour suivant.
                return Issue.REPORTEE, "le service de trajets ne répond pas"
            except DicibleError as refus:
                return Issue.REJETEE, str(refus)
            course.debut = nouveau_debut
    except IntegrityError as collision:
        # Le filet de dernier recours : l'index unique sur (chauffeur, début)
        # d'une course prévue. Il ne couvre que l'égalité stricte des débuts —
        # une réservation posée à la seconde près sur l'horaire visé — et c'est
        # justement le cas que la vérification rejouée peut manquer si les deux
        # transactions se croisent. Traduit en rejet : l'événement retourne à
        # sa place, et le chauffeur voit que son déplacement n'a pas pris.
        _journal.warning(
            "Google : adoption de la course %s refusée par la base (%s)",
            course_id,
            collision.orig,
        )
        return Issue.REJETEE, "ce créneau vient d'être pris"
    return Issue.ADOPTEE, "déplacement compatible avec le planning"


async def _conclure(
    fabrique: async_sessionmaker[AsyncSession],
    modification: pull.Modification,
    issue: Issue,
    motif: str,
    *,
    settings: Settings,
    client: httpx.AsyncClient | None,
) -> Arbitrage:
    """Journalise l'issue, puis remet l'agenda d'accord avec le planning.

    **Reporter, c'est ne rien faire** — et la règle se déduit de l'issue plutôt
    que de se demander à chaque appel. C'était un paramètre, et un paramètre
    s'oublie : une poussée sur un report écrirait dans l'agenda une version que
    personne n'a validée **et** noterait son empreinte, si bien que la relecture
    suivante n'y verrait plus de modification. La modification du chauffeur
    disparaîtrait sans avoir jamais été arbitrée, et le report perdrait
    exactement ce qu'il existe pour préserver.

    La poussée est faite **en attendant sa fin**, et non programmée en tâche de
    fond : l'arbitrage tourne déjà hors du temps de parole, et son résultat
    n'est complet que lorsque l'agenda le reflète. La programmer rendrait
    l'issue avant que l'événement ait bougé, et un test ne pourrait plus
    distinguer « rejeté et remis en place » de « rejeté, et l'agenda garde
    l'horaire refusé ».
    """
    _journal.info(
        "Google : course %s — %s (%s)", modification.course_id, issue.value, motif
    )
    await _tracer(fabrique, modification, issue, motif)
    if issue is not Issue.REPORTEE:
        await push.pousser_une_course(
            fabrique, modification.course_id, settings=settings, client=client
        )
    return Arbitrage(course_id=modification.course_id, issue=issue, motif=motif)


async def _tracer(
    fabrique: async_sessionmaker[AsyncSession],
    modification: pull.Modification,
    issue: Issue,
    motif: str,
) -> None:
    """Écrit l'arbitrage dans la table `journal`.

    C'est l'usage que sa docstring lui prévoyait depuis le lot 1 — « garder
    l'historique des arbitrages de synchronisation » —, et c'est le « rejet
    journalisé » que la story 6.4 demande. Les trois issues y sont écrites, pas
    seulement les rejets : une adoption silencieuse rendrait impossible de
    comprendre après coup pourquoi une course a changé d'heure sans que
    personne ne l'ait demandée au téléphone.

    Un commit ordinaire, comme pour la trace des opérations : cette écriture
    n'a rien à re-vérifier, et `transaction_ecriture` lui ferait prendre le
    verrou exclusif pour un seul INSERT.
    """
    arguments = {
        "course_id": modification.course_id,
        "chauffeur_id": modification.chauffeur_id,
        "evenement_id": modification.evenement_id,
        "genre": modification.genre.value,
        "ancien_debut": modification.ancien_debut.isoformat(),
        "debut_lu": modification.debut.isoformat() if modification.debut else None,
    }
    try:
        async with fabrique() as session:
            session.add(
                EntreeJournal(
                    operation=OPERATION,
                    arguments=json.dumps(arguments, ensure_ascii=False),
                    reponse=f"{issue.value} : {motif}",
                    succes=issue is Issue.ADOPTEE,
                    course_id=modification.course_id,
                )
            )
            await session.commit()
    except Exception:
        # La trace n'empêche pas l'arbitrage : le planning et l'agenda comptent
        # plus que son historique. L'échec part au journal applicatif — jamais
        # en silence, c'est l'exception que les conventions du dépôt tolèrent.
        _journal.exception(
            "Google : arbitrage de la course %s non tracé", modification.course_id
        )
