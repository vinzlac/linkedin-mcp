#!/usr/bin/env python3
"""Tests (sans navigateur) du journal de l'onglet partagé.

Depuis le 2026-12-22, l'onglet « disparaît » quelques secondes après une
navigation (« Frame was detached »), sans trace côté Chromium. Le journal doit
dire ce que Playwright a vu, et si Chromium, lui, a encore l'onglet.

Usage:
    uv run python test_tab_journal.py
"""
import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(__file__))

from linkedin_mcp import server
from linkedin_mcp.linkedin import tab_journal


class Emitter:
    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def emit(self, event, *args):
        for handler in self.handlers.get(event, []):
            handler(*args)


class Frame:
    def __init__(self, url):
        self.url = url


class Page(Emitter):
    def __init__(self, url="about:blank"):
        super().__init__()
        self.main_frame = Frame(url)

    @property
    def url(self):
        return self.main_frame.url


class Manager:
    def __init__(self, page):
        self.page = page
        self.context = Emitter()
        self.browser = Emitter()


class Logs:
    """Capture les messages du journal."""

    def __enter__(self):
        self.lines = []
        self.saved = tab_journal.logger.info
        tab_journal.logger.info = lambda msg, *args: self.lines.append(msg % args)
        return self.lines

    def __exit__(self, *exc):
        tab_journal.logger.info = self.saved


def test_events_of_the_shared_tab_are_logged():
    manager = Manager(Page("https://www.linkedin.com/feed/"))
    with Logs() as lines:
        tab_journal.watch(manager)
        manager.page.emit("framenavigated", manager.page.main_frame)
        manager.page.emit("framedetached", manager.page.main_frame)
        manager.page.emit("crash", manager.page)
        manager.page.emit("close", manager.page)
        manager.browser.emit("disconnected", manager.browser)
    text = "\n".join(lines)
    for expected in ("navigation", "cadre principal détaché", "planté", "fermé", "déconnecté"):
        assert expected in text, (expected, lines)


def test_sub_frames_are_ignored():
    manager = Manager(Page())
    with Logs() as lines:
        tab_journal.watch(manager)
        manager.page.emit("framenavigated", Frame("https://ads.example/x"))
        manager.page.emit("framedetached", Frame("https://ads.example/x"))
    assert lines == [], lines


def test_query_strings_are_never_logged():
    manager = Manager(Page("https://www.linkedin.com/login?session_redirect=secret#jeton"))
    with Logs() as lines:
        tab_journal.watch(manager)
        manager.page.emit("framenavigated", manager.page.main_frame)
    assert "linkedin.com/login" in lines[0], lines
    assert "secret" not in lines[0] and "jeton" not in lines[0], lines


def test_a_tab_opened_later_is_watched_too():
    manager = Manager(Page())
    with Logs() as lines:
        tab_journal.watch(manager)
        late = Page("https://www.linkedin.com/feed/")
        manager.context.emit("page", late)
        late.emit("close", late)
        manager.page.emit("close", manager.page)
    assert "nouvel onglet" in lines[0] and "onglet n°1" in lines[0], lines
    assert "onglet n°1" in lines[1] and "fermé" in lines[1], lines
    assert "onglet partagé" in lines[2] and "fermé" in lines[2], lines


def test_checkpoint_tokens_and_long_urls_are_masked():
    assert "AgF" not in tab_journal._safe_url("https://www.linkedin.com/checkpoint/challenge/AgFjeton")
    assert len(tab_journal._safe_url("data:text/html," + "a" * 5000)) <= 200


class CdpSession:
    async def send(self, method):
        assert method == "Target.getTargetInfo"
        return {"targetInfo": {"targetId": "ABCDEF0123456789"}}

    async def detach(self):
        pass


def test_the_shared_tab_id_is_given():
    manager = Manager(Page())

    async def new_cdp_session(page):
        assert page is manager.page
        return CdpSession()

    manager.context.new_cdp_session = new_cdp_session
    with Logs() as lines:
        asyncio.run(tab_journal.log_shared_tab_id(manager))
    assert len(lines) == 1 and "ABCDEF01" in lines[0], lines
    asyncio.run(tab_journal.log_shared_tab_id(object()))


def test_a_broken_page_never_raises():
    class Broken(Page):
        @property
        def url(self):
            raise RuntimeError("Target closed")

    manager = Manager(Broken())
    with Logs():
        tab_journal.watch(manager)
        manager.page.emit("close", manager.page)
    tab_journal.watch(object())


