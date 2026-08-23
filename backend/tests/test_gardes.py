"""Les gardes qu'aucun test ne cassait — story 7.7.

La story recense les gardes du dépôt qu'aucune mutation ne pouvait tuer, et les
partage en deux. Celles qui ne sont **pas** testables portent chacune leur motif
dans `AVANCEMENT.md`, et ne sont pas recopiées ici : deux exemplaires d'une même
liste divergent, et une liste incomplète qu'on croit exhaustive est pire que pas
de liste du tout.

Ce fichier tient les quatre qui, elles, se laissent éprouver. Les trois
premières le sont par une **valeur écrite en clair** plutôt que par la constante
qu'elles surveillent : c'est toute la différence entre un test qui fige une
valeur et un test qui suit la mutation. Écrire
`DISTANCE_RATTACHEMENT_MAX_M + 500` glisserait avec le seuil et resterait vert
quel que soit son réglage — précisément le trou que la story nomme.

Tous les nombres qui figurent ici ont été relevés à l'exécution avant d'être
écrits : 2 001 m est refusé et 2 000 m accepté, « 2 h 30 » est dit deux fois
pour deux instants différents, le planning saturé coûte vingt-huit appels, et un
vrai verrou occupé rend la main en 0,21 s. Aucun n'est déduit.
"""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

# Repris plutôt que recopiés, comme le reste de la suite le fait déjà :
# `test_trajets` porte les deux points et le gabarit de réponse d'OSRM, et
# `test_api` décrit le même service. Deux copies divergeraient au premier
# réglage changé — et ce fichier-ci reproche justement à une liste d'exister
# en double.
from test_api import DEBUT_ROUTE, reglages
from test_trajets import BASTILLE, GARE_DE_LYON, itineraire

from taxi import operations
from taxi.db import creer_sessionmaker
from taxi.models import Chauffeur, Client, Course, StatutCourse
from taxi.operations import TropDeDemandesError
from taxi.planning import heure_parlee
from taxi.trajets import ItineraireIntrouvableError, duree_trajet

PARIS = ZoneInfo("Europe/Paris")


# --- Le seuil de rattachement, entre 2 km et 900 km ---------------------------


@pytest.mark.parametrize("metres", [2500.0, 2001.0])
@pytest.mark.parametrize("role", ["depart", "destination"])
@respx.mock
async def test_un_rattachement_au_dessus_de_la_borne_est_refuse(
    role: str, metres: float
) -> None:
    """La borne du rattachement, éprouvée près d'elle et non à 5 000 km.

    Le seul test qui la tenait employait 5 535 km — Paris - New York, mesuré sur
    le vrai OSRM. Entre 2 km et 900 km, rien : porter
    `DISTANCE_RATTACHEMENT_MAX_M` à 100 000 laissait la suite entière verte, et
    la garde ne protégeait donc plus que d'une adresse sur un autre continent.

    **Les distances sont écrites en clair, et c'est le sujet du test.** Un
    `DISTANCE_RATTACHEMENT_MAX_M + 500` suivrait la constante : porté à 100 km,
    le test demanderait 100,5 km, obtiendrait son refus, et resterait vert sur
    une garde devenue inutile. Le littéral est ce qui rend la mutation mortelle.

    **Deux distances, parce qu'une seule laisse l'encadrement lâche.** 2 500 m
    est celle que la story demande ; face aux 1 900 m acceptés plus bas, elle
    laisse six cents mètres de jeu. Mesuré en portant la constante à 2 400 : les
    deux tests restaient verts. 2 001 m serre la borne, et avec les 2 000 m
    acceptés elle est tenue au mètre.

    Deux kilomètres et demi, ce n'est pas un autre continent : c'est une adresse
    dictée dans la bonne ville et rattachée au périphérique, ou un point tombé
    au milieu d'un parc. Le taxi irait au bord de la route la plus proche, et le
    client n'y serait pas.
    """
    rattachements = (metres, 89.0) if role == "depart" else (36.0, metres)
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(rattachements=rattachements))
    )

    with pytest.raises(ItineraireIntrouvableError) as leve:
        await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    attendu = "du départ" if role == "depart" else "de la destination"
    assert attendu in str(leve.value), leve.value


