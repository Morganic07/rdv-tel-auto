# Pile Dograh en local

Dograh tient l'appel de bout en bout : téléphonie, transcription, synthèse, et
les outils appelés pendant la conversation. On le configure, on ne l'écrit pas
(`PLAN.md`, D1). Ce répertoire ne contient donc que la description de la pile.

## Démarrer

Depuis la racine du dépôt, dans cet ordre — les trois blocs ne sont pas
interchangeables, la pile refuse de démarrer tant que le second n'est pas fait.

```bash
# 1. Le fichier de secrets. `-n` protège un .env déjà rempli : sans lui, cette
#    ligne rejouée écrase les cinq secrets, et le mot de passe Postgres étant
#    scellé dans le volume au premier démarrage, la pile ne redémarre plus.
cp -n .env.example .env

# 2. Une valeur par secret, à coller dans les lignes correspondantes de .env.
python3 -c "
import secrets
for v in ['OSS_JWT_SECRET','POSTGRES_PASSWORD','REDIS_PASSWORD','MINIO_ROOT_USER','MINIO_ROOT_PASSWORD']:
    print(f'{v}={secrets.token_urlsafe(32)}')
"

# 3. Lever la pile.
docker compose --env-file .env -f deploy/docker-compose.yml up
```

**Les cinq secrets sont exigés** : laissé vide, chacun fait refuser le démarrage
en nommant celui qui manque. C'est un écart avec l'amont, qui retombe sur
`postgres` et `redissecret` — des mots de passe publics, appliqués en silence,
sur une base qui contiendra des transcriptions d'appels.

Le premier démarrage télécharge les images et prend quelques minutes. Ensuite :

- **panneau de test** : <http://localhost:3010>
- API Dograh : <http://localhost:8000>
- console MinIO : <http://localhost:9001>

Ces trois adresses ne répondent que depuis la machine : les cinq services sont
publiés sur la boucle locale, panneau de test compris. Rien hors du poste n'a à
joindre la base, le cache, l'API ni l'interface — ils se parlent par le réseau
interne de la pile, et le navigateur du poste y accède comme si de rien n'était.

Le backend de ce dépôt ne fait pas partie de la pile. Il tourne sur l'hôte
(`uv run uvicorn taxi.api:app --port 8080`), et Dograh l'atteint par
`DOGRAH_BACKEND_BASE_URL`, soit `http://host.docker.internal:8080`.

Ce nom ne va pas de soi sous Linux : Docker Desktop le fournit, Docker Engine
non. Le service `api` le déclare donc lui-même par `extra_hosts`. Sans cette
ligne, l'appel au backend échouerait sur une résolution DNS — et l'on chercherait
un 4xx du backend au lieu d'un nom d'hôte manquant.

### Et ça ne suffit pas si un pare-feu tourne sur l'hôte

Mesuré le 10 août 2026 sur la machine de développement : le nom résout bien
(`getent hosts host.docker.internal` rend `172.17.0.1` dans le conteneur), le
backend écoute bien (`0.0.0.0:8080`), l'appel aboutit depuis l'hôte — et **expire
depuis le conteneur**, sur la passerelle du pont par défaut comme sur celle du
réseau de la pile. `ufw` était actif. Un port fermé rendrait un refus immédiat ;
une expiration est un paquet jeté, la signature d'un filtrage.

Le diagnostic tient en une commande, backend levé. Elle suppose d'appartenir au
groupe `docker` — sinon elle échoue sur la socket, bien avant d'atteindre le test
réseau, et le message parle de permissions et non de pare-feu :

```bash
docker exec deploy-api-1 python -c "import socket; s=socket.socket(); s.settimeout(4); s.connect(('host.docker.internal', 8080)); print('joignable')"
```

Trois issues, et elles ne disent pas la même chose : `joignable` tout va bien ;
un refus immédiat signifie que le pare-feu laisse passer mais que rien n'écoute
sur 8080 ; une **expiration** signifie que les paquets sont jetés. Dans ce dernier
cas, ouvrir le port aux réseaux Docker — au plus étroit, jamais au monde :

```bash
sudo ufw allow from 172.17.0.0/16 to any port 8080 proto tcp
sudo ufw allow from 172.18.0.0/16 to any port 8080 proto tcp
```

Ces règles portent sur des plages fixes, alors que Docker attribue les
sous-réseaux dynamiquement : un réseau recréé peut se déplacer en 172.19 et les
règles deviendraient muettes sans prévenir. Le sous-réseau de la pile est donc
**figé à 172.18.0.0/16** dans `networks.app-network.ipam` du compose. La seconde
règle le couvre ; la première couvre le pont Docker par défaut, que
`host-gateway` désigne.

## Ce qui est construit dans l'interface n'existe nulle part

