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

Elle vit ici et nulle part ailleurs. `operations.py` l'appelle sans la
réécrire, et `api.py` comme le pont Google feront de même quand ils viendront.
Une deuxième implémentation, fût-elle identique le jour où on l'écrit, divergera.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.config import Settings, get_settings
from taxi.erreurs import DicibleError
from taxi.models import DUREE_COURSE_MAX_S, Chauffeur, Course, StatutCourse
from taxi.trajets import DUREE_MAX_S, Point, duree_trajet

# De combien reculer la lecture du planning, marge non comprise.
#
# La requête filtre sur le DÉBUT des courses, mais une voisine ne contraint pas
# le créneau par son début : elle le contraint par sa fin, plus le trajet pour
# venir. Reculer de la seule durée maximale d'une course suffisait à écarter tout
# chevauchement — c'est ce que faisait la première version, et son raisonnement
# était juste pour cette branche-là seulement. Il laissait passer l'autre : une
# course commencée il y a plus d'une journée peut finir juste avant le créneau,
# être la voisine immédiate, et le rendre intenable.
#
# Mesuré avant correction : une course de 23 h commencée 25 h plus tôt, terminée
# deux heures avant le créneau, à trois heures de route — acceptée, sans un seul
# appel à OSRM.
#
# Les deux bornes s'additionnent donc : la course la plus longue que la table
# autorise, plus le repositionnement le plus long qu'OSRM puisse rendre.
PORTEE_LECTURE = timedelta(seconds=DUREE_COURSE_MAX_S + DUREE_MAX_S)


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
        # La colonne est un entier de secondes : une demi-seconde s'y écrit zéro,
        # que la contrainte `duree_trajet_positive` refuse. Sans cette borne, le
        # créneau était vérifié puis rejeté à l'écriture — le même « le client a
        # entendu c'est bon entre-temps » que la borne haute évite plus bas.
        if self.duree < timedelta(seconds=1):
            raise ValueError(f"durée de course inférieure à la seconde : {self.duree}")
        # La table refuse au-delà, et le refus y prend la forme d'une erreur
        # d'intégrité — celle que le commentaire de `DUREE_COURSE_MAX_S` dit
        # vouloir éviter. Le créneau vérifié puis refusé à l'écriture est le pire
        # des deux mondes : le client a entendu « c'est bon » entre-temps.
        if self.duree > timedelta(seconds=DUREE_COURSE_MAX_S):
            raise ValueError(f"durée de course au-delà du maximum admis : {self.duree}")
        if self.debut.tzinfo is None:
            raise ValueError(
                f"instant naïf refusé : {self.debut!r} ; "
                "fournir un datetime avec fuseau"
            )

    @property
    def fin(self) -> datetime:
        """Instant d'arrivée à destination, repositionnement non compris."""
        return self.debut + self.duree


class ChauffeurIndisponibleError(DicibleError):
    """Le chauffeur ne prend pas de course, quel que soit le créneau.

    Distincte du conflit : aucun décalage n'y changera rien, et il n'y a pas de
    course en cause à nommer. Sans elle, `actif` était une colonne qui mentait —
    déclarée pour retirer un chauffeur du service, lue nulle part, donc un
    chauffeur désactivé restait réservable.
    """


