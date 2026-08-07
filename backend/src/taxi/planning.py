"""Règle de conflit : ce qui rend un créneau tenable pour un chauffeur.

Une course n'occupe pas seulement le temps du trajet. Le chauffeur qui dépose un
client à un endroit doit ensuite rejoindre le départ de la course suivante, et
cette course-là ne commence pas à la seconde où il se gare. L'occupation réelle
va donc de la prise en charge jusqu'à l'arrivée, plus le repositionnement, plus
un tampon — la marge de `MARGE_REPOSITIONNEMENT_MIN`.

Sans ce calcul, le planning accepterait deux courses qui ne se chevauchent pas à
l'horloge et qu'aucun chauffeur ne peut enchaîner. C'est la seule règle du
projet dont une erreur ne se voit pas en test unitaire mais sur le trottoir, un
client qui attend.

Elle vit ici et nulle part ailleurs. `operations.py`, `api.py` et le pont Google
n'existent pas encore ; quand ils viendront, ils appelleront `verifier_creneau`
sans la réécrire. Une deuxième implémentation, fût-elle identique le jour où on
l'écrit, divergera.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.config import Settings, get_settings
from taxi.models import DUREE_COURSE_MAX_S, Chauffeur, Course, StatutCourse
from taxi.trajets import Point, duree_trajet

# Une course qui commence plus tôt que cela ne peut pas déborder sur le créneau
# demandé : inutile de charger le planning entier pour en vérifier un seul. La
# fenêtre ne tient que parce que la table borne la durée d'une course — c'est une
# contrainte de la base, pas une supposition sur les données.
FENETRE_LECTURE = timedelta(seconds=DUREE_COURSE_MAX_S)


@dataclass(frozen=True, slots=True)
class Creneau:
    """Une course envisagée : quand elle commence, combien elle dure, et où.

    Les deux points servent au repositionnement — c'est la destination de la
    course d'avant qui détermine le temps pour venir, et le départ de la course
    d'après le temps pour repartir.
    """

    debut: datetime
    duree: timedelta
    depart: Point
    destination: Point

    def __post_init__(self) -> None:
        # Une durée nulle ou négative donne une fin antérieure au début : plus
        # rien ne chevauche ce créneau, et la règle l'accepte partout. Vérifié :
        # un créneau de -30 minutes passait sans un mot.
        if self.duree <= timedelta():
            raise ValueError(f"durée de course nulle ou négative : {self.duree}")
        if self.debut.tzinfo is None:
            raise ValueError(
                f"instant naïf refusé : {self.debut!r} ; "
                "fournir un datetime avec fuseau"
            )

    @property
    def fin(self) -> datetime:
        """Instant d'arrivée à destination, repositionnement non compris."""
        return self.debut + self.duree


class ConflitCreneauError(RuntimeError):
    """Le créneau demandé n'est pas tenable pour ce chauffeur.

    Le message est rédigé pour être lu à voix haute au client : il nomme le
    chauffeur, la course qui bloque et le temps qui manque. `course_id` et
    `manque` sont là pour l'appelant — `deplacer` proposera une alternative à
    partir du temps manquant, il ne va pas le relire dans une phrase.
    """

    def __init__(self, message: str, *, course_id: int, manque: timedelta) -> None:
        super().__init__(message)
        self.course_id = course_id
        self.manque = manque