**Le graphe et les prompts bâtis dans le générateur visuel ne vivent que dans le
volume `postgres_data` de cette pile.** Pas dans git, pas dans un fichier. Un
`docker compose down -v`, un changement de poste, et le travail disparaît sans
laisser de trace — y compris l'agent d'accueil en français de la story 4.1.

La règle du dépôt (`CLAUDE.md`) est donc la sortie de secours : `agent/workflow.json`
reflète le graphe réellement en service, `agent/prompts/` porte les prompts, un
fichier par nœud. **Une modification faite dans l'interface n'est pas terminée
tant qu'elle n'est pas réexportée dans le dépôt** — et une story qui s'appuie
dessus n'est pas cochable avant.

L'export se fait par l'API, et la marche à suivre vit dans `agent/README.md` —
pas ici, pour n'avoir qu'un endroit à corriger.

Deux pièges de la pile, en revanche, sont à leur place ici :

**Le schéma complet est sur `/api/v1/openapi.json`, pas sur `/openapi.json`.** Ce
dernier répond `200` avec un document vide — `paths` à zéro —, ce qui se lit comme
« cette API n'expose rien » alors qu'elle expose 136 routes. La première version
de ce fichier en avait tiré la conclusion inverse, et rien dans la réponse ne
signalait l'erreur.

**L'en-tête d'authentification est `X-API-Key`, pas `Authorization`.** Une clé
créée depuis l'interface (`POST /api/v1/user/api-keys`) présentée en
`Authorization: Bearer` rend `401 Invalid or expired token` — un message qui
accuse la clé alors que c'est l'en-tête qui est faux. Vérifié : la même clé en
`X-API-Key` rend `200`.

## `--env-file`, et pourquoi il n'est pas facultatif

Compose lit le `.env` du répertoire du fichier `-f`, pas celui du répertoire
courant : sans `--env-file .env`, il chercherait `deploy/.env`, n'y trouverait
aucun des cinq secrets, et refuserait de démarrer en nommant le premier manquant
— `POSTGRES_PASSWORD`, dans l'ordre du fichier.

Aucun démarrage silencieux n'est donc possible, et c'est le sens de l'écart 3 :
tant que les cinq secrets retombaient sur les valeurs par défaut de l'amont, un
oubli de `--env-file` levait une pile complète avec les mots de passe publics.
Aujourd'hui il ne lève rien.

## Ce que fait `start_docker.sh` en amont, et ce qu'on fait à la place

Le projet Dograh distribue un script qui engendre lui-même un `.env` avec des
secrets tirés au sort, puis appelle Compose. On ne l'utilise pas : ce dépôt a
déjà une convention de secrets — tout par l'environnement, déclaré vide dans
`.env.example`, jamais deux fichiers de secrets pour un même projet.

La contrepartie est que **`docker compose up` seul ne suffit pas** tant que le
`.env` n'est pas renseigné ; c'est ce que le script faisait pour l'amont, et
c'est la seule étape manuelle que son absence ajoute.

## Resynchroniser avec l'amont

`deploy/docker-compose.yml` est dérivé du fichier que publie `dograh-hq/dograh`.
**L'en-tête de ce fichier fait seul foi, pour la source comme pour les écarts** :
il porte l'URL figée sur la révision amont d'où les écarts sont dérivés, et leur
liste numérotée et exhaustive. Une mise à jour consiste à les rejouer sur le
fichier amont, jamais à réécrire le nôtre.

Rien de tout cela n'est recopié ici, et c'est délibéré. Ni l'URL, ni la révision,
ni le nombre d'écarts : un renseignement dupliqué dans un second fichier se
périme au premier changement, et ce README l'a fait trois fois — deux fois sur le
décompte, une fois sur l'URL, qui a continué de pointer sur `main` alors que le
compose était déjà figé sur un SHA. Une personne suivant cette section aurait
comparé notre fichier à un amont mouvant, et n'aurait plus su distinguer nos
écarts des changements survenus depuis.

Les cinq services conservés sont exactement ceux que l'amont démarre sans
profil. Les quatre retirés — `dograh-init`, `nginx`, `coturn`, `cloudflared` —
sont tous gardés par un profil, donc inertes en local ; aucun n'est un service
d'amorçage, ni migration ni création de bucket.

Les images `dograh-api` et `dograh-ui` sont suivies en `latest`, comme en amont.
C'est le bon choix tant qu'on construit ; ça ne le sera plus au moment de mettre
en ligne, où une version figée devient nécessaire pour qu'un redémarrage ne
change pas l'agent sous les pieds des clients. À reprendre en **story 8.1**
(déploiement sur VPS), avec les quatre services retirés — c'est consigné dans la
dette du lot 8 d'`AVANCEMENT.md`.
