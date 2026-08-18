"""Pont entre le planning et les agendas Google des chauffeurs.

Le backend est la source de vérité, Google en est le miroir (décision D2 du
PLAN) : un agenda ne connaît ni marge de repositionnement, ni course suivante à
protéger. Il sert à afficher le planning sur le téléphone du chauffeur sans
qu'on écrive d'interface, et à recueillir les modifications que le chauffeur y
fait.

Ce paquet parle à Google en `httpx` asynchrone, comme `adresses.py` parle à la
BAN et `trajets.py` à OSRM, et **non** par `google-api-python-client` que le
tableau « Stack » du PLAN annonçait. Le motif est écrit dans la story 6.1
d'`AVANCEMENT.md` : ces bibliothèques sont synchrones, donc à porter par un fil
d'exécution dans un backend où tout ce qui touche au réseau est asynchrone, et
elles échappent à `respx` — le pont serait le seul service externe du dépôt dont
les requêtes ne seraient éprouvées nulle part, au moment précis où le risque
n° 3 du PLAN (l'écho de synchronisation) demande le contraire.

Les points d'entrée de Google sont des constantes, jamais des réglages : le
`client_secret` part dans le corps d'une de ces requêtes, et une adresse
configurable est une fuite qui se présente comme un paramètre.
"""
