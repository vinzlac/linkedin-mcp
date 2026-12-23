"""MCP server for LinkedIn integration."""
import asyncio
import functools
import json
import logging
import os
import time
import webbrowser
from pathlib import Path
from typing import List

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP, Context
from pydantic import FilePath
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.requests import Request
from starlette.responses import Response

from .metrics import record_session_seed, track_tool_calls

from .linkedin.auth import LinkedInOAuth, AuthError, TokenExpiredError
from .linkedin.post import PostManager, PostRequest, PostCreationError, MediaRequest, PostVisibility
from .linkedin.repost import (
    RepostManager,
    RepostError,
    is_repost_api_forbidden,
)
from .linkedin.repost_ui import RepostUI, RepostUIError
from .linkedin.like_ui import LikeUI, LikeUIError, AlreadyLikedError
from .linkedin.browser_recovery import is_recoverable_browser_error
from .linkedin.tab_journal import log_chromium_tabs, log_shared_tab_id, watch as watch_tab
from .linkedin.reader import PostReader
from .linkedin.reader_legacy import PostReaderLegacy
from .callback_server import LinkedInCallbackServer
from .utils.logging import configure_logging
from .config.settings import settings
from linkedin_scraper import (
    AuthenticationError,
    BrowserManager,
    CheckpointError,
    FeedScraper,
    InvitationScraper,
    MessagingScraper,
    RateLimitError,
    wait_for_manual_login,
)
from linkedin_scraper.core.rate_limit_guard import CooldownActiveError

from .linkedin.feed_sessions import FeedSessionRegistry, UnknownFeedSessionError

# Configure logging
configure_logging(
    log_level=settings.LOG_LEVEL,
)
logger = logging.getLogger(__name__)

# Initialize MCP server
mcp = FastMCP(
    "LinkedInServer",
    host=settings.MCP_HOST,
    port=settings.MCP_PORT,
    dependencies=[
        "httpx",
        "mcp[cli]",
        "pydantic",
        "pydantic-settings",
        "python-dotenv",
        "linkedin-playwright-scraper",
    ]
)


@mcp.custom_route("/metrics", methods=["GET"])
async def metrics(_request: Request) -> Response:
    """Prometheus scrape endpoint: tool-call counters + process/GC metrics."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Initialize LinkedIn clients
auth_client = LinkedInOAuth()
post_manager = PostManager(auth_client)
repost_manager = RepostManager(auth_client)
post_reader = PostReader(auth_client)
post_reader_legacy = PostReaderLegacy(auth_client)

# Browser Playwright pour le scraping (initialisé au premier appel)
_browser_manager: BrowserManager | None = None
_browser_initialized: bool = False

# Bounded ceiling for a single like/repost UI action. Every Playwright wait
# inside LikeUI/RepostUI already has its own timeout, but this hard cap makes
# sure a call can never appear to hang indefinitely from the MCP client's
# point of view (e.g. an unexpected LinkedIn UI state or an added navigation
# step upstream stacking waits past what the client itself is willing to wait).
_UI_ACTION_TIMEOUT_S = 100

# --- Sérialisation des accès au navigateur ---------------------------------
#
# Le serveur ne dispose que d'un navigateur, d'un contexte et d'un onglet,
# partagés par tous les outils et tous les appelants — la tâche planifiée de
# scraping comme le service linkedin-sync, qui interroge ce MCP en boucle.
# Sans verrou, deux appels simultanés naviguent dans la même page.
#
# Observé le 2026-09-04 : un cycle de linkedin-sync est tombé au milieu d'un
# scrape, la sonde de vivacité a trouvé la page occupée, en a conclu que le
# navigateur était mort et l'a relancé — emportant le scrape avec lui.
# Créé paresseusement : un `asyncio.Lock` construit à l'import se lie à la
# boucle d'événements de son premier usage et devient inutilisable si une autre
# boucle prend le relais (« is bound to a different event loop »).
_browser_lock: "asyncio.Lock | None" = None
_browser_lock_loop = None


def _get_browser_lock() -> asyncio.Lock:
    """Verrou d'accès au navigateur, attaché à la boucle courante."""
    global _browser_lock, _browser_lock_loop
    loop = asyncio.get_running_loop()
    if _browser_lock is None or _browser_lock_loop is not loop:
        _browser_lock = asyncio.Lock()
        _browser_lock_loop = loop
    return _browser_lock

# Budget d'attente du verrou, par nature d'appel. Un sondage périodique
# s'efface devant un travail utile : il repassera au cycle suivant, alors
# qu'un scrape déclenché par un humain ou par une tâche planifiée mérite
# d'attendre son tour.
_LOCK_WAIT_POLL_S = 5
_LOCK_WAIT_WORK_S = 60

# Borne sur le DÉTENTEUR du verrou. Sans elle, une opération partie en vrille
# le garderait indéfiniment : on aurait remplacé une collision par un
# interblocage. `scrape_feed` n'avait jusqu'ici aucun délai maximal.
_BROWSER_OP_TIMEOUT_S = 300


class BrowserBusyError(RuntimeError):
    """Le navigateur partagé est occupé par une autre opération LinkedIn."""


def serialize_browser_access(*, wait_s: float, timeout_s: float = _BROWSER_OP_TIMEOUT_S):
    """Sérialise les outils qui pilotent le navigateur partagé.

    L'attente est *bornée* : l'appelant obtient son tour, ou une erreur
    explicite. Un blocage sans limite finirait en délai d'attente côté client,
    sans que personne ne sache pourquoi.

    Le serveur reste disponible pendant l'attente : `asyncio.Lock` suspend la
    coroutine, pas la boucle d'événements — les métriques, les autres sessions
    MCP et les sondes de santé continuent d'être servies.

    Args:
        wait_s: temps maximal d'attente du verrou avant d'abandonner.
        timeout_s: temps maximal d'exécution une fois le verrou obtenu.
    """

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            lock = _get_browser_lock()
            try:
                await asyncio.wait_for(lock.acquire(), timeout=wait_s)
            except asyncio.TimeoutError:
                logger.info(
                    "%s : navigateur occupé, abandon après %ss d'attente",
                    func.__name__, wait_s,
                )
                raise BrowserBusyError(
                    "Navigateur LinkedIn occupé par une autre opération "
                    f"(attente de {wait_s:g}s dépassée). Réessaie dans un instant."
                ) from None
            try:
                return await asyncio.wait_for(func(*args, **kwargs), timeout=timeout_s)
            finally:
                try:
                    await _park_browser_page()
                finally:
                    lock.release()

        return wrapper

    return decorator


# --- Garage de l'onglet entre deux outils ------------------------------------
#
# L'onglet partagé reste sinon sur la dernière page LinkedIn visitée (feed
# déroulé, fils de commentaires, pages détail) : un renderer de plusieurs Go qui
# ne redescend jamais entre deux appels. Le 2026-09-21, un scrape feed a poussé
# le Chromium de l'hôte (chromium-cdp.service) à 3,26 G, au-dessus de son
# MemoryHigh : étranglé deux heures par le noyau, il écoutait toujours sur son
# port CDP sans répondre — deux runs de linkedin-sync perdus sur
# `connect_over_cdp` (timeout 180 s) et ~1 000 fautes de page majeures/s sur le
# nœud. about:blank rend le heap ; chaque scraper re-navigue de toute façon vers
# sa page cible (garde sur `page.url`).
_PARK_URL = "about:blank"
_PARK_TIMEOUT_S = 10


