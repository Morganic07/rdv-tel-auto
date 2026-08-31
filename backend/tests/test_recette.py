"""Recette des quatre situations — story 7.5.

Le critère : *un scénario écrit par situation, rejoué de bout en bout, avec le
résultat attendu en base et dans les agendas*.

**Les quatre situations sont celles du lot 4**, et le dépôt les a numérotées :
nouvelle course *(4.3, situation 1)*, changement d'horaire *(4.4, situation 2)*,
retard *(4.5, situation 3)*, annulation *(4.6, situation 4)*. `AVANCEMENT.md`
fixe ces numéros et refuse de les décaler, précisément pour que les renvois de
5.2 et de cette story-ci désignent toujours les mêmes branches ; la 5.2 les a
rejouées à l'identique après la bascule MCP, et la 8.3 les rejouera depuis un
vrai téléphone. Ce fichier est le maillon entre les deux : les mêmes quatre
parcours, joués par la machine, avec ce qu'ils laissent en base **et dans les
agendas**.

Ce que la recette ajoute aux tests du lot 4, c'est cette seconde moitié. Les
branches y sont éprouvées jusqu'à la base ; aucune n'ouvre un agenda. Or c'est
là que le chauffeur les lit :

  - **la base** décide si un taxi part ;
  - **l'agenda du chauffeur** décide s'il y va.

Les deux doivent tomber d'accord, et les quatre situations touchent les trois
verbes du pont, chacun à un endroit et un seul : une réservation **crée**, un
déplacement **modifie**, une annulation **supprime**. Une recette qui ne
compterait que des créations laisserait deux tiers du miroir sans témoin.

**Rejoué de bout en bout** veut dire par la façade MCP, jamais par un appel de
fonction : c'est celle que l'agent emprunte depuis la story 5.2, et c'est donc
elle qui doit rendre les mêmes résultats. Google est doublé — c'est la seule
pièce qu'on ne peut pas joindre pour de bon —, mais doublé **par calendrier**,
si bien que « dans l'agenda du bon chauffeur » est une assertion et non une
tournure.

Ce que la recette ne dit pas : rien du comportement de l'agent vocal, qui vit
dans `agent/prompts/` et se juge en conversation. Elle établit ce que le backend
laisse derrière lui quand chaque branche se déroule — c'est-à-dire ce que le
prompt, lui, suppose. Le micro, c'est la 8.3.

Les incidents du lot 7 — raccroché, réponse perdue, créneau disputé — sont
regardés du même œil dans `test_agendas_apres_incident.py`. Ils ne sont pas
« les quatre situations » ; les confondre a été la première version de ce
fichier.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Repris des fichiers de situation plutôt que recopiés : le double de la BAN et
# d'OSRM décrit le même environnement pour tout le monde, et celui de
# `test_google_push` est le seul qui écrive un jeton là où le pont le cherche.
from test_api import BASTILLE, GARE_DE_LYON, simuler_services
from test_api import reglages as reglages_api
from test_google_push import poser_un_jeton
from test_mcp_server import ouvrir_mcp, structure

from taxi.config import Settings
from taxi.google import agenda, push
from taxi.models import Chauffeur, Course, StatutCourse

AGENDA_KARIM = "karim@group.calendar.google.com"
AGENDA_SONIA = "sonia@group.calendar.google.com"

# Les deux libellés que le double de la BAN sait distinguer : il aiguille sur
# « armand », et deux adresses qui tomberaient au même point se feraient refuser
# pour « même endroit » avant d'atteindre ce que la recette regarde.
DEPART = BASTILLE
DESTINATION = GARE_DE_LYON


def google_branche(tmp_path: Path) -> dict[str, object]:
    """Les deux réglages sans lesquels le pont ne s'arme même pas.

    `push.programmer` sort sans rien faire quand `google_client_id` est vide —
    c'est ainsi que le backend tourne sans Google, ce que la story 6.5 exige. Une
    recette qui l'oublierait verrait zéro événement partout et conclurait que
    tout va bien.

    `google_token_dir` est l'autre : c'est là que `poser_un_jeton` écrit et que
    `auth.jeton_acces` relit. Sans lui, chaque poussée sortirait sur
    « chauffeur sans autorisation », en silence et en `info`.
    """
    return {
        "google_client_id": "client-de-test.apps.googleusercontent.com",
        "google_client_secret": "secret-de-l-application",  # pragma: allowlist secret
        "google_token_dir": tmp_path / "google",
    }


def espionner_les_agendas(*calendriers: str) -> dict[str, dict[str, respx.Route]]:
    """Un jeu de routes par calendrier et par verbe, pour dire *lequel* a reçu quoi.

    Une route unique sur tous les agendas dirait « un événement a bougé », ce qui
    ne suffit pas deux fois : la moitié du critère porte sur le **bon** chauffeur,
    et les quatre situations se distinguent par le **verbe** — création,
    modification, suppression. Une poussée qui se tromperait d'agenda, ou qui
    recréerait au lieu de modifier, passerait sans rougir sous un compteur
    unique.

    La création renvoie l'identifiant qu'on lui a posté. Le pont l'écrit
    lui-même — `taxi{course_id}` —, et un double qui rendrait un identifiant de
    son cru masquerait le jour où le pont cesserait de le faire.
    """
    espions: dict[str, dict[str, respx.Route]] = {}
    for calendrier in calendriers:
        base = f"{agenda.URL_CALENDRIERS}/{quote(calendrier, safe='')}/events"

        def creer(requete: httpx.Request) -> httpx.Response:
            envoye = json.loads(requete.content)
            return httpx.Response(200, json={"id": envoye["id"]})

        espions[calendrier] = {
            "creation": respx.post(url__startswith=base).mock(side_effect=creer),
            "mise_a_jour": respx.patch(url__startswith=f"{base}/").mock(
                side_effect=lambda requete: httpx.Response(
                    200, json={"id": requete.url.path.rsplit("/", 1)[-1]}
                )
            ),
            "suppression": respx.delete(url__startswith=f"{base}/").mock(
                return_value=httpx.Response(204)
            ),
        }
    return espions


def mouvements(espions: dict[str, dict[str, respx.Route]]) -> dict[str, dict[str, int]]:
    """Ce que chaque agenda a reçu, par verbe — la moitié « agendas » du critère."""
    return {
        calendrier: {verbe: route.call_count for verbe, route in routes.items()}
        for calendrier, routes in espions.items()
    }


def rien() -> dict[str, int]:
    return {"creation": 0, "mise_a_jour": 0, "suppression": 0}


def vise(*, cree: int = 0, modifie: int = 0, supprime: int = 0) -> dict[str, int]:
    return {"creation": cree, "mise_a_jour": modifie, "suppression": supprime}


def evenement_vise(route: respx.Route) -> str:
    """L'identifiant d'événement que la dernière requête désignait, dans l'URL."""
    return route.calls.last.request.url.path.rsplit("/", 1)[-1]


