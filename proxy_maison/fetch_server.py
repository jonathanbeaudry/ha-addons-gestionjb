#!/usr/bin/env python3
"""Proxy « maison » — sortie résidentielle pour un serveur distant.

Petit serveur HTTP qui tourne sur un ordi à la maison (Home Assistant OS). Un
serveur distant (IP de centre de données, souvent bloquée par Reddit,
Morningstar…) lui demande d'aller chercher une URL ; la maison la récupère avec
SON IP résidentielle (vue comme « un vrai humain ») et renvoie le contenu.

Chaîne complète :
    serveur distant ──► <hostname public> (Cloudflare Access, jeton de service)
              │  tunnel cloudflared (add-on)
              ▼
        CE serveur (réseau hôte, port 8099)
              │  IP résidentielle
              ▼  Reddit / Morningstar → répondent normalement

DEUX VERBES — l'add-on est une COQUILLE à capacités nommées :
  • `/fetch`  : HTML brut (urllib). Rapide, ~0 Mo de RAM. **Zéro dépendance à
    Chromium** — volontaire : si le navigateur casse, /fetch continue de servir
    Reddit/Morningstar, qui sont en production.
  • `/render` : la page **avec son JavaScript exécuté** (Chromium/Playwright).
    Pour les sites qui n'existent pas sans JS, ou qui exigent un jeton qu'un
    vrai navigateur seul sait produire (ex. `X-Recaptcha-Token` de Waze).

⚠️ JAMAIS d'exécution de code arbitraire. Il serait « pratique » d'accepter un
`?script=` que le VPS enverrait — ce serait une porte d'en arrière dans la
maison. Les verbes sont fixes et lisibles ici. Pour capter un appel réseau de la
page (le cas Waze), `/render` offre `?capture=<motif>`, qui filtre des réponses
XHR — pas un `eval`.

⚠️ SÉCURITÉ — un proxy « va chercher n'importe quoi » est dangereux s'il est
ouvert. Trois verrous, appliqués par `_verrous()` aux DEUX verbes (une seule
copie à corriger) :
  1. jeton porteur `X-Proxy-Token` (en plus du jeton de service Cloudflare) ;
  2. liste blanche de domaines (sauf `general_egress: true`) ;
  3. blocage des IP privées/loopback/réservées (anti-SSRF / DNS-rebinding).

`/fetch` n'utilise que la lib standard. `/render` importe Playwright **en
paresseux** (dans la fonction) pour la même raison qu'au point 1.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import http.cookiejar
import ipaddress
import json
import os
import platform
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVICE_VERSION = "2.22.3"   # = `version` de config.yaml (tests/test_addon_maison_init.py l'exige)

# UA « navigateur » pour /fetch (urllib, sites type Reddit/Morningstar) : qu'ils
# servent une page normale, pas un blocage API. NON utilisé par /render depuis la
# 2.7.0 — /render présente désormais un vrai Chrome avec sa propre identité (voir
# `_ouvrir_navigateur`).
#
# ⚠️ Historique à ne pas oublier : un essai du 2026-07-15 « UA Chrome cohérent +
# navigateur graphique » a fait 0/7, d'où l'ancien verdict « le levier c'est le
# NOMBRE d'appels, pas le déguisement ». MAIS le test décisif du 2026-07-16 (le
# cell de Jonathan, vrai Chrome, SUR LA MÊME IP maison, passe pendant que le
# Chromium headless se fait jeter) prouve que l'empreinte COMPTE. Réconciliation :
# le 15, l'essai « corrigé » était (a) partiel — pas de vrai Chrome, pas de patch
# webdriver, pas d'écran, pas de stealth — et (b) probablement fait pendant que
# l'IP était déjà en pénitence (bloquée quoi qu'il arrive). La 2.7.0 empile la
# version COMPLÈTE. Reste à vérifier UNE fois, hors pénitence.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) "
    "Gecko/20100101 Firefox/140.0"
)

# Petits patchs JS injectés AVANT tout chargement de page (add_init_script) pour
# gommer les « tells » qu'un moteur d'automatisation laisse et que reCAPTCHA
# Enterprise lit. C'est ce que fait aussi la lib playwright-stealth ; on le garde
# à la main comme socle FIABLE (la lib change d'API selon les versions). Usage
# perso, 1-2x/jour, affichage de données publiques — pas d'évasion de sécurité.
_STEALTH_JS = r"""
(() => {
  // 1) navigator.webdriver : le drapeau nº1 que lit reCAPTCHA (true = piloté).
  try { Object.defineProperty(navigator, 'webdriver', {get: () => undefined}); } catch (e) {}
  // 2) Un headless annonce 0 plugin ; un vrai navigateur en a. On en simule.
  try { Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]}); } catch (e) {}
  // 3) window.chrome : présent sur un vrai Chrome, absent en automation nue.
  try { if (!window.chrome) { window.chrome = { runtime: {} }; } } catch (e) {}
  // 4) permissions.query « notifications » : un headless répond de façon
  //    incohérente (denied alors que Notification.permission dit default).
  try {
    const q = window.navigator.permissions.query;
    window.navigator.permissions.query = (p) => (
      p && p.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : q(p)
    );
  } catch (e) {}
  // 5) Langues cohérentes avec la locale fr-CA du contexte.
  try { Object.defineProperty(navigator, 'languages', {get: () => ['fr-CA', 'fr', 'en-US', 'en']}); } catch (e) {}
})();
"""


def _stealth_lib(ctx, page) -> None:
    """Applique playwright-stealth s'il est installé — best-effort, JAMAIS fatal.
    L'API a changé entre versions (v2 = classe `Stealth` sur le contexte ; v1 =
    `stealth_sync(page)`). On tente les deux et on avale toute erreur : le socle
    `_STEALTH_JS` (add_init_script) reste le garant. « Fait les 3 » = ceci EN PLUS
    du Chrome graphique et des patchs maison, pas à leur place."""
    try:
        from playwright_stealth import Stealth  # v2.x
        try:
            Stealth().apply_stealth_sync(ctx)
            return
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001 - lib absente ou API différente
        pass
    try:
        from playwright_stealth import stealth_sync  # v1.x (par page)
        stealth_sync(page)
    except Exception:  # noqa: BLE001
        pass

# --------------------------------------------------------------------------- #
# Configuration (lue depuis /data/options.json en add-on HA, ou l'environnement)
# --------------------------------------------------------------------------- #

def _charger_config() -> dict:
    cfg = {
        "token": os.environ.get("PROXY_TOKEN", ""),
        "allowlist": [],
        "general_egress": os.environ.get("GENERAL_EGRESS", "").lower()
        in ("1", "true", "yes"),
        "port": int(os.environ.get("PORT", "8099")),
        "max_bytes": int(os.environ.get("MAX_BYTES", str(5_000_000))),
        "timeout": int(os.environ.get("TIMEOUT", "25")),
        # /render : Chromium. Coupable par option si jamais il fait des siennes —
        # /fetch (la production) reste debout dans ce cas.
        "render_enabled": os.environ.get("RENDER_ENABLED", "true").lower()
        not in ("0", "false", "no"),
        "render_timeout": int(os.environ.get("RENDER_TIMEOUT", "45")),
        # Les sites connectés (option `sites`) — voir « Les sites connectés ».
        # Les défauts vivent dans config.yaml, seul endroit.
        "sites": [],
        "navigateur_garder_min": 120,
        "redemarrage_ha": True,
    }
    env_allow = os.environ.get("ALLOWLIST", "")
    if env_allow:
        cfg["allowlist"] = [d.strip().lower() for d in env_allow.split(",") if d.strip()]

    # En add-on Home Assistant, les options de l'UI arrivent ici :
    options_path = os.environ.get("OPTIONS_PATH", "/data/options.json")
    if os.path.exists(options_path):
        try:
            with open(options_path, encoding="utf-8") as f:
                opts = json.load(f)
            if opts.get("token"):
                cfg["token"] = opts["token"]
            if opts.get("allowlist"):
                cfg["allowlist"] = [str(d).strip().lower() for d in opts["allowlist"]]
            if "general_egress" in opts:
                cfg["general_egress"] = bool(opts["general_egress"])
            if opts.get("port"):
                cfg["port"] = int(opts["port"])
            if "render_enabled" in opts:
                cfg["render_enabled"] = bool(opts["render_enabled"])
            if opts.get("render_timeout"):
                cfg["render_timeout"] = int(opts["render_timeout"])
            if isinstance(opts.get("sites"), list):
                cfg["sites"] = opts["sites"]
            if "redemarrage_ha" in opts:
                cfg["redemarrage_ha"] = bool(opts["redemarrage_ha"])
            if opts.get("navigateur_garder_min") is not None:
                cfg["navigateur_garder_min"] = int(opts["navigateur_garder_min"])
            # 2.17.0 — le relais LOCAL seulement (jamais dans config.yaml de
            # l'add-on) : accepter qu'on pose des témoins dans son profil.
            if "import_temoins" in opts:
                cfg["import_temoins"] = bool(opts["import_temoins"])
        except (OSError, ValueError, json.JSONDecodeError) as e:
            print(f"[config] options.json illisible: {e}", file=sys.stderr)

    # 2.17.0 — hors Home Assistant (le relais local de srv1), le jeton vit dans
    # UN fichier 0600 du serveur, monté en lecture seule : le même que lit le
    # client (`~/.config/ibkr/relais_local.json`, champ `token`). Une seule
    # copie du jeton. Absent de l'add-on : rien ne change pour lui.
    jeton_fichier = os.environ.get("PROXY_TOKEN_FILE", "")
    if jeton_fichier and not cfg["token"]:
        try:
            with open(jeton_fichier, encoding="utf-8") as f:
                cfg["token"] = str(json.load(f).get("token") or "")
        except (OSError, ValueError, AttributeError) as e:
            print(f"[config] fichier du jeton illisible ({type(e).__name__})",
                  file=sys.stderr)
    cfg.setdefault("import_temoins", False)
    return cfg


CFG = _charger_config()


# --------------------------------------------------------------------------- #
# Garde-fous
# --------------------------------------------------------------------------- #

def _host_autorise(host: str) -> bool:
    """Le domaine est-il dans la liste blanche (ou egress général activé) ?"""
    if CFG["general_egress"]:
        return True
    host = host.lower()
    for d in CFG["allowlist"]:
        if host == d or host.endswith("." + d):
            return True
    return False


def _ip_publique(host: str) -> tuple[bool, str]:
    """Résout l'hôte et vérifie que TOUTES ses IP sont publiques (anti-SSRF).

    Bloque loopback (127.x, ::1), privé (10.x, 192.168.x, 172.16-31.x, fc00::),
    lien-local (169.254.x, fe80::) et réservé. Empêche d'utiliser le proxy pour
    scanner le réseau maison.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        return False, f"résolution DNS impossible: {e}"
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False, f"IP invalide: {ip_str}"
        if not ip.is_global or ip.is_multicast:
            return False, f"IP non publique refusée: {ip_str}"
    return True, ""


# Cache de résolution pour le garde de Chromium : une page tire des dizaines de
# requêtes, souvent vers 3-4 hôtes. Sans cache, on refait un getaddrinfo à
# chaque image. Vidé à chaque appel de /render (voir _render) : il ne vit que le
# temps d'une page, donc pas de DNS périmé qui traîne.
_CACHE_HOTES: dict[str, bool] = {}


def _compter_processus(proc: str = "/proc") -> dict:
    """{"processus": n, "zombies": z, "pid1": "<nom>"} lus dans /proc — gratuit,
    aucun Chromium lancé. Illisible = {} (la santé ne doit jamais tomber pour ça)."""
    n = z = 0
    pid1 = ""
    try:
        for d in os.listdir(proc):
            if not d.isdigit():
                continue
            try:
                with open(f"{proc}/{d}/stat", encoding="utf-8", errors="replace") as f:
                    stat = f.read()
            except OSError:
                continue                    # le processus vient de finir
            # « pid (nom) état … » — le nom peut contenir des espaces/parenthèses.
            nom = stat[stat.find("(") + 1:stat.rfind(")")]
            etat = stat[stat.rfind(")") + 2:stat.rfind(")") + 3]
            n += 1
            z += etat == "Z"
            if d == "1":
                pid1 = nom
    except OSError:
        return {}
    return {"processus": n, "zombies": z, "pid1": pid1}


def _hote_sur_pour_navigateur(host: str) -> bool:
    """Version cachée de `_ip_publique`, pour le garde de requêtes de Chromium."""
    if host not in _CACHE_HOTES:
        ok, _ = _ip_publique(host)
        _CACHE_HOTES[host] = ok
    return _CACHE_HOTES[host]


# --------------------------------------------------------------------------- #
# Défi JS de Reddit (« Please wait for verification »)
# --------------------------------------------------------------------------- #

def _solve_challenge(html: str, opener: urllib.request.OpenerDirector) -> None:
    """Résout le petit défi JS de Reddit : solution = seed + seed.

    (Repris du gist Richard-Weiss. Depuis une IP résidentielle le défi n'apparaît
    souvent même pas, mais on le garde pour être robuste.)
    """
    seed_m = re.search(r'\(async e=>e\+e\)\("([0-9a-f]+)"\)', html)
    token_m = re.search(r'name="token"\s+value="([0-9a-f]+)"', html)
    action_m = re.search(r'<form[^>]*action="([^"]+)"', html)
    if not (seed_m and token_m and action_m):
        return
    params = urllib.parse.urlencode({
        "solution": seed_m.group(1) * 2,
        "js_challenge": "1",
        "token": token_m.group(1),
        "jsc_orig_r": "",
    })
    submit_url = "https://www.reddit.com" + action_m.group(1) + "?" + params
    req = urllib.request.Request(submit_url, headers={"User-Agent": BROWSER_UA})
    try:
        opener.open(req, timeout=CFG["timeout"]).read()
    except urllib.error.URLError:
        pass


def _browser_get(url: str, opener, accept: str,
                 referer: str = "", extra: dict | None = None
                 ) -> tuple[int, bytes, str]:
    """GET « navigateur ». Renvoie (status, corps, content_type)."""
    entetes = {
        "User-Agent": BROWSER_UA,
        "Accept": accept,
        "Accept-Language": "en-US,en;q=0.5",
    }
    # Certaines API « de carte » (ex. Waze live-map) refusent toute requête
    # sans Referer de leur propre site, même d'une IP résidentielle.
    if referer:
        entetes["Referer"] = referer
    # En-têtes sur mesure du VPS (jeton rejoué, Accept exotique…) — après les
    # nôtres, donc ils gagnent. Host et Content-Length restent à urllib.
    for cle, val in (extra or {}).items():
        if cle.lower() not in ("host", "content-length", "connection"):
            entetes[cle] = val
    req = urllib.request.Request(url, headers=entetes)
    try:
        with opener.open(req, timeout=CFG["timeout"]) as resp:
            body = resp.read(CFG["max_bytes"] + 1)
            return resp.status, body, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        # Un 403 porte souvent la page de défi dans son corps : on la renvoie.
        return e.code, e.read(CFG["max_bytes"] + 1), e.headers.get("Content-Type", "")


