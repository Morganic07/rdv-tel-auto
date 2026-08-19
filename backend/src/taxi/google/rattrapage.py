"""Rejouer vers Google ce que la base sait déjà, quand le service revient.

La poussée de la story 6.2 part en tâche de fond, après que le client a
raccroché : elle ne peut plus rien refuser, et ce qui échoue s'y journalise et
s'oublie. C'est le bon compromis pendant l'appel — mais il laisse un chauffeur
avec un agenda périmé dès la première coupure, et rien ne le rattrape. C'est ce
que la story 6.5 demande : l'écriture perdue est rejouée au retour du service.

**Aucune file d'attente.** La base porte déjà tout ce qu'il faut : une course
non annulée dont l'empreinte ne décrit plus ses horaires n'a pas été poussée
dans sa version courante, une course annulée qui garde un identifiant
d'événement n'a pas été retirée. Le retard se **déduit** donc de l'état, il ne
se note nulle part. Une table de tâches en attente aurait fallu la tenir à jour
à chaque écriture, et une file désynchronisée de la base rejoue des choses
fausses — exactement ce qu'un pont ne doit pas faire.

Le rejeu ne connaît pas d'autre chemin d'écriture que celui de la poussée
ordinaire : il appelle `push.pousser_une_course`, qui est idempotente et sait
déjà retomber sur la création quand l'événement a disparu. Écrire ici un second
chemin aurait fait deux façons de poser une course chez Google, et la seconde
aurait fini par diverger.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings
from taxi.google import push
from taxi.google.erreurs import (
    AgendaIntrouvableError,
    AutorisationIncompleteError,
    AutorisationRefuseeError,
    GoogleError,
    GoogleNonConfigureError,
    ServiceGoogleIndisponibleError,
)
from taxi.models import (
    DUREE_COURSE_MAX_S,
    Chauffeur,
    Course,
    StatutCourse,
    maintenant,
)

_journal = logging.getLogger(__name__)

# Jusqu'où en arrière on va chercher une course en retard. Deux heures, comme la
# fenêtre de relecture, et pour la même raison : une course terminée il y a une
# heure est encore celle que le chauffeur a sous les yeux. Au-delà, l'événement
# manquant est un trou dans un passé que personne ne conduira — le poursuivre
# coûterait un appel à Google toutes les quarante-cinq secondes, pour toujours.
#
# Rien vers l'avant, et c'est délibéré : toute course à venir doit figurer dans
# l'agenda, et leur nombre est déjà borné par l'horizon de réservation. Une
# borne ici rendrait invisibles au rejeu les courses posées au-delà, sans que
# rien ne le dise.
FENETRE_ARRIERE = timedelta(hours=2)

# Ce qu'une passe accepte d'écrire chez Google. Ce n'est pas une règle métier :
# c'est ce qui empêche une passe de durer une demi-heure au retour d'une longue
# coupure, pendant laquelle la relecture des agendas n'aurait pas lieu. Le
# reliquat part à la passe suivante, quarante-cinq secondes plus tard, et le
# journal dit combien reste — un plafond muet se lirait comme « tout est à
# jour ».
RATTRAPAGE_MAX = 20

# Le délai en deçà duquel une course n'est pas considérée en retard. La poussée
# ordinaire vient d'être programmée et travaille peut-être encore : sans ce
# répit, le rejeu doublerait chaque écriture du planning. Ce ne serait pas faux
# — la poussée est idempotente — mais ce serait deux fois le trafic vers Google
# pour tout ce que le standard écrit, et la moitié des lignes de journal.
DELAI_GRACE_S = 60


@dataclass(frozen=True, slots=True)
class Rattrapage:
    """Ce qu'une passe de rejeu a fait, et ce qu'elle laisse derrière elle.

    Les trois listes portent des numéros de course, et se lisent ensemble : leur
    somme est ce que la passe a trouvé en retard, plafond compris. `reportees`
    n'est pas un échec — c'est du travail encore à faire, que la passe suivante
    reprendra.
    """

    rejouees: list[int]
    echouees: list[int]
    reportees: list[int]
    interrompu: bool


@dataclass(frozen=True, slots=True)
class EnRetard:
    """Une course dont l'agenda ne porte pas la version que la base tient."""

    course_id: int
    chauffeur_id: int


