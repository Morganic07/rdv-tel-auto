# PLAN — Standard téléphonique automatique pour une compagnie de taxi

Un agent vocal décroche à la place du standardiste et tient le planning des courses
en direct : il prend une réservation, la déplace, la décale en cas de retard, ou
l'annule. Il ne décide rien seul — il interroge un backend qui détient la vérité du
planning et qui peut lui répondre non, avec le motif.

## Périmètre de la v1

Quatre situations, dans cet ordre de difficulté croissante :

1. **Demande de taxi** — le client donne son adresse, son heure et sa destination ;
   l'agent trouve un créneau et pose la course.
2. **Changement d'horaire** — le client rappelle ; l'agent retrouve sa réservation à
   partir de son numéro, vérifie que le nouveau créneau est libre, déplace.
3. **Retard ou avance** — l'agent décale la course et restitue au client l'impact
   sur la course suivante du chauffeur quand il y en a un.
4. **Annulation** — le créneau est libéré et redevient disponible immédiatement.

La v1 est finie quand ces quatre situations tiennent **au téléphone, sur un vrai
numéro**, avec les agendas Google des chauffeurs à jour, **et** qu'elles résistent
aux cas tordus : client qui raccroche en cours, adresse incompréhensible, Google
indisponible, deux appels visant le même créneau.

Hors périmètre v1 : paiement, course immédiate en maraude, affectation optimisée
d'une grande flotte, interface web pour le dispatcher, comptes clients.

## Cadre d'exploitation retenu

| Paramètre | Valeur | Raison |
|---|---|---|
| Flotte | 2 à 3 chauffeurs | Le conflit de créneau arrive naturellement sans devenir un problème d'optimisation |
| Amplitude | 24 h / 24 | Supprime la question du décalage en dehors des heures d'ouverture |
| Horizon | J+7 | Assez pour remplir un planning, assez court pour rester lisible |
| Langue | Français uniquement | Adresses françaises, voix et transcription francophones |
| Données client | Numéro de téléphone et prénom | Aucune donnée sensible ; les clients sont inventés |

## Architecture

Quatre morceaux, dont un seul est à écrire.

```
   Appel téléphonique
          │
   ┌──────▼──────────────────────────────┐
   │ Dograh (configuré, non écrit)       │   téléphonie, transcription,
   │ graphe de conversation + outils     │   LLM, voix, interruptions
   └──────┬──────────────────────────────┘
          │  REST puis MCP (Bearer)
   ┌──────▼──────────────────────────────┐
   │ Backend courses  ← LE SEUL CODE     │
   │ SQLite · règle de conflit · cascade │
   └───┬───────────────┬─────────────┬───┘
       │               │             │
   ┌───▼────┐   ┌──────▼──────┐  ┌───▼──────────────┐
   │  BAN   │   │    OSRM     │  │ Agendas Google   │
   │adresses│   │durées trajet│  │ (bidirectionnel) │
   └────────┘   └─────────────┘  └──────────────────┘
```

**Dograh** tient l'appel de bout en bout. On le configure, on ne l'écrit pas. La
définition du graphe de conversation est versionnée dans le dépôt en JSON, pas
seulement cliquée dans l'interface.

**Le backend courses** est la seule source de vérité. Il connaît les chauffeurs, les
courses, les durées de trajet et les marges de repositionnement. Il expose cinq
opérations et rien d'autre :

| Opération | Réponse |
|---|---|
| `chercher_disponibilite(départ, destination, heure_souhaitée)` | Créneaux possibles avec le chauffeur pressenti |
| `reserver(téléphone, prénom, départ, destination, créneau)` | Identifiant de course, ou refus si le créneau vient d'être pris |
| `retrouver_courses(téléphone)` | Les courses à venir de ce numéro |
| `deplacer(téléphone, course_id, nouvelle_heure)` | Accord, ou **refus motivé** nommant la course suivante et le temps qui manque |
| `annuler(téléphone, course_id)` | Confirmation et libération du créneau |

Le numéro figure dans les quatre opérations qui touchent à une course parce que
c'est lui qui désigne le client : le jeton de service authentifie l'agent, pas la
personne au bout du fil. Une course qui n'appartient pas au numéro présenté est
introuvable, du même refus qu'un identifiant qui ne désigne rien — les
identifiants se suivent, et un refus distinct les rendrait énumérables.

**La BAN et OSRM** règlent les deux problèmes que le métier ne peut pas trancher :
transformer une adresse dictée au téléphone en adresse réelle, et savoir combien de
temps il faut pour aller d'un point à un autre.

## Décisions et justifications

### D1 — Dograh plutôt qu'un pipeline vocal maison ou une plateforme hébergée

