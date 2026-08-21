"""Ce que les incidents du lot 7 laissent dans les agendas.

**Ce fichier n'est pas la recette de la story 7.5.** « Les quatre situations »
est un terme fixé du dépôt : ce sont les quatre branches du lot 4 — nouvelle
course, changement d'horaire, retard, annulation —, et `test_recette.py` les
rejoue. Les incidents du lot 7 sont autre chose, et les confondre a été la
première version de ce fichier-là.

Ce qui reste vrai, en revanche, c'est que les quatre stories du lot 7 s'arrêtent
toutes à la base. `test_raccroche.py`, `test_backend_lent.py` et
`test_meme_creneau.py` comptent des courses ; aucun n'ouvre un agenda. Or c'est
là que l'incident devient visible pour le chauffeur : une course fantôme en
base, personne ne la lit ; **un événement fantôme dans son agenda le fait
rouler**.

Trois incidents sont repris ici, et un seul critère les a retenus : *quelle
mutation les fait rougir ?* Chacun en a une, nommée dans sa docstring. Un
quatrième — l'adresse incomprise — a été écrit puis retiré : une recherche
n'écrit jamais, donc « aucune course, aucun événement » y était vrai de toute
implémentation, et aucune mutation ne pouvait le tuer. Ce qu'il en reste est le
dernier test du fichier, qui, lui, dit quelque chose de mesuré et de gênant.
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Repris de `test_recette` plutôt que recopiés : les deux fichiers décrivent le
# même montage — doubles par calendrier, chauffeurs avec agenda et jeton —, et
# deux copies divergeraient au premier réglage changé.
from test_api import ARMAND, correspondance, simuler_services
from test_api import reglages as reglages_api
from test_mcp_server import ouvrir_mcp, structure
from test_raccroche import (
    corps_de_reservation,
    requete_brute,
    serveur,
    simuler_les_services,
)
from test_raccroche import reglages as reglages_rest
from test_recette import (
    AGENDA_KARIM,
    AGENDA_SONIA,
    DEPART,
    DESTINATION,
    dans_deux_jours,
    demande_de_course,
    espionner_les_agendas,
    google_branche,
    les_courses,
    mouvements,
    rien,
    un_chauffeur,
    vise,
)

from taxi.google import push
from taxi.models import StatutCourse

COMMUNE_SEULE = correspondance(
    label="Toulouse",
    longitude=1.4442,
    latitude=43.6045,
    score=0.95,
    granularite="municipality",
)


async def attendre_la_course(
    fabrique: async_sessionmaker[AsyncSession], *, delai: float = 5.0
) -> None:
    """Attend qu'une course apparaisse en base, sans jamais dormir en aveugle."""
    limite = asyncio.get_running_loop().time() + delai
    while asyncio.get_running_loop().time() < limite:
        if await les_courses(fabrique):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("aucune course en base après le délai")