class ConflitCreneauError(DicibleError):
    """Le créneau demandé n'est pas tenable pour ce chauffeur.

    Le message est rédigé pour être lu à voix haute au client : il nomme le
    chauffeur, la course qui bloque et le temps qui manque. `deplacer` le laisse
    traverser tel quel — c'est lui que l'agent lit. `course_id` et `manque`
    restent pour l'appelant qui voudrait en faire autre chose qu'une phrase :
    proposer un décalage du temps manquant, ou désigner la course en cause. Les
    relire dans le message serait analyser ce qu'on vient d'écrire.

    `manque` vaut `None` sur un chevauchement, et jamais zéro : un recouvrement
    ne se répare pas en décalant du temps manquant, puisqu'il n'en manque pas.
    Encoder ce cas par `timedelta()` le rendait indistinguable de « il manque
    zéro seconde », et `deplacer` aurait proposé un décalage nul.
    """

    def __init__(
        self, message: str, *, course_id: int, manque: timedelta | None
    ) -> None:
        # L'invariant que le paragraphe ci-dessus énonce, tenu ici plutôt que
        # laissé à la bonne volonté des trois sites d'appel. Il a un bug nommé en
        # aval — « `deplacer` aurait proposé un décalage nul » —, et `manque` est
        # calculé par une soustraction d'instants : rien ne garantit sa stricte
        # positivité si les gardes en amont évoluent. `Creneau` applique déjà la
        # même discipline à sa durée.
        if manque is not None and manque <= timedelta():
            raise ValueError(f"temps manquant nul ou négatif : {manque}")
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

    Lève `ConflitCreneauError` sinon, avec un motif dicible au téléphone, ou
    `ChauffeurIndisponibleError` si le chauffeur ne prend pas de course du tout.
    Toute erreur d'OSRM traverse telle quelle : sans durée de repositionnement,
    la règle ne peut pas conclure, et accepter le créneau « par défaut » poserait
    une course que personne ne peut assurer.

    Ces trois-là sont des refus, et l'agent vocal les lit au client. Une
    `ValueError` en revanche — chauffeur sans identifiant ici, durée ou instant
    invalides à la construction du `Creneau` — est une faute de programmation :
    elle n'est pas rattrapée par l'agent, et ne doit jamais atteindre le
    téléphone. Le contrat est donc : `ConflitCreneauError` et ses voisines se
    disent, `ValueError` se corrige.

    Cette frontière se déduit désormais de la classe : ce qui dérive de
    `DicibleError` se dit, le reste se corrige. Un appelant n'a plus à connaître
    la liste — c'est tout l'objet de `taxi/erreurs.py`.

    Le cas qui faisait exception y est rangé du bon côté :
    `DemandeTrajetInvalideError`, levée en reconstruisant un `Point` depuis une
    course en base, est une `TrajetError` sans être dicible — son message nomme
    une coordonnée, à propos d'une course qui n'est pas celle du client au
    téléphone. Elle signale une donnée corrompue, pas un refus métier. Les
    `CheckConstraint` sur les colonnes ferment ce chemin-ci sur une base créée
    après leur ajout ; sur une base antérieure, faute de migrations, non.

    `course_ignoree` sert au déplacement : la course qu'on décale ne doit pas se
    déclarer en conflit avec elle-même.

    **Ce que l'appelant doit tenir.** Cette fonction lit le planning, elle
    n'écrit rien et ne verrouille rien. Vérifier puis écrire en deux temps
    laisse passer deux appels simultanés sur le même créneau : chacun vérifie,
    chacun trouve libre, chacun écrit. Les deux courses sont alors « vérifiées »
    et le planning est faux, sans qu'aucune ligne ne mente prise isolément.

    La parade se joue en **deux passes**, et pas en une :

    1. hors transaction, appeler `verifier_creneau`. C'est la passe qui parle à
       OSRM — jusqu'à deux appels de cinq secondes — et qui refuse tôt, avant
       d'avoir pris quoi que ce soit ;
    2. dans `db.transaction_ecriture`, sur une session vierge, relire le
       chauffeur, rappeler `verifier_creneau`, puis écrire. Cette seconde passe
       retrouve les durées dans le cache de `trajets.py` : elle ne fait plus que
       des lectures SQL, et le verrou n'est tenu que le temps de celles-ci.

    Tout tenir dans une seule passe verrouillée serait plus simple et ne marche
    pas : le verrou est exclusif et `busy_timeout` vaut cinq secondes, donc un
    appel réseau à l'intérieur fait expirer le concurrent sur un
    `OperationalError: database is locked` — ni un conflit, ni une erreur
    métier, une trace technique lue au client. Mesuré.

    L'index unique partiel `ux_course_chauffeur_debut_prevue` rattrape ce qui
    passerait quand même, mais il ne couvre que deux courses commençant à la
    même seconde : il ne remplace pas la transaction, il en limite les dégâts.
    """
    # Un chauffeur jamais persisté porte un identifiant nul, et `chauffeur_id =
    # NULL` ne rapproche aucune ligne en SQL : le planning paraîtrait vide et
    # tout créneau serait accepté. Vérifié — c'est passé en silence.
    if chauffeur.id is None:
        raise ValueError(
            f"chauffeur sans identifiant : {chauffeur.nom!r} n'est pas en base"
        )

    # Un chauffeur retiré du service ne tient aucun créneau. La colonne existait
    # pour ça — « un chauffeur qui porte des courses ne se supprime pas, il se
    # désactive » — et personne ne la lisait : il restait réservable. C'est la
    # dernière barrière, `chercher_disponibilite` ne devant pas le proposer.
    if not chauffeur.actif:
        raise ChauffeurIndisponibleError(
            f"{chauffeur.nom} ne prend pas de course en ce moment."
        )

    reglages = settings or get_settings()
    marge = reglages.marge_repositionnement
    fuseau = reglages.fuseau_compagnie

    voisines = await _courses_voisines(
        session, chauffeur, creneau, marge, course_ignoree
    )

    # Le chevauchement se traite en premier, et pour toutes les voisines : une
    # course qui recouvre le créneau n'a pas de « temps qui manque » à annoncer,
    # et la traiter comme un défaut de marge donnerait une phrase absurde.
    for course in voisines:
        if course.debut < creneau.fin and creneau.debut < course.fin:
            raise ConflitCreneauError(
                f"{chauffeur.nom} conduit déjà un client "
                f"de {heure_parlee(course.debut, fuseau)} "
                f"à {heure_parlee(course.fin, fuseau)}.",
                course_id=course.id,
                manque=None,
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
                f"à {heure_parlee(precedente.fin, fuseau)} et ne peut pas être "
                f"sur place avant "
                f"{heure_parlee(_minute_atteignable(disponible_a), fuseau)} : "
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
                f"à {heure_parlee(suivante.debut, fuseau)}, "
                f"il lui manque {_minutes_parlees(manque)}.",
                course_id=suivante.id,
                manque=manque,
            )


async def _courses_voisines(
    session: AsyncSession,
    chauffeur: Chauffeur,
    creneau: Creneau,
    marge: timedelta,
    course_ignoree: int | None,
) -> list[Course]:
    """Courses du chauffeur susceptibles de contraindre ce créneau.

    Les annulées et les terminées sont hors sujet : une course annulée rend son
    créneau, c'est tout l'objet de l'opération.

    La marge entre dans la portée et n'est donc pas figée dans une constante :
    elle se règle par l'environnement, sans borne haute, et une marge plus large
    que la portée écarterait de la lecture des courses qu'elle rend justement
    bloquantes.
    """
    portee = PORTEE_LECTURE + marge
    requete = (
        select(Course)
        .where(
            Course.chauffeur_id == chauffeur.id,
            Course.statut == StatutCourse.PREVUE,
            Course.debut >= creneau.debut - portee,
            Course.debut <= creneau.fin + portee,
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


def heure_parlee(instant: datetime, fuseau: ZoneInfo) -> str:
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


def _minute_atteignable(instant: datetime) -> datetime:
    """Première minute pleine à partir de laquelle l'instant est atteint.

    Même correctif que `_minutes_parlees`, sur l'heure au lieu de la durée, et
    pour la même raison — celle-là avait été manquée. `heure_parlee` tronque les
    secondes : un chauffeur disponible à 16 h 48 mn 23 s s'annonçait « pas avant
    16 h 48 », et demander 16 h 48 se faisait refuser. **Mesuré le 11 août 2026
    contre le vrai backend** : « ne peut pas être sur place avant 16 h 48 », puis
    la demande à 16 h 48 rendue avec « il lui manque 1 minute ». Le second refus
    était provoqué par la phrase du premier.

    Cela compte depuis la story 4.5 : le prompt du retard dit à l'agent de
    proposer l'heure que le motif nomme. Il faut donc que cette heure-là ne soit
    plus refusée **par l'obstacle que le motif nomme**, et c'est tout ce que
    cette fonction garantit — le premier jet de cette docstring promettait
    qu'elle serait « acceptée », ce qui est faux. Un chauffeur serré entre deux
    courses la refuse encore, cette fois au titre de la **suivante** :
    `test_l_heure_que_le_refus_nomme_ne_promet_que_de_lever_son_obstacle` en
    tient le contre-exemple, où l'intervalle tenable est vide. Ce qui change pour
    l'agent est qu'un second refus de forme différente lui dit « pas de place »
    au lieu de lui faire rejouer le même mur.

    L'arrondi va vers le haut, jamais vers le bas : annoncer une minute plus
    tard que la vérité coûte au pire cinquante-neuf secondes d'attente, annoncer
    une minute plus tôt coûte un appel de plus au client. Et il ne porte que sur
    la phrase — la comparaison qui décide, elle, reste à la seconde.
    """
    if instant.second == 0 and instant.microsecond == 0:
        return instant
    return (instant + timedelta(minutes=1)).replace(second=0, microsecond=0)


def _minutes_parlees(duree: timedelta) -> str:
    """Temps manquant, arrondi à la minute supérieure.

    Arrondi vers le haut : annoncer les 6 minutes d'un manque de 6 min 30 ferait
    proposer un décalage qui ne suffit pas, et le refus tomberait une deuxième
    fois sur le même client.
    """
    minutes = max(1, math.ceil(duree.total_seconds() / 60))
    return "1 minute" if minutes == 1 else f"{minutes} minutes"
