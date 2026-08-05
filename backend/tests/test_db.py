import logging
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from taxi.db import (
    _fabriquer_pragmas,
    creer_engine,
    creer_schema,
    creer_sessionmaker,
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
    with pytest.raises(IntegrityError):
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
