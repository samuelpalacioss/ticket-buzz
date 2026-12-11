"""Tests for ticket_buzz.

Each test asserts an observable effect through the public interface:
HTTP requests actually emitted, exit codes, and state-file bytes.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ticket_buzz as tb  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    routes = {}
    captured = []

    def do_GET(self):
        self._capture(b"")
        self._respond()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self._capture(self.rfile.read(length))
        self._respond()

    def _capture(self, body):
        type(self).captured.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )

    def _respond(self):
        path = urlparse(self.path).path
        route = type(self).routes.get(path)
        if route is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status, body = route
        if callable(body):
            body = body(type(self).captured)
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class ServerCase(unittest.TestCase):
    """Boots a throwaway HTTP server used as both ticket source and ntfy endpoint."""

    routes = {}

    def setUp(self):
        _Handler.routes = dict(self.routes)
        _Handler.captured = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.state_path = Path(self.tmp.name) / "seen.json"

    # -- helpers ---------------------------------------------------------
    def posts(self):
        return [c for c in _Handler.captured if c["method"] == "POST"]

    def config(self, sources=None, priority="urgent", **ntfy):
        payload = {
            "ntfy": {
                "server": self.base,
                "topic": "tix-test",
                "priority": priority,
                "tags": ["ticket"],
                "timeout_seconds": 5,
            },
            "state_file": str(self.state_path),
            "sources": sources
            if sources is not None
            else [
                {
                    "name": "band-site",
                    "url": f"{self.base}/page",
                    "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"},
                }
            ],
        }
        payload["ntfy"].update(ntfy)
        return payload

    def state(self):
        if not self.state_path.exists():
            return {}
        return json.loads(self.state_path.read_text(encoding="utf-8"))


class ExtractionAndDedupe(ServerCase):
    routes = {
        "/page": (200, "hello\nTICKETS ON SALE https://ex.com/t/1\nbye"),
        "/tix-test": (200, "ok"),
    }

    def test_new_item_publishes_once_and_marks_state(self):
        cfg = self.config()

        result = tb.run_once(cfg, tb.State(self.state_path))

        posts = self.posts()
        self.assertEqual(len(posts), 1, "exactly one notification must be published")
        self.assertEqual(posts[0]["path"], "/tix-test")
        self.assertIn("https://ex.com/t/1", posts[0]["body"].decode())
        self.assertEqual(len(result.notified), 1)
        self.assertEqual(len(self.state()), 1, "the published item must be remembered")

    def test_second_run_publishes_nothing(self):
        cfg = self.config()
        tb.run_once(cfg, tb.State(self.state_path))

        result = tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(len(self.posts()), 1, "a duplicate must not be published again")
        self.assertEqual(result.notified, [])

    def test_dry_run_publishes_nothing_and_keeps_state_empty(self):
        cfg = self.config()

        result = tb.run_once(cfg, tb.State(self.state_path), dry_run=True)

        self.assertEqual(self.posts(), [])
        self.assertEqual(self.state(), {}, "dry run must not consume the item")
        self.assertEqual(len(result.notified), 0)


class CrossSourceDedupe(ServerCase):
    routes = {
        "/page": (200, "TICKETS ON SALE https://ex.com/t/1"),
        "/tix-test": (200, "ok"),
    }

    def test_same_snippet_from_two_sources_publishes_once(self):
        # rawayana.com/tour currently serves the identical body as the homepage;
        # the same new snippet seen via two sources is one news item, one buzz.
        cfg = self.config(
            sources=[
                {"name": "rawayana.com", "url": f"{self.base}/page",
                 "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"}},
                {"name": "rawayana tour", "url": f"{self.base}/page",
                 "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"}},
            ]
        )
        tb.run_once(cfg, tb.State(self.state_path))
        self.assertEqual(len(self.posts()), 1, "identical snippet from two sources must publish once")
        self.assertEqual(len(self.state()), 1)


class PublishContract(ServerCase):
    routes = {
        "/page": (200, "TICKETS ON SALE https://ex.com/t/1"),
        "/tix-test": (200, "ok"),
    }

    def test_request_carries_title_priority_tags_and_click(self):
        cfg = self.config()
        cfg["ntfy"]["priority"] = "urgent"

        tb.run_once(cfg, tb.State(self.state_path))

        headers = self.posts()[0]["headers"]
        self.assertEqual(headers.get("priority"), "urgent")
        self.assertEqual(headers.get("tags"), "ticket")
        self.assertEqual(headers.get("click"), "https://ex.com/t/1")
        self.assertIn("band-site", headers.get("title", "") or headers.get("x-title", ""))

    def test_low_priority_is_rejected_because_the_air_stays_silent(self):
        for weak in ("min", "low"):
            with self.subTest(priority=weak):
                with self.assertRaises(tb.ConfigError):
                    tb.validate_config(self.config(priority=weak))


class FailureHandling(ServerCase):
    routes = {
        "/page": (200, "TICKETS ON SALE https://ex.com/t/1"),
        "/tix-test": (500, "boom"),
    }

    def test_publish_failure_keeps_item_for_the_next_run(self):
        cfg = self.config()

        result = tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(len(result.failures), 1)
        self.assertEqual(self.state(), {}, "a failed publish must not mark the item as seen")

        _Handler.routes["/tix-test"] = (200, "ok")
        _Handler.captured = []
        tb.run_once(cfg, tb.State(self.state_path))
        self.assertEqual(len(self.posts()), 1, "the retry must publish the kept item")


class SourceIsolation(ServerCase):
    routes = {
        "/page": (200, "TICKETS ON SALE https://ex.com/t/1"),
        "/tix-test": (200, "ok"),
    }

    def test_dead_source_does_not_block_a_working_one(self):
        cfg = self.config(
            sources=[
                {
                    "name": "dead",
                    "url": "http://127.0.0.1:1/nope",
                    "timeout_seconds": 2,
                    "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"},
                },
                {
                    "name": "band-site",
                    "url": f"{self.base}/page",
                    "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"},
                },
            ]
        )

        result = tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(len(result.notified), 1, "the healthy source must still notify")
        self.assertEqual(len(result.failures), 1)
        code = tb.main(["run", "--once", "--config", self._write(cfg)])
        self.assertEqual(code, 1, "a partial failure must exit non-zero")

    def test_config_error_exits_two_without_any_request(self):
        cfg = self.config(priority="low")
        code = tb.main(["run", "--once", "--config", self._write(cfg)])
        self.assertEqual(code, 2)
        self.assertEqual(_Handler.captured, [], "config must be rejected before any HTTP call")

    def _write(self, cfg):
        path = Path(self.tmp.name) / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return str(path)


class RateLimiting(ServerCase):
    routes = {
        "/page": (200, "TICKETS ON SALE https://ex.com/t/1"),
        "/limited": (429, "slow down"),
        "/broken": (500, "boom"),
    }

    def _source(self, name, path):
        return {
            "name": name,
            "url": f"{self.base}{path}",
            "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"},
        }

    def _write(self, cfg):
        path = Path(self.tmp.name) / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return str(path)

    def test_rate_limited_source_warns_and_the_run_still_succeeds(self):
        cfg = self.config(sources=[self._source("limited", "/limited")])
        code = tb.main(["run", "--once", "--config", self._write(cfg)])
        self.assertEqual(code, 0, "a 429 must not fail the run")

    def test_rate_limited_source_is_a_warning_not_a_failure(self):
        result = tb.run_once(
            self.config(sources=[self._source("limited", "/limited")]),
            tb.State(self.state_path),
        )
        self.assertEqual(result.failures, [], "a 429 is not a source failure")
        self.assertEqual(len(result.warnings), 1, "a 429 must still be reported")

    def test_other_http_errors_still_fail_the_run(self):
        cfg = self.config(sources=[self._source("broken", "/broken")])
        code = tb.main(["run", "--once", "--config", self._write(cfg)])
        self.assertEqual(code, 1, "a 500 is still a real failure")


class Diagnostics(ServerCase):
    routes = {
        "/page": (200, "TICKETS ON SALE https://ex.com/t/1"),
        "/tix-test": (200, "ok"),
        "/tix-test/json": (
            200,
            lambda captured: json.dumps(
                {
                    "id": "abc",
                    "event": "message",
                    "topic": "tix-test",
                    "message": [c for c in captured if c["method"] == "POST"][-1][
                        "body"
                    ].decode(),
                }
            )
            + "\n",
        ),
    }

    def test_diag_reports_published_when_token_is_read_back(self):
        cfg = self.config()
        code = tb.main(["diag", "--config", self._write(cfg)])

        self.assertEqual(code, 0, "diag must succeed once the token is readable")
        self.assertTrue(self.posts(), "diag must publish a probe message")
        token = self.posts()[-1]["body"].decode()
        self.assertTrue(token.strip(), "the probe must carry a token")

    def test_diag_reports_missing_when_read_back_lacks_the_token(self):
        cfg = self.config()
        _Handler.routes["/tix-test/json"] = (200, '{"event":"open"}\n')
        code = tb.main(["diag", "--config", self._write(cfg)])

        self.assertEqual(code, 1, "an unreadable probe must fail the diagnostic")

    def _write(self, cfg):
        path = Path(self.tmp.name) / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return str(path)


class EnvOverride(unittest.TestCase):
    """GitHub Actions injects the topic as a secret; it must never be committed."""

    def _write(self, tmp, cfg):
        path = Path(tmp) / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return str(path)

    def _cfg(self, topic):
        return {
            "ntfy": {"server": "https://ntfy.sh", "topic": topic, "priority": "urgent"},
            "sources": [{"name": "x", "url": "https://example.com", "extract": {"type": "hash"}}],
        }

    def test_env_topic_overrides_empty_config_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, self._cfg(""))
            with patch.dict(os.environ, {"TICKET_BUZZ_NTFY_TOPIC": "secret-topic"}):
                loaded = tb.load_config(path)
        self.assertEqual(loaded["ntfy"]["topic"], "secret-topic")

    def test_config_topic_kept_when_env_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, self._cfg("file-topic"))
            env = {k: v for k, v in os.environ.items() if not k.startswith("TICKET_BUZZ_")}
            with patch.dict(os.environ, env, clear=True):
                loaded = tb.load_config(path)
        self.assertEqual(loaded["ntfy"]["topic"], "file-topic",
                         "existing local config behaviour must be unchanged")

    def test_missing_topic_everywhere_is_a_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, self._cfg(""))
            env = {k: v for k, v in os.environ.items() if not k.startswith("TICKET_BUZZ_")}
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(tb.ConfigError):
                    tb.load_config(path)


class SeedMode(ServerCase):
    routes = {
        "/page": (200, "TICKETS ON SALE https://ex.com/t/1"),
        "/tix-test": (200, "ok"),
    }

    def test_seed_marks_existing_items_without_publishing(self):
        cfg = self.config()

        tb.run_once(cfg, tb.State(self.state_path), seed=True)

        self.assertEqual(self.posts(), [], "seeding must never publish")
        self.assertEqual(len(self.state()), 1, "seeding must remember current items")

        result = tb.run_once(cfg, tb.State(self.state_path))
        self.assertEqual(self.posts(), [], "seeded items must not alert on the next real run")
        self.assertEqual(result.notified, [])

    def test_seed_via_cli_exits_zero(self):
        cfg = self.config()
        path = Path(self.tmp.name) / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        code = tb.main(["run", "--once", "--seed", "--config", str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(self.posts(), [])


class ShippedRawayanaPatterns(ServerCase):
    """Pins the pattern shipped in config.gh.json against the real page shape.

    The band's homepage inlines its tour array and a reveal timer, e.g.

        const REVEAL_AT = '2026-12-09T21:25:00-05:00'; // ... Caracas)
        ['ca','2026-12-10','Panama, PA','Estadio Rommel Fernandez','https://...']

    A match must carry information: a date or a link. A bare code fragment can
    never change, so it either stays silent forever or buzzes with nothing to act on.
    """

    REVEAL = "  const REVEAL_AT = '2026-12-09T21:25:00-05:00'; // visible desde ya (9:25 PM New York / 10:25 PM Caracas)\n"
    PARSE = "    const t = Date.parse(REVEAL_AT);\n"
    PANAMA_ROW = "    ['ca','2026-12-10','Panama, PA','Estadio Rommel Fernandez','https://ex.com/t/pa'],\n"
    CARACAS_ROW = "    ['ca','2026-12-12','Caracas, VE','Estadio Monumental','https://ex.com/t/caracas'],\n"

    page_body = ""
    routes = {
        "/home": (200, lambda captured: ShippedRawayanaPatterns.page_body),
        "/tix-test": (200, "ok"),
    }

    def page(self, reveal=None, extra_rows=""):
        return (
            "<html><script>\n"
            + (self.REVEAL if reveal is None else reveal)
            + self.PARSE
            + "  const TOUR = [\n"
            + self.PANAMA_ROW
            + extra_rows
            + "  ];\n"
            "</script></html>"
        )

    def shipped_config(self):
        """Real config.gh.json, with the band source repointed at the fixture."""
        root = Path(__file__).resolve().parent
        shipped = json.loads((root / "config.gh.json").read_text(encoding="utf-8"))
        home = [s for s in shipped["sources"] if "rawayana.com" in s["url"]]
        cfg = self.config(sources=[dict(s, url=f"{self.base}/home") for s in home])
        return shipped, cfg, home

    def snippets(self):
        return [c["body"].decode().splitlines()[0] for c in self.posts()]

    def test_shipped_config_watches_the_band_page_once(self):
        _, _, home = self.shipped_config()

        self.assertEqual(
            len(home), 1,
            "rawayana.com must be watched once: /tour serves the byte-identical body",
        )

    def test_every_match_carries_a_date_or_a_link(self):
        _, cfg, _ = self.shipped_config()
        type(self).page_body = self.page()

        tb.run_once(cfg, tb.State(self.state_path))

        published = self.snippets()
        self.assertTrue(published, "the reveal timer must be seen at all")
        for snippet in published:
            self.assertRegex(
                snippet, r"\d{4}-\d{2}-\d{2}|https?://",
                f"inert match published, it can never change: {snippet!r}",
            )

    def test_a_caracas_row_buzzes_with_its_ticket_link(self):
        _, cfg, _ = self.shipped_config()
        type(self).page_body = self.page()
        tb.run_once(cfg, tb.State(self.state_path), seed=True)
        self.assertEqual(self.posts(), [], "seeding must never publish")

        type(self).page_body = self.page(extra_rows=self.CARACAS_ROW)
        tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(len(self.posts()), 1, "a new Caracas row must buzz exactly once")
        self.assertIn("https://ex.com/t/caracas", self.snippets()[0])

    def test_a_moved_reveal_timer_buzzes_again(self):
        _, cfg, _ = self.shipped_config()
        type(self).page_body = self.page()
        tb.run_once(cfg, tb.State(self.state_path), seed=True)
        self.assertEqual(self.posts(), [])

        moved = "  const REVEAL_AT = '2026-12-12T10:00:00-05:00'; // visible desde ya\n"
        type(self).page_body = self.page(reveal=moved)
        tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(len(self.posts()), 1, "a moved reveal timer must buzz")
        self.assertIn("2026-12-12T10:00:00-05:00", self.snippets()[0])


class SeatedApiPattern(ServerCase):
    """The Seated tour API is JSON, not HTML.

    Real shape (observed live), one object per event inside "included":

        "ends-at-date-local":"2026-12-12",...,"formatted-address":"San Jose, ..."

    The date field precedes the address, so a pattern that starts at the city
    captures everything after it but never the date. Keying on the event date
    plus the Caracas address gives a match that carries a date, not a fragment.
    """

    SRC = "https://cdn.seated.com/api/tour/fae0a0dd-1167-44d2-95e9-3570e7446f52?include=tour-events"
    PANAMA = (
        '{"attributes":{"ends-at-date-local":"2026-12-10","ends-at-short":"Dec 10, 2026",'
        '"exchange-listing-url":null,"formatted-address":"Panama, PA","is-sold-out":false},'
        '"type":"tour-events"}'
    )
    CARACAS = (
        '{"attributes":{"ends-at-date-local":"2026-12-19","ends-at-short":"Dec 19, 2026",'
        '"exchange-listing-url":"https://ex.com/t/caracas","formatted-address":"Caracas, VE",'
        '"is-sold-out":false},"type":"tour-events"}'
    )

    api_body = ""
    routes = {
        "/api": (200, lambda captured: SeatedApiPattern.api_body),
        "/tix-test": (200, "ok"),
    }

    def seated_config(self, body):
        type(self).api_body = body
        shipped = json.loads(
            (Path(__file__).resolve().parent / "config.gh.json").read_text(encoding="utf-8")
        )
        seated = [s for s in shipped["sources"] if "seated" in s["name"]][0]
        return self.config(sources=[dict(seated, url=f"{self.base}/api")])

    def test_a_caracas_event_carries_its_date(self):
        cfg = self.seated_config('{"included":[' + self.PANAMA + "," + self.CARACAS + "]}")

        tb.run_once(cfg, tb.State(self.state_path))

        snippets = [c["body"].decode().splitlines()[0] for c in self.posts()]
        self.assertEqual(len(snippets), 1, "only the Caracas event is news here")
        self.assertRegex(snippets[0], r"\d{4}-\d{2}-\d{2}", "the match must carry the event date")
        self.assertIn("Caracas", snippets[0])

    def test_a_panama_only_payload_is_silent(self):
        cfg = self.seated_config('{"included":[' + self.PANAMA + ']}')

        tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(self.posts(), [], "a Panama-only payload must not buzz")


class DondeEsElAfterTourSentinel(ServerCase):
    """`/rawayana-tour` is a Webflow shell around the Seated widget.

    The whole page is 4.7 KB: a nav, a widget div and CSS. Its only real datum:

        data-artist-id="fae0a0dd-1167-44d2-95e9-3570e7446f52"

    which is the same tour the `seated api caracas` source polls directly. The
    page carries no dates (the widget fetches them), so keyword matches there are
    static labels that can never change. What is worth watching is the tour id:
    if it moves, the seated source's URL is stale and would watch a dead tour.
    """

    TOUR_ID = "fae0a0dd-1167-44d2-95e9-3570e7446f52"
    page_body = ""
    routes = {
        "/tour": (200, lambda captured: DondeEsElAfterTourSentinel.page_body),
        "/tix-test": (200, "ok"),
    }

    def after_sources(self):
        shipped = json.loads(
            (Path(__file__).resolve().parent / "config.gh.json").read_text(encoding="utf-8")
        )
        return [s for s in shipped["sources"] if "dondeeselafter" in s["name"]]

    def test_ships_the_tour_page_not_the_album_page(self):
        found = self.after_sources()

        self.assertEqual(len(found), 1, "the album page is replaced, not kept alongside")
        self.assertTrue(
            found[0]["url"].endswith("/rawayana-tour"),
            f"must watch the tour page, got {found[0]['url']}",
        )

    def test_a_moved_tour_id_alerts(self):
        cfg = self.config(
            sources=[dict(self.after_sources()[0], url=f"{self.base}/tour")]
        )
        type(self).page_body = f'<div data-artist-id="{self.TOUR_ID}"></div>'
        tb.run_once(cfg, tb.State(self.state_path), seed=True)
        self.assertEqual(self.posts(), [])

        moved = "11111111-2222-3333-4444-555555555555"
        type(self).page_body = f'<div data-artist-id="{moved}"></div>'
        tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(len(self.posts()), 1, "a moved tour id means the seated URL needs updating")
        self.assertIn(moved, self.posts()[0]["body"].decode())

    def test_an_unchanged_tour_page_is_silent(self):
        cfg = self.config(
            sources=[dict(self.after_sources()[0], url=f"{self.base}/tour")]
        )
        type(self).page_body = f'<div data-artist-id="{self.TOUR_ID}"></div>'
        tb.run_once(cfg, tb.State(self.state_path), seed=True)

        tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(self.posts(), [], "a static shell must never buzz on its labels")


if __name__ == "__main__":
    unittest.main(verbosity=2)