async def un_chauffeur(
    fabrique: async_sessionmaker[AsyncSession],
    nom: str,
    calendrier: str,
    reglage: Settings,
) -> int:
    async with fabrique() as session:
        chauffeur = Chauffeur(nom=nom, calendrier_google=calendrier)
        session.add(chauffeur)
        await session.commit()
        chauffeur_id = chauffeur.id
    poser_un_jeton(chauffeur_id, reglage)
    return chauffeur_id


async def les_courses(fabrique: async_sessionmaker[AsyncSession]) -> list[Course]:
    async with fabrique() as session:
        return list(await session.scalars(select(Course).order_by(Course.id)))


def dans_deux_jours(heure: int, minute: int = 0) -> str:
    """Une heure à venir, calculée sur l'horloge réelle.

    Aucun « maintenant » n'est figé dans ce fichier, à la différence des tests du
    lot 4. Une recette se rejoue : une date en dur s'y ferait refuser pour heure
    passée le lendemain de son écriture, et ce refus-là se lirait comme le
    résultat de la branche jouée.
    """
    jour = (datetime.now(UTC) + timedelta(days=2)).date()
    return f"{jour.isoformat()}T{heure:02d}:{minute:02d}:00"


def demande_de_course(
    telephone: str, prenom: str, chauffeur_id: int, nom: str, debut: str
) -> dict[str, object]:
    return {
        "telephone": telephone,
        "prenom": prenom,
        "depart": DEPART,
        "destination": DESTINATION,
        "debut": debut,
        "chauffeur_id": chauffeur_id,
        "chauffeur_nom": nom,
    }


# --- Situation 1 — nouvelle course -------------------------------------------