async def _park_browser_page() -> None:
    """Gare l'onglet partagé sur about:blank. Best effort : jamais bloquant,
    jamais une erreur — le résultat de l'outil et la libération du verrou
    passent avant."""
    if not _browser_initialized or _browser_manager is None:
        return
    try:
        page = _browser_manager.page
        if page.is_closed() or page.url == _PARK_URL:
            return
        await asyncio.wait_for(
            page.goto(_PARK_URL, wait_until="commit"), timeout=_PARK_TIMEOUT_S
        )
        logger.debug("Onglet garé sur %s", _PARK_URL)
    except Exception as exc:  # noqa: BLE001 - page crashée, navigateur parti…
        logger.debug("Garage de l'onglet sans effet : %s", exc)



# --- Sessions de fil (spec lots de scraping, R55-R61) ------------------------
#
# Une session possède son PROPRE onglet, jamais garé sur about:blank : c'est ce
# qui lui permet de reprendre le fil là où elle l'a laissé. Elle coûte de la
# mémoire au Chromium hôte (le renderer a dépassé 3,26 G le 2026-09-21) : une
# seule à la fois, et fermeture automatique après inactivité.
_FEED_SESSION_IDLE_TTL_S = 600
_FEED_SESSION_REAP_EVERY_S = 30
_FEED_SESSION_CLOSE_TIMEOUT_S = 10
# Le défilement d'un appel est borné à 3·count + 10 passes. À 50 posts, le pire
# cas fait 160 défilements d'au moins 2,5 s, soit >= 400 s : au-dessus du délai
# du décorateur (300 s) et du client du worker (180 s). 50 n'est qu'un plafond
# de sécurité ; le worker demande 10 à 20 posts par appel.
_FEED_SESSION_MAX_COUNT = 50
# Plafond de posts par session : rien d'autre ne borne le DOM côté serveur, et ce
# MCP est aussi exposé à d'autres clients. Sans lui, un client qui enchaîne les
# next_feed_posts ferait grossir le renderer du Chromium partagé sans limite
# (3,26 G le 2026-09-21). Atteint : session fermée, exhausted = true.
_FEED_SESSION_MAX_POSTS = 300
# Marque l'onglet d'une session : en contexte persistant CDP, il survit à un
# redémarrage du pod et doit pouvoir être retrouvé (fuite d'onglets, af51454).
_FEED_SESSION_TAB_MARKER = "linkedin-mcp-feed-session"
# Marquage et sonde sont best effort : une borne courte, jamais le verrou tenu
# sur un onglet figé.
_FEED_SESSION_MARK_TIMEOUT_S = 5
_FEED_SESSION_PROBE_TIMEOUT_S = 2
# À l'ouverture, LinkedIn fait rebondir l'onglet par /uas/login puis /login
# avant de revenir sur le fil (essai réel du 2026-10-05). begin ne rend la main
# qu'une fois l'onglet sur le fil et sans navigation depuis QUIET secondes.
_FEED_SESSION_SETTLE_QUIET_S = 2.0
_FEED_SESSION_SETTLE_TIMEOUT_S = 15.0
_FEED_SESSION_SETTLE_POLL_S = 0.25
# Une session utilisée il y a moins de cette fenêtre appartient sans doute à un
# run en cours : un second begin est refusé au lieu de la remplacer. Entre deux
# lots, le worker trie le lot (LLM) avant de redemander ; 2026-10-06 : deux
# runs simultanés se sont volé leurs sessions (4 rechargements du fil).
_FEED_SESSION_BUSY_WINDOW_S = 120

_feed_sessions = FeedSessionRegistry(idle_ttl_s=_FEED_SESSION_IDLE_TTL_S)
_feed_session_reaper: "asyncio.Task | None" = None

_LINKEDIN_LIMIT_ERRORS = (RateLimitError, CheckpointError, CooldownActiveError)


def _page_url(page) -> str:
    """URL courante d'un onglet, sans jamais lever (onglet fermé ou planté)."""
    try:
        return str(page.url)
    except Exception:  # noqa: BLE001
        return "?"


def _log_feed_tab_navigation(page, session_tag: list, last_nav: list) -> None:
    """Journalise les navigations du cadre principal de l'onglet de session.

    Diagnostic 2026-10-05 : un premier next_feed_posts a échoué avec « Execution
    context was destroyed » — l'onglet avait navigué entre begin et next, sans
    trace de l'URL. `session_tag` est rempli avec l'identifiant une fois connu ;
    `last_nav[0]` reçoit l'instant (monotone) de la dernière navigation."""
    if not hasattr(page, "on"):
        return

    def handler(frame) -> None:
        try:
            if frame is not page.main_frame:
                return
            last_nav[0] = time.monotonic()
            logger.info(
                "Session de fil %s: navigation de l'onglet vers %s", session_tag[0], frame.url
            )
        except Exception:  # noqa: BLE001 - un diagnostic ne doit jamais casser Playwright
            pass

    try:
        page.on("framenavigated", handler)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Journal de navigation indisponible : %s", exc)


async def _wait_for_feed_tab_settled(page, last_nav: list) -> None:
    """Attend que l'onglet soit sur le fil et n'ait plus navigué depuis
    `_FEED_SESSION_SETTLE_QUIET_S` ; lève RuntimeError (avec l'URL) au-delà de
    `_FEED_SESSION_SETTLE_TIMEOUT_S`."""
    deadline = time.monotonic() + _FEED_SESSION_SETTLE_TIMEOUT_S
    while True:
        now = time.monotonic()
        on_feed = "linkedin.com/feed" in _page_url(page)
        if on_feed and now - last_nav[0] >= _FEED_SESSION_SETTLE_QUIET_S:
            return
        if now >= deadline:
            raise RuntimeError(
                "Erreur lors de l'ouverture de la session de fil : l'onglet ne s'est pas "
                f"stabilisé sur le fil, url={_page_url(page)}"
            )
        await asyncio.sleep(_FEED_SESSION_SETTLE_POLL_S)


