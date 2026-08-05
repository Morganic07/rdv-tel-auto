from collections.abc import Iterator

import pytest

from taxi.config import Settings, get_settings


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
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