async def rattraper(
    fabrique: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> Rattrapage:
    """Repousse vers Google les courses dont l'agenda a manqué une écriture.

    **La portée de l'échec décide de la conduite**, et c'est tout l'intérêt d'un
    rejeu par rapport à une simple boucle de réessai :

    - Ce qui vaut pour tout le monde arrête la passe. Google muet ne répondra
      pas davantage à la course suivante, et une application que Google refuse
      — `client_secret` tourné sans être redéployé — la refusera vingt fois.
      Insister ferait vingt appels de dix secondes chacun, soit une passe de
      trois minutes pendant laquelle la relecture des agendas n'a pas lieu. Ce
      qui reste part au tour suivant, quarante-cinq secondes plus tard.
    - Ce qui vaut pour un chauffeur l'écarte, lui seul. Autorisation retirée,
      agenda supprimé, jeton jamais donné : ses autres courses échoueraient à
      l'identique, et celles des autres chauffeurs n'ont aucune raison d'en
      pâtir. **L'écart ne dure qu'une passe**, et c'est voulu : le chauffeur qui
      repasse par le lien d'autorisation est repris au tour suivant, sans qu'on
      redémarre quoi que ce soit. Le prix en est une requête refusée par passe
      et par chauffeur brouillé tant que personne ne le relance — observé, un
      401 toutes les quarante-cinq secondes, à comparer au quota quotidien de
      Google, qui se compte en centaines de milliers.
    - Le reste est compté et la course suivante est tentée. Aucun chemin connu
      n'y mène aujourd'hui — les deux cas ci-dessus couvrent tout ce que le pont
      sait lever —, et c'est précisément à quoi sert ce filet : la promesse
      tenue à `synchronisation.une_passe` est que le rejeu ne lève **rien**. Un
      membre ajouté un jour à la famille `GoogleError` y tombera, où il coûtera
      une course, plutôt que de faire sauter la relecture de tous les agendas.
    """
    en_retard = await courses_en_retard(fabrique)
    a_tenter, au_dela = en_retard[:RATTRAPAGE_MAX], en_retard[RATTRAPAGE_MAX:]
    rejouees: list[int] = []
    echouees: list[int] = []
    ecartes: set[int] = set()
    interrompu = False
    reste: list[EnRetard] = []

    for rang, retard in enumerate(a_tenter):
        if retard.chauffeur_id in ecartes:
            reste.append(retard)
            continue
        try:
            poussee = await push.pousser_une_course(
                fabrique, retard.course_id, settings=settings, client=client
            )
        except (ServiceGoogleIndisponibleError, GoogleNonConfigureError) as panne:
            _journal.warning(
                "Google : rejeu interrompu à la course %s (%s)",
                retard.course_id,
                panne,
            )
            interrompu = True
            reste.extend(a_tenter[rang:])
            break
        except (
            AutorisationRefuseeError,
            AutorisationIncompleteError,
            AgendaIntrouvableError,
        ) as echec:
            _journal.warning(
                "Google : chauffeur %s écarté du rejeu de cette passe (%s)",
                retard.chauffeur_id,
                echec,
            )
            ecartes.add(retard.chauffeur_id)
            reste.append(retard)
            continue
        except GoogleError as echec:
            _journal.warning(
                "Google : course %s non rejouée (%s)", retard.course_id, echec
            )
            echouees.append(retard.course_id)
            continue

        if poussee is None:
            # `pousser_une_course` ne rend `None` que lorsqu'il n'y a rien à
            # écrire, et le tri ci-dessous a déjà exclu trois de ses quatre
            # causes : chauffeur sans agenda, annulation sans événement, et
            # course disparue — le dépôt n'en supprime aucune. Reste
            # l'autorisation jamais donnée, qui vaut pour **toutes** les courses
            # de ce chauffeur : l'écarter évite de redemander son jeton absent
            # une fois par course et par passe. Si une quatrième cause
            # apparaissait un jour, elle coûterait une passe à ce chauffeur,
            # jamais davantage — la suivante repart de zéro.
            _journal.info(
                "Google : rien à écrire pour la course %s, chauffeur %s écarté "
                "de cette passe",
                retard.course_id,
                retard.chauffeur_id,
            )
            ecartes.add(retard.chauffeur_id)
            reste.append(retard)
            continue
        rejouees.append(retard.course_id)

    reportees = [retard.course_id for retard in (*reste, *au_dela)]
    _journaliser(rejouees, echouees, reportees, plafonnees=len(au_dela))
    return Rattrapage(
        rejouees=rejouees,
        echouees=echouees,
        reportees=reportees,
        interrompu=interrompu,
    )


async def courses_en_retard(
    fabrique: async_sessionmaker[AsyncSession],
) -> list[EnRetard]:
    """Les courses dont l'agenda du chauffeur ne porte pas la version courante.

    Le tri du retard se fait ici, en deux temps. SQL écarte ce qui ne peut pas
    l'être — chauffeur sans agenda, course écrite à l'instant —, puis Python
    tranche sur ce qu'une clause `WHERE` ne sait pas dire.

    **La fenêtre porte sur la fin de la course, pas sur son début**, et c'est ce
    que fait déjà la relecture sans le laisser voir : le `timeMin` qu'elle envoie
    à Google y borne la fin des événements. Une course longue commencée il y a
    trois heures et qui roule encore est donc relue par l'une ; elle doit l'être
    par l'autre, sans quoi le chauffeur la voit à la mauvaise heure sur son
    téléphone et rien ne la remet en place. SQL ne sait pas additionner `debut`
    et `duree_trajet_s` sans passer par le dialecte, d'où la borne large ici et
    la comparaison exacte plus bas : au pire une journée de courses de plus à
    parcourir, jamais une de moins.

    Les plus proches d'abord : un chauffeur a besoin de la course de ce matin
    avant celle de la semaine prochaine, et c'est aussi l'ordre dans lequel le
    plafond doit mordre.
    """
    instant = maintenant()
    plancher = instant - FENETRE_ARRIERE
    async with fabrique() as session:
        courses = (
            await session.scalars(
                select(Course)
                .join(Chauffeur, Chauffeur.id == Course.chauffeur_id)
                .where(
                    Chauffeur.calendrier_google.is_not(None),
                    Chauffeur.calendrier_google != "",
                    Course.debut >= plancher - timedelta(seconds=DUREE_COURSE_MAX_S),
                    Course.maj_le <= instant - timedelta(seconds=DELAI_GRACE_S),
                    Course.statut != StatutCourse.TERMINEE,
                )
                .order_by(Course.debut)
            )
        ).all()
        return [
            EnRetard(course_id=course.id, chauffeur_id=course.chauffeur_id)
            for course in courses
            if course.fin >= plancher and _est_en_retard(course)
        ]


def _est_en_retard(course: Course) -> bool:
    """L'agenda porte-t-il autre chose que ce que la base tient pour vrai ?

    Une course annulée doit avoir perdu son événement, et la poussée efface
    l'identifiant en même temps qu'elle le retire de l'agenda : tant qu'il est
    là, le chauffeur voit une course que personne ne conduira.

    Le test est celui de la poussée — `if not evenement_id` —, et pas un `is not
    None` qui lui ressemble. Les deux ne se séparent que sur la chaîne vide, mais
    ils se séparent au pire endroit : le rejeu déclarerait la course en retard,
    la poussée n'aurait rien à retirer et rendrait `None`, et ce `None` écarte le
    chauffeur — toutes ses courses reportées, à chaque passe, sans qu'aucune
    ligne ne dise pourquoi.

    Une course prévue doit porter l'empreinte de ses horaires courants. Jamais
    poussée, elle n'en a aucune ; poussée puis déplacée sans que Google réponde,
    elle porte celle de l'ancienne version. Les deux se disent de la même façon,
    et c'est ce qui permet de se passer d'une file d'attente.
    """
    if course.statut is StatutCourse.ANNULEE:
        return bool(course.evenement_google)
    return course.empreinte_google != push.empreinte_de(course.debut, course.fin)


def _journaliser(
    rejouees: list[int], echouees: list[int], reportees: list[int], *, plafonnees: int
) -> None:
    """Une ligne par passe, et seulement si elle a trouvé quelque chose.

    Le plafond y figure nommément : sans lui, une passe qui écrit vingt courses
    sur deux cents se lit exactement comme une passe qui a tout rattrapé.
    """
    if not (rejouees or echouees or reportees):
        return
    _journal.info(
        "Google : rejeu — %d course(s) repoussée(s), %d en échec, %d reportée(s)%s",
        len(rejouees),
        len(echouees),
        len(reportees),
        f", dont {plafonnees} au-delà du plafond de {RATTRAPAGE_MAX}"
        if plafonnees
        else "",
    )
