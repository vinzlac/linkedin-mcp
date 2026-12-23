#!/usr/bin/env python3
"""Tests (sans navigateur) : les outils de lecture de linkedin-sync relancent le
navigateur et réessaient une fois quand l'onglet a été fermé sous leurs pieds.

Le 2026-12-02, list_pending_invitations est tombé quatre fois de suite (12:30,
13:30, 14:30, 20:30) sur « Target page, context or browser has been closed » :
la sonde de vivacité passait, puis l'onglet mourait pendant la navigation. Le
run de linkedin-sync s'arrêtait à cet outil, et LinkedinSyncStalled a fini par
se déclencher. Repost et like avaient déjà une relance + nouvel essai ; les
outils de lecture non.

Usage:
    uv run python test_read_tools_crash_retry.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from linkedin_mcp import server

server.settings.LINKEDIN_CDP_URL = ""  # jamais le vrai Chromium depuis un test

CLOSED = "Locator.text_content: Target page, context or browser has been closed"
# 2026-12-22 : lecture d'un post (ingestion par Hermes) et linkedin-sync, l'onglet restant
# inutilisable d'un appel à l'autre.
DETACHED = "Page.goto: Frame was detached"


class FakePage:
    url = "about:blank"

    def is_closed(self):
        return False


class FakeBrowserManager:
    def __init__(self, n):
        self.n = n
        self.page = FakePage()


class Harness:
    """Remplace _get_browser / _close_browser_singleton : chaque relance
    fournit un nouveau BrowserManager numéroté."""

    def __init__(self):
        self.launched = 0
        self.closed = 0
        self.current = None

    async def get_browser(self):
        if self.current is None:
            self.launched += 1
            self.current = FakeBrowserManager(self.launched)
        return self.current

    async def close(self):
        self.closed += 1
        self.current = None


def _scraper_failing_on_first_browser(method, result, error):
    """Classe de scraper dont `method` lève TargetClosed sur le navigateur n°1."""

    class FakeScraper:
        def __init__(self, page):
            self.page = page

    async def impl(self, *args, **kwargs):
        if harness.current.n == 1:
            raise RuntimeError(error)
        return result

    setattr(FakeScraper, method, impl)
    return FakeScraper


class Item:
    def to_public_dict(self):
        return {"id": "x"}


harness = None


def _run(tool, scraper_attr, method, error=CLOSED, **kwargs):
    global harness
    harness = Harness()
    saved = (
        server._get_browser,
        server._close_browser_singleton,
        getattr(server, scraper_attr),
        server._browser_initialized,
        server._browser_manager,
    )
    server._get_browser = harness.get_browser
    server._close_browser_singleton = harness.close
    setattr(server, scraper_attr, _scraper_failing_on_first_browser(method, [Item()], error))
    server._browser_initialized = False  # pas de garage d'onglet dans le test
    try:
        return asyncio.run(tool(**kwargs))
    finally:
        (
            server._get_browser,
            server._close_browser_singleton,
            scraper_cls,
            server._browser_initialized,
            server._browser_manager,
        ) = saved
        setattr(server, scraper_attr, scraper_cls)


def _assert_retried(out):
    assert '"id": "x"' in out, out
    assert harness.closed == 1, f"navigateur relancé {harness.closed} fois"
    assert harness.launched == 2, f"{harness.launched} navigateurs démarrés"


def test_list_pending_invitations_relaunches_and_retries_on_closed_page():
    _assert_retried(_run(server.list_pending_invitations, "InvitationScraper", "list_pending", limit=5))


def test_list_recent_conversations_relaunches_and_retries_on_closed_page():
    _assert_retried(_run(server.list_recent_conversations, "MessagingScraper", "list_recent", limit=5))


def test_get_conversation_relaunches_and_retries_on_closed_page():
    _assert_retried(
        _run(server.get_conversation, "MessagingScraper", "get_conversation", conversation_id="c1", limit=5)
    )


def test_scrape_post_relaunches_and_retries_on_closed_page():
    _assert_retried(_run(server.scrape_post, "FeedScraper", "scrape_post_by_url", post_url="u"))


def test_scrape_post_relaunches_and_retries_on_detached_frame():
    _assert_retried(_run(server.scrape_post, "FeedScraper", "scrape_post_by_url", error=DETACHED, post_url="u"))


def test_list_recent_conversations_retries_on_detached_frame():
    _assert_retried(_run(server.list_recent_conversations, "MessagingScraper", "list_recent", error=DETACHED, limit=5))


def test_scrape_post_does_not_retry_on_application_error():
    try:
        _run(server.scrape_post, "FeedScraper", "scrape_post_by_url", error="Post introuvable", post_url="u")
    except RuntimeError as exc:
        assert "Post introuvable" in str(exc), exc
    else:
        raise AssertionError("l'erreur applicative devait remonter")
    assert harness.closed == 0 and harness.launched == 1


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ✅ {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"  ❌ {name} : {exc!r}")
    sys.exit(1 if failed else 0)
