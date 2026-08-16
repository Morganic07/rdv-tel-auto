"""La reprise des numéros écrits avant leur normalisation (point 5 du carnet E1).

Ce que ces tests tiennent, et que rien d'autre ne tient : une base peuplée avant
la story 4.4 porte des numéros sous la forme dictée, et les quatre opérations les
cherchent désormais sous forme canonique. Sans reprise, les courses de ces
clients sont introuvables — refus **dicible**, lu au client sur des courses qui
existent.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from taxi.migration_numeros import reprendre
from taxi.models import Chauffeur, Client, Course, StatutCourse
from taxi.operations import retrouver_courses

QUAND = datetime(2026, 6, 3, 14, 0, tzinfo=UTC)


async def poser_client(session: AsyncSession, telephone: str, prenom: str) -> Client:
    client = Client(telephone=telephone, prenom=prenom)
    session.add(client)
    await session.flush()
    return client


async def poser_course_de(
    session: AsyncSession, client: Client, chauffeur: Chauffeur, debut: datetime
) -> Course:
    course = Course(
        client_id=client.id,
        chauffeur_id=chauffeur.id,
        depart="12 Rue du Faubourg Saint-Antoine 75012 Paris",
        depart_latitude=48.8532,
        depart_longitude=2.3692,
        destination="Place de la République 75011 Paris",
        destination_latitude=48.8675,
        destination_longitude=2.3634,
        debut=debut,
        duree_trajet_s=600,
        statut=StatutCourse.PREVUE,
    )
    session.add(course)
    await session.flush()
    return course


@pytest.fixture
async def karim(session: AsyncSession) -> Chauffeur:
    chauffeur = Chauffeur(nom="Karim")
    session.add(chauffeur)
    await session.flush()
    return chauffeur


async def test_sans_ecrire_rien_ne_bouge(session: AsyncSession) -> None:
    """Le mode par défaut recense et ne touche à rien.

    C'est ce qui rend la commande sûre à lancer sur une base de production dont
    on ne sait pas encore ce qu'elle contient : le rapport dit ce qui serait
    fait, et la base reste dans l'état où on l'a trouvée.
    """
    await poser_client(session, "0639987654", "Léa")

    rapport = await reprendre(session, ecrire=False)

    assert rapport.normalises == [("0639987654", "+33639987654")]
    assert rapport.a_faire
    reste = await session.scalar(select(Client.telephone))
    assert reste == "0639987654"


async def test_un_numero_dicte_redevient_trouvable(
    session: AsyncSession, karim: Chauffeur
) -> None:
    """Le cœur du point 5 : avant, la course était introuvable ; après, non.

    L'assertion qui compte est la première — `retrouver_courses` rend une liste
    vide sur une course bien présente, ce que l'agent lit « vous n'avez rien
    réservé ». Sans elle, ce test ne dirait que « la colonne a changé de
    valeur », ce qui n'intéresse personne.
    """
    client = await poser_client(session, "0639987654", "Léa")
    await poser_course_de(session, client, karim, QUAND)
    avant = await retrouver_courses(
        session, "+33639987654", instant_reference=QUAND - timedelta(hours=1)
    )
    assert avant == ()

    await reprendre(session, ecrire=True)

    apres = await retrouver_courses(
        session, "+33639987654", instant_reference=QUAND - timedelta(hours=1)
    )
    assert [course.debut for course in apres] == [QUAND]


async def test_deux_lignes_pour_un_seul_client_fusionnent_avec_leurs_courses(
    session: AsyncSession, karim: Chauffeur
) -> None:
    """Le cas que `Client.telephone` unique rend obligatoire de traiter.

    `0639987654` et `+33639987654` sont le même client sous deux écritures ; un
    simple `UPDATE` violerait la contrainte d'unicité. Les deux lignes portent
    chacune une course, et **les deux doivent se retrouver** : ne reprendre que
    l'une laisserait l'autre course orpheline et invisible, ce qui est le défaut
    d'origine déplacé plutôt que corrigé.

    La ligne conservée est la plus ancienne, donc `Léa` et non `Lea` : c'est le
    prénom de la première réservation.
    """
    ancien = await poser_client(session, "0639987654", "Léa")
    recent = await poser_client(session, "+33639987654", "Lea")
    await poser_course_de(session, ancien, karim, QUAND)
    await poser_course_de(session, recent, karim, QUAND + timedelta(hours=3))

    rapport = await reprendre(session, ecrire=True)

    assert rapport.fusionnes == [("+33639987654", "+33639987654", 1)]
    assert await session.scalar(select(func.count()).select_from(Client)) == 1
    restant = (await session.scalars(select(Client))).one()
    assert (restant.id, restant.telephone, restant.prenom) == (
        ancien.id,
        "+33639987654",
        "Léa",
    )

    trouvees = await retrouver_courses(
        session, "0639987654", instant_reference=QUAND - timedelta(hours=1)
    )
    assert [course.debut for course in trouvees] == [QUAND, QUAND + timedelta(hours=3)]


async def test_un_numero_irrecuperable_est_signale_et_laisse_tel_quel(
    session: AsyncSession,
) -> None:
    """On ne devine pas : deviner donnerait à un appelant les courses d'un autre.

    Un numéro annoncé français sans en avoir la forme — un chiffre de trop — n'a
    pas de canonique. La reprise le nomme dans son rapport et n'y touche pas,
    plutôt que de choisir à la place de l'exploitant.
    """
    await poser_client(session, "06399876541", "Inconnu")

    rapport = await reprendre(session, ecrire=True)

    assert [numero for numero, _ in rapport.refuses] == ["06399876541"]
    assert not rapport.a_faire
    assert await session.scalar(select(Client.telephone)) == "06399876541"


async def test_relancer_ne_trouve_plus_rien(
    session: AsyncSession, karim: Chauffeur
) -> None:
    """Idempotence : la seconde passe est un constat vide.

    C'est ce qui permet de lancer la commande sans tenir de registre de ce qui a
    déjà été repris, et de la mettre dans une procédure de déploiement.
    """
    client = await poser_client(session, "06 39 98 76 54", "Léa")
    await poser_course_de(session, client, karim, QUAND)

    premiere = await reprendre(session, ecrire=True)
    seconde = await reprendre(session, ecrire=True)

    assert premiere.a_faire
    assert not seconde.a_faire
    assert seconde.inchanges == 1


async def test_le_rapport_couvre_toutes_les_lignes(
    session: AsyncSession, karim: Chauffeur
) -> None:
    """Montage : les quatre familles sont disjointes et exhaustives.

    Sans cette confrontation, une ligne pourrait n'être ni reprise ni signalée —
    un rapport rassurant qui cache ce qu'il n'a pas su traiter. Les fusionnés
    comptent parmi les lignes lues et non parmi les lignes restantes, d'où la
    somme prise **avant** l'écriture.
    """
    await poser_client(session, "+33611111111", "Déjà bonne")
    await poser_client(session, "0639987654", "À normaliser")
    await poser_client(session, "+33639987654", "Doublon")
    await poser_client(session, "06399876541", "Irrécupérable")
    total = await session.scalar(select(func.count()).select_from(Client))

    rapport = await reprendre(session, ecrire=False)

    familles = (
        rapport.inchanges
        + len(rapport.normalises)
        + len(rapport.fusionnes)
        + len(rapport.refuses)
    )
    assert familles == total == 4
