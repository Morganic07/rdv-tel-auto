"""Ce que le cycle de vie de l'application pose, et que les routes relisent.

Trois valeurs — les réglages, la fabrique de sessions, le client HTTP partagé —
posées dans `app.state` par `creer_app` et lues par chaque route qui en a
besoin. Elles vivaient dans `api.py`, où elles sont nées ; elles en sont sorties
au lot 6, quand les routes du pont Google ont eu besoin des mêmes.

**Le motif est un cycle d'imports, pas un rangement.** `taxi.google.routes`
déclare des routes, donc a besoin de ces trois alias ; `api.py` monte ces routes,
donc importe `taxi.google.routes`. Les laisser dans `api.py` faisait que chacun
des deux modules devait être chargé avant l'autre. Un import différé dans
`creer_app` — le procédé employé pour `mcp_server` — ne referme le cas que si
`taxi.api` est toujours importé le premier, ce que rien ne garantit : un outil
qui importe `taxi.google.routes` seul obtenait un `taxi.api` à moitié construit,
et l'erreur ne désignait pas la cause. Un module que les deux importent n'a pas
ce défaut.
"""

from typing import Annotated

import httpx
from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from taxi.config import Settings


def reglages_de(request: Request) -> Settings:
    """Réglages du processus. Publique : le middleware du jeton s'en sert aussi,
    et il précède le routage, donc aucune dépendance ne peut les lui donner."""
    valeur: Settings = request.app.state.reglages
    return valeur


def fabrique_de(request: Request) -> async_sessionmaker[AsyncSession]:
    valeur: async_sessionmaker[AsyncSession] = request.app.state.fabrique
    return valeur


def client_http_de(request: Request) -> httpx.AsyncClient:
    valeur: httpx.AsyncClient = request.app.state.client_http
    return valeur


Reglages = Annotated[Settings, Depends(reglages_de)]
Sessions = Annotated[async_sessionmaker[AsyncSession], Depends(fabrique_de)]
ClientHttp = Annotated[httpx.AsyncClient, Depends(client_http_de)]