async def _close_page_quietly(page) -> None:
    """Ferme un onglet. Best effort : jamais une erreur."""
    try:
        await asyncio.wait_for(page.close(), timeout=_FEED_SESSION_CLOSE_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - onglet déjà parti, navigateur mort…
        logger.debug("Fermeture d'onglet sans effet : %s", exc)


async def _close_feed_session_page(sess) -> None:
    await _close_page_quietly(sess.page)


async def _refocus_shared_page() -> None:
    """Rend le premier plan à l'onglet partagé après un outil de session.

    Gelé en arrière-plan (af51454), il ferait expirer la sonde evaluate("1")
    de _browser_singleton_is_alive au prochain appel d'un autre outil :
    navigateur jugé mort, relancé, session de fil perdue."""
    if not _browser_initialized or _browser_manager is None:
        return
    try:
        await asyncio.wait_for(_browser_manager.page.bring_to_front(), timeout=_PARK_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Remise au premier plan sans effet : %s", exc)


async def _close_orphan_feed_tabs(browser) -> None:
    """Ferme les onglets de session laissés par un processus précédent.

    Un onglet d'arrière-plan est gelé par Chrome (af51454) : or l'orphelin d'un
    pod redémarré est justement en arrière-plan. On le passe donc au premier
    plan avant de lire son window.name. Le Chromium est partagé avec d'autres
    applications : seuls les onglets linkedin.com sont candidats (page.url est
    local, sans aller-retour), les autres ne sont jamais touchés."""
    candidats = [
        page
        for page in list(browser.context.pages)
        if page is not browser.page and "linkedin.com" in (page.url or "")
    ]
    if not candidats:
        return
    try:
        for page in candidats:
            try:
                await asyncio.wait_for(page.bring_to_front(), timeout=_FEED_SESSION_PROBE_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - la sonde dira si l'onglet répond
                logger.debug("Premier plan sans effet sur un onglet candidat : %s", exc)
            try:
                nom = await asyncio.wait_for(
                    page.evaluate("() => window.name"), timeout=_FEED_SESSION_PROBE_TIMEOUT_S
                )
            except Exception:  # noqa: BLE001 - onglet mort ou toujours figé : on le laisse
                continue
            if nom == _FEED_SESSION_TAB_MARKER:
                logger.warning("Onglet de session de fil orphelin retrouvé — fermé")
                await _close_page_quietly(page)
    finally:
        await _refocus_shared_page()


async def _reap_feed_sessions_once() -> int:
    """Ferme les sessions inactives depuis plus de _FEED_SESSION_IDLE_TTL_S."""
    expirees = _feed_sessions.pop_expired()
    for sess in expirees:
        logger.warning("Session de fil %s expirée après inactivité — onglet fermé", sess.session_id)
        await _close_feed_session_page(sess)
    return len(expirees)


async def _feed_session_reaper_loop() -> None:
    while len(_feed_sessions) > 0:
        await asyncio.sleep(_FEED_SESSION_REAP_EVERY_S)
        await _reap_feed_sessions_once()


def _ensure_feed_session_reaper() -> None:
    """Un worker qui plante ne ferme jamais sa session : sans ce nettoyeur,
    l'onglet resterait ouvert jusqu'au prochain run, le lendemain (R59)."""
    global _feed_session_reaper
    if _feed_session_reaper is None or _feed_session_reaper.done():
        _feed_session_reaper = asyncio.get_running_loop().create_task(_feed_session_reaper_loop())


async def _close_browser_singleton() -> None:
    """Ferme le navigateur Playwright réutilisé par scrape_feed (ex. après nouvelle session)."""
    global _browser_manager, _browser_initialized
    # Les onglets de session appartiennent au navigateur qu'on ferme : leurs
    # identifiants deviennent invalides, et le prochain appel doit le dire
    # (« session de fil inconnue ») plutôt que piloter une page morte.
    for sess in _feed_sessions.pop_all():
        await _close_feed_session_page(sess)
    if _browser_manager is not None:
        logger.info("Journal onglet : fermeture demandée par linkedin-mcp")
        try:
            await _browser_manager.close()
        except Exception:
            logger.exception("Erreur à la fermeture du navigateur MCP")
        _browser_manager = None
    _browser_initialized = False


_PLAYWRIGHT_INSTALL_HINT = (
    "Navigateur Playwright introuvable (souvent après nettoyage du cache macOS). "
    "Dans le dossier linkedin-mcp : `uv run playwright install chromium`, "
    "puis redémarre Claude Desktop."
)


def _playwright_start_error(exc: Exception) -> RuntimeError:
    msg = str(exc).lower()
    if "chrome-headless-shell" in msg or "executable doesn't exist" in msg:
        return RuntimeError(_PLAYWRIGHT_INSTALL_HINT)
    return RuntimeError(f"Impossible de démarrer le navigateur Playwright : {exc}")


async def _browser_singleton_is_alive() -> bool:
    """True si le navigateur/page mis en cache répond encore.

    Le process Playwright peut mourir sans que ce serveur en soit informé
    (crash, OOM, redémarrage du pod CDP distant...) — sans ce contrôle,
    _browser_initialized reste bloqué à True indéfiniment et chaque appel
    réutilise un navigateur mort (Page.goto: Target page, context or
    browser has been closed), en échouant systématiquement.

    Une page *crashée* (``Page crashed``) reste ``is_connected()`` et non
    ``is_closed()`` : seul un aller-retour réel (``evaluate``) le révèle, d'où
    la sonde active ci-dessous.
    """
    if _browser_manager is None:
        return False
    try:
        if not _browser_manager.browser.is_connected():
            return False
        if _browser_manager.page.is_closed():
            return False
        await asyncio.wait_for(_browser_manager.page.evaluate("1"), timeout=5)
        return True
    except Exception as exc:  # noqa: BLE001 - toute erreur = navigateur inutilisable
        # RuntimeError: browser/page pas démarré. Sinon: page crashée /
        # contexte détruit / navigateur déconnecté — traité comme "mort".
        logger.warning("Sonde navigateur Playwright: instance morte (%s)", exc)
        return False


async def _get_browser() -> BrowserManager:
    """Retourne l'instance BrowserManager, en l'initialisant si nécessaire.

    Relance automatiquement un navigateur si celui en cache est mort — pas
    besoin de create_scrape_session (pas de ré-authentification, le fichier
    de session sur disque reste valide, seul le process navigateur repart).
    """
    global _browser_manager, _browser_initialized

    if _browser_initialized and await _browser_singleton_is_alive():
        return _browser_manager

    if _browser_initialized:
        logger.warning(
            "Navigateur Playwright mis en cache mort/déconnecté — relance automatique"
        )
        await log_chromium_tabs(settings.LINKEDIN_CDP_URL or None, "à la panne (sonde)")
        await _close_browser_singleton()

    session_path = settings.LINKEDIN_SESSION_PATH
    if not session_path or not Path(session_path).exists():
        raise RuntimeError(
            f"Fichier de session LinkedIn introuvable : {session_path}. "
            "Crée-le avec l'outil create_scrape_session ou `uv run python create_session.py`."
        )

    cdp_url = settings.LINKEDIN_CDP_URL or None
    _browser_manager = BrowserManager(
        headless=settings.LINKEDIN_HEADLESS,
        cdp_url=cdp_url,
        persistent_context=bool(cdp_url) and settings.LINKEDIN_PERSISTENT_CONTEXT,
    )
    try:
        await _browser_manager.start()
        await _browser_manager.load_session(session_path)
    except Exception as exc:
        _browser_manager = None
        raise _playwright_start_error(exc) from exc
    record_session_seed(getattr(_browser_manager, "session_seeded", False))
    _browser_initialized = True
    watch_tab(_browser_manager)
    await log_shared_tab_id(_browser_manager)
    await log_chromium_tabs(cdp_url, "au démarrage")
    if getattr(_browser_manager, "session_seeded", False):
        logger.warning(
            "Navigateur initialisé : session LinkedIn AMORCÉE depuis %s "
            "(le profil n'en avait pas de valide)", session_path
        )
    else:
        logger.info("Navigateur initialisé : session LinkedIn du profil conservée")
    return _browser_manager


async def _with_browser_crash_retry(action, *, what: str):
    """Exécute une action Playwright ; si le navigateur/page crashe en cours de
    route, relance une instance propre une fois et réessaie.

    ``action`` : coroutine-factory ``(BrowserManager) -> Awaitable`` — refaite à
    partir de zéro au retry pour repartir sur la nouvelle ``page``.
    """
    browser = await _get_browser()
    try:
        return await action(browser)
    except Exception as exc:  # noqa: BLE001
        if not is_recoverable_browser_error(exc):
            raise
        logger.warning(
            "Navigateur Playwright crashé pendant %s (%s) — relance propre + nouvel essai",
            what,
            exc,
        )
        # Avant toute fermeture de notre part, sinon on ne saurait plus qui a fermé l'onglet.
        await log_chromium_tabs(settings.LINKEDIN_CDP_URL or None, "à la panne")
        await _close_browser_singleton()
        browser = await _get_browser()
        return await action(browser)


async def _try_load_oauth_from_disk() -> bool:
    """Charge le token OAuth depuis le disque si la session MCP n'est pas authentifiée.

    Sur token expiré (401), tente un refresh via le refresh token puis persiste
    le nouveau token. Échec de refresh -> False (ré-auth requise via authenticate).
    """
    if auth_client.is_authenticated:
        return True
    token_dir = settings.TOKEN_STORAGE_PATH
    if not os.path.isdir(token_dir):
        return False
    for filename in os.listdir(token_dir):
        if not filename.endswith(".json"):
            continue
        user_id = filename[:-5]
        if not auth_client.load_tokens(user_id):
            continue
        try:
            await auth_client.get_user_info()
            logger.info("Token OAuth chargé depuis %s", filename)
            return True
        except TokenExpiredError:
            logger.warning("Token OAuth expiré (%s) — tentative de refresh", filename)
            try:
                await auth_client.refresh_access_token()
                auth_client.save_tokens(user_id)
                await auth_client.get_user_info()
                logger.info("Token OAuth rafraîchi et persisté (%s)", filename)
                return True
            except AuthError as exc:
                logger.warning(
                    "Refresh impossible (%s) : %s. Ré-authentification requise via authenticate.",
                    filename,
                    exc,
                )
                return False
        except AuthError:
            logger.warning("Token OAuth invalide : %s", filename)
            return False
    return False


async def _repost_via_playwright(post_url: str, commentary: str) -> str:
    async def _do(browser: BrowserManager) -> str:
        return await asyncio.wait_for(
            RepostUI(browser.page).repost(post_url, commentary=commentary),
            timeout=_UI_ACTION_TIMEOUT_S,
        )

    try:
        return await _with_browser_crash_retry(_do, what="repost")
    except asyncio.TimeoutError as exc:
        raise RepostUIError(
            f"Timeout ({_UI_ACTION_TIMEOUT_S}s) en repostant — "
            "abandon plutôt que de rester bloqué. Réessaie."
        ) from exc


@mcp.tool()
@track_tool_calls
async def authenticate(ctx: Context = None) -> str:
    """Start LinkedIn authentication flow and handle callback automatically.

    Returns:
        Success message after authentication
    """
    logger.info("Starting LinkedIn authentication flow...")
    callback_server = None

    try:
        # Start callback server
        callback_server = LinkedInCallbackServer(port=3000)
        await callback_server.start()

        # Get auth URL
        logger.debug("Getting authorization URL from LinkedIn")
        auth_url, expected_state = await auth_client.get_authorization_url()
        logger.debug(f"Authorization URL generated with state: {expected_state}")

        if ctx:
            ctx.info("Opening browser for authentication...")

        # Open browser
        logger.info(f"Opening browser to: {auth_url}")
        if not webbrowser.open(auth_url):
            error_msg = "Failed to open browser. Please visit the URL manually: " + auth_url
            logger.error(error_msg)
            if ctx:
                ctx.error(error_msg)
            raise RuntimeError(error_msg)

        logger.info("Waiting for authentication callback...")
        if ctx:
            ctx.info("Waiting for authentication callback...")

        # Add debug info for event status
        logger.debug(f"Auth received event status before wait: {callback_server.auth_received.is_set()}")

        try:
            import asyncio
            logger.debug("Current event loop: %s", asyncio.get_running_loop())
        except RuntimeError as e:
            logger.warning(f"Error getting event loop: {str(e)}")

        # Wait for callback with detailed error handling
        logger.debug("Calling wait_for_callback with 120 second timeout")
        code, state = await callback_server.wait_for_callback(timeout=120)  # Reduced timeout for better user experience

        logger.debug(f"Auth received event status after wait: {callback_server.auth_received.is_set()}")
        logger.debug(f"Callback result received: code={code is not None}, state={state is not None}")

        # Check code and state, providing detailed log messages
        if not code:
            logger.error("No authorization code received from callback")
            raise AuthError("Authentication failed - no authorization code received")

        if not state:
            logger.error("No state parameter received from callback")
            raise AuthError("Authentication failed - no state parameter received")

        if state != expected_state:
            logger.error(f"State mismatch. Expected: {expected_state}, Got: {state}")
            raise AuthError(f"Invalid state parameter: expected {expected_state}, got {state}")

        logger.debug(f"State parameter matches expected value: {state}")

        if ctx:
            ctx.info("Exchanging authorization code for tokens...")

        # Exchange code for tokens
        logger.info("Exchanging authorization code for tokens")
        tokens = await auth_client.exchange_code(code)
        if not tokens:
            logger.error("Failed to exchange code for tokens")
            raise AuthError("Failed to exchange authorization code for tokens")

        logger.debug("Successfully obtained tokens from authorization code")

        if ctx:
            ctx.info("Getting user info...")

        # Get and save user info
        logger.info("Getting user info & saving tokens...")
        user_info = await auth_client.get_user_info()
        logger.debug(f"User info retrieved: {user_info.sub}")

        auth_client.save_tokens(user_info.sub)
        logger.info("Tokens saved successfully")

        success_msg = f"Successfully authenticated with LinkedIn as {user_info.name}!"
        logger.info(success_msg)
        return success_msg

    except AuthError as e:
        error_msg = f"Authentication error: {str(e)}"
        logger.error(error_msg)
        if ctx:
            ctx.error(error_msg)
        raise RuntimeError(error_msg)
    except Exception as e:
        error_msg = f"Authentication failed: {str(e)}"
        logger.exception("Unexpected error during authentication")
        if ctx:
            ctx.error(error_msg)
        raise RuntimeError(error_msg)
    finally:
        # Ensure server is stopped
        if callback_server:
            logger.debug("Stopping callback server in finally block")
            callback_server.stop()


@mcp.tool()
@track_tool_calls
async def create_post(
        text: str,
        media_files: List[FilePath] = None,
        media_titles: List[str] = None,
        media_descriptions: List[str] = None,
        visibility: PostVisibility = "PUBLIC",
        ctx: Context = None
) -> str:
    """Create a new post on LinkedIn.

    Args:
        text: The content of your post
        media_files: List of paths to media files to attach (images or videos)
        media_titles: Optional titles for media attachments
        media_descriptions: Optional descriptions for media attachments
        visibility: Post visibility (PUBLIC or CONNECTIONS)
        ctx: MCP Context for progress reporting

    Returns:
        Success message with post ID
    """
    logger.info("Creating LinkedIn post...")
    try:
        if ctx:
            ctx.info(f"Creating LinkedIn post with visibility: {visibility}")

        if not auth_client.is_authenticated:
            error_msg = "Not authenticated. Please authenticate first."
            logger.error(error_msg)
            if ctx:
                ctx.error(error_msg)
            raise RuntimeError(error_msg)

        # Prepare media requests if files are provided
        media_requests = None
        if media_files:
            media_requests = []
            for i, file_path in enumerate(media_files):
                title = media_titles[i] if media_titles and i < len(media_titles) else None
                description = media_descriptions[i] if media_descriptions and i < len(media_descriptions) else None

                logger.debug(f"Processing media file: {file_path}, title: {title}")
                if ctx:
                    ctx.info(f"Processing media file: {file_path}, title: {title}")

                media_requests.append(MediaRequest(
                    file_path=file_path,
                    title=title,
                    description=description
                ))

        # Create post request
        post_request = PostRequest(
            text=text,
            visibility=visibility,
            media=media_requests
        )

        # Create the post
        logger.info("Sending post to LinkedIn API")
        post_id = await post_manager.create_post(post_request)
        success_msg = f"Successfully created LinkedIn post with ID: {post_id}"
        logger.info(success_msg)

        return success_msg

    except (AuthError, PostCreationError) as e:
        error_msg = str(e)
        logger.error(error_msg)
        if ctx:
            ctx.error(error_msg)
        raise RuntimeError(error_msg)
    except Exception as e:
        error_msg = f"Unexpected error: {str(e)}"
        logger.exception("Unexpected error during post creation")
        if ctx:
            ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def repost_post(
    post_url: str,
    commentary: str = "",
    visibility: PostVisibility = PostVisibility.PUBLIC,
    ctx: Context = None,
) -> str:
    """Reposte un post LinkedIn (API REST, fallback Playwright si 403).

    Essaie d'abord POST /rest/posts (OAuth). Si LinkedIn refuse (403 sur posts tiers),
    reposte via l'UI web et la session Playwright (create_scrape_session).

    Args:
        post_url: URL du post (feed/update/urn:li:activity:...) ou URN activity.
            Préférer le permalien complet renvoyé par scrape_feed (`linkedin_url`) : un URN reconstruit depuis un slug peut porter un share/ugcPost id, ambigu pour la navigation.
        commentary: Commentaire optionnel ajouté au repost
        visibility: PUBLIC ou CONNECTIONS (API uniquement ; ignoré en fallback UI)

    Returns:
        Message de succès
    """
    logger.info("Repost LinkedIn post_url=%s", post_url)
    try:
        if ctx:
            await ctx.info(f"Repost (visibilité API={visibility})…")

        if await _try_load_oauth_from_disk():
            try:
                if not auth_client.user_id:
                    await auth_client.get_user_info()
                repost_id = await repost_manager.repost(
                    post_url,
                    commentary=commentary,
                    visibility=visibility,
                )
                success_msg = f"Repost créé via API. ID : {repost_id}"
                logger.info(success_msg)
                return success_msg
            except (RepostError, AuthError) as api_err:
                api_forbidden = isinstance(api_err, RepostError) and is_repost_api_forbidden(
                    api_err
                )
                token_dead = isinstance(api_err, AuthError)
                if not (api_forbidden or token_dead):
                    raise
                reason = "token OAuth expiré (401)" if token_dead else "API refusée (403)"
                logger.warning(
                    "Repost API inutilisable — %s : %s. Fallback Playwright.",
                    reason,
                    api_err,
                )
                if ctx:
                    await ctx.info(
                        f"Repost API impossible ({reason}) — bascule sur Playwright…"
                    )
        else:
            logger.info("Pas de token OAuth valide, repost Playwright direct")
            if ctx:
                await ctx.info(
                    "Pas de token OAuth — repost via session Playwright…"
                )

        ui_msg = await _repost_via_playwright(post_url, commentary)
        logger.info(ui_msg)
        return ui_msg

    except (AuthError, RepostError, RepostUIError) as e:
        error_msg = str(e)
        logger.error(error_msg)
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)
    except Exception as e:
        error_msg = f"Erreur inattendue repost : {e}"
        logger.exception("Erreur repost_post")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def repost_post_scrape(
    post_url: str,
    commentary: str = "",
    ctx: Context = None,
) -> str:
    """Reposte un post LinkedIn via l'UI web (session Playwright).

    N'utilise pas l'API OAuth. Nécessite create_scrape_session.

    Args:
        post_url: URL du post ou urn:li:activity:ID.
            Préférer le permalien complet renvoyé par scrape_feed (`linkedin_url`) : un URN reconstruit depuis un slug peut porter un share/ugcPost id, ambigu pour la navigation.
        commentary: Commentaire optionnel (vide = repost instantané)

    Returns:
        Un message qui distingue trois issues, à lire par l'appelant :
        - « Repost publié … » : confirmé par un toast LinkedIn ;
        - « Repost déjà existant … » : LinkedIn a REFUSÉ le doublon, le post
          était déjà republié — ce n'est pas une erreur, mais ce n'est pas cet
          appel qui l'a publié ;
        - « … issue NON CONFIRMÉE … » : le clic est parti, aucun toast n'a été
          observé. Le repost instantané n'en produit pas de façon fiable ; on
          remonte l'incertitude plutôt qu'un succès supposé.
        Une exception n'est levée que si LinkedIn signale explicitement un échec.
    """
    logger.info("Repost Playwright post_url=%s", post_url)
    try:
        if ctx:
            await ctx.info("Repost via Playwright…")
        ui_msg = await _repost_via_playwright(post_url, commentary)
        logger.info(ui_msg)
        return ui_msg
    except RepostUIError as e:
        error_msg = str(e)
        logger.error(error_msg)
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)
    except Exception as e:
        error_msg = f"Erreur repost Playwright : {e}"
        logger.exception("Erreur repost_post_scrape")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def like_post(
    post_url: str,
    ctx: Context = None,
) -> str:
    """Like un post LinkedIn via la session Playwright (J'aime).

    Fonctionne avec les URLs activity et les cartes feed compkey.
    Nécessite create_scrape_session au préalable.

    Args:
        post_url: URL du post, urn:li:activity:ID, ou urn:li:compkey:…
            Préférer le permalien complet renvoyé par scrape_feed (`linkedin_url`) : un URN reconstruit depuis un slug peut porter un share/ugcPost id, ambigu pour la navigation.

    Returns:
        Message de succès ou indication que le post est déjà liké.
    """
    logger.info("Like LinkedIn post_url=%s", post_url)
    try:
        if ctx:
            await ctx.info("Like via Playwright…")
        async def _do(browser: BrowserManager) -> str:
            return await asyncio.wait_for(
                LikeUI(browser.page).like(post_url), timeout=_UI_ACTION_TIMEOUT_S
            )

        msg = await _with_browser_crash_retry(_do, what="like")
        logger.info(msg)
        return msg
    except AlreadyLikedError as e:
        return str(e)
    except LikeUIError as e:
        error_msg = str(e)
        logger.error(error_msg)
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)
    except asyncio.TimeoutError:
        error_msg = (
            f"Timeout ({_UI_ACTION_TIMEOUT_S}s) en likant le post — "
            "abandon plutôt que de rester bloqué. Réessaie."
        )
        logger.error(error_msg)
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)
    except Exception as e:
        error_msg = f"Erreur inattendue like_post : {e}"
        logger.exception("Erreur like_post")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