def _fetch(url: str, referer: str = "",
           extra: dict | None = None) -> tuple[int, bytes, str]:
    """Récupère l'URL. Gère le défi Reddit (warm-up HTML puis .json, même jar)."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    parsed = urllib.parse.urlparse(url)
    est_reddit_json = parsed.netloc.endswith("reddit.com") and ".json" in parsed.path

    if est_reddit_json:
        # Le défi simple est servi sur la page HTML : on gagne les cookies là,
        # puis on frappe le .json avec le même jar (même IP, même clearance).
        html_url = url.split(".json")[0]
        _, page, _ = _browser_get(
            html_url, opener,
            "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
        page_txt = page.decode("utf-8", "replace")
        if "js_challenge" in page_txt or "e=>e+e" in page_txt:
            _solve_challenge(page_txt, opener)
        return _browser_get(url, opener, "application/json, text/plain, */*",
                            referer, extra)

    return _browser_get(
        url, opener,
        "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        referer, extra)


# --------------------------------------------------------------------------- #
# Le navigateur — partagé par /render et /navigateur_dire
# --------------------------------------------------------------------------- #

# Sans --no-sandbox, Chromium/Chrome refuse de démarrer dans un conteneur
# d'add-on (pas de user namespaces). L'isolation ici, c'est le conteneur
# lui-même. --disable-blink-features=AutomationControlled éteint côté moteur
# le drapeau navigator.webdriver que reCAPTCHA lit.
ARGS_NAV = ["--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled"]


def _ouvrir_navigateur(pw, profil: str = "", args_en_plus: list | tuple = ()):
    """(nav, ctx, mode). Voie 1 = vrai Chrome + écran (xvfb) : l'identité
    d'un visiteur normal pour que reCAPTCHA Enterprise NOTE « humain » et
    laisse passer georss (note en tête + mémoire waze-usage-perso). Voie 2
    (repli) = Chromium headless d'origine — pour que /render ne meure JAMAIS
    si Chrome ou l'écran virtuel manquent dans l'image."""
    # DISPLAY présent = run.sh a lancé xvfb → on peut faire du graphique.
    if os.environ.get("DISPLAY"):
        try:
            opts = {"locale": "fr-CA",
                    "viewport": {"width": 1366, "height": 900}}
            # Pas de user_agent forcé : un vrai Chrome présente SON UA et ses
            # client-hints cohérents — moins « menteur » qu'un UA plaqué.
            base = dict(headless=False, channel="chrome",
                        args=ARGS_NAV + list(args_en_plus),
                        ignore_default_args=["--enable-automation"])
            if profil:
                # Profils Chrome à part : un dossier écrit par Chromium puis
                # rouvert par Chrome peut coincer. On repart propre.
                c = pw.chromium.launch_persistent_context(
                    os.path.join("/data/profils_chrome", profil),
                    **base, **opts)
                return c, c, "chrome-graphique"
            n = pw.chromium.launch(**base)
            return n, n.new_context(**opts), "chrome-graphique"
        except Exception as e:  # noqa: BLE001 - Chrome/xvfb absent → repli
            print(f"[render] Chrome graphique indisponible "
                  f"({type(e).__name__}: {e}) — repli Chromium headless",
                  file=sys.stderr)
    # Voie 2 : l'ancien comportement — UA Firefox plaqué, headless.
    opts = {"user_agent": BROWSER_UA, "locale": "fr-CA",
            "viewport": {"width": 1366, "height": 900}}
    if profil:
        # /data = stockage persistant de l'add-on (survit aux mises à jour).
        c = pw.chromium.launch_persistent_context(
            os.path.join("/data/profils", profil),
            headless=True, args=ARGS_NAV + list(args_en_plus), **opts)
        return c, c, "chromium-headless"
    n = pw.chromium.launch(headless=True, args=ARGS_NAV)
    return n, n.new_context(**opts), "chromium-headless"


def _garder_anti_ssrf(ctx, bloquees: list) -> None:
    """⚠️ ANTI-SSRF, 2e étage — indispensable dès qu'un navigateur tourne.
    `_verrous()` ne valide que l'URL DEMANDÉE. Une fois la page ouverte, c'est
    ELLE qui décide quoi charger : images, XHR, iframes, redirections. Un site
    hostile pourrait donc faire tâter 192.168.x à Chromium — un trou qui
    n'existe pas avec /fetch. Ici chaque requête du navigateur est vérifiée,
    pas juste la première. Partagé par /render et /navigateur_dire."""
    def _garde(route, requete) -> None:
        hote = urllib.parse.urlparse(requete.url).hostname or ""
        if hote and not _hote_sur_pour_navigateur(hote):
            if hote not in bloquees:
                bloquees.append(hote)
                print(f"[navigateur] requête bloquée (IP non publique): {hote}",
                      file=sys.stderr)
            route.abort()
            return
        route.continue_()

    ctx.route("**/*", _garde)


# --------------------------------------------------------------------------- #
# /render — la page avec son JavaScript exécuté (Chromium)
# --------------------------------------------------------------------------- #

# 🕵️ 2.13.0 (BO-1295, Jonathan 2026-11-10 : « storygraph était super utile, j'aimerais qu'on trouve une solution »,
# puis « ah ça j'aime ça ») — LES HÔTES QUI DÉTECTENT PLAYWRIGHT. Depuis le 29-10, StoryGraph (Cloudflare) rend
# « Just a moment… / Un instant… » au vrai Chrome graphique de la maison, même avec un profil persistant et 46 s
# d'attente : ce n'est pas l'IP (pas « you have been blocked »), c'est le PILOTAGE qui est reconnu. Pour CES hôtes
# seulement, le rendu passe par patchright (Playwright modifié pour ne plus laisser ses traces), avec le vrai Chrome,
# SANS aucun camouflage ajouté (les scripts injectés et playwright-stealth sont eux-mêmes des traces), dans un profil
# PERSISTANT (le témoin de Cloudflare survit d'un appel à l'autre), un rendu à la fois par profil.
# TOUT LE RESTE (ChatGPT, Grok, Muse, Waze, Morningstar, Les Libraires) garde exactement le chemin d'avant.
# 2.21.4 (Jonathan 2026-12-23 : « ok essai ») — registers.nli.ie (registres paroissiaux irlandais) : même
# « Un instant… » sans fin, même avec des témoins importés.
# 2.21.5 : iserver.nli.ie sert les images des registres de la NLI, derrière le même Cloudflare.
# 2.21.6 (Jonathan 2026-12-23 : « on va faire marcher findmypast ») : index gratuit des mêmes registres de la NLI.
HOTES_INDETECTABLES = frozenset({"app.thestorygraph.com", "registers.nli.ie", "iserver.nli.ie",
                                 "search.findmypast.com", "www.findmypast.com",
                                 "recherche-collection-search.bac-lac.gc.ca",
                                 "genealogy.nationalarchives.ie", "www.askaboutireland.ie",
                                 "catalogue.nli.ie", "sources.nli.ie",
                                 "www.loc.gov", "chroniclingamerica.loc.gov", "digmichnews.cmich.edu"})


def _binaire(type_contenu: str) -> bool:
    """Un corps qui ne se lit pas en texte : image, PDF, octets bruts."""
    t = (type_contenu or "").split(";")[0].strip().lower()
    return t.startswith(("image/", "audio/", "video/")) or t in ("application/pdf", "application/octet-stream")


def _indetectable(url: str, site: dict | None) -> bool:
    """Ce rendu passe-t-il par patchright ? Seulement un hôte de la liste, hors site connecté, avec un écran."""
    hote = (urllib.parse.urlparse(url).hostname or "").lower()
    # 2.22.0 : un site à identifiant (Findmypast) y passe aussi — la session vit alors dans le profil patchright
    # persistant, connecté par la maison elle-même. Un site à témoins importés garde son chemin.
    return (hote in HOTES_INDETECTABLES and (site is None or recette_connexion(site) is not None)
            and bool(os.environ.get("DISPLAY")))


def _ouvrir_indetectable(pw, profil: str):
    """Le vrai Chrome graphique piloté par patchright, profil persistant, sans rien de plaqué."""
    c = pw.chromium.launch_persistent_context(
        os.path.join("/data/profils_patchright", profil),
        channel="chrome", headless=False, no_viewport=True)
    return c, c, "chrome-patchright"


def _render(url: str, referer: str = "", attendre: str = "",
            selecteur: str = "", capture: str = "", clic: str = "",
            clic_n: int = 1, profil: str = "", site: dict | None = None) -> dict:
    """Aiguille : un hôte de HOTES_INDETECTABLES passe par patchright (un rendu à la fois par profil) ; tout le reste
    par le moteur d'avant, inchangé."""
    if not _indetectable(url, site):
        return _render_moteur(url, referer, attendre, selecteur, capture, clic, clic_n, profil, site)
    nom = profil or (site["profil"] if site else
                     re.sub(r"[^a-z0-9]+", "-", (urllib.parse.urlparse(url).hostname or "site").lower())[:32])
    verrou = _verrou("patchright-" + nom)
    if not verrou.acquire(timeout=CFG["render_timeout"]):
        raise RuntimeError(f"profil patchright {nom} occupé depuis {CFG['render_timeout']} s")
    try:
        return _render_moteur(url, referer, attendre, selecteur, capture, clic, clic_n, nom, site,
                              indetectable=True)
    finally:
        verrou.release()


def _render_moteur(url: str, referer: str = "", attendre: str = "",
                   selecteur: str = "", capture: str = "", clic: str = "",
                   clic_n: int = 1, profil: str = "", site: dict | None = None,
                   indetectable: bool = False) -> dict:
    """Ouvre `url` dans Chromium, laisse tourner le JS, rend le DOM final.

    Un navigateur NEUF par appel : plus lent (~1-3 s de démarrage) qu'un
    Chromium persistant, mais aucun état qui fuit d'un appel à l'autre et aucun
    processus zombie si une page part en peanut. À l'échelle d'ici (quelques
    appels à l'heure, pas par seconde), le simple gagne.

    `capture` : motif (sous-chaîne) — les réponses réseau de la page dont l'URL
    contient ce motif sont retenues et renvoyées. C'est ce qui permet de lire
    l'appel XHR que la page fait elle-même, jetons d'en-tête inclus, sans jamais
    exécuter de script fourni par le VPS.

    `clic` + `clic_n` : APRÈS l'attente, cliquer `clic_n` fois (max 15) sur ce
    sélecteur CSS, puis laisser le réseau retomber. C'est ce qui permet de
    dézoomer une carte (le « − » de Waze) pour que la page refasse ses appels
    XHR sur une zone plus large — toujours SES appels, jamais un script à nous.

    `profil` : nom ([a-z0-9_-]) → contexte PERSISTANT sous /data/profils/<nom>.
    Les cookies survivent d'un appel à l'autre : pour les sites qui notent la
    « fraîcheur » du navigateur (reCAPTCHA de Waze), une session habituée passe
    là où un navigateur tout neuf se fait montrer la porte. Sans profil, on
    garde le navigateur jetable — zéro état qui fuit entre deux appels.

    `site` : la ligne de l'option `sites` qui couvre `url` (voir « Les sites
    connectés »). Son profil s'impose et ses témoins y sont posés : la page
    s'ouvre connectée au compte de Jonathan.
    """
    # Import PARESSEUX : /fetch ne doit jamais dépendre de Chromium (voir le
    # docstring en tête). Un add-on sans navigateur sert encore /fetch.
    if indetectable:
        # BO-1295 : MÊME API que Playwright, sans ses traces (voir HOTES_INDETECTABLES).
        from patchright.sync_api import TimeoutError as PWTimeout
        from patchright.sync_api import sync_playwright
    else:
        from playwright.sync_api import TimeoutError as PWTimeout
        from playwright.sync_api import sync_playwright

    ms = CFG["render_timeout"] * 1000
    captees: list[dict] = []
    bloquees: list[str] = []
    _CACHE_HOTES.clear()

    with sync_playwright() as pw:
        if indetectable:
            nav, ctx, mode_nav = _ouvrir_indetectable(pw, profil)
        else:
            nav, ctx, mode_nav = _ouvrir_navigateur(
                pw, site["profil"] if site else profil)
        try:
            # Socle stealth : injecté AVANT toute navigation, sur chaque page. PAS pour patchright : un script
            # injecté est justement une trace que ces sites lisent.
            if not indetectable:
                try:
                    ctx.add_init_script(_STEALTH_JS)
                except Exception:  # noqa: BLE001
                    pass

            _garder_anti_ssrf(ctx, bloquees)
            recette = recette_connexion(site)
            if recette:
                # Site à identifiant : sa seule source de session est la
                # connexion faite ICI ; les témoins exportés ne sont pas posés.
                _restaurer_session(ctx, site)
                temoins_poses = False
            else:
                temoins_poses = _poser_temoins(ctx, site) if site else False
            connexion = ""
            if site and not recette and any(d in CONNEXIONS for d in site["domaines"]):
                connexion = "sans identifiant (options de l'add-on)"
            page = ctx.new_page()
            # playwright-stealth EN PLUS du socle maison (best-effort, jamais
            # fatal) — la 3ᵉ couche de « fait les 3 ». Pas pour patchright (même raison).
            if not indetectable:
                _stealth_lib(ctx, page)

            if capture:
                def _sur_reponse(rep) -> None:
                    if capture not in rep.url:
                        return
                    entree = {"url": rep.url, "status": rep.status,
                              "headers": dict(rep.headers),
                              # En-têtes de la REQUÊTE aussi : c'est là que
                              # vivent les jetons négociés par la page
                              # (X-Recaptcha-Token de Waze) — capturés pour
                              # pouvoir REJOUER l'appel avec d'autres
                              # paramètres tant que le jeton vit.
                              "request_headers": dict(rep.request.headers)}
                    try:
                        corps = rep.body()
                        entree["body"] = corps[:CFG["max_bytes"]].decode(
                            "utf-8", "replace")
                        # 2.21.5 : une image décodée en UTF-8 est détruite. Pour un corps binaire, on ajoute
                        # les octets EXACTS en base64 (registres de la NLI : les pages sont servies en JPEG).
                        if _binaire(rep.headers.get("content-type", "")):
                            entree["body_b64"] = base64.b64encode(corps[:CFG["max_bytes"]]).decode("ascii")
                    except Exception as e:  # noqa: BLE001 - corps illisible ≠ échec
                        entree["body_error"] = f"{type(e).__name__}: {e}"
                    captees.append(entree)

                page.on("response", _sur_reponse)

            entetes = {"Referer": referer} if referer else {}
            if entetes:
                page.set_extra_http_headers(entetes)

            # BO-1295 : avec patchright, la 1re page est souvent le défi Cloudflare (403) que Chrome RÉSOUT seul en
            # quelques secondes, puis recharge la vraie page. Le statut rendu est celui du DERNIER document du cadre
            # principal, pas celui du défi (essai du 10-11 : 403 « The StoryGraph », 20 livres, après 15 s).
            documents: list[int] = []
            if indetectable:
                page.on("response", lambda r: documents.append(r.status)
                        if r.request.resource_type == "document" and r.frame == page.main_frame else None)

            rep = page.goto(url, wait_until="domcontentloaded", timeout=ms)
            statut = rep.status if rep else 0
            if recette and recette["page"] not in page.url:
                try:
                    lien = page.locator(recette["lien"]).first
                    lien.wait_for(state="visible", timeout=5000)
                    lien.click(timeout=10000)
                    page.wait_for_url(lambda u: recette["page"] in u, timeout=30000)
                except Exception:  # noqa: BLE001 - pas de lien = déjà connecté
                    pass
            if recette and recette["page"] in page.url:
                connexion = _se_connecter(page, recette, site, ms)
                if connexion == "faite" and recette["page"] not in url:
                    rep = page.goto(url, wait_until="domcontentloaded", timeout=ms)
                    statut = rep.status if rep else 0
            if indetectable:
                try:
                    page.wait_for_function(
                        "() => !/just a moment|un instant|checking your browser/i.test(document.title)",
                        timeout=min(ms, 30000))
                    page.wait_for_load_state("domcontentloaded", timeout=min(ms, 15000))
                except PWTimeout:
                    pass

            # « Fini de charger » n'existe pas vraiment sur une page moderne :
            # on laisse le choix au VPS plutôt que de deviner.
            attente_ratee = False
            try:
                if selecteur:
                    page.wait_for_selector(selecteur, timeout=ms)
                elif attendre == "networkidle":
                    page.wait_for_load_state("networkidle", timeout=ms)
                elif attendre.isdigit():
                    page.wait_for_timeout(min(int(attendre), 30) * 1000)
            except PWTimeout:
                # L'attente rate ≠ la page est inutile : on rend ce qu'on a, en
                # le disant. Au VPS de juger.
                attente_ratee = True

            # Les clics viennent APRÈS l'attente : la cible (un contrôle de
            # carte, un bouton) n'existe qu'une fois la page construite. 700 ms
            # entre deux clics = le temps d'animation d'un zoom Leaflet ; sans
            # ce répit, les clics s'empilent et la carte n'en applique qu'un.
            # On essaie même si l'attente a raté (la page peut être utilisable
            # quand même) : chaque clic a son propre garde-fou de 5 s.
            if clic:
                for _ in range(max(1, min(clic_n, 15))):
                    try:
                        page.click(clic, timeout=5000)
                    except PWTimeout:
                        break            # cible absente : on rend ce qu'on a
                    page.wait_for_timeout(700)
                # Laisser les XHR déclenchés retomber — BORNÉ à 8 s : une page
                # qui réessaie en boucle (un 403 têtu) n'atteint jamais l'idle
                # et gèlerait tout le render_timeout pour rien.
                try:
                    page.wait_for_load_state("networkidle",
                                             timeout=min(ms, 8000))
                except PWTimeout:
                    pass

            if indetectable and documents:
                statut = documents[-1]
            html = page.content()
            if recette:
                try:
                    _garder_session(ctx, site)
                except Exception as e:  # noqa: BLE001
                    print(f"[render] session non gardée : {e}", file=sys.stderr)
            purges = 0
            if site and statut == 403 and "Incapsula incident" in html:
                try:
                    purges = _purger_anti_robot(ctx)
                except Exception:  # noqa: BLE001 - la purge ne masque pas la page
                    pass
            return {"ok": True, "status": statut, "url": page.url,
                    "html": html[:CFG["max_bytes"]],
                    "anti_robot_purges": purges,
                    "captures": captees, "attente_ratee": attente_ratee,
                    # Quelle voie a servi (chrome-graphique / chromium-headless) :
                    # au VPS de savoir si l'humanisation a bien pris, sans deviner.
                    "navigateur": mode_nav,
                    "site": site["profil"] if site else "",
                    "cookies_reinjectes": temoins_poses,
                    "connexion": connexion,
                    # Remonté au VPS : une page amputée de ressources bloquées
                    # doit être explicable, jamais un mystère silencieux.
                    "hotes_bloques": bloquees}
        finally:
            nav.close()


# --------------------------------------------------------------------------- #
# /navigateur_dire et /navigateur_lire — parler à ChatGPT ou à Grok
# --------------------------------------------------------------------------- #
#
# Jonathan, 2026-10-07 :
#  1. « fait prochaine sur le mcp carcajou » tapé chaque jour dans sa
#     conversation ChatGPT (les tâches planifiées de ChatGPT ne le font pas) ;
#  2. puis, le même jour : « fais gérer Grok aussi et permets que ce soit toi
#     [Ti-Coq] qui lances une phrase d'ici ».
#
# Ce que le VPS peut choisir : le SERVICE (liste fermée ci-dessous), le TEXTE,
# et depuis 2.12.0 la CONVERSATION — mais seulement sur le site du service
# (`adresse_conversation`). Ce qu'il ne choisit JAMAIS : le compte (les témoins
# de la ligne du site dans l'option `sites`). Le texte libre est un geste
# explicite de Jonathan ; avant lui, seul le texte en option partait.
# 2.12.0 — Jonathan, 2026-10-15 : « fait que tu peux changer la convo, c'était
# cave de la mettre hardcodée dans l'add-on » : la conversation de l'option
# était restée bloquée sur une réponse jamais close (« en réflexion », bouton
# arrêter allumé), et plus rien ne pouvait partir.
#
# ⚠️ Conditions d'utilisation : OpenAI et xAI n'autorisent pas le pilotage de
# leur site par un robot. Jonathan l'a su avant de trancher (2026-10-07) ; ce
# sont ses comptes. Le plafond de phrases par jour qui allait avec est retiré
# (Jonathan, 2026-10-13 : « c'est inutile ») — la boucle des lots Carcajou en
# envoie autant qu'il reste de lots.
#
# La connexion : voir « Les sites connectés » plus bas.

NAV_DIR = "/data"
NAV_JOURNAL = os.path.join(NAV_DIR, "navigateur_journal.jsonl")
# 2.14.0 (Jonathan, 2026-11-25) : un lot de 5 à 10 œuvres compactées doit passer
# d'un coup. Bornes de SÉCURITÉ, pas des réglages : au-delà, refus (413) ou
# réponse coupée — et dans les deux cas, la réponse le DIT. Avant : 4 000 / 20 000,
# et la coupe de la réponse était muette.
TEXTE_MAX = 100_000
REPONSE_MAX = 200_000

