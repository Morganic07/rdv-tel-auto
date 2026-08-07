import asyncio
import itertools
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from taxi.db import (
    _fabriquer_pragmas,
    creer_engine,
    creer_schema,
    creer_sessionmaker,
    transaction_ecriture,
)
from taxi.models import Chauffeur, Client, Course, maintenant

TABLES_ATTENDUES = {"chauffeur", "client", "course", "journal"}


async def test_les_quatre_tables_existent(engine: AsyncEngine) -> None:
    async with engine.connect() as connexion:
        tables = await connexion.run_sync(
            lambda sync: set(inspect(sync).get_table_names())
        )
    assert tables >= TABLES_ATTENDUES


async def test_base_fichier_en_mode_wal(tmp_path: Path) -> None:
    moteur = creer_engine(f"sqlite+aiosqlite:///{tmp_path}/taxi.db")
    try:
        await creer_schema(moteur)
        async with moteur.connect() as connexion:
            mode = await connexion.scalar(text("PRAGMA journal_mode"))
    finally:
        await moteur.dispose()
    assert mode == "wal"


async def test_le_dossier_de_la_base_est_cree(tmp_path: Path) -> None:
    cible = tmp_path / "sous" / "dossier" / "taxi.db"
    moteur = creer_engine(f"sqlite+aiosqlite:///{cible}")
    try:
        await creer_schema(moteur)
    finally:
        await moteur.dispose()
    assert cible.exists()


async def test_integrite_referentielle_appliquee(session: AsyncSession) -> None:
    client = Client(telephone="+33600000009", prenom="Lea")
    session.add(client)
    await session.flush()

    session.add(
        Course(
            client_id=client.id,
            chauffeur_id=4242,  # aucun chauffeur ne porte cet identifiant
            depart="1 rue de la Paix, Paris",
            depart_latitude=48.86,
            depart_longitude=2.33,
            destination="Gare de Lyon, Paris",
            destination_latitude=48.84,
            destination_longitude=2.37,
            debut=maintenant(),
            duree_trajet_s=900,
        )
    )
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        await session.flush()


class _FauxCurseur:
    """Curseur DBAPI minimal, qui rend le mode de journal qu'on lui dicte."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.instructions: list[str] = []

    def execute(self, sql: str) -> None:
        self.instructions.append(sql)

    def fetchone(self) -> tuple[str]:
        return (self.mode,)

    def close(self) -> None:
        pass


class _FausseConnexion:
    def __init__(self, curseur: _FauxCurseur) -> None:
        self._curseur = curseur

    def cursor(self) -> _FauxCurseur:
        return self._curseur


def test_avertit_si_une_base_fichier_reste_hors_wal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    curseur = _FauxCurseur("delete")
    appliquer = _fabriquer_pragmas(base_fichier=True)
    with caplog.at_level(logging.WARNING):
        appliquer(_FausseConnexion(curseur), None)  # type: ignore[arg-type]

    assert "WAL" in caplog.text
    assert "delete" in caplog.text
    # L'attente sur verrou doit être armée avant la conversion, qui réclame
    # justement un accès exclusif bref.
    assert curseur.instructions[0].startswith("PRAGMA busy_timeout")
    assert curseur.instructions[-1] == "PRAGMA journal_mode=WAL"


async def test_une_url_sans_chemin_reste_une_base_en_memoire(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """« sqlite+aiosqlite:// » est en mémoire, malgré l'absence de « :memory: »."""
    moteur = creer_engine("sqlite+aiosqlite://")
    try:
        with caplog.at_level(logging.WARNING):
            await creer_schema(moteur)
    finally:
        await moteur.dispose()

    assert "WAL" not in caplog.text


def test_une_base_en_memoire_n_avertit_pas(
    caplog: pytest.LogCaptureFixture,
) -> None:
    curseur = _FauxCurseur("memory")
    appliquer = _fabriquer_pragmas(base_fichier=False)
    with caplog.at_level(logging.WARNING):
        appliquer(_FausseConnexion(curseur), None)  # type: ignore[arg-type]

    assert caplog.text == ""


async def test_deux_sessions_partagent_la_base_en_memoire(engine: AsyncEngine) -> None:
    fabrique = creer_sessionmaker(engine)
    async with fabrique() as ecriture:
        ecriture.add(Chauffeur(nom="Nadia"))
        await ecriture.commit()
    async with fabrique() as lecture:
        assert await lecture.scalar(text("SELECT count(*) FROM chauffeur")) == 1