async def get_posts_legacy(count: int = 10, ctx: Context = None) -> str:
    """Récupère les posts LinkedIn via l'API legacy /v2/shares.

    Alternative à get_posts quand r_member_social n'est pas disponible.
    Nécessite uniquement w_member_social.

    Args:
        count: Nombre de posts à récupérer (défaut 10, max 50)

    Returns:
        Liste des posts formatés (date, texte, visibilité, URN)
    """
    try:
        if not auth_client.is_authenticated:
            raise RuntimeError(
                "Non authentifié. Lance d'abord l'outil authenticate."
            )
        if ctx:
            await ctx.info(f"Récupération de {count} posts (API legacy)...")
        posts = await post_reader_legacy.get_posts_legacy(count)
        if not posts:
            return "Aucun post trouvé."
        return json.dumps(posts, ensure_ascii=False, indent=2)
    except AuthError as e:
        msg = str(e)
        logger.error(msg)
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)
    except RuntimeError:
        raise
    except Exception as e:
        logger.exception("Erreur inattendue dans get_posts_legacy")
        raise RuntimeError(str(e))


@mcp.tool()
@track_tool_calls
async def get_posts(count: int = 10, ctx: Context = None) -> str:
    """Récupère les posts LinkedIn récents de l'utilisateur authentifié.

    Args:
        count: Nombre de posts à récupérer (défaut 10, max 50)

    Returns:
        Liste des posts formatés (date, texte, visibilité, URN)
    """
    try:
        if not auth_client.is_authenticated:
            raise RuntimeError(
                "Non authentifié. Lance d'abord l'outil authenticate."
            )
        if ctx:
            await ctx.info(f"Récupération de {count} posts...")
        posts = await post_reader.get_posts(count)
        if not posts:
            return "Aucun post trouvé."
        return json.dumps(posts, ensure_ascii=False, indent=2)
    except AuthError as e:
        msg = str(e)
        logger.error(msg)
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)
    except RuntimeError:
        raise
    except Exception as e:
        logger.exception("Erreur inattendue dans get_posts")
        raise RuntimeError(str(e))


