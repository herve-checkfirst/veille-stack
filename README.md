# veille-stack

Une chaîne de veille complète, auto-hébergée, en une commande :

| Service | Rôle | Adresse |
| --- | --- | --- |
| [FreshRSS](https://freshrss.org/) | Agréger les flux RSS et Atom | http://localhost:8080 |
| [RSS-Bridge](https://github.com/RSS-Bridge/rss-bridge) | Fabriquer un flux pour un site qui n'en a pas | http://localhost:8081 |
| [Linkding](https://linkding.link/) | Garder ses favoris, avec une copie archivée de la page | http://localhost:9090 |
| [Meilisearch](https://www.meilisearch.com/) + page de recherche | Chercher dans les favoris et les articles en même temps | http://localhost:8082 |

Deux connecteurs envoient en continu les favoris Linkding (toutes les 5 minutes)
et les articles FreshRSS (toutes les 20 minutes) vers Meilisearch.

## Prérequis

- **Docker** avec **Compose v2** (la commande `docker compose`, sans tiret) :
  Docker Desktop sur macOS et Windows, Docker Engine sur Linux.
- Environ **3 Go** de disque : l'image de Linkding embarque Chromium pour
  archiver les pages.
- Sous Windows : lancer les commandes depuis WSL ou Git Bash.

## Démarrer

```bash
git clone https://github.com/herve-checkfirst/veille-stack.git
cd veille-stack
./setup.sh
```

Le script :

1. crée `.env` avec des mots de passe et des clés aléatoires ;
2. démarre les conteneurs ;
3. écrit la clé de recherche de Meilisearch dans `search-ui/config.js` ;
4. crée le jeton d'API de Linkding et relance son connecteur ;
5. affiche les adresses, l'identifiant et le mot de passe.

Le même compte (`admin` et le mot de passe affiché, à retrouver dans `.env`)
ouvre FreshRSS et Linkding. Le script est relançable sans risque.

## Utiliser

**S'abonner à un flux** : dans FreshRSS, « Abonnements » puis « Ajouter un
flux ». Une adresse de site suffit souvent : FreshRSS trouve le flux tout seul.

**Garder un favori** : installez l'extension de navigateur de Linkding
(Paramètres → Intégrations). Avec cette image, chaque favori est archivé :
la page reste lisible même si elle disparaît.

**Chercher** : http://localhost:8082. La recherche est vide tant que vous
n'avez ni favori ni flux ; comptez ensuite quelques minutes, le temps d'un
passage des connecteurs.

### Un flux RSS-Bridge dans FreshRSS : réécrire l'adresse

C'est le seul piège de la stack.

Sur http://localhost:8081, choisissez un pont, remplissez-le, puis copiez
l'adresse du flux (bouton « Atom »). Elle ressemble à :

```
http://localhost:8081/?action=display&bridge=CssSelectorBridge&...&format=Atom
```

**Ne la collez pas telle quelle dans FreshRSS.** FreshRSS tourne dans son propre
conteneur : pour lui, `localhost` désigne FreshRSS, pas RSS-Bridge. Remplacez
le début de l'adresse par le nom du service :

```
http://rss-bridge/?action=display&bridge=CssSelectorBridge&...&format=Atom
```

`http://localhost:8081` devient `http://rss-bridge` (sans port). Le reste ne
change pas.

FreshRSS refuse par défaut les flux servis par une adresse interne (protection
contre les attaques SSRF). `compose.yaml` l'autorise pour RSS-Bridge seulement :
`INTERNAL_HOST_ALLOWLIST: rss-bridge:80`.

Exemple qui fonctionne, à coller dans FreshRSS :

```
http://rss-bridge/?action=display&bridge=CssSelectorBridge&home_page=https%3A%2F%2Fquotes.toscrape.com%2F&url_selector=a.tag&limit=5&format=Atom
```

### Trouver le flux d'un site qui semble ne pas en avoir

Avant de sortir RSS-Bridge :

1. **Demander à la page** : cherchez `application/rss+xml` dans le code source.
2. **Les chemins par défaut** : `/feed/` (WordPress), `?format=rss`
   (Squarespace), `/rss.xml` (Drupal), `/rss/` (Ghost),
   `/feeds/posts/default` (Blogger).
3. Un flux WordPress **valide mais vide** : le site publie dans un type de
   contenu personnalisé.
4. Des profils de réseaux sociaux : `https://<instance>/@<compte>.rss`
   (Mastodon), `https://bsky.app/profile/<handle>/rss` (Bluesky).
5. En dernier recours : RSS-Bridge, et son pont générique `CssSelectorBridge`.

## Arrêter, mettre à jour, tout effacer

```bash
docker compose stop                 # arrêter, sans rien perdre
docker compose up -d                # relancer
docker compose pull && docker compose up -d   # mettre à jour les images
docker compose down -v && rm .env search-ui/config.js   # TOUT effacer
```

## Sur un serveur

Par défaut, tous les ports écoutent sur `127.0.0.1` (`BIND_ADDR` dans `.env`) :
la stack n'est joignable que depuis la machine qui la fait tourner.

**Le plus simple et le plus sûr : un tunnel SSH.** Gardez `BIND_ADDR=127.0.0.1`
et `PUBLIC_HOST=localhost` sur le serveur, puis depuis votre poste :

```bash
ssh -N -L 8080:localhost:8080 -L 8081:localhost:8081 -L 8082:localhost:8082 \
       -L 9090:localhost:9090 -L 7700:localhost:7700 utilisateur@serveur
```

Les adresses `http://localhost:...` fonctionnent alors dans votre navigateur
comme en local.

**Ouvrir sur le réseau** (`BIND_ADDR=0.0.0.0`, `PUBLIC_HOST=<ip ou nom du
serveur>`, à régler **avant** le premier `./setup.sh`) : à éviter sur Internet
sans précautions.

- FreshRSS et Linkding sont protégés par leur mot de passe ; choisissez-en un
  solide.
- **RSS-Bridge n'a pas de mot de passe** : n'importe qui pourrait se servir de
  votre serveur pour aller chercher des pages. Activez `[authentication]` dans
  `rss-bridge-config/config.ini.php`, puis `docker compose restart rss-bridge`.
- La page de recherche et la clé qu'elle contient sont lisibles par quiconque
  y accède : la clé ne permet que de chercher, mais elle permet de tout lire.
- Tout circule en HTTP, mots de passe compris. Sur Internet, mettez un reverse
  proxy HTTPS devant (Caddy, Traefik) plutôt que d'ouvrir les ports.

## En cas de problème

| Symptôme | Cause probable |
| --- | --- |
| La recherche affiche « Nothing indexed yet » | Aucun favori ni flux encore, ou les connecteurs n'ont pas tourné : `docker compose logs linkding-sync freshrss-sync` |
| La recherche affiche « Cannot reach » | Meilisearch arrêté (`docker compose ps`), ou port 7700 non joignable depuis le navigateur |
| FreshRSS refuse un flux RSS-Bridge (« URL is not allowed ») | Adresse en `localhost:8081` : la réécrire en `http://rss-bridge/...` |
| Un flux RSS-Bridge est vide | Le pont n'a rien trouvé : testez-le d'abord sur http://localhost:8081, au format HTML |
| `port is already allocated` | Un autre programme utilise 8080, 8081, 8082, 9090 ou 7700 : changez le port de gauche dans `compose.yaml` |

## Comment c'est fait

- **Pas de base de données séparée** : FreshRSS et Linkding utilisent SQLite,
  dans leurs volumes Docker. Largement suffisant pour une personne ou un petit
  groupe.
- **Un seul index Meilisearch**, `knowledge`, pour les deux sources, distinguées
  par le champ `source` : une requête renvoie favoris et articles ensemble.
- **Les connecteurs** (`connectors/`) n'utilisent que la bibliothèque standard
  de Python et tournent dans l'image `python:3.12-alpine`, sans build. FreshRSS
  est lu par son API Google Reader, Linkding par son API REST.
- **Deux clés Meilisearch** : la clé maîtresse (dans `.env`) pour les
  connecteurs, qui écrivent ; la clé de recherche, lecture seule, pour la page.
- **Pas de root là où ce n'est pas nécessaire.** Meilisearch, la page de
  recherche et les connecteurs tournent entièrement sous un utilisateur non
  privilégié. FreshRSS, RSS-Bridge et Linkding gardent un processus maître
  root (Apache, nginx, php-fpm, démarrage), mais tout ce qui traite les
  requêtes tourne sous `www-data`. Tous les conteneurs ont
  `no-new-privileges`.
- **Les articles ne sont jamais réécrits** : titre, lien et résumé tels que
  l'éditeur les a publiés. On doit pouvoir citer et vérifier.

Tests des connecteurs :

```bash
cd connectors && python3 -m unittest discover tests -v
```
