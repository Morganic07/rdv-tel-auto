from datetime import timedelta
from pathlib import Path

import pytest

from taxi.config import ConfigurationError, Settings, get_settings

JETON = "jeton-de-test-sans-valeur"


def charger(**surcharges: object) -> Settings:
    """Charge les réglages. La fixture `env_isole` a déjà neutralisé le .env."""
    return Settings.charger(**surcharges)


def test_jeton_absent_refuse_le_demarrage() -> None:
    with pytest.raises(ConfigurationError) as echec:
        charger()
    assert "BACKEND_TOKEN" in str(echec.value)


def test_jeton_vide_refuse_le_demarrage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKEND_TOKEN", "   ")
    with pytest.raises(ConfigurationError) as echec:
        charger()
    assert "BACKEND_TOKEN est vide" in str(echec.value)


def test_un_jeton_borde_d_espaces_est_nettoye(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sans ce nettoyage, l'API devenait inaccessible à tout le monde.

    La façade compare une valeur tirée d'un en-tête `Authorization: Bearer …`,
    que `_jeton_presente` nettoie par un `.strip()` explicite — le découpage, lui,
    laisse passer un espace de fin. Un `BACKEND_TOKEN`
    qui les garde ne peut donc plus jamais coïncider : mesuré sur l'API réelle,
    401 au jeton exact **comme** au jeton nettoyé — plus aucune valeur n'ouvrait
    la porte, et le refus muet ne disait pas pourquoi.
    """
    monkeypatch.setenv("BACKEND_TOKEN", f"  {JETON}\t")

    settings = charger()

    assert settings.backend_token.get_secret_value() == JETON


def test_valeurs_par_defaut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    settings = charger()
    assert settings.backend_token.get_secret_value() == JETON
    assert settings.backend_port == 8080
    assert settings.compagnie_timezone == "Europe/Paris"
    assert settings.marge_repositionnement == timedelta(minutes=5)
    assert settings.horizon_reservation == timedelta(days=7)
    assert settings.ban_score_minimum == 0.6
    assert str(settings.fuseau_compagnie) == "Europe/Paris"


def test_surcharge_par_environnement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    monkeypatch.setenv("MARGE_REPOSITIONNEMENT_MIN", "12")
    monkeypatch.setenv("HORIZON_RESERVATION_JOURS", "3")
    monkeypatch.setenv("BAN_SCORE_MINIMUM", "0.9")
    settings = charger()
    assert settings.marge_repositionnement == timedelta(minutes=12)
    assert settings.horizon_reservation == timedelta(days=3)
    assert settings.ban_score_minimum == 0.9


def test_fuseau_inconnu_refuse_le_demarrage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    monkeypatch.setenv("COMPAGNIE_TIMEZONE", "Europe/Toulouse")
    with pytest.raises(ConfigurationError) as echec:
        charger()
    assert "COMPAGNIE_TIMEZONE" in str(echec.value)


def test_score_hors_bornes_refuse_le_demarrage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    monkeypatch.setenv("BAN_SCORE_MINIMUM", "1.5")
    with pytest.raises(ConfigurationError) as echec:
        charger()
    assert "BAN_SCORE_MINIMUM" in str(echec.value)
    # Le rapport nomme la variable mais ne recopie jamais sa valeur : une autre
    # variable en defaut pourrait etre un secret.
    assert "1.5" not in str(echec.value)


def test_deux_facades_sur_le_meme_port_refusent_le_demarrage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Les deux façades sont deux processus : le même port les rend exclusives.

    Sans cette garde, l'égalité ne se voit qu'au lancement de la seconde, sur un
    « address already in use » qui accuse le réseau et non la configuration.
    """
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    monkeypatch.setenv("MCP_PORT", "8080")
    with pytest.raises(ConfigurationError) as echec:
        charger()
    assert "MCP_PORT" in str(echec.value)
    assert "BACKEND_PORT" in str(echec.value)


def test_les_ports_par_defaut_ne_se_marchent_pas_dessus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Le montage par défaut doit passer, sans quoi la garde ci-dessus bloque tout."""
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    settings = charger()
    assert settings.mcp_port != settings.backend_port


def test_le_jeton_ne_fuit_pas_dans_les_traces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    settings = charger()
    assert JETON not in repr(settings)
    assert JETON not in str(settings)


def test_lit_un_fichier_env(tmp_path: Path) -> None:
    fichier = tmp_path / ".env"
    fichier.write_text(
        f"BACKEND_TOKEN={JETON}\nMARGE_REPOSITIONNEMENT_MIN=9\n", encoding="utf-8"
    )
    settings = charger(_env_file=fichier)
    assert settings.backend_token.get_secret_value() == JETON
    assert settings.marge_repositionnement == timedelta(minutes=9)


def test_l_environnement_prime_sur_le_fichier_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fichier = tmp_path / ".env"
    fichier.write_text("BACKEND_TOKEN=jeton-du-fichier\n", encoding="utf-8")
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    settings = charger(_env_file=fichier)
    assert settings.backend_token.get_secret_value() == JETON


def test_get_settings_ne_lit_l_environnement_qu_une_fois(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BACKEND_TOKEN", JETON)
    premier = get_settings()
    assert premier.backend_token.get_secret_value() == JETON
    assert get_settings() is premier