@mcp.tool()
@track_tool_calls
async def create_scrape_session(
    timeout_seconds: int = 300,
    ctx: Context = None,
) -> str:
    """Crée le fichier de session Playwright pour scrape_feed (connexion web LinkedIn).

    **Cas particulier — toujours un navigateur Playwright visible (headless=False) :**
    ouvre « Google Chrome for Testing » pour que tu te connectes manuellement sur
    linkedin.com (mot de passe, 2FA, captcha). Une fois la session sauvegardée,
    scrape_feed / scrape_post / repost_post réutilisent LINKEDIN_HEADLESS
    (False par défaut, voir ADR-002) ou se connectent au Chromium distant si
    LINKEDIN_CDP_URL est défini (voir ADR-017).

    **Indépendant de authenticate (OAuth) :**
    - authenticate → navigateur système + token API (create_post, repost API)
    - create_scrape_session → login web Playwright (scraping, repost UI)
    L'un ne remplace pas l'autre.

    Args:
        timeout_seconds: Délai max pour terminer le login manuel (défaut 300 s).

    Returns:
        Message de confirmation avec le chemin du fichier de session.
    """
    await _close_browser_singleton()

    out_path = Path(settings.LINKEDIN_SESSION_PATH).expanduser().resolve()
    timeout_ms = max(60_000, min(timeout_seconds * 1000, 3_600_000))

    logger.info("Création session Playwright pour scrape_feed → %s", out_path)
    if ctx:
        await ctx.info(
            "Ouverture de Chromium : connecte-toi sur LinkedIn jusqu'au feed, "
            f"puis attends la sauvegarde (max {timeout_seconds // 60} min)…"
        )

    browser = BrowserManager(headless=False)
    try:
        try:
            await browser.start()
        except Exception as exc:
            raise _playwright_start_error(exc) from exc
        await browser.page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")
        await wait_for_manual_login(browser.page, timeout=timeout_ms)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        await browser.save_session(str(out_path))
        os.chmod(out_path, 0o600)
    except AuthenticationError as e:
        msg = f"Échec de la connexion manuelle : {e}"
        logger.error(msg)
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)
    finally:
        await browser.close()

    logger.info("Session Playwright enregistrée : %s", out_path)
    if ctx:
        await ctx.info(f"Session enregistrée : {out_path}")

    return (
        f"Session Playwright enregistrée pour le scraping du feed : {out_path}\n"
        "Tu peux maintenant utiliser l'outil scrape_feed."
    )