@respx.mock
async def test_un_raccroche_ne_laisse_aucun_evenement_dans_l_agenda(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Story 7.1, vue depuis l'agenda du chauffeur.

    1. Karim est en flotte, agenda branché, jeton posé.
    2. Une réservation part vers le backend, sur un vrai uvicorn.
    3. Pendant qu'OSRM calcule, la prise est fermée — le client a raccroché.
    4. Attendu **dans l'agenda** : rien.
    5. Attendu **en base** : aucune course.

    **Mutation qui le tue** : neutraliser `_refuser_si_raccroche` dans
    `operations.py`. Mesuré — l'agenda de Karim reçoit alors une création. Le
    taxi fantôme n'est pas une hypothèse : il a un rendez-vous.

    **L'agenda est asserté en premier, et l'ordre n'est pas cosmétique.** Les
    deux assertions tombent ensemble quand la garde saute, donc la première
    masque la seconde ; en mettant la base devant, la mutation faisait rougir
    « aucune course » et l'assertion sur l'agenda — la seule que ce fichier
    ajoute — n'était jamais évaluée.

    La coupure est posée par un feu vert et non par une durée, montage de
    `test_raccroche` repris tel quel : OSRM ne rend la main qu'une fois la prise
    fermée, donc la requête est forcément encore en vol au moment du raccroché.
    """
    atteint = asyncio.Event()
    feu_vert = asyncio.Event()
    simuler_les_services(attendre=(atteint, feu_vert))
    espions = espionner_les_agendas(AGENDA_KARIM)
    reglages_google = google_branche(tmp_path)
    karim = await un_chauffeur(
        sessions_independantes, "Karim", AGENDA_KARIM, reglages_rest(**reglages_google)
    )

    async with serveur(sessions_independantes, **reglages_google) as port:
        _, ecrivain = await asyncio.open_connection("127.0.0.1", port)
        ecrivain.write(requete_brute(corps_de_reservation(karim), port))
        await ecrivain.drain()
        await asyncio.wait_for(atteint.wait(), timeout=5)
        ecrivain.close()
        # Le temps qu'uvicorn note la fin de fil : sans cette pause la sonde
        # répond « toujours là » et la course est posée pour de bon.
        await asyncio.sleep(0.2)
        feu_vert.set()
        await push.attendre_les_poussees()

    assert mouvements(espions) == {AGENDA_KARIM: rien()}
    assert await les_courses(sessions_independantes) == []


@respx.mock
async def test_une_reponse_perdue_laisse_une_course_et_son_evenement(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Story 7.3, vue depuis l'agenda du chauffeur.

    1. Karim est en flotte, agenda branché.
    2. Un client réserve. Le backend écrit la course et pousse l'événement.
    3. La réponse ne parvient jamais à l'appelant : la prise est fermée
       **après** l'écriture. C'est le cas que le prompt distingue d'un refus —
       « une erreur sans motif ne dit pas que la course n'a pas été posée, elle
       dit que tu ne sais pas ».
    4. Attendu **en base** : une course, et une seule.
    5. Attendu **dans l'agenda** : un événement, et un seul, sur `taxi{id}`.
    6. Attendu **pour l'agent** : `POST /courses/recherche` la retrouve. C'est la
       vérification que le prompt prescrit avant toute relance, et elle doit
       rendre quelque chose, sans quoi la consigne est un vœu.

    **Mutation qui le tue** : neutraliser `push.programmer`. L'agenda reste vide
    alors que la base a sa course, et c'est précisément le désaccord que ce
    fichier existe pour attraper.

    **La coupure est l'inverse de celle du test précédent**, et c'est tout le
    sujet : là-bas la prise tombe *avant* l'écriture et rien ne doit rester ;
    ici elle tombe *après* et tout doit rester. Le backend voit la même chose —
    une connexion fermée —, et ce qui décide n'est pas la coupure mais l'instant.
    Une garde qui refuserait trop tard effacerait cette course-ci.

    L'attente est une condition, pas une durée : on ferme dès que la course est
    visible en base.
    """
    simuler_les_services()
    respx.route(host="127.0.0.1").pass_through()
    espions = espionner_les_agendas(AGENDA_KARIM)
    reglages_google = google_branche(tmp_path)
    karim = await un_chauffeur(
        sessions_independantes, "Karim", AGENDA_KARIM, reglages_rest(**reglages_google)
    )

    async with serveur(sessions_independantes, **reglages_google) as port:
        _, ecrivain = await asyncio.open_connection("127.0.0.1", port)
        ecrivain.write(requete_brute(corps_de_reservation(karim), port))
        await ecrivain.drain()
        await attendre_la_course(sessions_independantes)
        # La réponse existe peut-être déjà dans la prise ; on la jette sans la
        # lire. Du point de vue de l'appelant, l'outil n'a pas répondu.
        ecrivain.close()
        await push.attendre_les_poussees()

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as agent:
            retrouvees = await agent.post(
                "/courses/recherche",
                headers={"Authorization": "Bearer jeton-de-test"},
                json={"telephone": "+33600000009"},
            )

    courses = await les_courses(sessions_independantes)
    assert len(courses) == 1
    assert courses[0].statut is StatutCourse.PREVUE
    assert mouvements(espions) == {AGENDA_KARIM: vise(cree=1)}
    envoye = json.loads(espions[AGENDA_KARIM]["creation"].calls.last.request.content)
    assert envoye["id"] == f"taxi{courses[0].id}"

    assert retrouvees.status_code == 200, retrouvees.text
    trouvees = retrouvees.json()["courses"]
    assert [c["course_id"] for c in trouvees] == [courses[0].id], trouvees


@respx.mock
async def test_un_creneau_dispute_ne_pose_qu_un_evenement(
    sessions_independantes: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Story 7.4, vue depuis les agendas des deux chauffeurs.

    1. Karim et Sonia sont en flotte, leurs deux agendas branchés.
    2. Deux clients demandent Karim à la même heure, en même temps.
    3. L'un obtient sa course, l'autre s'entend refuser — en français.
    4. Le perdant cherche à nouveau, se voit proposer Sonia à la même heure, et
       réserve.
    5. Attendu **en base** : deux courses, une par client, sur deux chauffeurs.
    6. Attendu **dans les agendas** : un événement chez Karim, un chez Sonia. Ni
       deux chez l'un, ni un chez le mauvais.

    Le sixième point est le plus révélateur : le perdant a bel et bien atteint le
    backend, qui a bel et bien commencé à traiter sa demande. Si la poussée était
    programmée avant que le planning ne tranche, Karim verrait deux rendez-vous à
    la même heure — un pour la course posée, un pour celle qui n'existe pas. La
    base ne le dirait pas : elle n'a qu'une ligne.

    **Mutation qui tue l'assertion sur les agendas** : neutraliser
    `push.programmer` — la base garde sa course, les deux agendas restent vides,
    et c'est ce désaccord que ce fichier existe pour attraper.

    **Ce que la seconde mutation apprend, et qui n'est pas ce que je croyais.**
    Neutraliser la règle de chevauchement de `planning.py` fait bien rougir ce
    test, mais **pas** par les agendas : l'index unique sur
    `(chauffeur_id, debut)` tient la ligne derrière la règle, si bien qu'il n'y a
    toujours qu'une course et qu'une création. Ce qui change est le **libellé du
    refus** — « Ce créneau vient d'être pris à l'instant » au lieu de « Karim
    conduit déjà un client… » —, et c'est l'assertion sur le nom du chauffeur qui
    accuse. Mesuré en le faisant, après avoir écrit ici l'inverse.
    """
    simuler_services()
    espions = espionner_les_agendas(AGENDA_KARIM, AGENDA_SONIA)
    reglages_google = google_branche(tmp_path)
    reglage = reglages_api(**reglages_google)
    karim = await un_chauffeur(sessions_independantes, "Karim", AGENDA_KARIM, reglage)
    sonia = await un_chauffeur(sessions_independantes, "Sonia", AGENDA_SONIA, reglage)

    creneau = dans_deux_jours(16)
    appelants = [("0611111111", "Alice"), ("0622222222", "Bob")]

    async with ouvrir_mcp(sessions_independantes, **reglages_google) as session:
        premiere, seconde = await asyncio.gather(
            *(
                session.call_tool(
                    "reserver_course",
                    demande_de_course(telephone, prenom, karim, "Karim", creneau),
                )
                for telephone, prenom in appelants
            )
        )
        rendus = [structure(r) for r in (premiere, seconde)]
        poses = [r for r in rendus if "course_id" in r]
        refuses = [r for r in rendus if "refus" in r]
        assert len(poses) == 1 and len(refuses) == 1, rendus
        assert "Karim" in refuses[0]["refus"], refuses[0]

        # **Le perdant se déduit, il ne se choisit pas.** Lequel des deux appels
        # gagne dépend de l'ordonnancement, et désigner Bob d'avance ferait
        # rattraper le *gagnant* une fois sur deux : il repartirait avec deux
        # courses, et les assertions finales tiendraient quand même.
        perdant = next(
            appelant
            for appelant, rendu in zip(appelants, rendus, strict=True)
            if "refus" in rendu
        )

        # Le rattrapage que le prompt prescrit : chercher, pas réserver à
        # nouveau. Sonia est libre à la même heure — c'est le cas le plus courant
        # en exploitation, mesuré contre le vrai backend.
        cherche = structure(
            await session.call_tool(
                "chercher_disponibilites",
                {
                    "depart": DEPART,
                    "destination": DESTINATION,
                    "heure_souhaitee": creneau,
                },
            )
        )
        libres = [p for p in cherche["propositions"] if p["chauffeur_id"] == sonia]
        assert libres, cherche["propositions"]

        rattrape = structure(
            await session.call_tool(
                "reserver_course",
                demande_de_course(
                    perdant[0], perdant[1], sonia, "Sonia", libres[0]["debut"]
                ),
            )
        )
        assert "course_id" in rattrape, rattrape
        await push.attendre_les_poussees()

    courses = await les_courses(sessions_independantes)
    assert [c.chauffeur_id for c in courses] == [karim, sonia]
    # Une par client, et non deux au même : c'est la moitié du critère qui dit
    # que le perdant est reparti avec quelque chose.
    assert len({c.client_id for c in courses}) == 2, [c.client_id for c in courses]
    assert mouvements(espions) == {
        AGENDA_KARIM: vise(cree=1),
        AGENDA_SONIA: vise(cree=1),
    }
    pousses = {
        calendrier: json.loads(routes["creation"].calls.last.request.content)["id"]
        for calendrier, routes in espions.items()
    }
    assert pousses == {
        AGENDA_KARIM: f"taxi{courses[0].id}",
        AGENDA_SONIA: f"taxi{courses[1].id}",
    }


def ban_qui_rend_la_commune(requete: httpx.Request) -> httpx.Response:
    """La BAN à son plus trompeur : un score élevé sur une réponse imprécise.

    Voie inconnue, elle rattache la demande au centre de la commune et rend
    0,95. C'est `properties.type` qui trahit, jamais le score.

    Seul le **départ** est dégradé. Dégrader les deux ferait tomber les deux
    bouts au même point, et la demande se ferait refuser pour « même endroit »
    avant d'avoir rien à dire du doute.
    """
    demande = requete.url.params["q"].lower()
    trouvee = ARMAND if "armand" in demande else COMMUNE_SEULE
    return httpx.Response(
        200, json={"type": "FeatureCollection", "features": [trouvee]}
    )


@respx.mock
async def test_le_backend_ne_refuse_pas_une_adresse_douteuse_il_la_journalise(
    sessions_independantes: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Story 7.2 : où vit la garde — et ce n'est pas dans le backend.

    Mesuré en le faisant : une réservation dont le départ n'est situé qu'à la
    commune est **acceptée**. Le backend pose la course au centre de Toulouse,
    pousse l'événement dans l'agenda de Karim, et rend un `course_id`. Seule une
    ligne d'avertissement en garde la trace.

    Ce n'est pas un défaut, et `operations.py` dit pourquoi sur place :
    `douteuse` n'est pas un oracle. « gare de lyon paris » revient à faux sur une
    adresse fausse, « gare du nord » à 0,45 sur une adresse juste. Refuser ici
    écarterait des demandes correctes mal dictées, sans laisser à l'agent de quoi
    rattraper — c'est à lui de faire répéter, et c'est ce que le prompt ordonne.

    Le test est donc écrit à l'envers des autres : il fixe ce que le backend
    **ne** fait **pas**. Sans lui, on pourrait croire qu'une garde du domaine
    protège la situation de la story 7.2, alors que rien n'empêcherait une
    version du prompt qui aurait perdu sa règle absolue de poser des courses au
    centre des villes. La seule chose que l'exploitant pourra lire après coup est
    cette ligne de journal, d'où l'assertion qui la tient.

    **Mutation qui le tue** : neutraliser `push.programmer` — l'événement
    n'arrive plus. Retirer l'avertissement d'`operations.py` le tue aussi.
    """
    simuler_services(reponse_ban=ban_qui_rend_la_commune)
    espions = espionner_les_agendas(AGENDA_KARIM)
    reglages_google = google_branche(tmp_path)
    karim = await un_chauffeur(
        sessions_independantes, "Karim", AGENDA_KARIM, reglages_api(**reglages_google)
    )
    caplog.set_level("WARNING", logger="taxi.operations")

    async with ouvrir_mcp(sessions_independantes, **reglages_google) as session:
        rendu = structure(
            await session.call_tool(
                "reserver_course",
                {
                    **demande_de_course(
                        "0655555555", "Zoe", karim, "Karim", dans_deux_jours(17)
                    ),
                    "depart": "chez moi a toulouse",
                },
            )
        )
        await push.attendre_les_poussees()

    assert "course_id" in rendu, rendu
    assert len(await les_courses(sessions_independantes)) == 1
    assert mouvements(espions) == {AGENDA_KARIM: vise(cree=1)}
    avertissements = [
        e.getMessage()
        for e in caplog.records
        if e.name == "taxi.operations" and "douteuse" in e.getMessage()
    ]
    assert len(avertissements) == 1, caplog.records
    assert "départ" in avertissements[0], avertissements[0]
