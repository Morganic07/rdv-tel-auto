from collections.abc import AsyncIterator, Iterator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from taxi.config import Settings, get_settings
from taxi.db import creer_engine, creer_schema, creer_sessionmaker, get_engine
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
    yield
    get_settings.cache_clear()
    get_engine.cache_clear()
    vider_cache()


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
