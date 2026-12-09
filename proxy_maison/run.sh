#!/usr/bin/env sh
# Lance le proxy maison. fetch_server.py lit sa config depuis /data/options.json
# (rempli par l'UI Home Assistant : jeton, liste blanche, egress général, port).
set -e
# Écran virtuel : reCAPTCHA note « robot » un navigateur SANS écran (headless).
# On démarre Xvfb NOUS-MÊMES et on exporte DISPLAY, PLUTÔT que `xvfb-run` — qui
# exige xauth (absent avec --no-install-recommends) et qui, en échouant sous
# `exec`, TUAIT le conteneur (donc /fetch avec : régression vécue en 2.7.0). Ici
# la mise en place de l'écran ne peut JAMAIS empêcher le démarrage : quoi qu'il
# arrive on finit par « exec python3 ». Sans DISPLAY, le code retombe de lui-même
# en Chromium headless (voie 2 de _ouvrir).
#
# 🕳️ 2026-12-09 (relais local, `docker stop` puis `docker start`) : /tmp SURVIT au
# redémarrage d'un conteneur. Le verrou /tmp/.X99-lock nommait le pid 8 — celui
# que le nouvel Xvfb reçoit : il se croit « déjà lancé » et meurt, mais la vieille
# prise X99 existe encore, donc DISPLAY était exporté sans écran → Chrome échoue →
# repli Chromium headless sur un profil VIDE → « pas connecté », session intacte.
# Même famille : un verrou Singleton* de Chrome laissé dans /data par un AUTRE
# conteneur (reconstruction) → « profil utilisé sur un autre ordinateur ».
# Au démarrage, rien d'autre ne tourne ici : ces restes sont forcément périmés.
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
rm -f /data/profils_chrome/*/Singleton* 2>/dev/null || true
if command -v Xvfb >/dev/null 2>&1; then
  Xvfb :99 -screen 0 1366x900x24 -ac -nolisten tcp >/dev/null 2>&1 &
  XVFB=$!
  i=0
  while [ "$i" -lt 20 ]; do
    # La prise ET un Xvfb vivant : une prise seule peut être un reste.
    if [ -S /tmp/.X11-unix/X99 ] && kill -0 "$XVFB" 2>/dev/null; then
      export DISPLAY=:99; break
    fi
    i=$((i + 1)); sleep 0.25
  done
fi
exec python3 /fetch_server.py