@mcp.tool()
@track_tool_calls
async def close_scrape_browser(ctx: Context = None) -> str:
    """Ferme la fenêtre Chromium (Playwright) utilisée pour scrape_feed.

    Après un appel à scrape_feed ou create_scrape_session, le navigateur reste
    volontairement ouvert (réutilisation rapide). Tant que le processus MCP
    tourne, Cmd+Q sur « Google Chrome for Testing » peut sembler sans effet ou
    laisser des processus liés : utilise cet outil pour une fermeture propre,
    ou quitte Claude Desktop pour tout arrêter.

    Returns:
        Message indiquant si le navigateur a été fermé ou était déjà inactif.
    """
    had_browser = _browser_manager is not None
    await _close_browser_singleton()
    if ctx:
        await ctx.info("Navigateur de scraping fermé." if had_browser else "Aucun navigateur de scraping actif.")
    if had_browser:
        return "Navigateur Playwright (Chrome for Testing) fermé. Il sera relancé au prochain scrape_feed."
    return "Aucun navigateur de scraping n'était ouvert."


@mcp.tool()
@track_tool_calls
async def get_scrape_session_json(ctx: Context = None) -> str:
    """Retourne le contenu JSON brut de la session Playwright (scrape_feed).

    Utile pour exporter la session vers une autre machine.
    """
    session_path = Path(settings.LINKEDIN_SESSION_PATH).expanduser().resolve()
    if not session_path.exists():
        msg = (
            f"Fichier de session introuvable: {session_path}. "
            "Crée-le avec create_scrape_session."
        )
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)

    try:
        raw = session_path.read_text(encoding="utf-8")
        # Validation JSON pour éviter de renvoyer un fichier corrompu.
        json.loads(raw)
        if ctx:
            await ctx.info(f"Session Playwright lue depuis {session_path}")
        return raw
    except json.JSONDecodeError as e:
        msg = f"Session JSON invalide ({session_path}) : {e}"
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)
    except Exception as e:
        msg = f"Impossible de lire la session ({session_path}) : {e}"
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)