@respx.mock
async def test_situation_1_nouvelle_course_pose_la_course_et_cree_l_evenement(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le scénario, tel qu'il se rejoue à la main :

    1. Karim et Sonia sont en flotte, leurs deux agendas branchés.
    2. Le client donne ses deux adresses ; l'agent cherche les disponibilités et
       les lui relit. Les deux reviennent sûres.
    3. Il choisit un créneau ; l'agent réserve.
    4. Attendu **en base** : une course prévue, sur le chauffeur proposé.
    5. Attendu **dans l'agenda** : un événement créé chez **ce** chauffeur, et
       aucun mouvement chez l'autre. Le titre porte le prénom et le point de
       rendez-vous, `location` le départ seul — c'est ce que le chauffeur lit.

    Sonia est en flotte sans jamais être demandée, et ce n'est pas du décor : un
    pont qui pousserait dans le premier agenda venu passerait un test qui n'en
    surveille qu'un.
    """
    simuler_services()
    espions = espionner_les_agendas(AGENDA_KARIM, AGENDA_SONIA)
    reglages_google = google_branche(tmp_path)
    reglage = reglages_api(**reglages_google)
    karim = await un_chauffeur(sessions_independantes, "Karim", AGENDA_KARIM, reglage)
    await un_chauffeur(sessions_independantes, "Sonia", AGENDA_SONIA, reglage)

    async with ouvrir_mcp(sessions_independantes, **reglages_google) as session:
        cherche = structure(
            await session.call_tool(
                "chercher_disponibilites",
                {
                    "depart": DEPART,
                    "destination": DESTINATION,
                    "heure_souhaitee": dans_deux_jours(16),
                },
            )
        )
        assert cherche["depart"]["douteuse"] is False, cherche
        assert cherche["destination"]["douteuse"] is False, cherche
        choisi = next(p for p in cherche["propositions"] if p["chauffeur_id"] == karim)

        pose = structure(
            await session.call_tool(
                "reserver_course",
                demande_de_course(
                    "0611111111", "Alice", karim, "Karim", choisi["debut"]
                ),
            )
        )
        assert "course_id" in pose, pose
        await push.attendre_les_poussees()

    courses = await les_courses(sessions_independantes)
    assert [(c.chauffeur_id, c.statut) for c in courses] == [
        (karim, StatutCourse.PREVUE)
    ]
    assert mouvements(espions) == {
        AGENDA_KARIM: vise(cree=1),
        AGENDA_SONIA: rien(),
    }
    envoye = json.loads(espions[AGENDA_KARIM]["creation"].calls.last.request.content)
    assert envoye["id"] == f"taxi{courses[0].id}"
    assert envoye["summary"] == f"Alice — {courses[0].depart}"
    assert envoye["location"] == courses[0].depart


# --- Situation 2 — changement d'horaire ---------------------------------------


@respx.mock
async def test_situation_2_changement_d_horaire_modifie_l_evenement_sans_le_recreer(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le scénario, tel qu'il se rejoue à la main :

    1. Karim est en flotte, agenda branché ; une course est déjà posée à 16 h.
    2. Le client rappelle. L'agent retrouve sa réservation **par son numéro** —
       c'est la seule clé qu'il ait, le client ne connaît pas d'identifiant.
    3. Il la décale à 18 h.
    4. Attendu **en base** : la même course, à la nouvelle heure, toujours prévue.
    5. Attendu **dans l'agenda** : **une modification**, pas une création. Sur
       l'événement `taxi{course_id}`, avec le nouvel horaire.

    Le cinquième point est celui qui vaut le détour. Un pont qui recréerait au
    lieu de modifier laisserait le chauffeur avec **deux** rendez-vous, l'ancien
    et le nouveau, et la base ne le dirait pas : elle n'a qu'une ligne, à la
    bonne heure. C'est exactement le genre d'écart qu'aucun test du lot 4 ne
    pouvait voir.
    """
    simuler_services()
    espions = espionner_les_agendas(AGENDA_KARIM)
    reglages_google = google_branche(tmp_path)
    karim = await un_chauffeur(
        sessions_independantes, "Karim", AGENDA_KARIM, reglages_api(**reglages_google)
    )

    async with ouvrir_mcp(sessions_independantes, **reglages_google) as session:
        pose = structure(
            await session.call_tool(
                "reserver_course",
                demande_de_course(
                    "0611111111", "Alice", karim, "Karim", dans_deux_jours(16)
                ),
            )
        )
        await push.attendre_les_poussees()

        retrouvees = structure(
            await session.call_tool("retrouver_courses", {"telephone": "0611111111"})
        )
        assert [c["course_id"] for c in retrouvees["courses"]] == [pose["course_id"]]

        deplacee = structure(
            await session.call_tool(
                "deplacer_course",
                {
                    "course_id": pose["course_id"],
                    "telephone": "0611111111",
                    "nouvelle_heure": dans_deux_jours(18),
                },
            )
        )
        assert "course_id" in deplacee, deplacee
        await push.attendre_les_poussees()

    courses = await les_courses(sessions_independantes)
    assert len(courses) == 1
    assert courses[0].statut is StatutCourse.PREVUE
    assert courses[0].debut.astimezone(ZoneInfo("Europe/Paris")).hour == 18
    assert mouvements(espions) == {AGENDA_KARIM: vise(cree=1, modifie=1)}
    patch = espions[AGENDA_KARIM]["mise_a_jour"]
    assert evenement_vise(patch) == f"taxi{courses[0].id}"
    modifie = json.loads(patch.calls.last.request.content)
    assert modifie["start"]["dateTime"] == courses[0].debut.isoformat()


# --- Situation 3 — retard ------------------------------------------------------


@respx.mock
async def test_situation_3_un_retard_refuse_ne_touche_pas_l_agenda(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le scénario, tel qu'il se rejoue à la main :

    1. Karim est en flotte, agenda branché, avec **deux** courses : Alice à 16 h,
       Bob à 17 h. Chaque trajet dure dix minutes.
    2. Alice a du retard et veut partir à 16 h 50. Le planning refuse : elle
       finirait à 17 h, et Karim doit être chez Bob à 17 h — il lui manque le
       trajet de repositionnement et la marge, soit quinze minutes.
    3. L'agent lui restitue le motif et propose autre chose ; elle accepte 15 h.
    4. Attendu **en base** après le refus : rien n'a bougé, la course est
       toujours à 16 h.
    5. Attendu **dans l'agenda** après le refus : **aucun mouvement**. C'est le
       point de la situation : un refus ne doit pas laisser de trace, et un pont
       programmé trop tôt en laisserait une.
    6. Après l'acceptation : la course à 15 h, et **une seule** modification.

    Le refus est lu en français et nomme le chauffeur, l'heure et le temps qui
    manque — c'est ce que l'agent doit dire au téléphone, et la branche 4.5 le
    demande explicitement.
    """
    simuler_services()
    espions = espionner_les_agendas(AGENDA_KARIM)
    reglages_google = google_branche(tmp_path)
    karim = await un_chauffeur(
        sessions_independantes, "Karim", AGENDA_KARIM, reglages_api(**reglages_google)
    )

    async with ouvrir_mcp(sessions_independantes, **reglages_google) as session:
        alice = structure(
            await session.call_tool(
                "reserver_course",
                demande_de_course(
                    "0611111111", "Alice", karim, "Karim", dans_deux_jours(16)
                ),
            )
        )
        structure(
            await session.call_tool(
                "reserver_course",
                demande_de_course(
                    "0622222222", "Bob", karim, "Karim", dans_deux_jours(17)
                ),
            )
        )
        await push.attendre_les_poussees()
        assert mouvements(espions) == {AGENDA_KARIM: vise(cree=2)}

        refus = structure(
            await session.call_tool(
                "deplacer_course",
                {
                    "course_id": alice["course_id"],
                    "telephone": "0611111111",
                    "nouvelle_heure": dans_deux_jours(16, 50),
                },
            )
        )
        await push.attendre_les_poussees()
        assert "refus" in refus, refus
        # Le fragment discriminant, et non « il lui manque » : les deux branches
        # de marge finissent par cette phrase-là, si bien qu'un test qui la
        # cherche resterait vert sur l'autre branche que celle décrite ci-dessus.
        assert "doit prendre en charge un autre client" in refus["refus"], refus
        assert "Karim" in refus["refus"] and "15 minutes" in refus["refus"], refus

        # Le refus n'a rien touché : ni la base, ni l'agenda. On le constate
        # avant de proposer autre chose, sans quoi l'acceptation qui suit
        # masquerait une écriture faite au passage.
        apres_refus = await les_courses(sessions_independantes)
        assert apres_refus[0].debut.astimezone(ZoneInfo("Europe/Paris")).hour == 16
        assert mouvements(espions) == {AGENDA_KARIM: vise(cree=2)}

        acceptee = structure(
            await session.call_tool(
                "deplacer_course",
                {
                    "course_id": alice["course_id"],
                    "telephone": "0611111111",
                    "nouvelle_heure": dans_deux_jours(15),
                },
            )
        )
        assert "course_id" in acceptee, acceptee
        await push.attendre_les_poussees()

    courses = await les_courses(sessions_independantes)
    heures = [c.debut.astimezone(ZoneInfo("Europe/Paris")).hour for c in courses]
    assert heures == [15, 17]
    assert mouvements(espions) == {AGENDA_KARIM: vise(cree=2, modifie=1)}
    patch = espions[AGENDA_KARIM]["mise_a_jour"]
    assert evenement_vise(patch) == f"taxi{courses[0].id}"


# --- Situation 4 — annulation --------------------------------------------------


@respx.mock
async def test_situation_4_une_annulation_retire_l_evenement_et_libere_le_creneau(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Le scénario, tel qu'il se rejoue à la main :

    1. Karim est en flotte, agenda branché ; Alice a une course à 16 h.
    2. Elle rappelle et annule.
    3. Un autre client appelle et demande la même heure. Elle est libre : il
       réserve.
    4. Attendu **en base** : la course d'Alice au statut annulé — elle n'est pas
       supprimée, le dépôt n'efface aucune course —, et une seconde course posée
       sur le créneau libéré.
    5. Attendu **dans l'agenda** : l'événement d'Alice **supprimé**, puis un
       nouvel événement créé pour le second client.

    Le cinquième point est le seul endroit de la recette qui éprouve la
    suppression, et c'est celui qui compte le plus pour le chauffeur : une
    annulation qui resterait dans son agenda l'enverrait à un rendez-vous que
    personne n'attend, sans qu'aucune ligne de base ne le contredise — le statut
    y est bien « annulée ».

    Le second membre — « un appel suivant peut réserver le créneau libéré » — est
    le critère écrit de la branche 4.6. Sans lui, une annulation qui laisserait
    le créneau bloqué passerait pour un succès.
    """
    simuler_services()
    espions = espionner_les_agendas(AGENDA_KARIM)
    reglages_google = google_branche(tmp_path)
    karim = await un_chauffeur(
        sessions_independantes, "Karim", AGENDA_KARIM, reglages_api(**reglages_google)
    )
    creneau = dans_deux_jours(16)

    async with ouvrir_mcp(sessions_independantes, **reglages_google) as session:
        alice = structure(
            await session.call_tool(
                "reserver_course",
                demande_de_course("0611111111", "Alice", karim, "Karim", creneau),
            )
        )
        await push.attendre_les_poussees()

        annulee = structure(
            await session.call_tool(
                "annuler_course",
                {"course_id": alice["course_id"], "telephone": "0611111111"},
            )
        )
        assert "course_id" in annulee, annulee
        await push.attendre_les_poussees()
        assert mouvements(espions) == {AGENDA_KARIM: vise(cree=1, supprime=1)}
        assert evenement_vise(espions[AGENDA_KARIM]["suppression"]) == (
            f"taxi{alice['course_id']}"
        )

        repris = structure(
            await session.call_tool(
                "reserver_course",
                demande_de_course("0633333333", "Chloe", karim, "Karim", creneau),
            )
        )
        assert "course_id" in repris, repris
        await push.attendre_les_poussees()

    courses = await les_courses(sessions_independantes)
    assert [c.statut for c in courses] == [StatutCourse.ANNULEE, StatutCourse.PREVUE]
    assert mouvements(espions) == {AGENDA_KARIM: vise(cree=2, supprime=1)}
    assert (
        json.loads(espions[AGENDA_KARIM]["creation"].calls.last.request.content)["id"]
        == f"taxi{courses[1].id}"
    )


def test_la_recette_joue_bien_les_quatre_situations() -> None:
    """Le compte y est, et il rougira si un scénario disparaît.

    Une recette amputée ne se signale pas : la suite reste verte, avec un en-tête
    qui annonce quatre situations et un fichier qui n'en joue plus que trois.
    Personne ne relit un compte de tests qui baisse.

    Le rapprochement se fait sur le **numéro porté par le nom**, pas sur un
    total : un cinquième scénario numéroté 3 par mégarde laisserait le total
    juste et la couverture fausse.
    """
    joues = {
        int(nom.removeprefix("test_situation_").split("_", 1)[0])
        for nom in globals()
        if nom.startswith("test_situation_")
    }
    assert joues == {1, 2, 3, 4}, joues
