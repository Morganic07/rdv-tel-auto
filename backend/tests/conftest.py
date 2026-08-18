from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from taxi.config import Settings, get_settings
from taxi.db import creer_engine, creer_schema, creer_sessionmaker, get_engine
from taxi.google.auth import oublier_les_demandes
from taxi.trajets import vider_cache


@pytest.fixture(autouse=True)
def env_isole(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Coupe les tests de l'environnement de la machine et du .env local.

    La liste des variables est dérivée du modèle : un champ ajouté à Settings est
    neutralisé sans que personne ait à y penser.
    """
    for nom in Settings.model_fields:
        monkeypatch.delenv(nom.upper(), raising=False)
        monkeypatch.delenv(nom, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    # get_engine est lui aussi mis en cache : sans purge, un test hériterait du
    # moteur d'un test précédent, construit sur une autre base.
    get_settings.cache_clear()
    get_engine.cache_clear()
    # Le cache des durées vit dans le module : sans purge, un test hériterait
    # d'une durée posée par un autre et passerait sans jamais appeler OSRM.
    vider_cache()
    # Même raison pour les liens d'autorisation Google en attente : un état émis
    # par un test resterait valable dans le suivant, et un test qui vérifie
    # qu'un état ne sert qu'une fois passerait sur un état émis ailleurs.
    oublier_les_demandes()
    yield
    get_settings.cache_clear()
    get_engine.cache_clear()
    vider_cache()
    oublier_les_demandes()


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """Base neuve en mémoire, une par test."""
    moteur = creer_engine("sqlite+aiosqlite:///:memory:")
    await creer_schema(moteur)
    yield moteur
    await moteur.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    fabrique = creer_sessionmaker(engine)
    async with fabrique() as ouverte:
        yield ouverte


@pytest.fixture
async def engine_fichier(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """Base sur fichier, pool ordinaire : deux sessions, deux connexions.

    La fixture `engine` ouvre la base en mémoire, ce qui impose `StaticPool` —
    sans lui, chaque connexion ouvrirait sa propre base vide. Toutes les sessions
    y partagent donc une connexion unique, donc une transaction unique : deux
    tâches lancées en parallèle n'y verraient ni lecture obsolète, ni écriture
    perdue, ni « database is locked ». Un test de concurrence écrit dessus
    passerait au vert sur un code qui échoue en production.

    Cette fixture-ci reproduit les conditions réelles — un fichier, WAL, le
    `busy_timeout` — et c'est elle qu'exigent les stories touchant à la
    concurrence.
    """
    moteur = creer_engine(f"sqlite+aiosqlite:///{tmp_path / 'taxi.db'}")
    await creer_schema(moteur)
    yield moteur
    await moteur.dispose()


@pytest.fixture
def sessions_independantes(
    engine_fichier: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    """Fabrique de sessions qui ne partagent ni connexion ni transaction."""
    return creer_sessionmaker(engine_fichier)