def _serve(body):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_port}"


def test_chromium_tabs_are_listed_with_their_id():
    httpd, url = _serve(json.dumps([
        {"id": "ABCDEF0123456789", "type": "page", "url": "https://www.linkedin.com/messaging/?x=secret"},
        {"id": "999", "type": "service_worker", "url": "https://www.linkedin.com/sw.js"},
    ]).encode())
    try:
        with Logs() as lines:
            asyncio.run(tab_journal.log_chromium_tabs(url, "après la panne"))
    finally:
        httpd.shutdown()
    assert len(lines) == 1, lines
    assert "après la panne" in lines[0] and "ABCDEF01" in lines[0] and "/messaging/" in lines[0], lines
    assert "secret" not in lines[0] and "sw.js" not in lines[0], lines


def test_chromium_unreachable_or_garbled_never_raises():
    asyncio.run(tab_journal.log_chromium_tabs("http://127.0.0.1:1", "x"))
    asyncio.run(tab_journal.log_chromium_tabs(None, "x"))
    httpd, url = _serve(b"pas du json")
    try:
        asyncio.run(tab_journal.log_chromium_tabs(url, "x"))
    finally:
        httpd.shutdown()


def _get_browser_steps(alive):
    """Étapes de server._get_browser quand la sonde répond `alive` (None : premier démarrage)."""
    steps = []

    class FakeManager(Manager):
        def __init__(self, **_kwargs):
            super().__init__(Page())

        async def start(self):
            steps.append("démarrage")

        async def load_session(self, _path):
            steps.append("session")

    async def probe():
        return alive

    async def close():
        steps.append("fermeture")

    async def log_tabs(_url, when):
        steps.append(f"onglets {when}")

    async def log_id(_manager):
        steps.append("identifiant")

    fakes = {
        "BrowserManager": FakeManager,
        "_browser_singleton_is_alive": probe,
        "_close_browser_singleton": close,
        "log_chromium_tabs": log_tabs,
        "log_shared_tab_id": log_id,
        "watch_tab": lambda _manager: steps.append("écoute"),
        "record_session_seed": lambda _seeded: None,
        "_browser_manager": None,
        "_browser_initialized": alive is not None,
    }
    saved = {name: getattr(server, name) for name in fakes}
    session_path = server.settings.LINKEDIN_SESSION_PATH
    server.settings.LINKEDIN_SESSION_PATH = __file__
    for name, fake in fakes.items():
        setattr(server, name, fake)
    try:
        asyncio.run(server._get_browser())
    finally:
        server.settings.LINKEDIN_SESSION_PATH = session_path
        for name, value in saved.items():
            setattr(server, name, value)
    return steps


_START = ["démarrage", "session", "écoute", "identifiant", "onglets au démarrage"]


def test_the_journal_starts_with_the_browser():
    assert _get_browser_steps(None) == _START


def test_chromium_tabs_are_logged_when_the_probe_finds_a_dead_tab():
    assert _get_browser_steps(False) == ["onglets à la panne (sonde)", "fermeture", *_START]


def test_chromium_tabs_are_logged_before_the_relaunch():
    steps = []

    async def get_browser():
        steps.append("navigateur")
        return object()

    async def close():
        steps.append("fermeture")

    async def log_tabs(_url, _when):
        steps.append("onglets")

    async def action(_browser):
        if steps.count("navigateur") == 1:
            raise RuntimeError("Page.goto: Frame was detached")
        return "ok"

    saved = (server._get_browser, server._close_browser_singleton, server.log_chromium_tabs)
    server._get_browser, server._close_browser_singleton, server.log_chromium_tabs = get_browser, close, log_tabs
    try:
        assert asyncio.run(server._with_browser_crash_retry(action, what="t")) == "ok"
    finally:
        server._get_browser, server._close_browser_singleton, server.log_chromium_tabs = saved
    assert steps == ["navigateur", "onglets", "fermeture", "navigateur"], steps


if __name__ == "__main__":
    failed = 0
    for name, test in sorted(globals().copy().items()):
        if name.startswith("test_") and callable(test):
            try:
                test()
                print(f"✅ {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"❌ {name} : {exc!r}")
    sys.exit(1 if failed else 0)
