import itertools
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, InvalidRequestError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from taxi.models import (
    Chauffeur,
    Client,
    Course,
    EntreeJournal,
    OperationIdempotente,
    StatutCourse,
)

PARIS = ZoneInfo("Europe/Paris")
_compteur = itertools.count(1)


async def poser_course(session: AsyncSession, **surcharges: object) -> Course:
    # Un compteur, et surtout pas id() du dictionnaire de kwargs : CPython
    # recycle les adresses, deux appels successifs pourraient poser le même nom
    # et faire échouer le flush sur la mauvaise contrainte.
    rang = next(_compteur)
    chauffeur = Chauffeur(nom=f"Chauffeur {rang}")
    client = Client(telephone=f"+3360{rang:08d}", prenom="Ines")
    session.add_all([chauffeur, client])
    await session.flush()

    champs: dict[str, object] = {
        "client_id": client.id,
        "chauffeur_id": chauffeur.id,
        "depart": "12 rue du Faubourg Saint-Antoine, Paris",
        "depart_latitude": 48.85,
        "depart_longitude": 2.37,
        "destination": "Gare du Nord, Paris",
        "destination_latitude": 48.88,
        "destination_longitude": 2.35,
        "debut": datetime(2026, 8, 10, 14, 30, tzinfo=PARIS),
        "duree_trajet_s": 1200,
    }
    champs.update(surcharges)
    course = Course(**champs)
    session.add(course)
    await session.flush()
    return course


async def test_un_instant_revient_en_utc(session: AsyncSession) -> None:
    course = await poser_course(session)
    session.expunge_all()

    relue = await session.scalar(select(Course).where(Course.id == course.id))
    assert relue is not None
    assert relue.debut.tzinfo is not None
    assert relue.debut == datetime(2026, 8, 10, 12, 30, tzinfo=UTC)
    assert relue.debut.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    ("heure_locale", "attendu_utc"),
    [
        # Heure d'hiver : Paris est à UTC+1.
        (
            datetime(2026, 1, 15, 14, 30, tzinfo=PARIS),
            datetime(2026, 1, 15, 13, 30, tzinfo=UTC),
        ),
        # Heure d'été : UTC+2. Le même 14 h 30 dit au téléphone ne désigne pas
        # le même instant selon la saison.
        (
            datetime(2026, 8, 15, 14, 30, tzinfo=PARIS),
            datetime(2026, 8, 15, 12, 30, tzinfo=UTC),
        ),
    ],
)
async def test_le_changement_d_heure_ne_deforme_pas_l_instant(
    session: AsyncSession, heure_locale: datetime, attendu_utc: datetime
) -> None:
    course = await poser_course(session, debut=heure_locale)
    session.expunge_all()

    relue = await session.scalar(select(Course).where(Course.id == course.id))
    assert relue is not None
    assert relue.debut == attendu_utc
    # Et l'aller-retour rend bien l'heure que le client a énoncée.
    assert relue.debut.astimezone(PARIS).strftime("%H:%M") == "14:30"


async def test_un_instant_naif_est_refuse(session: AsyncSession) -> None:
    with pytest.raises(StatementError) as echec:
        await poser_course(session, debut=datetime(2026, 8, 10, 14, 30))
    assert "instant naïf refusé" in str(echec.value)


async def test_la_fin_decoule_du_debut_et_de_la_duree(session: AsyncSession) -> None:
    course = await poser_course(session, duree_trajet_s=900)
    assert course.fin == course.debut + timedelta(minutes=15)


async def test_statut_par_defaut(session: AsyncSession) -> None:
    course = await poser_course(session)
    assert course.statut is StatutCourse.PREVUE
    session.expunge_all()

    relue = await session.scalar(select(Course).where(Course.id == course.id))
    assert relue is not None
    assert relue.statut is StatutCourse.PREVUE


async def test_le_statut_est_stocke_en_clair_dans_la_base(
    session: AsyncSession,
) -> None:
    """La valeur du membre, pas son nom : une requête SQL doit pouvoir le lire."""
    course = await poser_course(session)
    stocke = await session.scalar(
        text("SELECT statut FROM course WHERE id = :id"), {"id": course.id}
    )
    assert stocke == "prevue"


async def test_un_telephone_client_est_unique(session: AsyncSession) -> None:
    session.add(Client(telephone="+33611111111", prenom="Ali"))
    await session.flush()
    session.add(Client(telephone="+33611111111", prenom="Alice"))
    # Sans `match`, ce test passerait sur n'importe quelle violation — NOT NULL,
    # CHECK — et cesserait de prouver l'unicité qu'il annonce.
    with pytest.raises(
        IntegrityError, match=r"UNIQUE constraint failed: client\.telephone"
    ):
        await session.flush()


