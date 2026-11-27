#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

# =============================================================================
# Entrypoint Nginx — sélection HTTP-only vs dual-stack (HTTP+HTTPS)
# =============================================================================
set -e

SSL_CRT=/etc/nginx/ssl/server/hub/server.crt
SSL_KEY=/etc/nginx/ssl/server/hub/server.key

if [ "${HUB_HTTPS_ENABLED:-true}" = "true" ] && [ -f "$SSL_CRT" ] && [ -f "$SSL_KEY" ]; then
    echo "🚀 Démarrage de Nginx (HTTP + HTTPS)..."
    # HUB_HTTPS_PORT = port PUBLIÉ (docker-compose "${HUB_HTTPS_PORT}:443") ;
    # le nginx interne écoute toujours 443 — le placeholder ${HTTPS_PORT} du
    # template construit l'URL de redirection du bloc 80 (301).
    sed -e "s/\${HTTPS_PORT}/${HUB_HTTPS_PORT:-443}/g" \
        /etc/nginx/templates/nginx-ssl.conf > /etc/nginx/conf.d/default.conf
    # Chantier B : vhosts SNI générés par hub-api (routage par noms des apps
    # et services tiers) — dossier vide tant que la zone n'est pas configurée
    echo 'include /etc/nginx/vhosts.d/*.conf;' > /etc/nginx/conf.d/routing-gateway.conf
else
    echo "🚀 Démarrage de Nginx (HTTP only)..."
    cp /etc/nginx/templates/nginx.conf /etc/nginx/conf.d/default.conf
fi

exec nginx -g "daemon off;"
