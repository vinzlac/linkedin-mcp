"""Journal de l'onglet partagé : ce que Playwright voit, et ce que Chromium a.

Diagnostic du 2026-12-22 : l'onglet « disparaît » quelques secondes après une
navigation (« Frame was detached », « Target page … has been closed ») alors que
Chromium n'enregistre aucun plantage. L'identifiant d'onglet relevé au démarrage
puis à la panne tranche : toujours présent, c'est Playwright qui l'a perdu ;
absent, c'est Chromium qui l'a fermé.

Tout est best effort : un diagnostic ne doit jamais faire échouer un outil.
"""
import asyncio
import itertools
import json
import logging
import re
import urllib.request

logger = logging.getLogger(__name__)

_CHROMIUM_TIMEOUT_S = 3
_URL_MAX_LENGTH = 200
_ID_LENGTH = 8


def _safe_url(url) -> str:
    """URL sans paramètres, ancre ni suite de /checkpoint/ : LinkedIn y met des jetons."""
    bare = str(url).split("?", 1)[0].split("#", 1)[0]
    return re.sub(r"(/checkpoint/).*", r"\1…", bare)[:_URL_MAX_LENGTH]


def _on(emitter, event: str, message: str, describe) -> None:
    def handler(*args) -> None:
        try:
            detail = describe(*args)
            if detail is not None:
                logger.info("Journal onglet : %s — %s", message, detail)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Journal onglet : %s illisible (%s)", event, exc)

    emitter.on(event, handler)


def _watch_page(page, name: str) -> None:
    def main_frame_url(frame):
        return _safe_url(frame.url) if frame is page.main_frame else None

    def page_url(*_):
        return _safe_url(page.url)

    _on(page, "framenavigated", f"{name}, navigation", main_frame_url)
    _on(page, "framedetached", f"{name}, cadre principal détaché", main_frame_url)
    _on(page, "crash", f"{name} planté", page_url)
    _on(page, "close", f"{name} fermé", page_url)


def watch(manager) -> None:
    """Journalise la vie de l'onglet partagé et des onglets ouverts ensuite."""
    numbers = itertools.count(1)

    def new_page(page):
        name = f"onglet n°{next(numbers)}"
        _watch_page(page, name)
        return f"{name}, {_safe_url(page.url)}"

    try:
        _watch_page(manager.page, "onglet partagé")
        _on(manager.context, "page", "nouvel onglet", new_page)
        _on(manager.browser, "disconnected", "navigateur déconnecté", lambda *_: "connexion CDP close")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Journal onglet indisponible : %s", exc)


async def _shared_tab_id(manager) -> str:
    session = await manager.context.new_cdp_session(manager.page)
    try:
        info = await session.send("Target.getTargetInfo")
        return info["targetInfo"]["targetId"][:_ID_LENGTH]
    finally:
        await session.detach()


async def log_shared_tab_id(manager) -> None:
    """Journalise l'identifiant Chromium de l'onglet partagé, à chercher dans les relevés."""
    try:
        tab_id = await asyncio.wait_for(_shared_tab_id(manager), timeout=_CHROMIUM_TIMEOUT_S)
        logger.info("Journal onglet : l'onglet partagé est %s", tab_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Journal onglet : identifiant illisible (%s)", exc)


def _chromium_tabs(cdp_url: str) -> list[str]:
    with urllib.request.urlopen(f"{cdp_url.rstrip('/')}/json/list", timeout=_CHROMIUM_TIMEOUT_S) as resp:
        targets = json.loads(resp.read().decode())
    return [f"{t['id'][:_ID_LENGTH]} {_safe_url(t['url'])}" for t in targets if t.get("type") == "page"]


async def log_chromium_tabs(cdp_url: str | None, when: str) -> None:
    """Journalise les onglets que Chromium déclare lui-même, avec leur identifiant."""
    if not cdp_url:
        return
    try:
        tabs = await asyncio.to_thread(_chromium_tabs, cdp_url)
        logger.info("Journal onglet : onglets de Chromium %s — %s", when, tabs)
    except Exception as exc:  # noqa: BLE001
        logger.info("Journal onglet : onglets de Chromium illisibles %s — %s", when, exc)