async def test_une_cle_d_idempotence_ne_sert_qu_une_fois(session: AsyncSession) -> None:
    """C'est la base qui tranche entre deux rejeux, pas le code applicatif.

    La clé porte la clé primaire de `idempotence` : deux appels simultanés
    passent forcément l'un après l'autre sous le verrou d'écriture, et le second
    se heurte à la contrainte plutôt que de mémoriser un second résultat pour la
    même demande.

    La colonne portait autrefois sur `course`. Elle ne pouvait retenir qu'une clé
    par course, alors qu'une même course est réservée, déplacée puis annulée —
    trois écritures, trois clés.
    """
    session.add(
        OperationIdempotente(
            cle="appel-42", operation="reserver", empreinte="abc", resultat="{}"
        )
    )
    await session.flush()
    session.add(
        OperationIdempotente(
            cle="appel-42", operation="reserver", empreinte="abc", resultat="{}"
        )
    )
    # La contrainte est nommée dans l'assertion : sans cela le test passerait
    # aussi bien sur n'importe quelle autre violation d'unicité.
    with pytest.raises(IntegrityError, match=r"idempotence\.cle"):
        await session.flush()


async def test_la_base_refuse_un_statut_inconnu(session: AsyncSession) -> None:
    """Le refus doit venir de la base, pas de l'ORM.

    Sans contrainte, une écriture faite hors du modèle — script de reprise,
    outil externe — passerait, et n'exploserait qu'à la relecture.
    """
    course = await poser_course(session)
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        await session.execute(
            text("UPDATE course SET statut = 'nimportequoi' WHERE id = :id"),
            {"id": course.id},
        )


async def test_une_relation_non_chargee_refuse_clairement(
    session: AsyncSession,
) -> None:
    """Plutôt que le MissingGreenlet illisible du chargement paresseux."""
    course = await poser_course(session)
    session.expunge_all()

    relue = await session.scalar(select(Course).where(Course.id == course.id))
    assert relue is not None
    with pytest.raises(InvalidRequestError, match="lazy='raise_on_sql'"):
        _ = relue.chauffeur


async def test_une_relation_chargee_explicitement_est_lisible(
    session: AsyncSession,
) -> None:
    course = await poser_course(session)
    session.expunge_all()

    relue = await session.scalar(
        select(Course)
        .where(Course.id == course.id)
        .options(selectinload(Course.chauffeur), selectinload(Course.client))
    )
    assert relue is not None
    assert relue.chauffeur.nom.startswith("Chauffeur ")
    assert relue.client.prenom == "Ines"


async def test_un_chauffeur_qui_porte_des_courses_ne_se_supprime_pas(
    session: AsyncSession,
) -> None:
    """Le refus vient de la clé étrangère, pas d'une dissociation ratée.

    Sans `passive_deletes`, SQLAlchemy tenterait d'abord de mettre
    `course.chauffeur_id` à NULL — une écriture destructrice.
    """
    course = await poser_course(session)
    chauffeur = await session.get(Chauffeur, course.chauffeur_id)
    assert chauffeur is not None

    await session.delete(chauffeur)
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        await session.flush()


async def test_une_duree_negative_est_refusee(session: AsyncSession) -> None:
    with pytest.raises(IntegrityError, match="duree_trajet_positive"):
        await poser_course(session, duree_trajet_s=-1)


async def test_le_journal_horodate_en_utc(session: AsyncSession) -> None:
    session.add(EntreeJournal(operation="reserver", arguments='{"telephone":"+336"}'))
    await session.flush()
    session.expunge_all()

    entree = await session.scalar(select(EntreeJournal))
    assert entree is not None
    assert entree.horodatage.tzinfo is not None
    assert entree.horodatage.utcoffset() == timedelta(0)
    assert entree.succes is True


@pytest.mark.parametrize(
    ("colonne", "valeur", "contrainte"),
    [
        ("depart_latitude", 999.0, "depart_latitude_bornee"),
        ("depart_longitude", -4000.0, "depart_longitude_bornee"),
        ("destination_latitude", -91.0, "destination_latitude_bornee"),
        ("destination_longitude", 200.0, "destination_longitude_bornee"),
    ],
)
async def test_la_table_refuse_une_coordonnee_hors_bornes(
    session: AsyncSession, colonne: str, valeur: float, contrainte: str
) -> None:
    """`Point` borne à la construction, mais rien n'oblige à passer par lui.

    Vérifié avant : une course de latitude 999 s'insérait sans broncher, et la
    règle de conflit reconstruisait ensuite un `Point` depuis ces colonnes — qui
    levait sur la jambe de repositionnement d'un autre client.
    """
    with pytest.raises(IntegrityError, match=contrainte):
        await poser_course(session, **{colonne: valeur})


async def test_la_table_refuse_une_course_de_duree_nulle(
    session: AsyncSession,
) -> None:
    """Fin égale au début : plus rien ne la chevauche, elle recouvre n'importe quoi.

    `Creneau` refuse déjà ce cas ; la table est la dernière défense pour les
    écritures qui ne passent pas par lui — le pont Google, un import, une
    correction à la main.
    """
    with pytest.raises(IntegrityError, match="duree_trajet_positive"):
        await poser_course(session, duree_trajet_s=0)