# Les sélecteurs de chaque site — en un seul endroit : le jour où un site
# change, c'est ici qu'on regarde, et l'échec le dit (capture d'écran rendue).
SERVICES = {
    "chatgpt": {
        "hotes": ("chatgpt.com", "www.chatgpt.com"),
        "domaines_cookies": ("chatgpt.com", "openai.com"),
        # Refonte d'octobre 2026 : plus d'id ni de data-testid sur la page.
        # Les anciens repères restent en tête, les nouveaux suivent.
        "composeur": '#prompt-textarea, div.ProseMirror[contenteditable="true"]',
        "envoyer": '[data-testid="send-button"], #composer-submit-button',
        "arreter": '[data-testid="stop-button"]',
        # La dernière réponse a un conteneur à elle ; sinon, repli générique.
        "reponses": ('[data-message-author-role="assistant"], '
                     '[data-markdown-text-style="assistant-message"]'),
        # Un tour (question + réponse) porte cet attribut ; la page n'en garde
        # que les derniers, donc on ne COMPTE plus les réponses : on lit celles
        # du dernier tour, s'il est neuf. Son état de fin remplace le bouton
        # « arrêter », qui n'a plus de repère.
        "tour": "data-turn-key",
        "tour_fini": '[data-talvt-turn-state="complete"]',
        # 2.16.0 — /navigateur_historique : les messages de l'utilisateur, pour
        # le repli « lu dans la page » (la source d'abord lue est l'appel que la
        # page fait elle-même, voir `tours_de_conversation`).
        "utilisateur": '[data-message-author-role="user"]',
        "pret": "",
        "saisie": "",
        # 2.17.0 : la page déconnectée de décembre 2026 n'a plus de data-testid
        # (vu depuis le relais local : `data-login-button`).
        "connexion": '[data-testid="login-button"], [data-login-button]',
        # 2.15.0 — les SEULS modèles qu'on peut demander (`modele`).
        "modeles": ("gpt-6-2-thinking",),
    },
    "grok": {
        "hotes": ("grok.com", "www.grok.com"),
        "domaines_cookies": ("grok.com", "x.ai"),
        # Octobre 2026 : la saisie est un bloc éditable ; le textarea qui
        # reste dans le formulaire est un gabarit CACHÉ (aria-hidden).
        "composeur": ('form[data-composer="true"] [contenteditable="true"], '
                      'form[data-composer="true"] textarea:not([aria-hidden])'),
        "envoyer": 'form[data-composer="true"] button[type="submit"]',
        "arreter": ('form[data-composer="true"] button[aria-label*="Arrêter"], '
                    'form[data-composer="true"] button[aria-label*="Stop"]'),
        "reponses": "",
        # Repli générique : la zone de saisie est retirée du texte lu, sinon
        # ses libellés (« Envoyer »…) finissent collés à la réponse.
        "tour": "",
        "tour_fini": "",
        "pret": "",
        "saisie": 'form[data-composer="true"]',
        "connexion": 'a[href*="sign-in"]',
    },
    # Muse (muse.ai, l'agent personnel de Meta) — ajouté le 2026-10-13 à la
    # demande de Jonathan. ⚠️ Repères GÉNÉRIQUES : la page connectée n'a pas
    # encore été vue (la page publique n'est qu'un formulaire de connexion).
    # À caler au premier essai, comme l'ont été ChatGPT et Grok.
    "muse": {
        "hotes": ("muse.ai", "www.muse.ai"),
        "domaines_cookies": ("muse.ai",),
        "composeur": '[contenteditable="true"], textarea:not([aria-hidden])',
        "envoyer": 'button[type="submit"]',
        "arreter": 'button[aria-label*="Arrêter"], button[aria-label*="Stop"]',
        "reponses": "",
        "tour": "",
        "tour_fini": "",
        # À l'ouverture, l'agent « est en train de se préparer » ; une phrase
        # tapée à ce moment-là part en « Diffusion non confirmée » et se perd
        # quand la page se recharge (vu le 2026-10-13). On attend « Connecté ».
        "pret": "text=/Connecté|Connected/",
        "saisie": "form",
        "connexion": 'input[type="tel"], input[type="email"], input[name="email"]',
    },
}

_VERROUS: dict = {}           # profil -> verrou : un profil Chrome, un seul
_VERROUS_GARDE = threading.Lock()       # navigateur à la fois


def _verrou(profil: str) -> threading.Lock:
    with _VERROUS_GARDE:
        return _VERROUS.setdefault(profil, threading.Lock())
IMMOBILE_MAX_S = 15 * 60       # sans un caractère de plus : on rend la main
_DERNIERE: dict = {}          # service, ou (service, conversation) -> dernier échange


# --------------------------------------------------------------------------- #
# Les sites connectés — l'option `sites`
# --------------------------------------------------------------------------- #
#
# Jonathan, 2026-10-13 : « je mets l'URL et le json et tu y as accès direct ».
# Une ligne par site : `url` (une page du site, en https), `cookies` (l'export
# JSON de l'extension Cookie-Editor, depuis SON navigateur connecté) et `clic`.
# Chaque site a son profil Chrome PERSISTANT sous /data ; les témoins n'y sont
# reposés que quand la ligne CHANGE, sinon on écraserait la session que le
# profil a rafraîchie lui-même.
#
# /render sur une adresse d'un de ces sites s'ouvre connecté, sans rien
# demander de plus. Il LIT ; il ne clique que si la ligne dit `clic: true`.
# Les services de SERVICES passent par la même liste : leur ligne donne en
# plus la conversation de /navigateur_dire et son `message` par défaut.

def sites_configures(entrees: list) -> list[dict]:
    """L'option `sites` → les sites connectés. Une ligne illisible est sautée
    en le disant ; deux lignes pour le même site : la première gagne."""
    sites: list[dict] = []
    for e in entrees or []:
        if not isinstance(e, dict):
            continue
        url = str(e.get("url") or "").strip()
        p = urllib.parse.urlparse(url)
        hote = (p.hostname or "").lower()
        if p.scheme != "https" or "." not in hote:
            print(f"[sites] ligne ignorée (adresse https attendue) : {url[:80]!r}",
                  file=sys.stderr)
            continue
        service = next((n for n, sv in SERVICES.items() if hote in sv["hotes"]), "")
        if service:
            profil = service
            domaines = tuple(SERVICES[service]["domaines_cookies"])
        else:
            domaine = hote[4:] if hote.startswith("www.") else hote
            profil = re.sub(r"[^a-z0-9]+", "-", domaine).strip("-")[:32]
            domaines = (domaine,)
        if any(s["profil"] == profil for s in sites):
            print(f"[sites] ligne ignorée (site déjà présent) : {profil}",
                  file=sys.stderr)
            continue
        sites.append({"profil": profil, "url": url, "domaines": domaines,
                      "cookies": str(e.get("cookies") or "").strip(),
                      "clic": bool(e.get("clic")),
                      "message": str(e.get("message") or "").strip(),
                      "identifiant": str(e.get("identifiant") or "").strip(),
                      "mot_de_passe": str(e.get("mot_de_passe") or "")})
    return sites


SITES = sites_configures(CFG["sites"])


# Connexion par la maison (2.21.0, FamilySearch) : le site lie la session à
# l'appareil qui s'est connecté — des témoins copiés d'un téléphone n'y tiennent
# pas. Le navigateur de la maison se connecte donc LUI-MÊME, et garde ses
# propres témoins (Chrome efface ceux « de session » à la fermeture).
CONNEXIONS = {
    "familysearch.org": {
        "page": "ident.familysearch.org",          # on y est renvoyé quand il faut se connecter
        "identifiant": "#userName, input[name='userName']",
        "mot_de_passe": "#password, input[name='password']",
        "bouton": "#login, button[type='submit']",
        # Le lien « Ouvrir une session » visible = pas connecté. On le CLIQUE
        # (l'accès direct à /auth/… est refusé par l'anti-robot, 2026-12-13).
        "lien": "#signInLink, a[href*='/auth/familysearch/login']",
        # Les SEULS témoins gardés d'un rendu à l'autre (liste BLANCHE). Tout
        # le reste — dont les jetons anti-robot, quel que soit leur nom — est
        # laissé au navigateur : les rejouer fait bloquer (2.20.1, puis 2.21.x).
        "garder": ("fssessionid",),
    },
    # 2.22.0 (Jonathan 2026-12-23) : index gratuit des registres catholiques irlandais. Rendu par patchright
    # (HOTES_INDETECTABLES) : la session vit dans son profil persistant, rien à rejouer (« garder » vide).
    # Le bouton exige « Log in » : sur l'écran d'INSCRIPTION (où la recherche renvoie), il échoue sans rien créer.
    "findmypast.com": {
        "page": "auth.findmypast.com",
        "identifiant": "input[name='username']",
        "mot_de_passe": "input[name='password']",
        "bouton": "button[name='submit'][aria-label='Log in']",
        "lien": "a[href*='/whodis/auth/login']",
        "avant": "#onetrust-reject-all-handler",
        "garder": (),
    },
}


def recette_connexion(site: dict | None) -> dict | None:
    if not site or not site.get("identifiant") or not site.get("mot_de_passe"):
        return None
    return next((CONNEXIONS[d] for d in site["domaines"] if d in CONNEXIONS), None)


def _fichier_session(profil: str) -> str:
    return os.path.join(NAV_DIR, f"session_{profil}.json")


def _restaurer_session(ctx, site: dict) -> int:
    try:
        with open(_fichier_session(site["profil"]), encoding="utf-8") as fh:
            temoins = json.load(fh)
    except (OSError, ValueError):
        return 0
    garder = recette_connexion(site)["garder"]
    temoins = [c for c in temoins if c.get("name") in garder]
    if temoins:
        ctx.add_cookies(temoins)
    return len(temoins)


def _garder_session(ctx, site: dict) -> None:
    doms = site["domaines"]
    garder = [c for c in ctx.cookies()
              if any((c.get("domain") or "").lstrip(".") == d or (c.get("domain") or "").lstrip(".").endswith("." + d) for d in doms)
              and c.get("name") in recette_connexion(site)["garder"]]
    chemin = _fichier_session(site["profil"])
    tmp = chemin + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(garder, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, chemin)


def _se_connecter(page, recette: dict, site: dict, ms: int) -> str:
    """Remplit le formulaire de connexion. Rend « faite » ou la raison de l'échec."""
    # 2.22.1 : un bandeau (témoins) peut couvrir le bouton → on le ferme d'abord, s'il est là.
    if recette.get("avant"):
        try:
            page.locator(recette["avant"]).first.click(timeout=4000)
        except Exception:  # noqa: BLE001 - pas de bandeau = rien à fermer
            pass
    etape = "remplir"
    try:
        page.fill(recette["identifiant"], site["identifiant"], timeout=15000)
        page.fill(recette["mot_de_passe"], site["mot_de_passe"], timeout=15000)
        etape = "cliquer"
        page.click(recette["bouton"], timeout=15000)
        etape = "attendre"
        page.wait_for_url(lambda u: recette["page"] not in u, timeout=min(ms, 30000))
        return "faite"
    except Exception as e:  # noqa: BLE001 - l'échec est rendu au VPS, avec la page
        # L'étape dit où ça casse : « cliquer » = bouton caché/absent, « attendre » = refusé par le site.
        return f"échouée à « {etape} » ({type(e).__name__})"


def site_pour(hote: str) -> dict | None:
    """Le site connecté qui couvre cet hôte (lui ou un sous-domaine), ou None.
    Deux sites emboîtés : le plus précis gagne."""
    hote = (hote or "").lower()
    trouves = [(len(d), s) for s in SITES for d in s["domaines"]
               if hote == d or hote.endswith("." + d)]
    return max(trouves, key=lambda t: t[0])[1] if trouves else None


def site_du_profil(profil: str) -> dict | None:
    return next((s for s in SITES if s["profil"] == profil), None)


def juger_rendu(url: str, profil: str, clic: str) -> tuple[dict | None, int, str]:
    """Ce /render peut-il avoir lieu ? (site, code, erreur) — code 0 = oui,
    `site` étant la ligne qui couvre `url` (None : page ordinaire).

    Un site connecté impose son profil et ne se laisse cliquer que si sa ligne
    le permet. Un profil qui porte (ou peut porter) une session de Jonathan ne
    s'ouvre jamais hors de son site."""
    cible = urllib.parse.urlparse(url)
    site = site_pour(cible.hostname or "")
    if not site:
        if profil in SERVICES or site_du_profil(profil):
            return None, 403, f"le profil {profil} ne s'ouvre que sur son site"
        return None, 0, ""
    if cible.scheme != "https":
        return site, 400, "site connecté : https seulement"
    if profil and profil != site["profil"]:
        return site, 400, f"ce site a son profil : {site['profil']}"
    if clic and not site["clic"]:
        return site, 403, (f"{site['profil']} est en lecture seule "
                           "(clic: false sur sa ligne de l'option sites)")
    return site, 0, ""


def cookies_pour_playwright(brut: str, domaines: tuple) -> list[dict]:
    """Export Cookie-Editor (liste JSON, ou {"cookies": [...]}) → format
    Playwright. Seuls les témoins des `domaines` passent : un export trop
    large ne doit pas semer d'autres sessions dans ce profil. Lève ValueError
    si l'export est illisible ou ne contient rien d'utile."""
    try:
        data = json.loads(brut)
    except json.JSONDecodeError as e:
        raise ValueError(f"témoins illisibles (pas du JSON) : {e}") from e
    if isinstance(data, dict):
        data = data.get("cookies", [])
    if not isinstance(data, list):
        raise ValueError("les témoins doivent être une liste")
    sites = {"no_restriction": "None", "none": "None", "lax": "Lax",
             "strict": "Strict"}
    sortie = []
    for c in data:
        if not isinstance(c, dict) or not c.get("name") or "value" not in c:
            continue
        domaine = str(c.get("domain", "")).lower()
        hote = domaine.lstrip(".")
        # Le témoin est du site, d'un de ses sous-domaines, ou d'un domaine
        # parent (un site « app.exemple.com » garde sa session sur
        # « .exemple.com ») — jamais d'un suffixe nu comme « com ».
        if not any(hote == d or hote.endswith("." + d)
                   or ("." in hote and d.endswith("." + hote))
                   for d in domaines):
            continue
        ck = {"name": str(c["name"]), "value": str(c["value"]),
              "domain": domaine, "path": c.get("path") or "/",
              "secure": bool(c.get("secure", True)),
              "httpOnly": bool(c.get("httpOnly", False))}
        expire = c.get("expirationDate") or c.get("expires")
        if isinstance(expire, (int, float)) and expire > 0:
            ck["expires"] = float(expire)
        site = sites.get(str(c.get("sameSite") or "").lower())
        if site:
            ck["sameSite"] = site
            if site == "None":
                ck["secure"] = True
        sortie.append(ck)
    if not sortie:
        raise ValueError(f"aucun témoin de {domaines[0]} dans l'export")
    return sortie


def reponse_apres(texte_page: str, envoye: str, rang: int, saisie: str = "") -> str:
    """Repli générique : ce qui suit la (rang+1)-ième occurrence de la phrase
    envoyée — NOTRE message, compté avant l'envoi — et précède la zone de
    saisie. Pas « la dernière occurrence » : une réponse qui cite la question
    se faisait couper au milieu (vu au banc)."""
    cle = envoye.strip()[:200]
    if not cle:
        return ""
    i = -1
    for _ in range(rang + 1):
        i = texte_page.find(cle, i + 1)
        if i < 0:
            return ""
    reste = texte_page[i + len(cle):]
    saisie = saisie.strip()
    if saisie:
        j = reste.rfind(saisie)
        if j >= 0:
            reste = reste[:j]
    return reste.strip()