async def verifier_creneau(
    session: AsyncSession,
    chauffeur: Chauffeur,
    creneau: Creneau,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    course_ignoree: int | None = None,
) -> None:
    """Vérifie qu'un chauffeur peut tenir ce créneau. Ne rend rien s'il le peut.

    Lève `ConflitCreneauError` sinon, avec un motif dicible au téléphone. Toute
    erreur d'OSRM traverse telle quelle : sans durée de repositionnement, la
    règle ne peut pas conclure, et accepter le créneau « par défaut » poserait
    une course que personne ne peut assurer.

    `course_ignoree` sert au déplacement : la course qu'on décale ne doit pas se
    déclarer en conflit avec elle-même.
    """
    # Un chauffeur jamais persisté porte un identifiant nul, et `chauffeur_id =
    # NULL` ne rapproche aucune ligne en SQL : le planning paraîtrait vide et
    # tout créneau serait accepté. Vérifié — c'est passé en silence.
    if chauffeur.id is None:
        raise ValueError(
            f"chauffeur sans identifiant : {chauffeur.nom!r} n'est pas en base"
        )

    reglages = settings or get_settings()
    marge = reglages.marge_repositionnement
    fuseau = reglages.fuseau_compagnie

    voisines = await _courses_voisines(session, chauffeur, creneau, course_ignoree)

    # Le chevauchement se traite en premier, et pour toutes les voisines : une
    # course qui recouvre le créneau n'a pas de « temps qui manque » à annoncer,
    # et la traiter comme un défaut de marge donnerait une phrase absurde.
    for course in voisines:
        if course.debut < creneau.fin and creneau.debut < course.fin:
            raise ConflitCreneauError(
                f"{chauffeur.nom} conduit déjà un client "
                f"de {_heure_parlee(course.debut, fuseau)} "
                f"à {_heure_parlee(course.fin, fuseau)}.",
                course_id=course.id,
                manque=timedelta(),
            )

    # Aucun chevauchement : chaque voisine est soit entièrement avant, soit
    # entièrement après. Seules les deux plus proches contraignent le créneau —
    # celles d'encore avant ou d'encore après sont tenues par leur propre
    # voisine, pas par celle-ci. Deux appels à OSRM au maximum, et le client
    # patiente au téléphone pendant ce temps-là.
    precedente = max(
        (course for course in voisines if course.fin <= creneau.debut),
        key=lambda course: course.fin,
        default=None,
    )
    if precedente is not None:
        retour = await duree_trajet(
            _destination(precedente),
            creneau.depart,
            settings=reglages,
            client=client,
        )
        disponible_a = precedente.fin + retour + marge
        if disponible_a > creneau.debut:
            manque = disponible_a - creneau.debut
            raise ConflitCreneauError(
                f"{chauffeur.nom} termine une course "
                f"à {_heure_parlee(precedente.fin, fuseau)} et ne peut pas être "
                f"sur place avant {_heure_parlee(disponible_a, fuseau)} : "
                f"il lui manque {_minutes_parlees(manque)}.",
                course_id=precedente.id,
                manque=manque,
            )

    suivante = min(
        (course for course in voisines if course.debut >= creneau.fin),
        key=lambda course: course.debut,
        default=None,
    )
    if suivante is not None:
        aller = await duree_trajet(
            creneau.destination,
            _depart(suivante),
            settings=reglages,
            client=client,
        )
        pret_a = creneau.fin + aller + marge
        if pret_a > suivante.debut:
            manque = pret_a - suivante.debut
            raise ConflitCreneauError(
                f"{chauffeur.nom} doit prendre en charge un autre client "
                f"à {_heure_parlee(suivante.debut, fuseau)}, "
                f"il lui manque {_minutes_parlees(manque)}.",
                course_id=suivante.id,
                manque=manque,
            )


async def _courses_voisines(
    session: AsyncSession,
    chauffeur: Chauffeur,
    creneau: Creneau,
    course_ignoree: int | None,
) -> list[Course]:
    """Courses du chauffeur susceptibles de contraindre ce créneau.

    Les annulées et les terminées sont hors sujet : une course annulée rend son
    créneau, c'est tout l'objet de l'opération.
    """
    requete = (
        select(Course)
        .where(
            Course.chauffeur_id == chauffeur.id,
            Course.statut == StatutCourse.PREVUE,
            Course.debut >= creneau.debut - FENETRE_LECTURE,
            Course.debut <= creneau.fin + FENETRE_LECTURE,
        )
        .order_by(Course.debut)
    )
    if course_ignoree is not None:
        requete = requete.where(Course.id != course_ignoree)
    return list((await session.scalars(requete)).all())


def _depart(course: Course) -> Point:
    return Point(latitude=course.depart_latitude, longitude=course.depart_longitude)


def _destination(course: Course) -> Point:
    return Point(
        latitude=course.destination_latitude, longitude=course.destination_longitude
    )


def _heure_parlee(instant: datetime, fuseau: ZoneInfo) -> str:
    """Heure locale telle qu'on la dit — c'est la frontière, les instants sont en UTC.

    « 15 heures » et non « 15 h 00 » : la phrase est lue à voix haute, et un
    zéro prononcé sonne comme un horaire de gare. Minuit et une heure ont leurs
    formes à eux : la compagnie roule 24 h sur 24, et « 0 heures » comme
    « 1 heures » s'entendent tous les deux, l'un absurde et l'autre fautif.
    """
    locale = instant.astimezone(fuseau)
    if locale.minute != 0:
        return f"{locale.hour} h {locale.minute:02d}"
    match locale.hour:
        case 0:
            return "minuit"
        case 1:
            return "1 heure"
        case 12:
            return "midi"
        case _:
            return f"{locale.hour} heures"


def _minutes_parlees(duree: timedelta) -> str:
    """Temps manquant, arrondi à la minute supérieure.

    Arrondi vers le haut : annoncer les 6 minutes d'un manque de 6 min 30 ferait
    proposer un décalage qui ne suffit pas, et le refus tomberait une deuxième
    fois sur le même client.
    """
    minutes = max(1, math.ceil(duree.total_seconds() / 60))
    return "1 minute" if minutes == 1 else f"{minutes} minutes"