@pytest.mark.parametrize("metres", [1900.0, 2000.0])
@respx.mock
async def test_un_rattachement_jusqu_a_la_borne_passe(metres: float) -> None:
    """L'autre moitié, sans laquelle la précédente ne prouve rien.

    Un test qui ne montre que des refus est satisfait par un code qui refuse
    tout. Ces deux distances doivent passer : c'est ce qui dit que la
    comparaison est un seuil et non une interdiction.

    2 000 m est la borne elle-même, et elle est **acceptée** : la comparaison est
    `distance > DISTANCE_RATTACHEMENT_MAX_M`, donc la valeur du seuil est le
    dernier rattachement encore toléré. Avec 2 001 m refusé juste au-dessus, les
    deux littéraux tiennent la borne au mètre — la déplacer d'un seul fait
    tomber l'un des deux.
    """
    respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(
            200, json=itineraire(rattachements=(metres, metres))
        )
    )

    duree = await duree_trajet(BASTILLE, GARE_DE_LYON, settings=reglages())

    assert duree == timedelta(seconds=420)


# --- L'heure ambiguë du changement d'heure ------------------------------------


def test_l_heure_du_changement_d_heure_se_dit_pareil_deux_fois() -> None:
    """`heure_parlee` est le seul chemin de `planning.py` qui convertit un fuseau.

    Le 25 octobre 2026, Paris repasse à l'heure d'hiver à 3 h locales. Deux
    instants UTC distincts d'une heure tombent alors sur la même heure locale, et
    la fonction dit la même phrase pour les deux :

        00 h 30 UTC → 02 h 30 CEST (+02:00) → « 2 h 30 »
        01 h 30 UTC → 02 h 30 CET  (+01:00) → « 2 h 30 »

    **Ce n'est pas un défaut, et le test n'est pas là pour le corriger.** Une
    phrase dite au téléphone n'a pas à porter un décalage horaire : personne ne
    dit « deux heures trente, heure d'été d'Europe centrale ». Ce qui compte est
    que les instants, eux, restent distincts en base — ils le sont, tout est
    stocké en UTC —, et que cette ambiguïté-là soit **connue** plutôt que
    découverte un dimanche d'octobre par un client qui s'entend proposer deux
    fois le même créneau.

    Le test fige donc les deux phrases. Le jour où quelqu'un croira bien faire en
    ajoutant le fuseau, ou en désambiguïsant par un « heure d'hiver », il tombera
    ici et lira pourquoi la réponse était voulue.
    """
    ete = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    hiver = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)

    # Le montage d'abord : les deux instants sont bien de part et d'autre de la
    # bascule, sans quoi le test dirait « la même heure donne la même phrase ».
    assert ete.astimezone(PARIS).utcoffset() == timedelta(hours=2)
    assert hiver.astimezone(PARIS).utcoffset() == timedelta(hours=1)
    assert ete != hiver

    assert heure_parlee(ete, PARIS) == "2 h 30"
    assert heure_parlee(hiver, PARIS) == "2 h 30"


@pytest.mark.parametrize(
    ("heure_utc", "dite"),
    [
        (datetime(2026, 10, 25, 23, 0, tzinfo=UTC), "minuit"),
        (datetime(2026, 10, 25, 0, 0, tzinfo=UTC), "2 heures"),
        (datetime(2026, 10, 25, 11, 0, tzinfo=UTC), "midi"),
    ],
)
def test_les_formes_particulieres_traversent_le_changement_d_heure(
    heure_utc: datetime, dite: str
) -> None:
    """Minuit, midi et l'heure ronde, le jour où le décalage bouge.

    Ces trois formes sont calculées sur l'heure **locale**, après conversion.
    Une conversion oubliée les rendrait justes sur les jours ordinaires et
    fausses ce dimanche-là — « minuit » annoncé une heure trop tôt, à un client
    qui attendrait son taxi dans la rue.
    """
    assert heure_parlee(heure_utc, PARIS) == dite