Dograh (BSD-2, ~5 100 étoiles, activité quotidienne) est bâti sur Pipecat, le socle
de référence des agents vocaux Python. Il apporte déjà la téléphonie (Twilio,
Telnyx, Vonage, Plivo, Asterisk et d'autres), la gestion des interruptions, le
traçage des appels, et surtout des outils appelables **pendant** la conversation.

Écarté : écrire directement sur Pipecat, qui redonne tout à faire pour le même
résultat ; Vapi et Retell, qui facturent à la minute et interdisent l'auto-hébergement,
incompatible avec un embryon de produit qu'on veut pouvoir déployer soi-même.

### D2 — Le backend est la source de vérité, Google en est le miroir

Un agenda Google ne connaît ni chauffeur, ni marge de repositionnement, ni
« course suivante à protéger ». Il ne sait dire qu'occupé ou libre. Toute la logique
de conflit reste donc à écrire quoi qu'il arrive : autant qu'elle vive dans une base
qui la modélise correctement, et que Google serve à ce pour quoi il est bon —
afficher le planning sur le téléphone du chauffeur, sans qu'on écrive d'interface.

### D3 — Synchronisation bidirectionnelle, avec rollback en cas de conflit

Le chauffeur peut déplacer une course depuis son agenda. Le backend relit les
agendas par appels incrémentaux (`syncToken`) toutes les 45 secondes — plus simple
que les notifications *push* de Google, qui exigent une URL publique et un
réabonnement hebdomadaire, et parfaitement suffisant à cette échelle.

Si la modification du chauffeur est compatible avec le planning, elle est adoptée.
Si elle crée un conflit, **le backend repose l'événement à sa place d'origine** et
journalise le rejet. Le chauffeur voit sa modification annulée : c'est brutal, mais
c'est la seule lecture cohérente de « le backend est la source de vérité ». La
tolérance à ce comportement sera à réévaluer au contact d'un vrai chauffeur.

Chaque course mémorise l'empreinte de la dernière version poussée vers Google. À la
relecture, un événement identique à cette empreinte est ignoré : sans cela le
backend réagirait à ses propres écritures et la boucle ne s'arrêterait jamais.

### D4 — REST d'abord, façade MCP ensuite

La logique métier est écrite et testée une fois, puis exposée deux fois. REST
(`HTTP API tool` de Dograh) sert à construire et déboguer : les erreurs y sont
lisibles et un `curl` suffit à rejouer un cas. La façade MCP vient par-dessus la même
logique, en Streamable HTTP avec jeton *Bearer* — le seul mode que le client MCP de
Dograh accepte. Elle rend le calendrier réutilisable par d'autres agents sans rien
réécrire.

Écarté : les serveurs MCP calendrier existants (`nspady/google-calendar-mcp`,
`taylorwilsdon/google_workspace_mcp`). Ils parlent stdio, pensés pour un assistant de
bureau, et ne portent aucune notion de flotte ni de conflit. Les brancher coûterait
une passerelle stdio→HTTP pour n'obtenir qu'un accès brut à Google.

### D5 — Base Adresse Nationale pour les adresses

Service public français, gratuit, sans clé. Il rend une adresse normalisée, ses
coordonnées et un **score de confiance** — ce dernier point est ce qui compte : il
donne à l'agent un critère objectif pour décider s'il confirme ou s'il fait répéter.

### D6 — OSRM pour les durées de trajet

Sans durée réelle, la marge entre deux courses est un chiffre arbitraire et la
cascade de retard ne veut rien dire. Serveur de démonstration public en
développement ; instance dédiée avant la mise en production, sa politique d'usage
interdisant le trafic applicatif.

### D7 — SQLite, et pourquoi c'est suffisant

Trois chauffeurs, un horizon d'une semaine, quelques dizaines de courses : le volume
ne justifie aucun serveur de base de données. En mode WAL, SQLite encaisse largement
la charge d'un standard téléphonique. La pose d'un créneau s'effectue dans une
transaction en écriture immédiate — vérifier puis écrire en deux temps laisserait
passer deux appels simultanés sur le même créneau.

### D8 — Instants en UTC, affichage en Europe/Paris

Tout est stocké en UTC. La conversion vers le fuseau de la compagnie se fait à la
frontière : ce que l'agent dit, ce qu'il lit. Les changements d'heure d'été et
d'hiver ne doivent jamais atteindre la règle de conflit.

### D9 — Outils idempotents

Un agent vocal réessaie : il perd le fil, le client répète, la transcription
bafouille. Chaque opération d'écriture accepte une clé d'idempotence ; un second
appel identique rend le même résultat au lieu de créer une deuxième course.

### D10 — Les suggestions de forme de la revue du lot 1 sont abandonnées

Nommage, découpage de modules, commentaires à retoucher : la revue croisée de fin de
lot 1 en a rendu quatorze, dont aucune ne décrivait un défaut observable. **Leur
liste n'a pas été conservée** — cette décision ne se rouvre donc pas depuis le dépôt,
et relancer une revue coûtera toujours moins cher que d'entretenir un inventaire
qu'on ne traite jamais. Les deux constats de couverture rendus par la même revue,
eux, sont retenus et vivent en 7.7 ; la story 7.6 vient d'ailleurs, du lancement réel
de la story 2.1.

### D11 — Le pont Google parle `httpx`, et non `google-api-python-client`

Décidé à la story 6.1, contre ce que le tableau ci-dessous annonçait depuis le
cadrage. Trois raisons, dans l'ordre de leur poids.

**Les bibliothèques de Google sont synchrones.** Tout ce qui touche au réseau
ici est asynchrone, et les employer imposerait de porter chaque appel dans un
fil d'exécution — pour un besoin qui se réduit à quatre requêtes REST : deux sur
le point d'entrée des jetons, deux sur celui des calendriers.

**Elles échappent à `respx`.** Leurs requêtes partent par `requests`, que les
tests du dépôt n'interceptent pas : le pont serait le seul service externe dont
aucune requête ne serait éprouvée, au moment précis où le risque n° 3 — l'écho
de synchronisation — demande le contraire, et où la story 6.3 exige un test qui
reproduise réellement une poussée suivie d'une relecture.

**Ce qu'elles apportent ici est mince.** L'échange d'un code, le
rafraîchissement d'un jeton et deux appels de calendrier tiennent dans ce que
`adresses.py` fait déjà pour la BAN. La partie délicate d'OAuth — validation de
jeton d'identité, PKCE — ne concerne pas un client confidentiel qui garde son
secret sur son serveur.

Ce que la décision coûte, et qui est réel : le rafraîchissement, la lecture des
codes d'erreur et l'expiration sont écrits ici plutôt que reçus. Ils sont
couverts par `test_google_auth.py`, et la ligne du tableau ci-dessous est
corrigée en conséquence — un plan qui annonce une dépendance absente est pire
qu'un plan muet.

## Stack

| Couche | Choix |
|---|---|
| Langage | Python 3.12 |
| Dépendances | `uv` |
| API REST | FastAPI + Pydantic |
| Base | SQLite (WAL) via SQLAlchemy 2 asynchrone |
| Façade MCP | SDK Python MCP, transport Streamable HTTP |
| Appels sortants | `httpx` asynchrone |
| Google | `httpx` asynchrone, comme la BAN et OSRM (décision D11) |
| Tests | `pytest`, `pytest-asyncio`, `respx` pour simuler BAN et OSRM |
| Qualité | `ruff` (format et lint), `mypy` |
| Agent vocal | Dograh auto-hébergé (Docker Compose) |
| Téléphonie | Twilio ou Telnyx, numéro français, en fin de parcours |

Pas d'interface graphique en v1 : l'étape *Design* du workflow est sans objet.

## Arborescence prévue

```
backend/
  src/taxi/
    config.py            réglages issus de l'environnement
    db.py                moteur, session, WAL
    models.py            chauffeur, client, course, journal
    adresses.py          client BAN et score de confiance
    trajets.py           client OSRM et cache des durées
    planning.py          règle de conflit et cascade   ← le cœur
    operations.py        les cinq opérations métier
    api.py               exposition REST
    mcp_server.py        façade MCP
    google/
      auth.py            OAuth par chauffeur
      push.py            backend → Google, avec empreinte
      pull.py            relecture incrémentale par syncToken
      arbitrage.py       adoption ou rollback
  tests/
agent/
  workflow.json          définition du graphe Dograh, versionnée
  prompts/               prompts des nœuds, un fichier par nœud
deploy/
  docker-compose.yml
```

## Risques, par ordre de gravité réelle

**1. La transcription des adresses.** Le vrai risque du projet, et il n'est ni dans
Dograh ni dans Google. « Allée des Peupliers » dictée depuis une rue passante sur une
ligne téléphonique à 8 kHz, avec un accent : la reconnaissance vocale se trompe, et le
taxi part ailleurs. Parade : chaque adresse passe par la BAN, l'agent relit
l'adresse normalisée à voix haute et fait confirmer, et sous le score minimum il
demande le code postal ou un point de repère plutôt que de faire répéter à
l'identique. Cette boucle mérite plus de soin que tout le reste du projet.

**2. La latence perçue.** La chaîne transcription → LLM → voix laisse peu de marge.
Tout appel d'outil dépassant la seconde s'entend comme un blanc. Les durées OSRM sont
mises en cache, les écritures Google partent en tâche de fond après la réponse au
client, et l'agent dispose d'une phrase d'attente quand une recherche prend du temps.

**3. L'écho de synchronisation Google.** Traité par l'empreinte (D3) — mais c'est le
bug classique de ce type de pont, et il se manifeste par une boucle infinie plutôt
que par une erreur. À couvrir par un test dès l'écriture du pont, pas après.

**4. La concurrence sur un créneau.** Deux appels simultanés visant le même chauffeur
à la même heure. Traité par la transaction (D7), à démontrer par un test qui lance
réellement deux réservations en parallèle.

**5. La qualité du français en voix.** Transcription et synthèse francophones sont
bonnes aujourd'hui, mais les noms de rue restent un cas limite. À mesurer tôt sur
une dizaine d'adresses réelles avant d'aller plus loin.