async def test_deux_sessions_sur_fichier_ne_partagent_pas_leur_transaction(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Sans cette fixture, aucun test de concurrence ne prouverait quoi que ce soit.

    La base en mémoire impose `StaticPool` : toutes les sessions y partagent une
    connexion, donc une transaction. Un `asyncio.gather` de deux réservations y
    verrait chaque tâche lire les écritures non commitées de l'autre, et
    passerait au vert sur un code qui échoue en production. Ce test tient la
    propriété dont la story 2.2 dépendra.
    """
    async with (
        sessions_independantes() as premiere,
        sessions_independantes() as seconde,
    ):
        connexion_1 = (await premiere.connection()).sync_connection
        connexion_2 = (await seconde.connection()).sync_connection
        assert connexion_1 is not None and connexion_2 is not None
        assert (
            connexion_1.connection.dbapi_connection
            is not connexion_2.connection.dbapi_connection
        )

        premiere.add(Chauffeur(nom="Karim"))
        await premiere.flush()
        # Écrit mais non commité : la seconde session ne doit rien en voir.
        assert await seconde.scalar(select(func.count()).select_from(Chauffeur)) == 0

        await premiere.commit()
        assert await seconde.scalar(select(func.count()).select_from(Chauffeur)) == 1


_numeros = itertools.count(1)


async def test_deux_ecritures_concurrentes_sont_serialisees(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Deux tâches réellement en parallèle, pas deux appels l'un après l'autre.

    `BEGIN IMMEDIATE` prend le verrou d'écriture dès l'ouverture : la seconde
    tâche attend son tour au lieu de lire un état déjà périmé. Sans lui, SQLite
    ouvre en mode différé et les deux liraient le même planning vide avant
    d'écrire toutes les deux.
    """
    ordre: list[str] = []

    async def ecrire(nom: str, pause: float) -> None:
        async with (
            sessions_independantes() as session,
            transaction_ecriture(session),
        ):
            ordre.append(f"debut {nom}")
            # Sans le verrou immédiat, l'autre tâche s'intercale ici.
            await asyncio.sleep(pause)
            session.add(Chauffeur(nom=nom))
            ordre.append(f"fin {nom}")

    await asyncio.gather(ecrire("Karim", 0.05), ecrire("Sonia", 0.0))

    # Aucun entrelacement : une transaction se termine avant que l'autre commence.
    assert ordre in (
        ["debut Karim", "fin Karim", "debut Sonia", "fin Sonia"],
        ["debut Sonia", "fin Sonia", "debut Karim", "fin Karim"],
    ), ordre
    async with sessions_independantes() as lecture:
        assert await lecture.scalar(select(func.count()).select_from(Chauffeur)) == 2


async def test_deux_reservations_sur_le_meme_creneau_ne_passent_pas_toutes_deux(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """Le filet de dernier recours, quand la sérialisation a été oubliée.

    Deux tâches qui vérifient chacune un planning vide, le trouvent libre, et
    écrivent : l'index unique partiel en refuse une. Une réussite, un refus,
    jamais deux réussites — ce que le critère de la story 2.2 exigera.
    """
    quand = datetime(2026, 6, 3, 10, tzinfo=UTC)

    async def reserver(prenom: str) -> str:
        async with sessions_independantes() as session:
            chauffeur = await session.scalar(select(Chauffeur).limit(1))
            assert chauffeur is not None
            client = Client(telephone=f"+336{next(_numeros):08d}", prenom=prenom)
            session.add(client)
            await session.flush()
            session.add(
                Course(
                    client_id=client.id,
                    chauffeur_id=chauffeur.id,
                    depart="a",
                    depart_latitude=48.85,
                    depart_longitude=2.37,
                    destination="b",
                    destination_latitude=48.88,
                    destination_longitude=2.35,
                    debut=quand,
                    duree_trajet_s=1200,
                )
            )
            try:
                await session.commit()
            except IntegrityError as erreur:
                # Nommer les colonnes : sans cela, une collision sur le
                # téléphone du client passerait aussi pour un refus, et le test
                # resterait vert même sans l'index qu'il est seul à prouver.
                # SQLite désigne les colonnes de l'index, pas son nom.
                assert "course.chauffeur_id, course.debut" in str(erreur), erreur
                return "refus"
            return "reussite"

    async with sessions_independantes() as amorce:
        amorce.add(Chauffeur(nom="Karim"))
        await amorce.commit()

    verdicts = await asyncio.gather(reserver("Lea"), reserver("Nour"))

    assert sorted(verdicts) == ["refus", "reussite"], verdicts
    async with sessions_independantes() as lecture:
        assert await lecture.scalar(select(func.count()).select_from(Course)) == 1


async def test_une_session_deja_en_transaction_est_refusee_clairement(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """SQLAlchemy ouvre une transaction dès la première lecture.

    `BEGIN IMMEDIATE` ne peut alors plus rien : le verrou serait pris trop tard.
    Le refus doit dire quoi faire, plutôt que de laisser sortir le « transaction
    is already begun » de SQLAlchemy — c'est le premier usage venu à l'esprit,
    lire le chauffeur puis ouvrir le bloc, et il casse.
    """
    async with sessions_independantes() as session:
        await session.get(Chauffeur, 1)  # autobegin
        assert session.in_transaction()

        with pytest.raises(InvalidRequestError, match="sans transaction ouverte"):
            async with transaction_ecriture(session):
                pass


async def test_le_verrou_n_est_pas_tenu_pendant_les_appels_reseau(
    sessions_independantes: async_sessionmaker[AsyncSession],
) -> None:
    """La séquence en deux passes, celle que le contrat prescrit.

    Tout tenir dans une seule passe verrouillée fait expirer le concurrent :
    `busy_timeout` vaut 5 s, et deux appels OSRM peuvent en prendre 10. Mesuré —
    6 s dans le bloc, et le second abandonne sur « database is locked ».

    Ici la lenteur est hors du bloc : les deux tâches aboutissent.
    """

    async def reserver(nom: str, reseau: float) -> str:
        # Passe 1, hors verrou : ce qui parle au réseau.
        await asyncio.sleep(reseau)
        # Passe 2, sous verrou : rien que du SQL.
        async with sessions_independantes() as session, transaction_ecriture(session):
            session.add(Chauffeur(nom=nom))
        return nom

    faits = await asyncio.gather(reserver("Karim", 6.0), reserver("Sonia", 0.0))

    assert sorted(faits) == ["Karim", "Sonia"]