# --- Le coût en appels d'un planning saturé -----------------------------------

# Le pas de la recherche, sa fenêtre et la taille de la flotte, écrits en clair.
# Ce sont eux qui font le compte, et les recopier ici est ce qui permet à
# l'assertion de dire *pourquoi* elle vaut 28 plutôt que de l'affirmer.
CANDIDATS = 9  # l'heure demandée, puis huit pas de 15 min sur 2 h de fenêtre
CHAUFFEURS = 3
APPELS_ATTENDUS = 1 + CANDIDATS * CHAUFFEURS  # la durée de la course, puis un
#                                               repositionnement par candidat

T0 = datetime(2026, 6, 3, 14, 0, tzinfo=UTC)


async def planning_sature(
    fabrique: async_sessionmaker[AsyncSession],
) -> None:
    """Une course tous les quarts d'heure, chez chacun des trois chauffeurs.

    **Chaque course a ses propres points**, et ce n'est pas décoratif : le cache
    de `trajets.py` porte sur un couple de coordonnées. Avec des courses au même
    endroit, le couple (destination précédente, départ demandé) est le même pour
    tous les candidats, une seule durée est demandée, et la mesure tombe à quatre
    appels au lieu de vingt-huit. Mesuré en le faisant.

    Chaque course finit **une minute** avant le candidat qu'elle précède. Le
    repositionnement demande trois minutes de trajet et cinq de marge : la
    vérification échoue donc à tous les coups, et elle échoue sur la marge — pas
    sur un chevauchement, qui court-circuite avant tout appel à OSRM et ferait
    mesurer autre chose. Que les courses durent dix minutes n'entre pas dans ce
    calcul ; seule compte la minute qui les sépare du candidat suivant.
    """
    async with fabrique() as session:
        client = Client(telephone="+33600000001", prenom="Zoe")
        session.add(client)
        await session.flush()
        for n in range(CHAUFFEURS):
            chauffeur = Chauffeur(nom=f"Chauffeur{n}")
            session.add(chauffeur)
            await session.flush()
            for k in range(CANDIDATS):
                candidat = T0 + timedelta(minutes=15 * k)
                ecart = 0.001 * (k + 1) + 0.01 * n
                session.add(
                    Course(
                        client_id=client.id,
                        chauffeur_id=chauffeur.id,
                        depart="Départ",
                        depart_latitude=48.85 + ecart,
                        depart_longitude=2.37 + ecart,
                        destination="Arrivée",
                        destination_latitude=48.86 + ecart,
                        destination_longitude=2.38 + ecart,
                        debut=candidat - timedelta(minutes=11),
                        duree_trajet_s=600,
                        statut=StatutCourse.PREVUE,
                    )
                )
        await session.commit()