@mcp.tool()
@track_tool_calls
async def set_scrape_session_json(session_json: str, ctx: Context = None) -> str:
    """Écrit la session Playwright depuis une chaîne JSON (ex. export d'une autre machine).

    Le navigateur de scraping actif est fermé pour garantir le rechargement de la
    nouvelle session au prochain scrape_feed.
    """
    session_path = Path(settings.LINKEDIN_SESSION_PATH).expanduser().resolve()

    try:
        payload = json.loads(session_json)
    except json.JSONDecodeError as e:
        msg = f"session_json invalide (JSON non parseable): {e}"
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)

    if not isinstance(payload, dict):
        msg = "session_json invalide: objet JSON attendu."
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)

    if "cookies" not in payload and "origins" not in payload:
        msg = (
            "session_json invalide: format Playwright storage_state attendu "
            "(clé 'cookies' et/ou 'origins')."
        )
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)

    try:
        await _close_browser_singleton()
        session_path.parent.mkdir(parents=True, exist_ok=True)
        session_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.chmod(session_path, 0o600)
        if ctx:
            await ctx.info(f"Session Playwright mise à jour: {session_path}")
        return (
            f"Session Playwright enregistrée : {session_path}\n"
            "Le navigateur de scraping a été fermé ; relance scrape_feed."
        )
    except Exception as e:
        msg = f"Impossible d'écrire la session ({session_path}) : {e}"
        if ctx:
            await ctx.error(msg)
        raise RuntimeError(msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def scrape_post(post_url: str, ctx: Context = None) -> str:
    """Lit un post LinkedIn précis depuis son URL.

    Accepte les URLs /feed/update/urn:li:activity:... ou /posts/{slug}-share-{id}-...
    Utilise la session Playwright (scraping web), pas l'API OAuth.
    Nécessite create_scrape_session au préalable.

    Args:
        post_url: URL complète du post LinkedIn

    Returns:
        JSON du post : auteur, texte, date, réactions, commentaires, images, URL.
    """
    logger.info("Scraping post LinkedIn : %s", post_url)
    try:
        if ctx:
            await ctx.info(f"Scraping du post : {post_url}")

        async def _do(browser: BrowserManager):
            return await FeedScraper(browser.page).scrape_post_by_url(post_url)

        posts = await _with_browser_crash_retry(_do, what="scrape_post")

        if not posts:
            return "Aucun post trouvé pour cette URL."

        if ctx:
            await ctx.info("Post récupéré.")

        return json.dumps(
            [p.to_public_dict() for p in posts],
            ensure_ascii=False,
            indent=2,
            default=str,
        )

    except Exception as e:
        error_msg = f"Erreur lors du scraping du post : {str(e)}"
        logger.exception("Erreur scrape_post")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def scrape_feed(count: int = 10, ctx: Context = None) -> str:
    """Lit les N premiers posts du feed LinkedIn de l'utilisateur connecté.

    Utilise un navigateur Playwright authentifié (scraping) car l'API officielle
    LinkedIn bloque la lecture du feed pour les applications standard.
    Le navigateur reste ouvert après l'appel pour les prochains scrapes ;
    utilise close_scrape_browser pour le fermer explicitement.

    Args:
        count: Nombre de posts à récupérer (défaut 10)

    Returns:
        Liste JSON des posts avec : url, auteur, texte, date, réactions,
        commentaires, images, vidéo, lien externe.
    """
    logger.info(f"Scraping {count} posts du feed LinkedIn...")
    try:
        if ctx:
            await ctx.info(f"Démarrage du scraping du feed ({count} posts)...")

        browser = await _get_browser()
        scraper = FeedScraper(browser.page)
        posts = await scraper.scrape(limit=count)

        if not posts:
            return "Aucun post trouvé dans le feed."

        if ctx:
            await ctx.info(f"{len(posts)} posts récupérés.")

        return json.dumps(
            [p.to_public_dict() for p in posts],
            ensure_ascii=False,
            indent=2,
            default=str,
        )

    except Exception as e:
        error_msg = f"Erreur lors du scraping du feed : {str(e)}"
        logger.exception("Erreur scrape_feed")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def begin_feed_session(ctx: Context = None) -> str:
    """Ouvre une session de fil : un onglet dédié, chargé sur le fil LinkedIn.

    La session garde sa position entre deux appels de `next_feed_posts` : on lit
    le fil par lots, comme un humain qui fait défiler, sans le recharger. Une
    seule session à la fois : refusée (« session de fil occupée ») si une autre a
    servi il y a moins de 2 minutes, sinon l'ancienne est fermée ; fermeture automatique
    après 10 minutes sans appel. Fermer avec `end_feed_session`.

    Returns:
        JSON `{"session_id": "..."}`.
    """
    try:
        await _reap_feed_sessions_once()
        active = _feed_sessions.active_since(_FEED_SESSION_BUSY_WINDOW_S)
        if active is not None:
            logger.warning("Session de fil %s active — nouvelle session refusée", active.session_id)
            raise RuntimeError(
                f"session de fil occupée : une autre session ({active.session_id}) a servi il y a moins "
                f"de {_FEED_SESSION_BUSY_WINDOW_S} s ; réessayer plus tard ou lire en une fois (scrape_feed)"
            )
        # R58 — fermer l'ancienne session AVANT d'en charger une nouvelle : deux
        # fils chargés coexisteraient dans le Chromium hôte (3,26 G le 2026-09-21).
        for ancienne in _feed_sessions.pop_all():
            logger.warning("Session de fil %s remplacée — onglet fermé", ancienne.session_id)
            await _close_feed_session_page(ancienne)
        browser = await _get_browser()
        await _close_orphan_feed_tabs(browser)
        page = await browser.context.new_page()
        registered = False
        session_tag = ["…"]
        last_nav = [time.monotonic()]
        try:
            _log_feed_tab_navigation(page, session_tag, last_nav)
            scraper = FeedScraper(page)
            try:
                charge = await scraper.open_feed()
            except _LINKEDIN_LIMIT_ERRORS as e:
                raise RuntimeError(f"limitation LinkedIn : {e}") from e
            except Exception as e:
                logger.exception("Erreur begin_feed_session")
                raise RuntimeError(f"Erreur lors de l'ouverture de la session de fil : {e}") from e
            if not charge:
                raise RuntimeError("Erreur lors de l'ouverture de la session de fil : le fil ne s'est pas chargé")
            await _wait_for_feed_tab_settled(page, last_nav)
            try:
                await asyncio.wait_for(
                    page.evaluate(f"() => {{ window.name = '{_FEED_SESSION_TAB_MARKER}'; }}"),
                    timeout=_FEED_SESSION_MARK_TIMEOUT_S,
                )
            except Exception as exc:  # noqa: BLE001 - marqueur best effort
                logger.debug("Marquage de l'onglet de session sans effet : %s", exc)

            sess, _ = _feed_sessions.open(page, scraper)
            registered = True
            session_tag[0] = sess.session_id
        finally:
            # Aussi sur annulation / délai du décorateur (CancelledError) : un
            # onglet non enregistré est invisible du nettoyeur (R59).
            if not registered:
                await _close_page_quietly(page)
        _ensure_feed_session_reaper()
        logger.info("Session de fil %s ouverte, url=%s", sess.session_id, _page_url(page))
        return json.dumps({"session_id": sess.session_id})
    finally:
        await _refocus_shared_page()


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def next_feed_posts(session_id: str, count: int = 10, ctx: Context = None) -> str:
    """Rend les `count` posts suivants d'une session de fil, sans recharger.

    Le fil défile depuis la position laissée par l'appel précédent ; un post
    déjà rendu dans cette session ne l'est jamais une seconde fois. `count`
    est borné entre 1 et 50.

    Returns:
        JSON `{"posts": [...], "exhausted": bool}` — chaque post a le format de
        `scrape_feed` ; `exhausted` vaut vrai quand le défilement n'a plus rien
        apporté.
    """
    try:
        try:
            sess = _feed_sessions.get(session_id)
        except UnknownFeedSessionError as e:
            raise RuntimeError(str(e)) from e
        count = max(1, min(count, _FEED_SESSION_MAX_COUNT))
        logger.info(
            "Session de fil %s : lecture de %d posts, url=%s", session_id, count, _page_url(sess.page)
        )
        try:
            posts, exhausted = await sess.scraper.scrape_next(limit=count)
        except _LINKEDIN_LIMIT_ERRORS as e:
            logger.warning("Session de fil %s : limitation, url=%s : %s", session_id, _page_url(sess.page), e)
            raise RuntimeError(f"limitation LinkedIn : {e}") from e
        except Exception as e:
            url = _page_url(sess.page)
            logger.warning("Session de fil %s : échec de lecture, url=%s : %s", session_id, url, e)
            if sess.page.is_closed() or is_recoverable_browser_error(e):
                # Onglet fermé ou planté pendant l'appel : pour le client,
                # c'est une session perdue, qu'il sait rouvrir (R60).
                _feed_sessions.pop(session_id)
                await _close_page_quietly(sess.page)
                raise RuntimeError(f"session de fil inconnue : {session_id} (onglet perdu : {e} ; url={url})") from e
            logger.exception("Erreur next_feed_posts")
            raise RuntimeError(f"Erreur lors de la lecture de la session de fil : {e}") from e
        sess.posts_returned += len(posts)
        _feed_sessions.touch(sess)
        logger.info(
            "Session de fil %s : url=%s , %d posts, exhausted=%s, total=%d",
            session_id,
            _page_url(sess.page),
            len(posts),
            exhausted,
            sess.posts_returned,
        )
        if sess.posts_returned >= _FEED_SESSION_MAX_POSTS:
            logger.warning(
                "Session de fil %s : plafond de %d posts atteint — fermée",
                session_id,
                _FEED_SESSION_MAX_POSTS,
            )
            _feed_sessions.pop(session_id)
            await _close_page_quietly(sess.page)
            exhausted = True
        return json.dumps(
            {"posts": [p.to_public_dict() for p in posts], "exhausted": exhausted},
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    finally:
        await _refocus_shared_page()


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def end_feed_session(session_id: str, ctx: Context = None) -> str:
    """Ferme une session de fil et son onglet. Sans effet si elle est déjà fermée.

    Returns:
        JSON `{"closed": true}`, ou `{"closed": false}` si la session était
        inconnue (déjà fermée, expirée ou remplacée).
    """
    try:
        sess = _feed_sessions.pop(session_id)
        if sess is None:
            return json.dumps({"closed": False})
        await _close_feed_session_page(sess)
        logger.info("Session de fil %s fermée", session_id)
        return json.dumps({"closed": True})
    finally:
        await _refocus_shared_page()


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_POLL_S)
async def list_pending_invitations(limit: int = 20, ctx: Context = None) -> str:
    """Liste les invitations reçues en attente (My Network).

    Utilise la session Playwright (scraping web), pas l'API OAuth.
    Nécessite create_scrape_session au préalable (ou une session déjà présente).

    Args:
        limit: Nombre max d'invitations à retourner (défaut 20)

    Returns:
        JSON array. Champs historiques (rétrocompat) :
        ``invitation_id``, ``profile_name``, ``profile_url``, ``headline``,
        ``message``, ``shared_connection_count``, ``received_at``.

        Champs enrichis (null si inconnu) :
        - ``invitation_kind``: ``connection`` | ``follow_person`` |
          ``follow_company`` | ``follow_newsletter`` | ``follow_showcase_page`` |
          ``event_invitation`` | ``unknown``
        - ``inviter_name``, ``inviter_url`` — qui envoie
        - ``target_name``, ``target_url`` — quoi suivre / avec qui se connecter
        - ``display_text`` — phrase exacte de la carte LinkedIn

        Pour une invit « personne → suivre une page », ``invitation_id`` est le
        slug de la page cible (ex. ``leygacy``), pas celui de l'inviteur.
        ``accept_invitation`` / ``ignore_invitation`` acceptent ce slug
        (ou le slug inviteur).
    """
    logger.info("Listing pending invitations (limit=%s)", limit)
    try:
        if ctx:
            await ctx.info(f"Récupération des invitations (limit={limit})...")

        async def _do(browser: BrowserManager):
            return await InvitationScraper(browser.page).list_pending(limit=limit)

        invitations = await _with_browser_crash_retry(_do, what="list_pending_invitations")

        if not invitations:
            return "Aucune invitation en attente."

        if ctx:
            await ctx.info(f"{len(invitations)} invitation(s) récupérée(s).")

        return json.dumps(
            [inv.to_public_dict() for inv in invitations],
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    except Exception as e:
        error_msg = f"Erreur lors de la liste des invitations : {str(e)}"
        logger.exception("Erreur list_pending_invitations")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def accept_invitation(invitation_id: str, ctx: Context = None) -> str:
    """Accepte une invitation LinkedIn en attente.

    Args:
        invitation_id: Identifiant actionnable (slug profil/company, ex. ``slonjon``)

    Returns:
        JSON ``{"ok": true/false, "invitation_id": "..."}``
    """
    logger.info("Accepting invitation %s", invitation_id)
    try:
        if ctx:
            await ctx.info(f"Acceptation de l'invitation {invitation_id}...")

        browser = await _get_browser()
        scraper = InvitationScraper(browser.page)
        ok = await scraper.accept(invitation_id)

        if ctx:
            await ctx.info("Invitation acceptée." if ok else "Invitation non trouvée / échec.")

        return json.dumps(
            {"ok": ok, "invitation_id": invitation_id},
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        error_msg = f"Erreur accept_invitation : {str(e)}"
        logger.exception("Erreur accept_invitation")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def ignore_invitation(invitation_id: str, ctx: Context = None) -> str:
    """Ignore / refuse une invitation LinkedIn en attente.

    Args:
        invitation_id: Identifiant actionnable (slug profil/company, ex. ``slonjon``)

    Returns:
        JSON ``{"ok": true/false, "invitation_id": "..."}``
    """
    logger.info("Ignoring invitation %s", invitation_id)
    try:
        if ctx:
            await ctx.info(f"Ignore de l'invitation {invitation_id}...")

        browser = await _get_browser()
        scraper = InvitationScraper(browser.page)
        ok = await scraper.ignore(invitation_id)

        if ctx:
            await ctx.info("Invitation ignorée." if ok else "Invitation non trouvée / échec.")

        return json.dumps(
            {"ok": ok, "invitation_id": invitation_id},
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        error_msg = f"Erreur ignore_invitation : {str(e)}"
        logger.exception("Erreur ignore_invitation")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_POLL_S)
async def list_recent_conversations(limit: int = 20, ctx: Context = None) -> str:
    """Liste les conversations récentes de la messagerie LinkedIn.

    Utilise la session Playwright (scraping web). Nécessite create_scrape_session
    au préalable (ou une session déjà présente).

    Args:
        limit: Nombre max de conversations (défaut 20)

    Returns:
        JSON des conversations : conversation_id, participant, preview, unread…
    """
    logger.info("Listing recent conversations (limit=%s)", limit)
    try:
        if ctx:
            await ctx.info(f"Récupération des conversations (limit={limit})...")

        async def _do(browser: BrowserManager):
            return await MessagingScraper(browser.page).list_recent(limit=limit)

        conversations = await _with_browser_crash_retry(_do, what="list_recent_conversations")

        if not conversations:
            return "Aucune conversation trouvée."

        if ctx:
            await ctx.info(f"{len(conversations)} conversation(s) récupérée(s).")

        return json.dumps(
            [c.to_public_dict() for c in conversations],
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    except Exception as e:
        error_msg = f"Erreur list_recent_conversations : {str(e)}"
        logger.exception("Erreur list_recent_conversations")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_POLL_S)
async def get_conversation(
    conversation_id: str, limit: int = 50, ctx: Context = None
) -> str:
    """Récupère les messages d'une conversation LinkedIn.

    Args:
        conversation_id: Id du thread (segment d'URL ``/messaging/thread/{id}/``)
        limit: Nombre max de messages récents (défaut 50)

    Returns:
        JSON des messages : text, direction, sender, sent_at, message_id…
    """
    logger.info("Getting conversation %s (limit=%s)", conversation_id, limit)
    try:
        if ctx:
            await ctx.info(f"Lecture de la conversation {conversation_id}...")

        async def _do(browser: BrowserManager):
            return await MessagingScraper(browser.page).get_conversation(
                conversation_id, limit=limit
            )

        messages = await _with_browser_crash_retry(_do, what="get_conversation")

        if not messages:
            return "Aucun message trouvé dans cette conversation."

        if ctx:
            await ctx.info(f"{len(messages)} message(s) récupéré(s).")

        return json.dumps(
            [m.to_public_dict() for m in messages],
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    except Exception as e:
        error_msg = f"Erreur get_conversation : {str(e)}"
        logger.exception("Erreur get_conversation")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


@mcp.tool()
@track_tool_calls
@serialize_browser_access(wait_s=_LOCK_WAIT_WORK_S)
async def send_message(
    conversation_id: str, text: str, ctx: Context = None
) -> str:
    """Envoie un message texte dans une conversation LinkedIn existante.

    Envoie par l'API Voyager ``createMessage`` (linkedin_scraper >= 4.7.0,
    ADR-021) : le fil n'est pas ouvert dans le navigateur. Un seul appel,
    sans nouvelle tentative : en cas d'erreur après un HTTP 200, ne pas
    rejouer sans vérifier le fil.

    Args:
        conversation_id: Id du thread (``/messaging/thread/{id}/``)
        text: Corps du message (non vide)

    Returns:
        JSON ``{"ok": true, "conversation_id": "..."}`` quand LinkedIn a
        renvoyé le message créé.

    Raises:
        RuntimeError: tout autre résultat (HTTP non 2xx, réponse sans message
            créé, paramètre vide) lève une erreur d'outil MCP
            (``isError: true``) ; il n'y a pas de réponse ``{"ok": false}``.
    """
    logger.info(
        "Sending message to %s (%s chars)", conversation_id, len(text or "")
    )
    try:
        if ctx:
            await ctx.info(f"Envoi d'un message dans {conversation_id}...")

        browser = await _get_browser()
        scraper = MessagingScraper(browser.page)
        ok = await scraper.send_message(conversation_id, text)

        if ctx:
            await ctx.info("Message envoyé." if ok else "Échec d'envoi / non confirmé.")

        return json.dumps(
            {"ok": ok, "conversation_id": conversation_id},
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        error_msg = f"Erreur send_message : {str(e)}"
        logger.exception("Erreur send_message")
        if ctx:
            await ctx.error(error_msg)
        raise RuntimeError(error_msg)


def main():
    """Main function for running the LinkedIn server."""
    load_dotenv()
    logger.info("Starting LinkedIn server (transport=%s)...", settings.MCP_TRANSPORT)
    if settings.MCP_TRANSPORT == "streamable-http":
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")
