#!/bin/sh
# Premier démarrage de la stack de veille, et rien d'autre à faire à la main.
#
#   1. crée .env avec des secrets aléatoires (si absent) ;
#   2. démarre les conteneurs ;
#   3. écrit la clé de recherche Meilisearch dans search-ui/config.js ;
#   4. crée le jeton d'API Linkding et relance son connecteur.
#
# Relançable sans risque : rien n'est écrasé si c'est déjà fait.
set -eu
cd "$(dirname "$0")"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
rand() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1"; }
setenv() { # setenv CLE valeur : remplace la ligne CLE= de .env
  tmp=$(mktemp)
  sed "s|^$1=.*|$1=$2|" .env >"$tmp" && cat "$tmp" >.env && rm -f "$tmp"
}

docker compose version >/dev/null 2>&1 || {
  echo "Docker Compose v2 est requis (commande « docker compose »)." >&2
  exit 1
}

# --- 1. Secrets --------------------------------------------------------------
if [ ! -f .env ]; then
  say "Création de .env"
  cp .env.example .env
  setenv ADMIN_PASSWORD "$(rand 16)"
  setenv FRESHRSS_API_PASSWORD "$(rand 24)"
  setenv MEILI_MASTER_KEY "$(rand 32)"
fi
# shellcheck disable=SC1091
. ./.env

# La page de recherche charge config.js : un fichier vide en attendant la clé.
[ -f search-ui/config.js ] || echo "window.VEILLE_CONFIG = {};" >search-ui/config.js

# --- 2. Démarrage ------------------------------------------------------------
say "Démarrage des conteneurs (le premier téléchargement prend quelques minutes)"
docker compose up -d

# Les étapes suivantes passent par le conteneur linkding-sync : il a Python et
# il voit les autres services par leur nom, quel que soit l'OS de la machine.
py() { docker compose run --rm -T --no-deps linkding-sync python3 -c "$1"; }

say "Attente de Meilisearch"
py '
import time, urllib.request
for _ in range(60):
    try:
        urllib.request.urlopen("http://meilisearch:7700/health", timeout=2); break
    except Exception:
        time.sleep(2)
else:
    raise SystemExit("Meilisearch ne répond pas : docker compose logs meilisearch")
'

# --- 3. Clé de recherche -----------------------------------------------------
if ! grep -q '"key"' search-ui/config.js; then
  say "Écriture de la clé de recherche dans search-ui/config.js"
  SEARCH_KEY=$(py "
import json, urllib.request
req = urllib.request.Request('http://meilisearch:7700/keys',
    headers={'Authorization': 'Bearer $MEILI_MASTER_KEY'})
keys = json.load(urllib.request.urlopen(req))['results']
# La clé intégrée « Default Search API Key » : actions == ['search'] seulement.
print(next(k['key'] for k in keys if k['actions'] == ['search']))
")
  cat >search-ui/config.js <<EOF
// Écrit par setup.sh. Clé de RECHERCHE seule : elle ne permet ni d'écrire ni
// de supprimer. Ne jamais mettre ici la clé maîtresse.
window.VEILLE_CONFIG = {
  url: 'http://$PUBLIC_HOST:7700',
  key: '$SEARCH_KEY',
};
EOF
fi

# --- 4. Jeton Linkding -------------------------------------------------------
if [ -z "${LINKDING_TOKEN:-}" ]; then
  say "Attente de Linkding (migrations au premier démarrage)"
  i=0
  until docker compose exec -T linkding python manage.py shell -c \
      "from django.contrib.auth.models import User; User.objects.get(username='$ADMIN_USER')" \
      >/dev/null 2>&1; do
    i=$((i + 1))
    [ "$i" -lt 60 ] || { echo "Linkding ne démarre pas : docker compose logs linkding" >&2; exit 1; }
    sleep 3
  done
  say "Création du jeton d'API Linkding"
  TOKEN=$(docker compose exec -T linkding python manage.py shell -c "
from django.contrib.auth.models import User
user = User.objects.get(username='$ADMIN_USER')
try:
    # Linkding >= 1.47 : plusieurs jetons nommés par utilisateur.
    from bookmarks.models import ApiToken
    print(ApiToken.objects.get_or_create(user=user, name='veille-stack')[0].key)
except ImportError:
    # Versions antérieures : le jeton unique de Django REST Framework.
    from rest_framework.authtoken.models import Token
    print(Token.objects.get_or_create(user=user)[0].key)
" | tail -n 1 | tr -d '\r')
  setenv LINKDING_TOKEN "$TOKEN"
  docker compose up -d linkding-sync
fi

# --- Fin ---------------------------------------------------------------------
. ./.env
say "C'est prêt."
cat <<EOF

  FreshRSS     http://$PUBLIC_HOST:8080
  RSS-Bridge   http://$PUBLIC_HOST:8081
  Linkding     http://$PUBLIC_HOST:9090
  Recherche    http://$PUBLIC_HOST:8082

  Identifiant  $ADMIN_USER
  Mot de passe $ADMIN_PASSWORD     (dans .env)

La recherche reste vide tant que vous n'avez ni favori ni flux : les
connecteurs indexent toutes les 5 minutes (Linkding) et 20 minutes (FreshRSS).
EOF