def _journaliser(entree: dict) -> None:
    try:
        with open(NAV_JOURNAL, "a", encoding="utf-8") as f:
            f.write(json.dumps(entree, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"[navigateur] journal non écrit : {e}", file=sys.stderr)


def _etat_cookies(profil: str) -> dict:
    try:
        with open(os.path.join(NAV_DIR, f"navigateur_{profil}.json"),
                  encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _noter_cookies(profil: str, empreinte: str) -> None:
    try:
        with open(os.path.join(NAV_DIR, f"navigateur_{profil}.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"cookies_sha": empreinte}, f)
    except OSError as e:
        print(f"[navigateur] état non écrit : {e}", file=sys.stderr)


# Témoins d'anti-robot : propres à l'appareil et à l'IP qui les a gagnés.
ANTI_ROBOT = re.compile(r"^(incap_ses_|nlbi_|visid_incap_|reese84$|__cf_bm$|"
                        r"cf_clearance$|_abck$|bm_s|bm_sv$|bm_sz$|ak_bmsc$|"
                        r"datadome$)")


def _purger_anti_robot(ctx) -> int:
    """Retire du profil les témoins anti-robot (après un blocage) : au rendu
    suivant, le site en délivre des neufs à la maison. Rend le nombre retiré."""
    tous = ctx.cookies()
    garder = [c for c in tous if not ANTI_ROBOT.match(c.get("name", ""))]
    if len(garder) == len(tous):
        return 0
    ctx.clear_cookies()
    if garder:
        ctx.add_cookies(garder)
    return len(tous) - len(garder)


def _retirer_homonymes(ctx, temoins: list) -> int:
    """Retire du profil un témoin qui porte le NOM d'un témoin de l'export
    mais sur un AUTRE domaine (ex. le `fssessionid` anonyme que FamilySearch
    pose sur www. pendant qu'on n'est pas connecté) : le navigateur enverrait
    les deux et le site lirait l'anonyme. Même nom ET même domaine = une
    version plus fraîche du témoin de Jonathan : on la garde."""
    cles = {(c["name"], c["domain"].lstrip(".")) for c in temoins}
    noms = {n for n, _ in cles}
    tous = ctx.cookies()
    garder = [c for c in tous if c.get("name") not in noms
              or (c.get("name"), (c.get("domain") or "").lstrip(".")) in cles]
    if len(garder) == len(tous):
        return 0
    ctx.clear_cookies()
    if garder:
        ctx.add_cookies(garder)
    return len(tous) - len(garder)


def _poser_temoins(ctx, site: dict) -> bool:
    """Pose les témoins de la ligne dans son profil — seulement s'ils ont
    changé depuis la dernière pose. Vrai s'ils viennent d'être posés."""
    brut = site["cookies"]
    if not brut:
        return False
    empreinte = hashlib.sha256(brut.encode()).hexdigest()
    temoins = cookies_pour_playwright(brut, site["domaines"])
    if empreinte == _etat_cookies(site["profil"]).get("cookies_sha"):
        # Mêmes témoins qu'à la dernière pose : ne rien écraser (le profil a
        # peut-être des versions plus fraîches, ex. ChatGPT), MAIS remettre
        # ceux qui ont disparu. Un témoin « de session » (sans date
        # d'expiration) est effacé par Chrome à la fermeture du profil : sans
        # ce rattrapage, seul le 1er rendu était connecté (FamilySearch,
        # 2026-12-13 : la 2e recherche repartait anonyme).
        # JAMAIS les jetons anti-robot (Incapsula, Cloudflare, Akamai…) : ils
        # sont liés à l'appareil et à l'IP de Jonathan, les rejouer depuis la
        # maison les fait passer pour volés → 403 « Incapsula incident »
        # (2.20.1, FamilySearch). La maison gagne les siens.
        _retirer_homonymes(ctx, [c for c in temoins
                                 if not ANTI_ROBOT.match(c["name"])])
        presents = {(c.get("name"), (c.get("domain") or "").lstrip("."))
                    for c in ctx.cookies()}
        manquants = [c for c in temoins
                     if (c["name"], c["domain"].lstrip(".")) not in presents
                     and not ANTI_ROBOT.match(c["name"])]
        if manquants:
            ctx.add_cookies(manquants)
        return False
    neufs = [c for c in temoins if not ANTI_ROBOT.match(c["name"])]
    _retirer_homonymes(ctx, neufs)
    ctx.add_cookies(neufs)
    _noter_cookies(site["profil"], empreinte)
    return True


def _capture(page) -> str:
    """Capture d'écran JPEG en base64 — pour qu'un échec soit VU, pas deviné."""
    try:
        return base64.b64encode(
            page.screenshot(type="jpeg", quality=45)).decode("ascii")
    except Exception:  # noqa: BLE001 - une capture ratée ne masque pas l'erreur
        return ""


def _texte_de(page, selecteur: str) -> str:
    try:
        return page.locator(selecteur).inner_text(timeout=3000)
    except Exception:  # noqa: BLE001
        return ""


def _dernier_tour(page, sv: dict):
    """Le dernier tour de la conversation (ou None : service sans tours, ou
    ancienne page)."""
    if not sv["tour"]:
        return None
    tours = page.locator(f'[{sv["tour"]}]')
    n = tours.count()
    return tours.nth(n - 1) if n else None


def _cle_tour(tour, sv: dict) -> str:
    return (tour.get_attribute(sv["tour"]) or "") if tour is not None else ""


def _occupe(page, sv: dict) -> bool:
    if page.locator(sv["arreter"]).count() > 0:
        return True
    tour = _dernier_tour(page, sv)
    return tour is not None and tour.locator(sv["tour_fini"]).count() == 0


def _lire_reponse(page, sv: dict, envoye: str, avant_n: int, avant_occ: int,
                  avant_tour: str = "") -> str:
    tour = _dernier_tour(page, sv)
    if tour is not None:
        try:
            if _cle_tour(tour, sv) == avant_tour:
                return ""
            return "\n".join(t.strip() for t in
                             tour.locator(sv["reponses"]).all_inner_texts()).strip()
        except Exception:  # noqa: BLE001
            return ""
    if sv["reponses"]:
        loc = page.locator(sv["reponses"])
        n = loc.count()
        if n > avant_n:
            try:
                return loc.nth(n - 1).inner_text(timeout=3000).strip()
            except Exception:  # noqa: BLE001
                pass
        return ""
    saisie = _texte_de(page, sv["saisie"]) if sv["saisie"] else ""
    return reponse_apres(_texte_de(page, "main") or _texte_de(page, "body"),
                         envoye, avant_occ, saisie)


def adresse_conversation(service: str, conversation: str) -> tuple[str, str]:
    """(adresse, erreur) de la conversation où taper. `conversation` :
      ""          -> celle de la ligne du site dans l'option `sites` (comme avant) ;
      "nouvelle"  -> une conversation neuve : l'adresse de la ligne sans son
                     `/c/<id>` (un projet ChatGPT `/g/g-p-…` s'ouvre sur `/project`) ;
      une adresse -> acceptée seulement en https et sur un hôte du service.
    Le COMPTE ne change jamais : ce sont les témoins de la ligne du site."""
    site = site_du_profil(service)
    if not site:
        return "", f"aucune ligne pour {service} dans l'option sites"
    conversation = (conversation or "").strip()
    if not conversation:
        return site["url"], ""
    if conversation == "nouvelle":
        p = urllib.parse.urlparse(site["url"])
        chemin = re.sub(r"/c/[^/]+/?$", "", p.path or "")
        if re.fullmatch(r"/g/g-p-[^/]+", chemin):
            chemin += "/project"
        return f"https://{p.netloc}{chemin or '/'}", ""
    p = urllib.parse.urlparse(conversation)
    if p.scheme != "https" or (p.hostname or "").lower() not in SERVICES[service]["hotes"]:
        return "", (f"conversation hors du site de {service} "
                    f"(https://{'|'.join(SERVICES[service]['hotes'])}/… attendu)")
    return conversation, ""


# --------------------------------------------------------------------------- #
# 2.15.0 — DEMANDER UN MODÈLE, ET CONSTATER LEQUEL A RÉPONDU
# --------------------------------------------------------------------------- #
#
# 2026-12-01 : les lots Carcajou tombaient sur gpt-6-2 (rapide) alors que le
# compte demande gpt-6-2-thinking par défaut. `modele` (facultatif) ouvre la
# conversation NEUVE avec `?model=<slug>`. ⚠️ Ça n'OBLIGE pas ChatGPT : il peut
# router le message ailleurs. Donc on CONSTATE, et seulement si `modele` est donné :
#   · modele_demande : le `model` que la page a mis dans sa requête d'envoi ;
#   · modele_vu : le modèle du dernier message de l'assistant, lu dans la
#     conversation que le site renvoie quand on recharge la page à la fin.
# Seuls ces deux noms sont gardés, jamais le texte. Échec de lecture = absent.

def adresse_avec_modele(url: str, modele: str) -> str:
    """`url` + `?model=` — sauf sur une conversation existante (/c/…), dont
    l'adresse reste intacte."""
    p = urllib.parse.urlparse(url)
    if not modele or "/c/" in p.path:
        return url
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
         if k != "model"]
    return p._replace(query=urllib.parse.urlencode(q + [("model", modele)])).geturl()


def _slug(v) -> str:
    """Un nom de modèle, ou "" : rien d'autre ne doit sortir d'ici."""
    return v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,60}", v) else ""


def modele_de_conversation(d) -> str:
    """Le modèle du DERNIER message de l'assistant (resolved_model_slug, sinon
    model_slug) d'une conversation du backend — liste `messages` ou `mapping`."""
    if not isinstance(d, dict):
        return ""
    if isinstance(d.get("messages"), list):
        messages = d["messages"]
    else:
        noeuds, messages, n = d.get("mapping"), [], d.get("current_node")
        while isinstance(noeuds, dict) and isinstance(noeuds.get(n), dict) \
                and len(messages) < len(noeuds):
            messages.insert(0, noeuds[n].get("message"))
            n = noeuds[n].get("parent")
    for m in reversed(messages):
        if not isinstance(m, dict) or (m.get("author") or {}).get("role") != "assistant":
            continue
        md = m.get("metadata") or {}
        slug = _slug(md.get("resolved_model_slug")) or _slug(md.get("model_slug"))
        if slug:
            return slug
    return ""


def modele_de_requete(chemin: str, corps: str) -> str:
    """Le `model` d'une requête d'ENVOI (backend-api[/f]/conversation), ou ""."""
    if not re.fullmatch(r"/backend-api/(f/)?conversation", chemin):
        return ""
    try:
        d = json.loads(corps or "")
    except ValueError:
        return ""
    return _slug(d.get("model")) if isinstance(d, dict) else ""


def _ecouter_envoi(page, res: dict) -> None:
    def sur_requete(req) -> None:
        try:
            if req.method == "POST":
                m = modele_de_requete(urllib.parse.urlparse(req.url).path, req.post_data)
                if m:
                    res["modele_demande"] = m
        except Exception:  # noqa: BLE001 - un constat raté ne gêne pas l'échange
            pass
    page.on("request", sur_requete)


def _constater_modele(page):
    """Générateur : recharge la conversation finie et rend (StopIteration) le
    modèle qui a répondu, ou "". Borné (~25 s d'attentes) ; ne lève jamais."""
    trouve = re.search(r"/c/([A-Za-z0-9-]+)", page.url)
    if not trouve:
        return ""
    lues: list = []

    def sur_reponse(rep) -> None:
        # GET backend-api/conversation(s)/<id> exactement : pas ses sous-adresses.
        if re.fullmatch(r"/backend-api/conversations?/" + re.escape(trouve.group(1)),
                        urllib.parse.urlparse(rep.url).path):
            lues.append(rep)
    try:
        page.on("response", sur_reponse)
        page.goto(page.url, wait_until="commit", timeout=10_000)
        for _ in range(15):
            yield 1
            while lues:
                rep = lues.pop(0)
                try:
                    vu = modele_de_conversation(json.loads(rep.body()))
                except Exception:  # noqa: BLE001 - corps illisible : la suivante
                    continue
                if vu:
                    return vu
    except Exception as e:  # noqa: BLE001
        print(f"[navigateur] modèle non constaté : {type(e).__name__}", file=sys.stderr)
    return ""


# --------------------------------------------------------------------------- #
# 2.14.0 — PLUSIEURS CONVERSATIONS DU MÊME SERVICE EN MÊME TEMPS
# --------------------------------------------------------------------------- #
#
# Jonathan, 2026-11-25 : faire travailler le ChatGPT de Mary sur le PMB de
# Boussole en DEUX lots de 10 dans DEUX conversations séparées, en parallèle.
# Avant, un verrou par SERVICE : la 2ᵉ phrase prenait un 409 tant que la 1ʳᵉ
# n'était pas finie, quelle que soit la conversation.
#
# Le profil Chrome d'un service est PERSISTANT (sa session, ses témoins) : Chrome
# refuse de l'ouvrir deux fois. Donc UN Chrome par service, tenu par UN fil
# « propriétaire » (l'API sync de Playwright est liée au fil qui l'ouvre), et UNE
# PAGE (onglet) par conversation. Chaque conversation est un générateur : il
# avance jusqu'à sa prochaine attente (`yield <secondes>`) et le propriétaire
# passe à la suivante — c'est lui seul qui touche au navigateur.
#
# Les verrous :
#   · PAR CONVERSATION : deux phrases dans la même conversation = 409, comme avant
#     (la 2ᵉ se taperait en brouillon dans la 1ʳᵉ — piège payé le 2026-10-13) ;
#   · « nouvelle » = une conversation neuve à chaque appel, jamais en conflit ;
#     quand ChatGPT lui donne son adresse (/c/<id>), cette adresse est verrouillée
#     aussi (`_ALIAS`) ;
#   · au plus CONVERSATIONS_MAX onglets en même temps, tous services confondus ;
#   · pas de nouvel onglet si la machine a moins de MEMOIRE_MIN_MO de libre, et
#     chaque onglet a un tas JavaScript plafonné (ARGS_CONVERSATIONS) : la maison
#     de Mary a 4 Go en tout, et Home Assistant tourne sur la même.
# Le verrou de PROFIL (`_verrou(service)`) reste : le propriétaire le tient tant
# que Chrome est ouvert, donc un /render sur le site prend encore son 409.

CONVERSATIONS_MAX = 3
MEMOIRE_MIN_MO = 700
ARGS_CONVERSATIONS = ["--js-flags=--max-old-space-size=1024"]
DERNIERES_GARDEES = 50        # conversations finies que /navigateur_lire retrouve

_NAV_GARDE = threading.Lock()
_CONVS: dict = {}             # (service, cle) -> travail, conversations EN COURS
_ALIAS: dict = {}             # (service, adresse) -> cle (une « nouvelle » a reçu son adresse)
_FILES: dict = {}             # service -> travaux qui attendent leur onglet
_PROPRIOS: dict = {}          # service -> fil propriétaire vivant


def _norm_adresse(adresse: str) -> str:
    """Une adresse de conversation, sans requête ni fragment ni « / » final :
    https://chatgpt.com/c/abc?x=1 et https://chatgpt.com/c/abc/ sont la même."""
    p = urllib.parse.urlparse(adresse)
    return f"https://{(p.hostname or '').lower()}{(p.path or '').rstrip('/') or '/'}"


CGROUP_MEM = "/sys/fs/cgroup"   # cgroup v2 du conteneur


def _memoire_cgroup_mo() -> int | None:
    """Ce qui reste sous la LIMITE du conteneur (memory.max − memory.current, en
    Mo) ; None sans limite (« max ») ou illisible. 🕳️ 2026-12-09 : dans le relais
    local de srv1 (`--memory 2g`), /proc/meminfo montre la mémoire de l'HÔTE
    (18 Go libres) — la garde ne se serait jamais déclenchée avant que le noyau
    tue Chrome à 2 Go."""
    try:
        with open(os.path.join(CGROUP_MEM, "memory.max"), encoding="utf-8") as f:
            brut = f.read().strip()
        if brut == "max":
            return None
        with open(os.path.join(CGROUP_MEM, "memory.current"), encoding="utf-8") as f:
            courant = int(f.read().strip())
        # Le cache de fichiers inactif se récupère : ce n'est pas de la place prise.
        with open(os.path.join(CGROUP_MEM, "memory.stat"), encoding="utf-8") as f:
            for ligne in f:
                if ligne.startswith("inactive_file "):
                    courant -= int(ligne.split()[1])
                    break
        return max(0, int(brut) - courant) // (1024 * 1024)
    except (OSError, ValueError):
        return None


def _memoire_dispo_mo() -> int | None:
    """La mémoire libre pour un onglet (en Mo) : la PLUS PETITE de MemAvailable de
    la machine et de la marge sous la limite du conteneur. None si illisible."""
    machine = None
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for ligne in f:
                if ligne.startswith("MemAvailable:"):
                    machine = int(ligne.split()[1]) // 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    vus = [m for m in (machine, _memoire_cgroup_mo()) if m is not None]
    return min(vus) if vus else None


def _noter_derniere(service: str, cle: str, d: dict) -> None:
    """Le dernier échange : celui du service (lu sans `conversation`, comme
    avant 2.14.0) ET celui de la conversation."""
    with _NAV_GARDE:
        _DERNIERE[service] = d
        _DERNIERE[(service, cle)] = d
        par_conv = [k for k in _DERNIERE if isinstance(k, tuple)]
        for vieux in par_conv[:-DERNIERES_GARDEES]:
            _DERNIERE.pop(vieux, None)


def borner_reponse(lue: str) -> dict:
    """La réponse se lit EN ENTIER jusqu'à REPONSE_MAX ; au-delà, coupée ET dit
    — jamais une coupe silencieuse (avant 2.14.0 : 20 000, sans un mot)."""
    if len(lue) <= REPONSE_MAX:
        return {"reponse": lue}
    return {"reponse": lue[:REPONSE_MAX], "reponse_coupee": True,
            "avertissement": f"réponse coupée à {REPONSE_MAX} caractères sur "
                             f"{len(lue)} (borne REPONSE_MAX de l'add-on)"}


def _attendre_selecteur(page, selecteur: str, secondes: float):
    """Générateur : attend `selecteur` sans bloquer les autres conversations.
    Rend (par StopIteration) vrai s'il est apparu."""
    limite = time.monotonic() + secondes
    while True:
        try:
            if page.locator(selecteur).count() > 0:
                return True
        except Exception:  # noqa: BLE001 - page en cours de navigation
            pass
        if time.monotonic() >= limite:
            return False
        yield 0.5


_LIMITE_TEMPORAIRE = re.compile(
    r"limite temporaire|temporary limit|too many requests|trop de requ", re.I)


def _deconnecte(page, service: str) -> bool:
    """LE juge de « la session est perdue » : le bouton de connexion est là, OU
    la page a été renvoyée vers la connexion. 🕳️ 2026-12-09 : une session
    révoquée renvoie sur https://chatgpt.com/auth/login?next=… , où le bouton
    n'existe pas — l'historique disait « zone de saisie absente » et le relais
    auto ne savait pas qu'il fallait passer à la maison."""
    chemin = urllib.parse.urlparse(getattr(page, "url", "") or "")
    if (chemin.path or "").startswith("/auth/") or (chemin.hostname or "").startswith("auth."):
        return True
    return page.locator(SERVICES[service]["connexion"]).count() > 0


def _echange(page, service: str, t: dict, bloquees: list):
    """Une phrase dans UNE conversation, sur SON onglet. Générateur : chaque
    `yield` rend la main au propriétaire pour le nombre de secondes donné. Met
    `t["res"]` à jour au fil de l'eau. La page reste ouverte tant que le service
    travaille, au plus `navigateur_garder_min` minutes : fermer en plein travail
    ne doit pas pouvoir couper une boucle d'outils de ChatGPT."""
    sv = SERVICES[service]
    res, texte, cle, quand = t["res"], t["texte"], t["cle"], t["quand"]
    if t.get("modele"):
        _ecouter_envoi(page, res)
    page.goto(t["url"], wait_until="domcontentloaded", timeout=40_000)
    if not (yield from _attendre_selecteur(page, sv["composeur"], 25)):
        deconnecte = _deconnecte(page, service)
        res.update(ok=False, etape="composeur", url=page.url,
                   capture_jpeg=_capture(page),
                   error=(f"pas connecté à {service} : recoller les "
                          "témoins dans sa ligne de l'option sites")
                   if deconnecte else
                   "zone de saisie introuvable (le site a changé ?)")
        return

    if sv["pret"]:
        if not (yield from _attendre_selecteur(page, sv["pret"], 150)):
            res.update(ok=False, etape="pas_pret", url=page.url,
                       capture_jpeg=_capture(page),
                       error=f"{service} n'était toujours pas prêt après 150 s")
            return
        yield 1.5
    cle_texte = texte.strip()[:200]
    if sv["tour"]:
        # Chrome à froid : la saisie arrive avant l'historique. On laisse aux
        # tours le temps de se poser avant de noter « le dernier tour d'avant »
        # (fil neuf = aucun, c'est permis).
        yield from _attendre_selecteur(page, f'[{sv["tour"]}]', 6)
    avant_occ = (_texte_de(page, "main") or _texte_de(page, "body")).count(cle_texte)
    avant_n = page.locator(sv["reponses"]).count() if sv["reponses"] else 0
    avant_tour = _cle_tour(_dernier_tour(page, sv), sv)
    # Le service travaille DÉJÀ dans cette conversation (réponse lancée avant un
    # redémarrage de l'add-on, ou par Jonathan) : Entrée n'enverrait rien, la
    # phrase resterait en brouillon et se collerait à la suivante (vu le
    # 2026-10-13 : un message double). On ne tape pas.
    if _occupe(page, sv):
        res.update(ok=False, etape="occupe", url=page.url,
                   capture_jpeg=_capture(page),
                   error=f"{service} travaille encore (vu sur la page)")
        return
    try:
        page.click(sv["composeur"], timeout=8_000)
    except Exception:  # noqa: BLE001 - un bandeau par-dessus bloque le clic, pas le focus
        page.locator(sv["composeur"]).first.focus()
    # Un brouillon resté d'un essai raté : on repart d'une zone vide.
    page.keyboard.press("Control+A")
    page.keyboard.press("Delete")
    page.keyboard.insert_text(texte)
    yield 0.8
    bouton = page.locator(sv["envoyer"])
    if bouton.count() and bouton.first.is_enabled():
        bouton.first.click()
    else:
        page.keyboard.press("Enter")

    # La phrase est partie quand un tour NEUF la porte. Sur un service à tours,
    # la page n'affiche que les derniers : compter les occurrences y rendait
    # « jamais apparue » pour une phrase bel et bien partie (2026-10-13). Sans
    # tours : elle apparaît UNE fois de plus dans la page.
    limite_envoi = time.monotonic() + 30
    while True:
        if time.monotonic() >= limite_envoi:
            res.update(ok=False, etape="envoi", url=page.url,
                       capture_jpeg=_capture(page),
                       error="phrase tapée mais jamais apparue dans la conversation")
            return
        yield 1
        tour = _dernier_tour(page, sv)
        if tour is not None:
            try:
                if _cle_tour(tour, sv) != avant_tour and \
                        cle_texte in tour.inner_text(timeout=3000):
                    break
            except Exception:  # noqa: BLE001 - tour en cours de rendu
                pass
            continue
        occ = (_texte_de(page, "main") or _texte_de(page, "body")).count(cle_texte)
        if occ > avant_occ:
            break

    res.update(ok=True, etape="envoye", fini=False, reponse="",
               url=page.url, hotes_bloques=bloquees)
    _journaliser({"quand": quand, "service": service, "ok": True,
                  "conversation": cle, "texte": texte[:500]})

    # Fini = bouton « arrêter » absent ET réponse non vide et inchangée deux
    # relevés de suite (entre deux appels d'outils, le bouton disparaît un
    # instant ; la réponse, elle, bouge).
    limite = time.monotonic() + CFG["navigateur_garder_min"] * 60
    debut = time.monotonic()
    precedent, stable = None, 0
    bouge = time.monotonic()
    d = {"texte": texte[:500], "reponse": "", "fini": False, "quand": quand,
         "conversation": cle, "url": page.url}
    while time.monotonic() < limite:
        yield 3 if time.monotonic() - debut < 120 else 15
        lue = _lire_reponse(page, sv, texte, avant_n, avant_occ, avant_tour)
        occupe = _occupe(page, sv)
        borne = borner_reponse(lue)
        rep = borne["reponse"]
        res.pop("reponse_coupee", None)
        res.pop("avertissement", None)
        res.update(borne)
        if page.url != d["url"] and page.url.startswith("https://"):
            # Une conversation « nouvelle » a maintenant son /c/<id> : cette
            # adresse est verrouillée et lisible elle aussi.
            res["url"] = d["url"] = page.url
            # Avec `modele`, la page peut seulement perdre son `?model=` : ce
            # n'est pas encore l'adresse de CETTE conversation.
            if not t.get("modele") or "/c/" in page.url:
                with _NAV_GARDE:
                    _ALIAS[(service, _norm_adresse(page.url))] = cle
        d = {"texte": d["texte"], "fini": False, "quand": quand,
             "conversation": cle, "url": d["url"], **borne}
        if res.get("modele_demande"):
            d["modele_demande"] = res["modele_demande"]
        _noter_derniere(service, cle, d)
        stable = stable + 1 if (rep and rep == precedent and not occupe) else 0
        if rep != precedent:
            bouge = time.monotonic()
        precedent = rep
        # Une réponse qui ne bouge plus (ou qu'on lit vide) alors que le site se
        # dit occupé : vu le 2026-10-13, la page restait ouverte pour rien.
        if time.monotonic() - bouge > IMMOBILE_MAX_S:
            break
        if stable >= 2:
            res["fini"] = True
            res["url"] = page.url
            d = {**d, "fini": True, "url": page.url}
            _noter_derniere(service, cle, d)
            break
    if t.get("modele"):
        vu = yield from _constater_modele(page)
        if vu:
            res["modele_vu"] = vu
            _noter_derniere(service, cle, {**d, "modele_vu": vu})
    print(f"[navigateur] {service} {cle} : onglet fermé ("
          + ("réponse finie" if res.get("fini")
             else "plus de mouvement ou limite atteinte") + ")", file=sys.stderr)


def _finir(service: str, t: dict, erreur: Exception | None = None) -> None:
    """Une conversation se termine (bien ou mal) : on libère SA place."""
    res = t["res"]
    if erreur is not None and "ok" not in res:
        res.update(ok=False, etape="exception",
                   error=f"{type(erreur).__name__}: {erreur}")
        print(f"[navigateur] {service} : {type(erreur).__name__}: {erreur}",
              file=sys.stderr)
    if not res.get("ok"):
        _journaliser({"quand": t["quand"], "service": service, "ok": False,
                      "conversation": t["cle"], "texte": t["texte"][:500],
                      "erreur": res.get("error", "")})
    with _NAV_GARDE:
        _CONVS.pop((service, t["cle"]), None)
        v = t.get("veille")
        if v is not None:                        # 2.18.0 : la veille se ferme
            if _VEILLES.get((service, v["id"])) is v:   # pas celle rouverte après
                _VEILLES.pop((service, v["id"]), None)
    if v is not None:
        with v["cond"]:
            v["fermee"] = True
            v["erreur"] = v.get("erreur") or res.get("error", "")
            v["cond"].notify_all()
    t["termine"].set()


def _fermer_page(page) -> None:
    try:
        page.close()
    except Exception:  # noqa: BLE001
        pass


def _proprietaire(service: str) -> None:
    """LE fil qui tient le Chrome du service : il ouvre un onglet par
    conversation demandée, les fait avancer à tour de rôle, et ferme Chrome
    quand la dernière est finie."""
    actifs: list = []
    verrou = _verrou(service)
    try:
        # Un /render sur le site (ou le Chrome d'avant, en train de se fermer)
        # tient le profil : on l'attend, borné.
        if not verrou.acquire(timeout=CFG["render_timeout"] + 30):
            raise RuntimeError(f"le profil {service} est tenu par un rendu (/render)")
        try:
            from playwright.sync_api import sync_playwright
            site = site_du_profil(service)
            with sync_playwright() as pw:
                nav, ctx, mode_nav = _ouvrir_navigateur(pw, service, ARGS_CONVERSATIONS)
                try:
                    try:
                        ctx.add_init_script(_STEALTH_JS)
                    except Exception:  # noqa: BLE001
                        pass
                    bloquees: list = []
                    _garder_anti_ssrf(ctx, bloquees)
                    temoins = _poser_temoins(ctx, site)
                    # L'onglet de départ ne porte aucune conversation : c'est lui
                    # qui fait tourner Playwright (routes anti-SSRF comprises)
                    # pendant les attentes.
                    pompe = ctx.pages[0] if ctx.pages else ctx.new_page()
                    _stealth_lib(ctx, pompe)
                    while True:
                        with _NAV_GARDE:
                            nouveaux = _FILES.pop(service, [])
                            if not nouveaux and not actifs:
                                _PROPRIOS.pop(service, None)
                                break
                        for t in nouveaux:
                            t["res"]["navigateur"] = mode_nav
                            t["res"]["onglets"] = len(actifs) + 1
                            if temoins:
                                t["res"]["cookies_reinjectes"] = True
                                temoins = False
                            try:
                                page = ctx.new_page()
                            except Exception as e:  # noqa: BLE001
                                _finir(service, t, e)
                                continue
                            # 2.16.0 : un travail est une phrase (`_echange`) ou
                            # une LECTURE de toute la conversation (`_historique`).
                            # 2.17.0 : ou les témoins du profil (export/import).
                            faire = {"historique": _historique,
                                     "temoins_importer": _temoins_importer,
                                     "veille": _veille,
                                     }.get(t.get("genre"), _echange)
                            actifs.append({"t": t, "page": page, "reveil": 0.0,
                                           "gen": faire(page, service, t, bloquees)})
                        for a in list(actifs):
                            if a["reveil"] > time.monotonic():
                                continue
                            try:
                                a["reveil"] = time.monotonic() + next(a["gen"])
                            except StopIteration:
                                actifs.remove(a)
                                _fermer_page(a["page"])
                                _finir(service, a["t"])
                            except Exception as e:  # noqa: BLE001 - dit au VPS, jamais muet
                                actifs.remove(a)
                                _fermer_page(a["page"])
                                _finir(service, a["t"], e)
                        if actifs:
                            attente = min(a["reveil"] for a in actifs) - time.monotonic()
                            pompe.wait_for_timeout(max(50, min(attente, 1.0) * 1000))
                finally:
                    nav.close()
        finally:
            verrou.release()
    except Exception as e:  # noqa: BLE001 - Chrome n'a pas pu s'ouvrir, ou est tombé
        with _NAV_GARDE:
            restants = _FILES.pop(service, [])
            _PROPRIOS.pop(service, None)
        for t in restants + [a["t"] for a in actifs]:
            _finir(service, t, e)


def _lancer_proprietaire(service: str) -> threading.Thread:
    fil = threading.Thread(target=_proprietaire, args=(service,), daemon=True)
    fil.start()
    return fil


def _admettre(service: str, t: dict) -> tuple[int, dict] | None:
    """Un onglet de plus pour ce travail ? Les bornes de 2.14.0 (onglets,
    mémoire), UNE copie pour /navigateur_dire et /navigateur_historique : une
    lecture prend un onglet comme une phrase. None = admis (le travail est mis
    en file et le fil propriétaire lancé au besoin). À appeler sous _NAV_GARDE."""
    if len(_CONVS) >= CONVERSATIONS_MAX:
        return 409, {"error": f"{service} travaille encore : {len(_CONVS)} "
                              f"conversations ouvertes, la borne est "
                              f"{CONVERSATIONS_MAX} — réessayer quand une finit"}
    libre = _memoire_dispo_mo()
    if libre is not None and libre < MEMOIRE_MIN_MO:
        return 503, {"error": f"mémoire basse : {libre} Mo libres, il en faut "
                              f"{MEMOIRE_MIN_MO} pour ouvrir une conversation"}
    _CONVS[(service, t["cle"])] = t
    _FILES.setdefault(service, []).append(t)
    if service not in _PROPRIOS:
        _PROPRIOS[service] = _lancer_proprietaire(service)
    return None


def navigateur_dire(service: str, texte: str, conversation: str = "",
                    modele: str = "") -> tuple[int, dict]:
    """(code HTTP, corps). 4xx = demande refusée ; 200 = la tentative a eu
    lieu : `ok` dit si la phrase est partie, `fini` si la réponse est complète
    (sinon /navigateur_lire la donnera plus tard). `conversation` du corps =
    la poignée à rendre à /navigateur_lire. `modele` : voir 2.15.0 plus haut."""
    if service not in SERVICES:
        return 400, {"error": f"service inconnu (permis : {', '.join(SERVICES)})"}
    permis = SERVICES[service].get("modeles", ())
    if modele and modele not in permis:
        return 400, {"error": f"modèle refusé pour {service} "
                              f"(permis : {', '.join(permis) or 'aucun'})"}
    site = site_du_profil(service)
    if not site:
        return 412, {"error": f"aucune ligne pour {service} dans l'option sites"}
    url, erreur = adresse_conversation(service, conversation)
    if erreur:
        return 400, {"error": erreur}
    texte = (texte or site["message"]).strip()
    if not texte:
        return 400, {"error": "texte vide (et aucun message par défaut sur sa ligne)"}
    if len(texte) > TEXTE_MAX:
        return 413, {"error": f"texte trop long : {len(texte)} caractères, la borne "
                              f"de l'add-on est {TEXTE_MAX}"}
    cle = ("nouvelle-" + os.urandom(4).hex()
           if (conversation or "").strip() == "nouvelle" else _norm_adresse(url))
    res: dict = {"conversation": cle}
    t = {"service": service, "texte": texte,
         "url": adresse_avec_modele(url, modele), "modele": modele, "res": res,
         "termine": threading.Event(),
         "quand": datetime.datetime.now().isoformat(timespec="seconds")}
    with _NAV_GARDE:
        cle = _ALIAS.get((service, cle), cle)
        t["cle"] = res["conversation"] = cle
        if (service, cle) in _CONVS:
            return 409, {"error": f"{service} travaille encore dans cette conversation "
                                  "(voir /navigateur_lire?conversation=…)",
                         "conversation": cle}
        refus = _admettre(service, t)
        if refus:
            return refus
    # Sous les 100 s de Cloudflare. Pas fini à temps = on rend le partiel.
    t["termine"].wait(timeout=88)
    corps = dict(res)
    # Pas de verdict à temps (page lente à s'ouvrir) : la session continue
    # derrière et peut encore envoyer. Le dire, au lieu de rendre un corps
    # sans statut que l'appelant prenait pour un échec muet (2026-10-13).
    if "ok" not in corps:
        corps.update(ok=False, etape="attente",
                     error="toujours en cours après 88 s")
    return 200, corps


def navigateur_lire(service: str, conversation: str = "") -> tuple[int, dict]:
    """Le dernier échange connu depuis le démarrage de l'add-on. Sans
    `conversation` : celui du SERVICE, et `en_cours` = le Chrome du service est
    ouvert (le sens d'avant 2.14.0, dont la boucle des lots dépend). Avec : la
    conversation donnée (poignée rendue par /navigateur_dire, ou son adresse)."""
    if service not in SERVICES:
        return 400, {"error": f"service inconnu (permis : {', '.join(SERVICES)})"}
    conversation = (conversation or "").strip()
    with _NAV_GARDE:
        ouvertes = sorted(c for (s, c) in _CONVS if s == service)
        veilles = sum(1 for (s, _i) in _VEILLES if s == service)
        if not conversation:
            d = _DERNIERE.get(service)
            if not d:
                return 404, {"error": "aucun échange en mémoire depuis le démarrage"}
            # 🕳️ 2026-12-09 : `en_cours` valait « le Chrome du service est
            # ouvert » — une VEILLE le tient ouvert des heures, donc le ménage de
            # Boussole voyait « en cours » sans aucune phrase en route. En cours =
            # une conversation travaille (phrase ou lecture), ou un /render tient
            # le profil sans fil propriétaire. `veilles` dit à part qu'un /render
            # sur ce site prendrait quand même son 409.
            rendu = _verrou(service).locked() and service not in _PROPRIOS
            return 200, {"ok": True, "service": service,
                         "en_cours": bool(ouvertes) or rendu,
                         "conversations_en_cours": ouvertes, "veilles": veilles, **d}
        cle = conversation
        if (service, cle) not in _DERNIERE and (service, cle) not in _CONVS:
            norm = _norm_adresse(conversation)
            cle = _ALIAS.get((service, norm), norm)
        d = _DERNIERE.get((service, cle))
        en_cours = (service, cle) in _CONVS
    if not d:
        if en_cours:
            return 200, {"ok": True, "service": service, "conversation": cle,
                         "en_cours": True, "fini": False, "reponse": ""}
        return 404, {"error": "conversation inconnue depuis le démarrage de l'add-on"}
    return 200, {"ok": True, "service": service, "en_cours": en_cours,
                 "conversations_en_cours": ouvertes, **d}


# --------------------------------------------------------------------------- #
# 2.16.0 — /navigateur_historique : LIRE TOUTE UNE CONVERSATION, sans y écrire
# --------------------------------------------------------------------------- #
#
# Jonathan, 2026-12-08 : « c'est un défaut du relais, tu peux corriger pour voir
# tout ? ». /navigateur_lire ne rend que la mémoire de l'add-on : la suite de la
# DERNIÈRE réponse d'une conversation qu'IL a ouverte depuis son démarrage
# (`_DERNIERE`), sinon 404. Ce verbe-ci ouvre n'importe quelle conversation du
# site du service — la sienne, une d'un autre fil, une de Jonathan — et rend
# TOUS ses tours, dans l'ordre, sans rien taper.
#
# Pourquoi /navigateur_lire reste tel quel (404 compris) : la boucle des lots
# l'interroge chaque minute (`attendre_libre`) et lit son 404 comme « libre ».
# Lui faire ouvrir un onglet transformerait une lecture de mémoire gratuite en un
# chargement de page par minute dans le Chrome partagé, prendrait une des
# CONVERSATIONS_MAX places et changerait un contrat dont la nuit dépend. Le
# repli « conversation inconnue → je l'ouvre » vit donc chez l'appelant
# (`navigateur_maison.py lire`), qui appelle CE verbe-ci.
#
# La lecture passe par le fil propriétaire du service, comme une phrase : le
# profil Chrome ne s'ouvre qu'une fois, un /render sur chatgpt.com prendrait
# son 409 pendant les lots. Elle prend un onglet (borne CONVERSATIONS_MAX) mais
# AUCUN verrou de conversation : lire pendant qu'une phrase s'y écrit ne gêne
# personne. Elle ne touche pas à `_DERNIERE` : ce n'est pas un échange.
#
# LA source : l'appel que la page fait elle-même pour s'afficher
# (backend-api/conversation(s)/<id>, déjà lu par `_constater_modele` et par le
# ménage des lots Boussole). Il porte les rôles et le texte exacts. On fait
# défiler vers le haut pour que la page charge les tours plus anciens, jusqu'à
# ce que l'appel dise « rien avant, rien après », ou que plus rien ne bouge, ou
# la limite de temps. Repli, SEULEMENT si aucun appel n'a été capté : le texte
# des tours de la page (`tours_de_html`). La réponse dit laquelle a servi
# (`source`), et `complet: false` dès qu'on n'est pas sûr d'avoir tout.

HISTORIQUE_S = 70             # lecture entière, page comprise : sous les 88 s du verbe
HISTORIQUE_MAX = 1_000_000    # caractères rendus en tout ; au-delà, les PLUS VIEUX tombent, et c'est dit
STABLE_TOURS = 3              # relevés identiques de suite = la page ne charge plus rien
ID_CONVERSATION = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ROLES = {"user": "utilisateur", "assistant": "assistant"}


def id_conversation(adresse: str) -> str:
    """L'identifiant d'une adresse …/c/<id>, ou ""."""
    m = re.search(r"/c/([A-Za-z0-9-]+)", urllib.parse.urlparse(adresse or "").path)
    return m.group(1) if m else ""


def adresse_lecture(service: str, conversation: str) -> tuple[str, str]:
    """(adresse, erreur) de la conversation à LIRE. Comme `adresse_conversation`
    (même site, même compte), plus l'identifiant nu (`6b0d…-…`) → /c/<id>.
    « nouvelle » n'a rien à lire."""
    conversation = (conversation or "").strip()
    if conversation == "nouvelle" or conversation.startswith("nouvelle-"):
        return "", ("une conversation neuve n'a rien à lire : donner son adresse "
                    "(…/c/<id>) ou son identifiant")
    if re.fullmatch(ID_CONVERSATION, conversation):
        if not site_du_profil(service):
            return "", f"aucune ligne pour {service} dans l'option sites"
        return f"https://{SERVICES[service]['hotes'][0]}/c/{conversation}", ""
    return adresse_conversation(service, conversation)


def _texte_message(m: dict) -> str:
    """Le texte VISIBLE d'un message du backend, ou "" (outil, réflexion,
    message caché, contenu non textuel)."""
    md = m.get("metadata") or {}
    if md.get("is_visually_hidden_from_conversation"):
        return ""
    if m.get("recipient") not in (None, "all"):
        return ""                                    # un appel d'outil
    contenu = m.get("content") or {}
    if contenu.get("content_type") not in ("text", "multimodal_text"):
        return ""
    morceaux = []
    for p in contenu.get("parts") or []:
        if isinstance(p, str):
            morceaux.append(p)
        elif isinstance(p, dict):
            morceaux.append("[pièce jointe]")
    return "".join(morceaux).strip()


def _messages_de(d: dict) -> list:
    """Les messages d'une réponse du backend, dans l'ordre : liste `messages`,
    ou arbre `mapping` suivi depuis `current_node` (la branche affichée)."""
    if isinstance(d.get("messages"), list):
        return d["messages"]
    noeuds, messages, n = d.get("mapping"), [], d.get("current_node")
    while isinstance(noeuds, dict) and isinstance(noeuds.get(n), dict) \
            and len(messages) < len(noeuds):
        messages.insert(0, noeuds[n].get("message"))
        n = noeuds[n].get("parent")
    return messages


def tours_de_conversation(corps: list) -> dict | None:
    """Les réponses du backend captées pour UNE conversation (dans l'ordre de
    capture) → {"tours": [{"role", "texte"}], "complet", "titre"} ; None si
    aucune n'est lisible.

    La 1re réponse = les derniers tours (chargement de la page) ; une réponse
    suivante qui a encore une page APRÈS elle (`has_next_page`) a été chargée en
    remontant : ses messages neufs passent DEVANT. Doublons écartés par `id`.
    Messages consécutifs d'un même rôle = un tour (une réponse coupée par des
    appels d'outils se lit d'un bloc). Complet = un arbre `mapping` (il porte
    tout), ou une page sans rien avant ET une sans rien après."""
    vus: dict = {}
    ordre: list = []
    titre, debut, fin, lu = "", False, False, False
    for d in corps:
        if not isinstance(d, dict):
            continue
        messages = [m for m in _messages_de(d) if isinstance(m, dict)]
        if not messages and not isinstance(d.get("messages"), list):
            continue
        lu = True
        titre = titre or str(d.get("title") or "")
        info = d.get("page_info")
        if "mapping" in d or not isinstance(info, dict):
            debut = fin = True
            avant = False
        else:
            debut = debut or info.get("has_previous_page") is False
            fin = fin or info.get("has_next_page") is False
            avant = bool(ordre) and info.get("has_next_page") is True
        neufs = []
        for m in messages:
            cle = m.get("id") or json.dumps([m.get("author"), m.get("content")],
                                            sort_keys=True, ensure_ascii=False)
            if cle in vus:
                vus[cle] = m                         # la version la plus récente
                continue
            vus[cle] = m
            neufs.append(cle)
        ordre = neufs + ordre if avant else ordre + neufs
    if not lu:
        return None
    messages = [vus[c] for c in ordre]
    if messages and all(isinstance(m.get("create_time"), (int, float)) for m in messages):
        messages.sort(key=lambda m: m["create_time"])
    tours: list = []
    for m in messages:
        role = ROLES.get((m.get("author") or {}).get("role"))
        texte = _texte_message(m) if role else ""
        if not texte:
            continue
        if tours and tours[-1]["role"] == role:
            tours[-1]["texte"] += "\n\n" + texte
        else:
            tours.append({"role": role, "texte": texte})
    return {"tours": tours, "complet": debut and fin, "titre": titre}


def _attributs(selecteur: str) -> list:
    """'[a="x"], [b="y"]' → [("a", "x"), ("b", "y")] : le repli lit les MÊMES
    repères que `SERVICES`, sans les recopier sous une autre forme."""
    return re.findall(r'\[([\w-]+)="([^"]*)"\]', selecteur or "")


class _LecteurTours(HTMLParser):
    """Le texte des tours d'une page : pour chaque élément qui porte l'attribut
    de tour, ses blocs « utilisateur » puis « assistant », dans l'ordre."""
    VIDES = {"br", "img", "input", "hr", "meta", "link", "source", "area",
             "base", "col", "embed", "param", "track", "wbr"}
    MUETS = {"script", "style", "svg", "button", "template", "noscript"}
    BLOCS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "tr",
             "blockquote", "ul", "ol", "table", "section", "article"}

    def __init__(self, attr_tour: str, roles: dict):
        super().__init__(convert_charrefs=True)
        self.attr_tour, self.roles = attr_tour, roles
        self.pile: list = []          # (balise, ouvre_tour, ouvre_role, muet)
        self.tours: list = []          # [[(role, texte), …], …]
        self.role, self.texte, self.muet = "", [], 0

    def _role_de(self, attrs: dict) -> str:
        for role, paires in self.roles.items():
            if any(attrs.get(a) == v for a, v in paires):
                return role
        return ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.BLOCS and self.role:
            self.texte.append("\n")
        if tag == "br" and self.role:
            self.texte.append("\n")
        if tag in self.VIDES:
            return
        tour = self.attr_tour in a
        if tour:
            self.tours.append([])
        role = "" if self.role or not self.tours else self._role_de(a)
        if role:
            self.role, self.texte = role, []
        muet = tag in self.MUETS
        self.muet += muet
        self.pile.append((tag, tour, bool(role), muet))

    def handle_endtag(self, tag):
        if tag in self.VIDES or not any(b == tag for b, *_ in self.pile):
            return
        while self.pile:
            b, _, role, muet = self.pile.pop()
            self.muet -= muet
            if role:
                texte = re.sub(r"\n\s*\n+", "\n\n", "".join(self.texte)).strip()
                if texte:
                    self.tours[-1].append((self.role, texte))
                self.role, self.texte = "", []
            if self.role and b in self.BLOCS and b != "li":   # une liste reste serrée
                self.texte.append("\n")
            if b == tag:
                break

    def handle_data(self, data):
        if self.role and not self.muet:
            self.texte.append(data)


def tours_de_html(html: str, sv: dict) -> list:
    """REPLI : les tours lus dans le HTML de la page (quand aucun appel du
    backend n'a été capté). [{"role", "texte"}] dans l'ordre de la page."""
    roles = {"utilisateur": _attributs(sv.get("utilisateur", "")),
             "assistant": _attributs(sv.get("reponses", ""))}
    lecteur = _LecteurTours(sv["tour"], roles)
    try:
        lecteur.feed(html or "")
        lecteur.close()
        if lecteur.pile:                     # un bloc jamais fermé : on ferme tout
            lecteur.handle_endtag(lecteur.pile[0][0])
    except Exception as e:  # noqa: BLE001 - une page tordue rend ce qu'on a lu
        print(f"[historique] page mal lue : {type(e).__name__}", file=sys.stderr)
    return [{"role": r, "texte": x} for tour in lecteur.tours for r, x in tour]


def choisir_tours(tours: list, depuis: int = 0, derniers: int = 0) -> dict:
    """Numérote TOUS les tours (1, 2, …), puis ne garde que ceux après le
    `depuis`-ième et, parmi eux, les `derniers` ; borne la taille à
    HISTORIQUE_MAX en laissant tomber les plus vieux, en le disant."""
    numerotes = [{"n": i, **t} for i, t in enumerate(tours, 1)]
    gardes = [t for t in numerotes if t["n"] > max(0, depuis)]
    if derniers > 0:
        gardes = gardes[-derniers:]
    sortie = {"total": len(numerotes), "tours": gardes}
    taille = sum(len(t["texte"]) for t in gardes)
    if taille > HISTORIQUE_MAX:
        while gardes and taille > HISTORIQUE_MAX and len(gardes) > 1:
            taille -= len(gardes.pop(0)["texte"])
        sortie.update(tours=gardes, coupe=True,
                      avertissement=f"historique coupé à {HISTORIQUE_MAX} caractères : "
                                    f"tours {gardes[0]['n'] if gardes else '?'} et "
                                    f"suivants seulement (donner --depuis pour la suite)")
    return sortie


def _remonter(page, sv: dict) -> None:
    """Fait défiler la conversation vers le HAUT : la page charge alors ses
    tours plus anciens. Rien n'est cliqué ni tapé."""
    try:
        page.locator(f'[{sv["tour"]}]').first.scroll_into_view_if_needed(timeout=2000)
    except Exception:  # noqa: BLE001
        pass
    try:
        page.mouse.move(800, 400)
        page.mouse.wheel(0, -30000)
    except Exception:  # noqa: BLE001
        pass


def _historique(page, service: str, t: dict, bloquees: list):
    """Lit TOUTE la conversation `t["url"]` sur SON onglet. Générateur, comme
    `_echange` ; ne tape rien, ne clique rien."""
    sv = SERVICES[service]
    res = t["res"]
    lues: list = []

    def sur_reponse(rep) -> None:
        # GET backend-api/conversation(s)/<id> exactement (pas ses sous-adresses) ;
        # le corps se lit plus bas, dans le générateur.
        if re.fullmatch(r"/backend-api/conversations?/[A-Za-z0-9-]+",
                        urllib.parse.urlparse(rep.url).path):
            lues.append(rep)
    page.on("response", sur_reponse)
    page.goto(t["url"], wait_until="domcontentloaded", timeout=40_000)
    if not (yield from _attendre_selecteur(page, sv["composeur"], 25)):
        deconnecte = _deconnecte(page, service)
        try:
            texte = page.locator("body").inner_text(timeout=3000)
        except Exception:  # noqa: BLE001 - la page seule ne doit pas faire planter
            texte = ""
        # « Une limite temporaire empêche le chargement de ce clavardage » =
        # un 429 de ChatGPT affiché dans la page (vu au relais local, 2026-12-09) :
        # le dire « 429 » pour que le VPS passe à l'autre relais.
        limite = _LIMITE_TEMPORAIRE.search(texte or "")
        res.update(ok=False, etape="composeur", url=page.url,
                   capture_jpeg=_capture(page),
                   error=(f"pas connecté à {service} : recoller les "
                          "témoins dans sa ligne de l'option sites")
                   if deconnecte else
                   f"429 : ChatGPT refuse de charger la conversation ({limite.group(0)})"
                   if limite else
                   "conversation introuvable ou page changée (zone de saisie absente)")
        return
    yield from _attendre_selecteur(page, f'[{sv["tour"]}]', 8)
    ident = id_conversation(t["url"]) or id_conversation(page.url)
    corps: list = []
    api = None
    avant, stable = None, 0
    while True:
        while lues:
            rep = lues.pop(0)
            if ident and urllib.parse.urlparse(rep.url).path.rstrip("/") \
                    .rsplit("/", 1)[-1] != ident:
                continue
            try:
                corps.append(json.loads(rep.body()))
            except Exception:  # noqa: BLE001 - corps illisible : la suivante
                continue
        api = tours_de_conversation(corps)
        if api and api["complet"]:
            break
        try:
            n = page.locator(f'[{sv["tour"]}]').count()
        except Exception:  # noqa: BLE001
            n = -1
        releve = (n, len(corps))
        stable = stable + 1 if releve == avant else 0
        avant = releve
        if stable >= STABLE_TOURS or time.monotonic() >= t["limite"]:
            break
        _remonter(page, sv)
        yield 1.5
    # L'appel du backend fait foi. La page ne sert que s'il manque, ou s'il est
    # resté incomplet alors que la page, elle, montre PLUS de tours (ChatGPT a
    # chargé les anciens par un autre chemin) — et alors rien n'est « sûr ».
    sur_page = [] if api and api["complet"] else tours_de_html(page.content(), sv)
    if api and len(api["tours"]) >= len(sur_page):
        source, tours, complet, titre = "api", api["tours"], api["complet"], api["titre"]
    else:
        source, tours = "page", sur_page
        complet = not api and stable >= STABLE_TOURS and bool(tours)
        titre = api["titre"] if api else ""
    if not titre:
        try:
            titre = re.sub(r"\s*[-|–]\s*ChatGPT\s*$", "", page.title() or "").strip()
        except Exception:  # noqa: BLE001
            titre = ""
    res.update(ok=True, etape="lu", service=service, url=page.url,
               conversation=t["url"], id=ident or id_conversation(page.url),
               titre=titre, source=source, complet=bool(complet),
               reponse_en_cours=_occupe(page, sv), hotes_bloques=bloquees,
               **choisir_tours(tours, t["depuis"], t["derniers"]))
    print(f"[navigateur] {service} lecture {ident or page.url} : {len(tours)} tours "
          f"({source}, {'complet' if complet else 'PAS sûr d’avoir tout'})",
          file=sys.stderr)


def navigateur_historique(service: str, conversation: str, depuis: int = 0,
                          derniers: int = 0) -> tuple[int, dict]:
    """(code HTTP, corps) : TOUS les tours de la conversation donnée (adresse du
    site du service, ou identifiant nu), même si l'add-on ne l'a jamais vue.
    `depuis` : seulement les tours après le n-ième ; `derniers` : les N derniers.
    Rien n'est tapé."""
    if service not in SERVICES:
        return 400, {"error": f"service inconnu (permis : {', '.join(SERVICES)})"}
    if not SERVICES[service]["tour"]:
        return 400, {"error": f"historique : pas de repère de tours pour {service} "
                              "(ChatGPT seulement)"}
    if not site_du_profil(service):
        return 412, {"error": f"aucune ligne pour {service} dans l'option sites"}
    if not (conversation or "").strip():
        return 400, {"error": "conversation manquante (adresse …/c/<id> ou identifiant)"}
    url, erreur = adresse_lecture(service, conversation)
    if erreur:
        return 400, {"error": erreur}
    cle = "lecture-" + os.urandom(4).hex()
    res: dict = {"conversation": url}
    t = {"service": service, "genre": "historique", "texte": f"(lecture) {url}",
         "url": url, "res": res, "cle": cle, "termine": threading.Event(),
         "depuis": max(0, depuis), "derniers": max(0, derniers),
         "limite": time.monotonic() + HISTORIQUE_S,
         "quand": datetime.datetime.now().isoformat(timespec="seconds")}
    with _NAV_GARDE:
        refus = _admettre(service, t)
        if refus:
            return refus
    t["termine"].wait(timeout=88)
    corps = dict(res)
    if "ok" not in corps:
        corps.update(ok=False, etape="attente",
                     error="lecture toujours en cours après 88 s")
    return 200, corps


# --------------------------------------------------------------------------- #
# 2.18.0 — /navigateur_veille : ÊTRE RÉVEILLÉ par un nouveau tour, SANS appeler
# ChatGPT en boucle
# --------------------------------------------------------------------------- #
#
# Jonathan, 2026-12-09 : « change ta veille, pourquoi tu fais pas une injection
# JS, si nouveau message ça lance un py ? ». La veille d'avant appelait
# /navigateur_historique toutes les 60-90 s : un chargement complet de la page
# (~40 requêtes, dont la conversation, plus les remontées) chaque minute. Le
# compte a fini par prendre des 429 « Too many requests » sur
# backend-api/conversations — « une limite temporaire empêche le chargement de
# ce clavardage ».
#
# MESURÉ le 2026-12-09 (relais local) : un onglet ouvert sur chatgpt.com garde
# un websocket `ws.chatgpt.com/…/ws/user/…` qui POUSSE un `conversation-update`
# quand une conversation du compte bouge, même écrite depuis un autre appareil.
# Le DOM de l'onglet, lui, ne s'est pas mis à jour tout seul. D'où :
#
#   · UN onglet de veille par conversation, ouvert sur la page d'ACCUEIL (pas la
#     conversation : aucun chargement de tours pour veiller), qui écoute ce
#     websocket. Un message qui cite l'identifiant de la conversation = un SIGNAL.
#   · Après un signal, l'onglet relit la conversation par UN appel, celui que la
#     page fait elle-même (backend-api/conversation/<id>, script fixe ci-dessous,
#     jamais fourni par le VPS), à +20, +40, +80, +160, +300 s, jusqu'à ce que la
#     réponse soit finie. Sans aucun signal : une relecture de contrôle par
#     VEILLE_CONTROLE_S. Un 429 : on attend VEILLE_PENALITE_S.
#   · Chaque tour neuf ET fini devient un ÉVÉNEMENT {n, role, debut, texte, quand}.
#     /navigateur_veille?depuis=N&attente=S répond dès qu'il en existe un après N
#     (attente longue, bornée sous les 100 s de Cloudflare) : LIRE la veille ne
#     touche jamais ChatGPT.
#   · L'onglet de veille ne compte PAS dans CONVERSATIONS_MAX et ne prend aucun
#     verrou de conversation : un `dire` dans la même conversation ouvre son
#     propre onglet comme avant, et « travaille encore » n'y change rien (la
#     veille ne tape jamais). Sa seule borne : VEILLES_MAX, et la mémoire.
#   · Personne ne lit la veille depuis VEILLE_ABANDON_S : l'onglet se ferme.

VEILLES_MAX = 2
VEILLE_ATTENTE_MAX = 85
VEILLE_RELECTURES_S = (20, 40, 80, 160, 300)
VEILLE_CONTROLE_S = 1800
VEILLE_PENALITE_S = 600
VEILLE_ABANDON_S = 3600
VEILLE_TEXTE_MAX = 20_000
_VEILLES: dict = {}           # (service, id) -> état de la veille

# Le SEUL script que la veille exécute dans la page : l'appel que ChatGPT fait
# lui-même pour afficher une conversation. L'identifiant est vérifié
# (ID_CONVERSATION) avant d'arriver ici ; le jeton de session ne sort jamais
# de la page.
_JS_LIRE_CONVERSATION = r"""
async (id) => {
  try {
    const now = Date.now();
    if (!window.__veilleJeton || now - window.__veilleJetonT > 600000) {
      const s = await fetch('/api/auth/session', {credentials: 'include'});
      if (!s.ok) return {status: s.status, corps: null};
      window.__veilleJeton = (await s.json()).accessToken || '';
      window.__veilleJetonT = now;
    }
    const r = await fetch('/backend-api/conversation/' + id, {credentials: 'include',
      headers: {'Authorization': 'Bearer ' + window.__veilleJeton}});
    if (r.status === 401) window.__veilleJeton = '';
    return {status: r.status, corps: r.ok ? await r.json() : null};
  } catch (e) {
    return {status: 0, corps: null, erreur: String(e).slice(0, 200)};
  }
}
"""


def conversation_finie(d: dict) -> bool:
    """La dernière réponse est-elle FINIE ? Le dernier message de la branche
    affichée est de l'assistant, adressé à tous, statut fini, fin de tour."""
    messages = [m for m in _messages_de(d) if isinstance(m, dict)]
    if not messages:
        return False
    m = messages[-1]
    return ((m.get("author") or {}).get("role") == "assistant"
            and m.get("recipient") in (None, "all")
            and m.get("status") in (None, "finished_successfully")
            and m.get("end_turn") is not False)


# 🕳️ 2.19.0 — UN TOUR DE JONATHAN MANQUÉ (2026-12-09, conversation 6b1958e4) :
# Jonathan a écrit depuis une page restée en arrière ; son message s'est accroché
# à une réponse PLUS ANCIENNE (une 2e branche de l'arbre `mapping`), et la branche
# courante a basculé sur la sienne. La 2.18.0 numérotait les tours par RANG sur la
# branche courante et annonçait « tout ce qui dépasse le dernier rang » : le
# message de Jonathan, inséré sous ce rang, n'a jamais été rendu. Désormais :
#   · un tour = son IDENTIFIANT (celui de son premier message visible) ;
#   · on lit TOUTES les branches (chaque feuille de l'arbre), pas seulement la
#     courante ;
#   · `seq` = le rang du tour parmi TOUS les tours de TOUTES les branches, rangés
#     par heure de création. Il ne dépend que de la conversation : deux veilles (un
#     relais redémarré, l'autre relais) donnent le même `seq` au même tour. Un
#     message écrit plus tard est créé plus tard : son `seq` est plus grand, même
#     s'il s'accroche plus haut dans l'arbre. `depuis` et `dernier` comptent `seq` ;
#     `n` reste le rang du tour sur sa branche ;
#   · seule la branche COURANTE peut s'écrire : son dernier tour, tant qu'il n'est
#     pas fini, RETIENT l'annonce de tout ce qui vient après lui (sinon un tour plus
#     récent ferait passer `dernier` au-dessus de lui, et un appelant qui repart de
#     `dernier` le sauterait).


def _branche(noeuds: dict, feuille: str) -> list:
    """Les messages de la racine à `feuille`, dans l'ordre."""
    messages, n = [], feuille
    while isinstance(noeuds.get(n), dict) and len(messages) < len(noeuds):
        if isinstance(noeuds[n].get("message"), dict):
            messages.insert(0, noeuds[n]["message"])
        n = noeuds[n].get("parent")
    return messages


def tours_de_branche(messages: list, courante: bool = True) -> list:
    """Les tours VISIBLES d'une branche : {"id", "role", "texte", "t", "n",
    "fini", "question"}. Messages consécutifs d'un même rôle = un tour, identifié
    par son PREMIER message visible (stable pendant que la réponse s'allonge).
    Un tour est fini s'il est suivi d'un autre, si c'est une question, ou si la
    branche l'est ; une branche qui n'est pas la courante ne s'écrit plus.
    `question` (réponses seulement) = la fin du tour utilisateur d'avant."""
    tours: list = []
    for m in messages:
        role = ROLES.get((m.get("author") or {}).get("role"))
        texte = _texte_message(m) if role else ""
        if not texte:
            continue
        if tours and tours[-1]["role"] == role:
            tours[-1]["texte"] += "\n\n" + texte
        else:
            question = tours[-1]["texte"][-200:] if tours and role == "assistant" else ""
            tours.append({"id": str(m.get("id") or ""), "role": role, "texte": texte,
                          "t": m.get("create_time") or 0, "n": len(tours) + 1,
                          "question": question})
    finie = not courante or conversation_finie({"messages": messages})
    for i, t in enumerate(tours):
        t["fini"] = i < len(tours) - 1 or t["role"] == "utilisateur" or finie
    return tours


def tours_de_l_arbre(d: dict) -> list:
    """TOUS les tours de la conversation, toutes branches, sans doublon, rangés par
    heure de création, chacun avec `seq` (1, 2, …) et `courante` (sur la branche
    affichée ?)."""
    noeuds = d.get("mapping")
    if not isinstance(noeuds, dict):
        branches = [(True, [m for m in _messages_de(d) if isinstance(m, dict)])]
    else:
        courant = d.get("current_node")
        feuilles = sorted(k for k, n in noeuds.items() if isinstance(n, dict)
                          and not any(c in noeuds for c in n.get("children") or []))
        branches = [(True, _branche(noeuds, courant))] + [
            (False, _branche(noeuds, f)) for f in feuilles if f != courant]
    tous: dict = {}
    for courante, messages in branches:
        for t in tours_de_branche(messages, courante):
            if t["id"] not in tous:
                tous[t["id"]] = {**t, "courante": courante}
    rangs = sorted(tous.values(), key=lambda t: (t["t"], t["id"]))
    for i, t in enumerate(rangs):
        t["seq"] = i + 1
    return rangs


def evenements_neufs(v: dict, d: dict, quand: str) -> list:
    """Les tours de `d` jamais annoncés → événements, et met `v` à jour. La 1re
    lecture pose la BASE (rien d'annoncé : on veille ce qui vient après). Un tour
    de l'assistant n'est annoncé que FINI, et rien ne passe devant lui. Chaque
    événement : `seq`, `n`, `id`, `role`, `courante`, `debut`, `texte`, `quand`,
    et pour une réponse `question_fin` (la fin de la question à laquelle elle
    répond — l'appelant y lit une signature)."""
    tours = tours_de_l_arbre(d)
    retenue = min((t["seq"] for t in tours if not t["fini"]), default=len(tours) + 1)
    sures = [t for t in tours if t["seq"] < retenue]
    vus = v.setdefault("vus", set())
    # « en cours » = une réponse est attendue ou s'écrit : on continue de relire.
    v["en_cours"] = not conversation_finie(d)
    if v.get("base") is None:
        # 2.20.0 : une veille rouverte avec `depuis` N (après une fermeture à la
        # demande) rend les tours > N écrits pendant qu'elle était fermée.
        d0 = v.get("depuis_base", -1)
        if d0 is None or d0 < 0:
            vus.update(t["id"] for t in sures)
            v["base"] = v["annonce"] = len(sures)
            return []
        vus.update(t["id"] for t in sures if t["seq"] <= d0)
        v["base"] = v["annonce"] = min(d0, len(sures))
    neufs = []
    for t in sures:
        if t["id"] in vus:
            continue
        vus.add(t["id"])
        e = {"seq": t["seq"], "n": t["n"], "id": t["id"], "role": t["role"],
             "courante": t["courante"], "debut": t["texte"][:300],
             "texte": t["texte"][:VEILLE_TEXTE_MAX], "quand": quand}
        if t["role"] == "assistant":
            e["question_fin"] = t["question"]
        neufs.append(e)
    v["annonce"] = max([v["annonce"]] + [e["seq"] for e in neufs])
    return neufs


def _veille(page, service: str, t: dict, bloquees: list):
    """L'onglet de veille. Générateur : ne finit que par abandon ou erreur."""
    v = t["veille"]
    ident = v["id"]
    signaux: list = []

    def sur_ws(ws) -> None:
        if "/ws/" not in ws.url:
            return

        def trame(f) -> None:
            if isinstance(f, str) and ident in f:
                signaux.append(time.monotonic())
        ws.on("framereceived", trame)
    page.on("websocket", sur_ws)
    page.goto(f"https://{SERVICES[service]['hotes'][0]}/", wait_until="domcontentloaded",
              timeout=40_000)
    yield 5
    if _deconnecte(page, service):
        raise RuntimeError(f"pas connecté à {service} : la veille ne peut rien lire")
    plan = [time.monotonic()]                    # la BASE, tout de suite
    dernier_signal = 0.0
    while True:
        maintenant = time.monotonic()
        if v.get("a_fermer"):
            print(f"[veille] {ident} : fermée à la demande", file=sys.stderr)
            v["erreur"] = "fermée à la demande"
            t["res"].update(ok=True, etape="fermee_a_la_demande")
            return
        if maintenant - v["lue"] > VEILLE_ABANDON_S:
            print(f"[veille] {ident} : personne ne lit depuis {VEILLE_ABANDON_S} s — fermée",
                  file=sys.stderr)
            t["res"].update(ok=True, etape="abandon")
            return
        if signaux:
            v["signaux"] += len(signaux)
            signaux.clear()
            dernier_signal = maintenant
            if maintenant >= v.get("penalite", 0):
                plan = [maintenant + s for s in VEILLE_RELECTURES_S]
        if not plan:
            # Une réponse attendue après la série : toutes les 5 min, 30 min au
            # plus après le dernier signal ; sinon, le contrôle lent.
            if v.get("en_cours") and maintenant - dernier_signal < VEILLE_CONTROLE_S:
                plan = [v["derniere_lecture"] + VEILLE_RELECTURES_S[-1]]
            else:
                plan = [v["derniere_lecture"] + VEILLE_CONTROLE_S]
        if maintenant >= plan[0]:
            plan.pop(0)
            r = page.evaluate(_JS_LIRE_CONVERSATION, ident) or {}
            v["lectures"] += 1
            v["derniere_lecture"] = time.monotonic()
            statut = r.get("status")
            if statut == 200 and isinstance(r.get("corps"), dict):
                quand = datetime.datetime.now().isoformat(timespec="seconds")
                v["refus"] = 0
                with v["cond"]:
                    v["erreur"] = ""
                    neufs = evenements_neufs(v, r["corps"], quand)
                    v["evts"].extend(neufs)
                    v["cond"].notify_all()
                if neufs:
                    print(f"[veille] {ident} : {len(neufs)} tour(s) neuf(s), dernier "
                          f"seq {neufs[-1]['seq']} ({neufs[-1]['role']})", file=sys.stderr)
                if not v.get("en_cours"):
                    plan = []                    # réponse finie : plus rien à relire
            else:
                v["erreur"] = f"lecture {statut}" + (f" ({r['erreur']})" if r.get("erreur") else "")
                # 401/403 deux fois de suite (le 1er a déjà vidé le jeton mis en
                # cache) = la session est perdue : on ferme, le VPS passe ailleurs.
                v["refus"] = v.get("refus", 0) + 1 if statut in (401, 403) else 0
                if v["refus"] >= 2:
                    raise RuntimeError(f"pas connecté à {service} : lecture {statut} "
                                       "deux fois de suite")
                if statut in (401, 403):
                    plan = [time.monotonic() + 5]
                elif statut == 429:
                    v["penalite"] = time.monotonic() + VEILLE_PENALITE_S
                    plan = [v["penalite"]]
                elif not plan:
                    plan = [time.monotonic() + VEILLE_RELECTURES_S[-1]]
                print(f"[veille] {ident} : {v['erreur']}", file=sys.stderr)
        yield 2


def navigateur_veille(service: str, conversation: str, depuis: int = -1,
                      attente: int = VEILLE_ATTENTE_MAX) -> tuple[int, dict]:
    """(code HTTP, corps). Ouvre la veille de la conversation au besoin, puis
    attend (au plus `attente` s) un événement après `depuis` (-1 = « à partir de
    maintenant »). Ne touche pas ChatGPT : seul l'onglet de veille le fait."""
    if service not in SERVICES or not SERVICES[service]["tour"]:
        return 400, {"error": "veille : ChatGPT seulement"}
    if not site_du_profil(service):
        return 412, {"error": f"aucune ligne pour {service} dans l'option sites"}
    url, erreur = adresse_lecture(service, conversation)
    if erreur:
        return 400, {"error": erreur}
    ident = id_conversation(url)
    if not re.fullmatch(ID_CONVERSATION, ident or ""):
        return 400, {"error": "veille : une conversation existante (…/c/<id>) est exigée"}
    attente = max(0, min(int(attente), VEILLE_ATTENTE_MAX))
    with _NAV_GARDE:
        v = _VEILLES.get((service, ident))
        if v is None or v.get("a_fermer"):   # fermée à la demande : une neuve
            if len(_VEILLES) >= VEILLES_MAX:
                return 409, {"error": f"déjà {len(_VEILLES)} veilles ouvertes (borne "
                                      f"{VEILLES_MAX})"}
            libre = _memoire_dispo_mo()
            if libre is not None and libre < MEMOIRE_MIN_MO:
                return 503, {"error": f"mémoire basse : {libre} Mo libres"}
            v = {"id": ident, "url": url, "evts": [], "cond": threading.Condition(),
                 "base": None, "annonce": 0, "signaux": 0, "lectures": 0, "erreur": "",
                 "derniere_lecture": 0.0, "lue": time.monotonic(),
                 "ouverte": datetime.datetime.now().isoformat(timespec="seconds"),
                 "depuis_base": depuis}
            _VEILLES[(service, ident)] = v
            t = {"service": service, "genre": "veille", "veille": v,
                 "cle": "veille-" + ident, "texte": f"(veille) {ident}", "res": {},
                 "termine": threading.Event(),
                 "quand": v["ouverte"]}
            _FILES.setdefault(service, []).append(t)
            if service not in _PROPRIOS:
                _PROPRIOS[service] = _lancer_proprietaire(service)
        v["lue"] = time.monotonic()
    limite = time.monotonic() + attente
    with v["cond"]:
        while True:
            if depuis < 0 and v["base"] is not None:
                depuis = v["annonce"]            # « maintenant » : on attend après
            neufs = [e for e in v["evts"] if depuis >= 0 and e["seq"] > depuis]
            reste = limite - time.monotonic()
            if neufs or reste <= 0 or v.get("fermee"):
                break
            v["cond"].wait(timeout=min(reste, 5))
    return 200, {"ok": True, "service": service, "conversation": url, "id": ident,
                 "evenements": neufs, "dernier": v["annonce"],
                 "base_posee": v["base"] is not None,
                 "veille": {"ouverte": v["ouverte"], "lectures": v["lectures"],
                            "signaux": v["signaux"], "erreur": v["erreur"],
                            "en_cours": bool(v.get("en_cours")),
                            "fermee": bool(v.get("fermee"))},
                 "fermee_a_la_demande": bool(v.get("a_fermer")) and bool(v.get("fermee"))}


def navigateur_veille_fermer(service: str, conversation: str = "") -> tuple[int, dict]:
    """2.20.0 — FERMER une veille à la demande (Jonathan, 2026-12-09 : « fermer la
    veille et rallumer quand fini »), pour qu'un /render sur le site retrouve le
    profil. Sans `conversation` : toutes celles du service. L'onglet se ferme au
    prochain tour du fil propriétaire (≤ 2 s), Chrome aussi s'il ne tient plus
    rien ; chaque /navigateur_veille en attente rend `fermee_a_la_demande`."""
    if service not in SERVICES:
        return 400, {"error": f"service inconnu (permis : {', '.join(SERVICES)})"}
    ident = ""
    if (conversation or "").strip():
        url, erreur = adresse_lecture(service, conversation)
        if erreur:
            return 400, {"error": erreur}
        ident = id_conversation(url) or ""
    with _NAV_GARDE:
        visees = [v for (s, i), v in _VEILLES.items()
                  if s == service and (not ident or i == ident)]
        for v in visees:
            v["a_fermer"] = True
    return 200, {"ok": True, "service": service, "fermees": [v["id"] for v in visees],
                 "dernier": {v["id"]: v["annonce"] for v in visees}}


# --------------------------------------------------------------------------- #
# 2.17.0 — COPIER LA SESSION ChatGPT de la maison vers le relais local (srv1)
# --------------------------------------------------------------------------- #
#
# Jonathan, 2026-12-09 : un deuxième relais, LOCAL au serveur, réservé à la
# conversation à trois, en reprenant la session ChatGPT de la maison plutôt que
# de se reconnecter. La copie a été faite UNE fois le 2026-12-09 (29 témoins,
# Cloudflare exclu) par un verbe d'export à usage unique, RETIRÉ en 2.17.1 :
# la maison ne sait plus rendre ses témoins.
#
# Reste l'import, /navigateur_temoins_importer : il pose des témoins dans le
# profil du service. Fermé sauf `import_temoins: true` dans les options — que
# l'add-on n'a pas (absent de config.yaml) ; seul le relais local l'ouvre.
# Il passe par le fil propriétaire (c'est lui qui tient le profil Chrome) et
# ne journalise que des NOMS de témoins et des nombres.

TEMOINS_SERVICES = ("chatgpt",)
VERBES_TEMOINS = ("/navigateur_temoins_importer",)


def noms_des_temoins(temoins: list) -> list:
    """Ce qu'on a le droit de MONTRER d'une liste de témoins : leurs noms."""
    return sorted({str(c.get("name", "")) for c in temoins if isinstance(c, dict)})


def temoin_cloudflare(nom: str) -> bool:
    """Un témoin de Cloudflare (`cf_clearance`, `__cf_bm`, `_cfuvid`…) : lié à
    l'IP et au navigateur qui l'a gagné. Copié ailleurs, il trahit la copie et
    peut déclencher un défi ; le relais local gagne les siens lui-même."""
    return (nom or "").lower().startswith(("cf_", "__cf", "_cf"))


def _temoins_importer(page, service: str, t: dict, bloquees: list):
    """Pose les témoins (déjà filtrés) dans le profil. Générateur."""
    yield 0
    try:
        page.context.add_cookies(t["temoins"])
    except Exception as e:  # noqa: BLE001 - le message de Playwright peut citer une valeur
        raise RuntimeError(f"le navigateur a refusé les témoins ({type(e).__name__})") from None
    t["res"].update(ok=True, etape="importe", n=len(t["temoins"]),
                    noms=noms_des_temoins(t["temoins"]))


def _travail_temoins(service: str, genre: str, extra: dict) -> tuple[int, dict]:
    """Met un travail de témoins en file du fil propriétaire et attend."""
    if service not in TEMOINS_SERVICES:
        return 400, {"error": f"témoins : service permis = {', '.join(TEMOINS_SERVICES)}"}
    if not site_du_profil(service):
        return 412, {"error": f"aucune ligne pour {service} dans l'option sites"}
    cle = genre + "-" + os.urandom(4).hex()
    res: dict = {}
    t = {"service": service, "genre": genre, "texte": f"({genre})", "res": res,
         "cle": cle, "termine": threading.Event(),
         "quand": datetime.datetime.now().isoformat(timespec="seconds"), **extra}
    with _NAV_GARDE:
        refus = _admettre(service, t)
        if refus:
            return refus
    t["termine"].wait(timeout=88)
    corps = dict(res)
    if "ok" not in corps:
        corps.update(ok=False, etape="attente", error="toujours en cours après 88 s")
    return 200, corps


def navigateur_temoins_importer(service: str, brut: str) -> tuple[int, dict]:
    """(code HTTP, corps). `brut` = liste JSON de témoins (celle de l'export)."""
    if not CFG.get("import_temoins"):
        return 403, {"error": "import fermé (import_temoins absent des options)"}
    if service not in TEMOINS_SERVICES:
        return 400, {"error": f"témoins : service permis = {', '.join(TEMOINS_SERVICES)}"}
    try:
        temoins = [c for c in cookies_pour_playwright(brut or "",
                                                      SERVICES[service]["domaines_cookies"])
                   if not temoin_cloudflare(c["name"])]
    except ValueError as e:
        return 400, {"error": str(e)}
    if not temoins:
        return 400, {"error": "aucun témoin de session (Cloudflare exclu)"}
    http, corps = _travail_temoins(service, "temoins_importer", {"temoins": temoins})
    if http == 200 and corps.get("ok"):
        print(f"[temoins] import : {corps['n']} témoins ({', '.join(corps['noms'])})",
              file=sys.stderr)
    return http, corps


# --------------------------------------------------------------------------- #
# Serveur HTTP
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Relancer Home Assistant à distance (2.10.0)
# --------------------------------------------------------------------------- #
# Jonathan, 2026-10-07 (« go 1 ») : HA est tombé à 10 h 10 pendant qu'il était
# loin, Nabu Casa ET le tunnel morts avec lui, et personne à la maison. Cet
# add-on tourne sous le SUPERVISOR, pas sous HA : il restait debout. Il gagne
# donc le droit de demander au Supervisor de relancer le cœur, ou la machine.
#
# Garde-fous, tous ici (le VPS n'en porte aucun qui compte) :
#   · jeton porteur, comme tous les verbes ;
#   · option `redemarrage_ha` = coupe-circuit ;
#   · REFUS si HA répond encore localement — ce n'est pas un bouton de confort ;
#   · UNE relance par heure au plus (journal sous /data, survit au redémarrage).
# `machine` (reboot de l'hôte) exige `hassio_role: manager` ; `core` suffirait
# avec `homeassistant`. Mesuré nulle part encore : premier vrai essai = la
# prochaine panne.

SUPERVISEUR = "http://supervisor"
HA_LOCAL = "http://127.0.0.1:8123/manifest.json"   # host_network : HA est là
RELANCE_JOURNAL = os.path.join(NAV_DIR, "relances_ha.jsonl")
RELANCE_ECART_S = 3600
RELANCE_CHEMINS = {"core": "/core/restart", "machine": "/host/reboot"}


def ha_repond(timeout: float = 5) -> bool:
    try:
        with urllib.request.urlopen(HA_LOCAL, timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def _superviseur(methode: str, chemin: str, timeout: float = 30) -> tuple[int, bytes]:
    jeton = os.environ.get("SUPERVISOR_TOKEN", "")
    if not jeton:
        return 503, b"SUPERVISOR_TOKEN absent (hassio_api off ?)"
    req = urllib.request.Request(SUPERVISEUR + chemin, method=methode,
                                 headers={"Authorization": "Bearer " + jeton})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        return 502, str(e).encode()


def derniere_relance(lignes: list) -> float:
    """L'horodatage (epoch) de la dernière relance LANCÉE, 0 si aucune.
    Une relance que le Supervisor a REFUSÉE (4xx/5xx sauf 502 : un reboot coupe
    la connexion) ne compte pas : on doit pouvoir tenter `machine` juste après."""
    entrees = []
    for brut in lignes:
        try:
            entrees.append(json.loads(brut))
        except ValueError:
            continue
    refusees = {e.get("lancement") for e in entrees
                if isinstance(e.get("resultat"), int) and e["resultat"] >= 400
                and e["resultat"] != 502}
    for e in reversed(entrees):
        if e.get("lancee") and e.get("t") not in refusees:
            return float(e.get("t", 0))
    return 0.0


def _lire_relances() -> list:
    try:
        with open(RELANCE_JOURNAL, encoding="utf-8") as f:
            return f.readlines()
    except OSError:
        return []


def _noter_relance(entree: dict) -> None:
    try:
        with open(RELANCE_JOURNAL, "a", encoding="utf-8") as f:
            f.write(json.dumps(entree, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"[relance] journal non écrit : {e}", file=sys.stderr)


def ha_etat() -> tuple[int, dict]:
    code, brut = _superviseur("GET", "/core/info", 10)
    info = {}
    if code == 200:
        try:
            info = json.loads(brut).get("data", {})
        except ValueError:
            pass
    return 200, {
        "ok": True,
        "ha_repond": ha_repond(),
        "superviseur": code,
        "core": {k: info.get(k) for k in ("version", "version_latest",
                                          "update_available", "boot",
                                          "watchdog", "state") if k in info},
        "derniere_relance": derniere_relance(_lire_relances()) or None,
    }


def ha_journal(lignes: int) -> tuple[int, dict]:
    code, brut = _superviseur("GET", "/core/logs", 20)
    if code != 200:
        return 502, {"ok": False, "error": f"superviseur {code}: {brut[:300]!r}"}
    texte = brut.decode("utf-8", "replace").splitlines()
    return 200, {"ok": True, "lignes": texte[-max(1, min(lignes, 2000)):]}


def ha_redemarrer(niveau: str, maintenant: float | None = None) -> tuple[int, dict]:
    maintenant = time.time() if maintenant is None else maintenant
    if not CFG["redemarrage_ha"]:
        return 503, {"ok": False, "error": "relance désactivée (option redemarrage_ha)"}
    if niveau not in RELANCE_CHEMINS:
        return 400, {"ok": False, "error": "niveau = core ou machine"}
    if ha_repond():
        return 409, {"ok": False, "error": "HA répond localement : rien à relancer"}
    avant = derniere_relance(_lire_relances())
    if avant and maintenant - avant < RELANCE_ECART_S:
        reste = int(RELANCE_ECART_S - (maintenant - avant)) // 60 + 1
        return 429, {"ok": False, "error": f"une relance par heure — encore {reste} min"}
    _noter_relance({"t": maintenant, "niveau": niveau, "lancee": True})

    # Le Supervisor ne rend la main qu'une fois HA relancé (minutes), et un
    # reboot coupe la réponse : on répond 202 tout de suite, le résultat va
    # au journal.
    def _lancer() -> None:
        code, brut = _superviseur("POST", RELANCE_CHEMINS[niveau], 600)
        _noter_relance({"t": time.time(), "lancement": maintenant,
                        "niveau": niveau, "resultat": code,
                        "detail": brut[:300].decode("utf-8", "replace")})
        print(f"[relance] {niveau} → superviseur {code}", file=sys.stderr)

    threading.Thread(target=_lancer, daemon=True).start()
    return 202, {"ok": True, "lancee": niveau}


class Handler(BaseHTTPRequestHandler):
    server_version = "ProxyMaison/2.1"

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # noqa: A002 - garder le log court
        sys.stderr.write("[proxy] " + (fmt % args) + "\n")

    def _verrous(self, qs: dict) -> tuple[str, str] | None:
        """Les 3 verrous + la validation d'URL — partagés par /fetch et /render.

        UNE seule copie : un verbe neuf ne peut pas oublier un verrou, et un
        correctif de sécurité se fait ici une fois pour tous les verbes.
        Rend (url, referer), ou None après avoir déjà répondu l'erreur.
        """
        # 1) Jeton porteur
        if not CFG["token"] or self.headers.get("X-Proxy-Token") != CFG["token"]:
            self._json(401, {"error": "jeton invalide"})
            return None

        target = (qs.get("url") or [""])[0]
        if not target:
            self._json(400, {"error": "paramètre ?url= manquant"})
            return None

        referer = (qs.get("referer") or [""])[0]
        if referer and not referer.startswith(("http://", "https://")):
            self._json(400, {"error": "referer invalide (http/https requis)"})
            return None

        p = urllib.parse.urlparse(target)
        if p.scheme not in ("http", "https") or not p.netloc:
            self._json(400, {"error": "URL invalide (http/https requis)"})
            return None

        # 2) Liste blanche
        if not _host_autorise(p.hostname or ""):
            self._json(403, {"error": f"domaine non autorisé: {p.hostname}"})
            return None

        # 3) Anti-SSRF : IP publiques seulement
        ok, why = _ip_publique(p.hostname or "")
        if not ok:
            self._json(403, {"error": why})
            return None

        return target, referer

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/health":
            self._json(200, {
                "ok": True,
                "service": "proxy-maison",
                "version": SERVICE_VERSION,
                # L'arch de la machine maison : la seule façon simple de la
                # savoir depuis le VPS (le proxy Supervisor de HA refuse les
                # jetons longue durée). Dit aussi si Chromium est bien là.
                "arch": platform.machine(),
                "verbes": ["/fetch"] + (["/render", "/sites", "/navigateur_dire",
                                       "/navigateur_lire", "/navigateur_historique",
                                       "/navigateur_veille", "/navigateur_veille_fermer",
                                       *VERBES_TEMOINS]
                                      if CFG["render_enabled"] else [])
                          + ["/ha_etat", "/ha_journal", "/ha_redemarrer"],
                # Les processus du conteneur : des zombies qui montent = des
                # Chromium mal récoltés (voir `init` dans config.yaml).
                **_compter_processus(),
                # 2.14.0 : les bornes du navigateur, pour que le VPS les lise
                # au lieu de les recopier.
                "navigateur": {"texte_max": TEXTE_MAX, "reponse_max": REPONSE_MAX,
                               "conversations_max": CONVERSATIONS_MAX,
                               "conversations_en_cours": len(_CONVS),
                               "veilles": len(_VEILLES),
                               "memoire_min_mo": MEMOIRE_MIN_MO,
                               "memoire_dispo_mo": _memoire_dispo_mo()},
            })
            return

        if parsed.path in ("/ha_etat", "/ha_journal", "/ha_redemarrer"):
            if not CFG["token"] or self.headers.get("X-Proxy-Token") != CFG["token"]:
                self._json(401, {"error": "jeton invalide"})
                return
            if parsed.path == "/ha_etat":
                code, corps = ha_etat()
            elif parsed.path == "/ha_journal":
                n = (qs.get("lignes") or ["200"])[0]
                code, corps = ha_journal(int(n) if n.isdigit() else 200)
            else:
                code, corps = ha_redemarrer((qs.get("niveau") or [""])[0])
            self._json(code, corps)
            return

        if parsed.path == "/render":
            self._route_render(qs)
            return

        if parsed.path == "/sites":
            # Ce que le VPS peut ouvrir connecté — jamais les témoins.
            if not CFG["token"] or self.headers.get("X-Proxy-Token") != CFG["token"]:
                self._json(401, {"error": "jeton invalide"})
                return
            self._json(200, {"ok": True, "sites": [
                {"site": s["profil"], "url": s["url"],
                 "domaines": list(s["domaines"]), "clic": s["clic"],
                 "temoins": bool(s["cookies"]),
                 "dire": s["profil"] in SERVICES} for s in SITES]})
            return

        if parsed.path in ("/navigateur_dire", "/navigateur_lire",
                           "/navigateur_historique", "/navigateur_veille",
                           "/navigateur_veille_fermer"):
            self._route_navigateur(parsed.path, qs)
            return

        if parsed.path != "/fetch":
            self._json(404, {"error": "route inconnue"})
            return

        verrouille = self._verrous(qs)
        if verrouille is None:
            return
        target, referer = verrouille

        # En-têtes sur mesure (JSON) : rejouer un appel capturé par /render
        # avec son jeton (X-Recaptcha-Token de Waze) mais d'autres paramètres.
        extra = None
        brut = (qs.get("headers") or [""])[0]
        if brut:
            try:
                extra = json.loads(brut)
                assert isinstance(extra, dict)
                extra = {str(k): str(v) for k, v in extra.items()}
            except (json.JSONDecodeError, AssertionError):
                self._json(400, {"error": "headers doit être un objet JSON"})
                return

        try:
            status, body, ctype = _fetch(target, referer, extra)
        except Exception as e:  # noqa: BLE001 - renvoyer une erreur propre au VPS
            self._json(502, {"error": f"échec fetch: {type(e).__name__}: {e}"})
            return

        if len(body) > CFG["max_bytes"]:
            body = body[: CFG["max_bytes"]]
            tronque = "1"
        else:
            tronque = "0"

        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Upstream-Status", str(status))
        self.send_header("X-Truncated", tronque)
        self.end_headers()
        self.wfile.write(body)

    # 2.14.0 : un texte long ne tient pas dans une URL (Cloudflare la borne à
    # ~16 Ko, et un caractère accentué en coûte 6 une fois encodé). Le POST
    # porte les mêmes paramètres dans un corps x-www-form-urlencoded ; seul
    # /navigateur_dire l'accepte.
    CORPS_MAX = 2 * 1024 * 1024

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/navigateur_dire",) + VERBES_TEMOINS:
            self._json(405, {"error": "POST seulement pour /navigateur_dire et les témoins"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > self.CORPS_MAX:
            self._json(413, {"error": f"corps absent ou trop gros (max {self.CORPS_MAX} octets)"})
            return
        qs = urllib.parse.parse_qs(parsed.query)
        corps = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"),
                                      keep_blank_values=True)
        if parsed.path in VERBES_TEMOINS:
            # Les témoins : dans le CORPS seulement, jamais l'adresse
            # (elle finit dans le journal, voir `log_message`).
            self._route_temoins(parsed.path, corps)
            return
        qs.update(corps)
        self._route_navigateur(parsed.path, qs)

    def _route_temoins(self, chemin: str, corps: dict) -> None:
        if not CFG["token"] or not hmac.compare_digest(
                (self.headers.get("X-Proxy-Token") or "").encode(), CFG["token"].encode()):
            self._json(401, {"error": "jeton invalide"})
            return
        if not CFG["render_enabled"]:
            self._json(503, {"error": "navigateur désactivé (option render_enabled)"})
            return
        service = (corps.get("service") or ["chatgpt"])[0]
        code, rep = navigateur_temoins_importer(service, (corps.get("temoins") or [""])[0])
        self._json(code, rep)

    def _route_navigateur(self, chemin: str, qs: dict) -> None:
        # Seul le jeton porteur s'applique. La conversation est un paramètre
        # depuis 2.12.0, borné au site du service (adresse_conversation).
        if not CFG["token"] or self.headers.get("X-Proxy-Token") != CFG["token"]:
            self._json(401, {"error": "jeton invalide"})
            return
        if not CFG["render_enabled"]:
            self._json(503, {"error": "navigateur désactivé (option render_enabled)"})
            return
        service = (qs.get("service") or [""])[0]
        conversation = (qs.get("conversation") or [""])[0]
        if chemin == "/navigateur_lire":
            code, corps = navigateur_lire(service, conversation)
        elif chemin == "/navigateur_historique":
            def entier(nom: str) -> int:
                v = (qs.get(nom) or ["0"])[0]
                return int(v) if v.isdigit() else 0
            code, corps = navigateur_historique(service, conversation,
                                                depuis=entier("depuis"),
                                                derniers=entier("derniers"))
        elif chemin == "/navigateur_veille_fermer":
            code, corps = navigateur_veille_fermer(service, conversation)
        elif chemin == "/navigateur_veille":
            def relatif(nom: str, defaut: int) -> int:
                v = (qs.get(nom) or [""])[0]
                return int(v) if re.fullmatch(r"-?\d{1,6}", v) else defaut
            code, corps = navigateur_veille(service, conversation,
                                            depuis=relatif("depuis", -1),
                                            attente=relatif("attente", VEILLE_ATTENTE_MAX))
        else:
            modele = (qs.get("modele") or [""])[0]
            code, corps = navigateur_dire(service, (qs.get("texte") or [""])[0],
                                          conversation,
                                          **({"modele": modele} if modele else {}))
        self._json(code, corps)

    def _route_render(self, qs: dict) -> None:
        """La page avec son JS exécuté. Mêmes verrous que /fetch, via _verrous()."""
        if not CFG["render_enabled"]:
            self._json(503, {"error": "render désactivé (option render_enabled)"})
            return

        verrouille = self._verrous(qs)
        if verrouille is None:
            return
        target, referer = verrouille

        # `profil` finit dans un chemin sous /data : liste blanche stricte,
        # jamais le texte reçu tel quel.
        profil = (qs.get("profil") or [""])[0]
        if profil and not re.fullmatch(r"[a-z0-9_-]{1,32}", profil):
            self._json(400, {"error": "profil invalide ([a-z0-9_-]{1,32})"})
            return

        # Un site connecté : son profil s'impose, et on n'y clique que si sa
        # ligne le permet. Hors de son site, ce profil ne s'ouvre pas.
        clic = (qs.get("clic") or [""])[0]
        site, code, erreur = juger_rendu(target, profil, clic)
        if code:
            self._json(code, {"error": erreur})
            return
        if site:
            verrou = _verrou(site["profil"])
            if not verrou.acquire(blocking=False):
                self._json(409, {"error": f"{site['profil']} est déjà ouvert "
                                          "(une phrase ou un autre rendu en cours)"})
                return

        try:
            clic_n = (qs.get("clic_n") or ["1"])[0]
            res = _render(
                target,
                referer=referer,
                attendre=(qs.get("wait") or [""])[0],
                selecteur=(qs.get("selector") or [""])[0],
                capture=(qs.get("capture") or [""])[0],
                clic=clic,
                clic_n=int(clic_n) if clic_n.isdigit() else 1,
                profil=profil,
                site=site,
            )
        except ImportError as e:
            # Chromium absent de l'image : /fetch marche encore, on le dit sans
            # faire semblant que tout va bien.
            self._json(501, {"error": f"Playwright indisponible: {e}"})
            return
        except Exception as e:  # noqa: BLE001 - erreur propre au VPS
            self._json(502, {"error": f"échec render: {type(e).__name__}: {e}"})
            return
        finally:
            if site:
                verrou.release()
                _journaliser({"quand": datetime.datetime.now().isoformat(
                                  timespec="seconds"),
                              "site": site["profil"], "rendu": target[:500],
                              "clic": clic[:200]})

        self._json(200, res)


def main():
    port = CFG["port"]
    if not CFG["token"]:
        print("[proxy] ⚠️ AUCUN jeton configuré — le service refusera tout.",
              file=sys.stderr)
    mode = "EGRESS GÉNÉRAL" if CFG["general_egress"] else \
        f"liste blanche ({', '.join(CFG['allowlist']) or 'vide'})"
    print(f"[proxy] démarrage sur 0.0.0.0:{port} — {mode}", file=sys.stderr)

    # Dire tout de suite si Chromium est là : le journal de l'add-on est le seul
    # endroit où ça se voit après un « Reconstruire ».
    if CFG["render_enabled"]:
        try:
            import playwright  # noqa: F401
            etat = "prêt"
        except ImportError:
            etat = "⚠️ Playwright ABSENT de l'image — /render répondra 501"
        print(f"[proxy] /render ({platform.machine()}) : {etat}", file=sys.stderr)
    else:
        print("[proxy] /render : désactivé par option", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