@respx.mock
async def test_un_planning_sature_coute_vingt_huit_appels_a_osrm(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le chiffre qu'`operations.py` annonce, et que rien ne tenait.

    Son commentaire dit « 28 appels à OSRM, sur 28 couples de points tous
    distincts », et en tire le raisonnement qui fixe `BUDGET_RECHERCHE` à huit
    secondes : à 0,07 s l'appel, vingt-huit font deux secondes ; à une seconde
    l'appel, vingt-huit secondes, et le client a raccroché. Aucune assertion ne
    le tenait — le chiffre glissait librement avec `PAS_PROPOSITION`,
    `FENETRE_RECHERCHE` ou la taille de la flotte.

    Il est ici décomposé plutôt qu'écrit : un appel pour la durée de la course
    demandée, puis un repositionnement par candidat et par chauffeur. Neuf
    candidats — l'heure demandée et huit pas de quinze minutes sur une fenêtre de
    deux heures — fois trois chauffeurs, plus un. Le jour où l'une de ces trois
    valeurs bouge, c'est le décompte qui l'explique qui rougit, pas un nombre nu.

    **La course demandée dure trois minutes**, et cela commande tout : avec les
    dix minutes des autres tests, chaque candidat chevaucherait la course
    suivante, le chevauchement court-circuiterait avant tout appel, et la mesure
    tomberait à quatre. Le cas que le commentaire décrit est bien celui où
    *chaque candidat échoue sur la marge* — c'est le plus coûteux qu'on sache
    construire, et il n'est pas le pire : `verifier_creneau` peut demander deux
    durées par candidat, ce qui porte le plafond à une cinquantaine.

    Le budget est desserré exprès : il s'agit de compter les appels d'une
    recherche menée à son terme, pas de mesurer où `BUDGET_RECHERCHE` l'arrête.
    """
    await planning_sature(sessions_independantes)
    route = respx.get(url__startswith=DEBUT_ROUTE).mock(
        return_value=httpx.Response(200, json=itineraire(duree_s=180.0))
    )

    async with sessions_independantes() as session:
        trouvees = await operations.chercher_disponibilite(
            session,
            BASTILLE,
            GARE_DE_LYON,
            T0,
            settings=reglages(),
            instant_reference=T0 - timedelta(hours=1),
            budget=timedelta(hours=1),
        )

    # Le montage : aucun créneau ne passe, donc tous les candidats ont été
    # essayés. Sans cela, une recherche qui s'arrêterait au premier succès
    # compterait moins d'appels et le test lirait ce compte-là comme le pire cas.
    assert trouvees.propositions == ()
    assert trouvees.motif is not None
    assert route.call_count == APPELS_ATTENDUS == 28, (
        f"{route.call_count} appels à OSRM au lieu de {APPELS_ATTENDUS} : "
        "PAS_PROPOSITION ou FENETRE_RECHERCHE ont changé — la flotte, elle, "
        "est fixée par le montage — et le raisonnement qui fixe "
        "BUDGET_RECHERCHE à huit secondes est à refaire"
    )


# --- Le vrai « database is locked », et non un talon --------------------------


async def test_un_verrou_reellement_occupe_devient_trop_de_demandes(
    engine_fichier: AsyncEngine, tmp_path: Path
) -> None:
    """Le déclencheur de `TropDeDemandesError`, cette fois pour de bon.

    Sept tests du dépôt remplacent `transaction_ecriture` par un talon qui lève à
    l'entrée. Ils prouvent la **traduction** — une `OperationalError` devient une
    phrase dicible — et rien du **déclencheur** : `_verrou_occupe` n'y voit
    jamais qu'une exception fabriquée, dont le message est celui qu'on a bien
    voulu lui donner. Si SQLite changeait le sien, ou si la garde cessait de le
    reconnaître, les sept resteraient verts et le client s'entendrait dire une
    panne au lieu d'une saturation.

    Ici, le verrou est réellement pris : une connexion `sqlite3` ordinaire tient
    un `BEGIN IMMEDIATE` sur le même fichier pendant que `annuler` écrit. Tout ce
    qui est éprouvé est le vrai : `creer_engine`, `creer_sessionmaker`,
    `transaction_ecriture`, `_verrou_occupe`, et le message que SQLite produit
    lui-même — « database is locked », relu à l'exécution.

    **Le délai d'attente est raccourci par un second écouteur, et c'est ce qui
    rend le test possible.** `db.py` pose `PRAGMA busy_timeout=5000` à chaque
    ouverture de connexion ; un écouteur ajouté ensuite sur le même moteur repose
    le pragma à 200 ms sur la même connexion. Le chemin de production est
    inchangé — c'est le même moteur, construit par la même fabrique —, seul le
    temps d'attente l'est. Mesuré : **5,01 s** sans lui, **0,21 s** avec.

    Les cinq secondes ne sont pas une fatalité, et il faut deux choses pour s'en
    défaire : l'écouteur, et le `dispose` ci-dessous. Ni modifier `db.py`, ni
    monter un moteur hors de la fabrique du dépôt.

    `annuler` plutôt que `reserver` : c'est la seule des trois écritures gardées
    qui ne parle à aucun service, donc la seule dont l'échec ne puisse pas venir
    d'ailleurs que du verrou.
    """

    def raccourcir_l_attente(connexion: Any, _entree: Any) -> None:
        # Le curseur est refermé comme le fait `_fabriquer_pragmas` dans
        # `db.py` : un `connexion.cursor().execute(...)` en une ligne laisse un
        # curseur par connexion, ramassé au hasard.
        curseur = connexion.cursor()
        try:
            curseur.execute("PRAGMA busy_timeout=200")
        finally:
            curseur.close()

    event.listen(engine_fichier.sync_engine, "connect", raccourcir_l_attente)
    # **Et le pool est vidé**, sans quoi l'écouteur ne sert à rien : la fixture a
    # déjà ouvert une connexion pour créer le schéma, elle dort dans le pool, et
    # `connect` ne se déclenche pas à sa réutilisation. Mesuré : 5,03 s sans ce
    # `dispose`, c'est-à-dire le délai que l'écouteur était censé raccourcir.
    await engine_fichier.dispose()
    sessions = creer_sessionmaker(engine_fichier)
    course_id = await une_course_a_annuler(sessions)

    bloqueur = sqlite3.connect(tmp_path / "taxi.db")
    try:
        bloqueur.execute("BEGIN IMMEDIATE")
        bloqueur.execute("INSERT INTO chauffeur (nom, actif) VALUES ('Bloqueur', 1)")

        debut = monotonic()
        with pytest.raises(TropDeDemandesError) as leve:
            await operations.annuler(
                sessions,
                course_id,
                telephone=TELEPHONE,
                instant_reference=T0 - timedelta(hours=1),
            )
        attente = monotonic() - debut
    finally:
        bloqueur.rollback()
        bloqueur.close()

    # **Deux secondes, contre 0,22 mesuré et 5,03 sans le raccourci.** La borne
    # est large exprès : elle ne mesure pas la performance, elle dit que le
    # pragma a bien été reposé. Le jour où l'écouteur cessera de mordre — un
    # `dispose` retiré, un pool qui garde ses connexions —, le test resterait
    # vert en dormant cinq secondes à chaque exécution, et personne ne le verrait.
    assert attente < 2.0, f"{attente:.2f} s d'attente : le busy_timeout est resté à 5 s"

    # La phrase est celle qu'on lit au client, pas une trace technique.
    assert "locked" not in str(leve.value)
    assert str(leve.value) == operations.MESSAGE_TROP_DE_DEMANDES

    # Et le montage : la course est intacte, l'annulation n'a rien écrit.
    async with sessions() as session:
        course = await session.get(Course, course_id)
        assert course is not None
        assert course.statut is StatutCourse.PREVUE


TELEPHONE = "+33600000042"


async def une_course_a_annuler(
    fabrique: async_sessionmaker[AsyncSession],
) -> int:
    """Une course prévue, posée directement — le verrou n'est pas encore tenu."""
    async with fabrique() as session:
        client = Client(telephone=TELEPHONE, prenom="Lea")
        session.add(client)
        chauffeur = Chauffeur(nom="Karim")
        session.add(chauffeur)
        await session.flush()
        course = Course(
            client_id=client.id,
            chauffeur_id=chauffeur.id,
            depart="Départ",
            depart_latitude=48.8517,
            depart_longitude=2.3757,
            destination="Arrivée",
            destination_latitude=48.8443,
            destination_longitude=2.3743,
            debut=T0,
            duree_trajet_s=600,
            statut=StatutCourse.PREVUE,
        )
        session.add(course)
        await session.commit()
        return course.id
