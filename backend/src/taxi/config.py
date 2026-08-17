"""Réglages du backend, lus depuis l'environnement et validés au démarrage."""

from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

# En dépôt, le .env vit à la racine ; une fois le paquet installé dans un
# site-packages, ce chemin ne veut plus rien dire et le .env du répertoire
# d'exécution prend le relais. Les deux sont lus, le second l'emporte.
RACINE_DEPOT = Path(__file__).resolve().parents[3]
FICHIERS_ENV = (RACINE_DEPOT / ".env", Path(".env"))


class ConfigurationError(RuntimeError):
    """La configuration lue depuis l'environnement est inutilisable."""


def _nom_variable(chemin: tuple[int | str, ...]) -> str:
    """Nom de la variable d'environnement correspondant à un champ en défaut."""
    return str(chemin[0]).upper() if chemin else "(configuration)"


class Settings(BaseSettings):
    """Réglages du backend. Toute valeur vient de l'environnement ou du `.env`."""

    model_config = SettingsConfigDict(
        env_file=FICHIERS_ENV,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "sqlite+aiosqlite:///data/taxi.db"
    backend_host: str = "0.0.0.0"
    backend_port: int = Field(default=8080, ge=1, le=65535)

    # La façade MCP est un second processus — `python -m taxi.mcp_server` —, donc
    # un second port : partager `BACKEND_PORT` empêcherait les deux façades de
    # tourner ensemble, et la seconde démarrée mourrait sur « address already in
    # use », une erreur qui ne dit pas que c'est la configuration qui est en
    # cause. Un validateur croisé refuse l'égalité plutôt que de la laisser
    # découvrir au démarrage.
    mcp_port: int = Field(default=8081, ge=1, le=65535)

    # Aucune valeur par défaut : sans jeton, l'API serait ouverte à tous.
    backend_token: SecretStr

    compagnie_timezone: str = "Europe/Paris"
    marge_repositionnement_min: int = Field(default=5, ge=0)
    horizon_reservation_jours: int = Field(default=7, ge=1)

    ban_base_url: str = "https://api-adresse.data.gouv.fr"
    ban_score_minimum: float = Field(default=0.6, ge=0.0, le=1.0)
    # Une voie sans numéro exige davantage qu'un numéro dans une voie. Mesuré sur
    # la BAN le 11 août 2026 : « place de la republique paris » rend une voie à
    # 0,97 et « rue du faubourg saint antoine paris » à 0,98, tandis que « gare
    # de lyon paris » rend « Rue de Lyon » à 0,67 et « gare saint lazare paris »
    # « Rue Saint-Lazare » à 0,71. Le seuil commun de 0,6 laissait passer les
    # deux derniers — un lieu nommé par son usage, rendu par la voie qui porte
    # son nom. Six requêtes ne font pas une campagne : ce seuil se règle, il ne
    # se déduit pas.
    ban_score_minimum_voie: float = Field(default=0.8, ge=0.0, le=1.0)

    osrm_base_url: str = "https://router.project-osrm.org"

    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    google_redirect_uri: str = "http://localhost:8080/google/callback"
    google_token_dir: Path = Path("data/google")
    google_sync_interval_s: int = Field(default=45, ge=1)

    dograh_backend_base_url: str = "http://host.docker.internal:8080"

    @field_validator("backend_token")
    @classmethod
    def _jeton_non_vide(cls, valeur: SecretStr) -> SecretStr:
        """Refuse un jeton vide, et rend la valeur **nettoyée**, jamais la brute.

        Le nettoyage n'est pas cosmétique. La façade lit le jeton d'un en-tête
        `Authorization: Bearer <jeton>` et le nettoie **explicitement** — c'est le
        `.strip()` de `_jeton_presente`, pas le découpage, qui s'en charge : un
        `partition(" ")` ne retire ni un espace de fin ni le second d'un double
        espace. Elle compare donc une valeur nettoyée. Garder ici les
        espaces d'un `BACKEND_TOKEN=" abc "` rendait les deux à jamais
        incomparables : mesuré, l'API répondait 401 au jeton exact **comme** au
        jeton nettoyé, c'est-à-dire à tout. Personne ne pouvait plus l'ouvrir, et
        le refus étant muet par construction, rien ne mettait sur la voie.

        Un espace au bord d'un `.env` édité à la main, ou d'une variable posée
        par un `docker-compose`, est une faute de saisie — pas un jeton que
        quelqu'un aurait voulu.
        """
        nettoye = valeur.get_secret_value().strip()
        if not nettoye:
            raise ValueError(
                "BACKEND_TOKEN est vide ; générer un jeton avec "
                'python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )
        return SecretStr(nettoye)

    @model_validator(mode="after")
    def _deux_ports_distincts(self) -> Self:
        """Deux façades, deux processus, donc deux ports.

        Sans cette garde, l'égalité ne se découvre qu'au démarrage de la seconde,
        par un « address already in use » qui accuse le réseau et non la
        configuration — et seulement si les deux sont lancées dans cet ordre.
        """
        if self.mcp_port == self.backend_port:
            raise ValueError(
                f"MCP_PORT et BACKEND_PORT valent tous deux {self.backend_port} ; "
                "les deux façades sont deux processus et ne peuvent pas écouter "
                "le même port"
            )
        return self

    @field_validator("compagnie_timezone")
    @classmethod
    def _fuseau_connu(cls, valeur: str) -> str:
        try:
            ZoneInfo(valeur)
        except (ZoneInfoNotFoundError, ValueError) as erreur:
            raise ValueError(
                f"COMPAGNIE_TIMEZONE={valeur!r} n'est pas un fuseau connu"
            ) from erreur
        return valeur

    @property
    def fuseau_compagnie(self) -> ZoneInfo:
        """Fuseau d'affichage. Les instants restent stockés en UTC."""
        return ZoneInfo(self.compagnie_timezone)

    @property
    def marge_repositionnement(self) -> timedelta:
        return timedelta(minutes=self.marge_repositionnement_min)

    @property
    def horizon_reservation(self) -> timedelta:
        return timedelta(days=self.horizon_reservation_jours)

    @classmethod
    def charger(cls, **surcharges: object) -> Self:
        """Construit les réglages en nommant les variables d'environnement fautives."""
        try:
            return cls(**surcharges)  # type: ignore[arg-type]
        except ValidationError as erreur:
            # Le rapport de pydantic cite le champ et sa valeur ; on cite la
            # variable d'environnement, et jamais la valeur, qui peut etre un secret.
            details = "\n".join(
                f"  {_nom_variable(faute['loc'])} : {faute['msg']}"
                for faute in erreur.errors()
            )
            raise ConfigurationError(
                f"Configuration du backend inutilisable :\n{details}"
            ) from erreur


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Réglages du processus, lus une seule fois."""
    return Settings.charger()
