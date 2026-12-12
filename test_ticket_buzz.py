"""Tests for ticket_buzz.

Each test asserts an observable effect through the public interface:
HTTP requests actually emitted, exit codes, and state-file bytes.
"""

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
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

    def config(self, sources=None, priority="urgent", official_hosts=None, **ntfy):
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
        if official_hosts is not None:
            payload["official_hosts"] = list(official_hosts)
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


class OfficialLinkTrust(ServerCase):
    """An alert must never present a resale or scam link as the official one.

    Dropping the alert is worse than flagging it: a silent miss on the day
    tickets drop is the failure this whole script exists to prevent.
    """

    routes = {
        "/official": (200, "TICKETS ON SALE https://rawayana.ticketmundo.com.ve/"),
        "/resale": (200, "TICKETS ON SALE https://reventa-caracas.example/t/9"),
        "/mixed": (
            200,
            "TICKETS https://reventa-caracas.example/t/9 then https://rawayana.ticketmundo.com.ve/",
        ),
        "/lookalike": (200, "TICKETS ON SALE https://ticketmundo.com.ve.evil.example/t/9"),
        "/backslash": (
            200,
            "TICKETS ON SALE https://reventa-caracas.example\\@ticketmundo.com.ve/t/9",
        ),
        "/many": (
            200,
            "TICKETS https://reventa-a.example/1 https://rawayana.ticketmundo.com.ve/ "
            "https://reventa-b.example/2",
        ),
        # The same official link followed by the punctuation prose puts after a
        # URL, one alert per line. The last three are already outside URL_RE;
        # they pin the prose set as a whole.
        "/punctuation": (
            200,
            "TICKETS https://rawayana.ticketmundo.com.ve/,\n"
            "TICKETS https://rawayana.ticketmundo.com.ve/.\n"
            "TICKETS https://rawayana.ticketmundo.com.ve/;\n"
            "TICKETS https://rawayana.ticketmundo.com.ve/:\n"
            "TICKETS https://rawayana.ticketmundo.com.ve/!\n"
            "TICKETS https://rawayana.ticketmundo.com.ve/?\n"
            "TICKETS https://rawayana.ticketmundo.com.ve/]\n"
            "TICKETS https://rawayana.ticketmundo.com.ve/}\n"
            "TICKETS https://rawayana.ticketmundo.com.ve/>\n"
            "TICKETS (https://rawayana.ticketmundo.com.ve/)\n"
            "TICKETS 'https://rawayana.ticketmundo.com.ve/'\n"
            'TICKETS "https://rawayana.ticketmundo.com.ve/"',
        ),
        "/punctuated-mixed": (
            200,
            "TICKETS https://reventa-caracas.example/t/9, then "
            "https://rawayana.ticketmundo.com.ve/.",
        ),
        "/clean-path": (
            200,
            "TICKETS https://rawayana.ticketmundo.com.ve/comprar?zona=a&n=2",
        ),
        "/tix-test": (200, "ok"),
    }

    HOSTS = ["ticketmundo.com.ve", "rawayana.com", "58-nation.com"]

    def page(self, page, official_hosts=HOSTS):
        cfg = self.config(
            sources=[
                {
                    "name": "band-site",
                    "url": f"{self.base}/{page}",
                    "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"},
                }
            ],
            official_hosts=official_hosts,
        )
        tb.run_once(cfg, tb.State(self.state_path))
        posts = self.posts()
        self.assertEqual(len(posts), 1, "the alert must never be dropped, only flagged")
        return posts[0]

    def test_an_official_link_is_clicked_and_not_flagged(self):
        post = self.page("official")
        self.assertEqual(post["headers"].get("click"), "https://rawayana.ticketmundo.com.ve/")
        self.assertNotIn("NOT OFFICIAL", post["body"].decode())

    def test_a_resale_link_is_flagged_and_never_clicked(self):
        post = self.page("resale")
        body = post["body"].decode()
        self.assertIn("NOT OFFICIAL", body)
        self.assertIn("https://reventa-caracas.example/t/9", body)
        self.assertIn("the tap opens the watched page", body)
        self.assertEqual(post["headers"].get("click"), f"{self.base}/resale")

    def test_an_official_link_wins_even_when_a_resale_link_comes_first(self):
        post = self.page("mixed")
        body = post["body"].decode()
        self.assertEqual(post["headers"].get("click"), "https://rawayana.ticketmundo.com.ve/")
        # The warning must name the unlisted link and say what the tap does, not
        # follow the official URL and read as if it were accusing it.
        warning = body.splitlines()[-1]
        self.assertTrue(warning.startswith("NOT OFFICIAL"), warning)
        self.assertIn("https://reventa-caracas.example/t/9", warning)
        self.assertIn("the tap opens the official link above", warning)
        self.assertNotIn("watched page", warning)

    def test_every_unlisted_link_is_named_in_the_warning(self):
        post = self.page("many")
        warning = post["body"].decode().splitlines()[-1]
        self.assertIn("https://reventa-a.example/1", warning)
        self.assertIn("https://reventa-b.example/2", warning)
        self.assertEqual(post["headers"].get("click"), "https://rawayana.ticketmundo.com.ve/")

    def test_prose_punctuation_after_an_official_link_is_trimmed(self):
        cfg = self.config(
            sources=[
                {
                    "name": "band-site",
                    "url": f"{self.base}/punctuation",
                    "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"},
                }
            ],
            official_hosts=self.HOSTS,
        )

        tb.run_once(cfg, tb.State(self.state_path))

        posts = self.posts()
        self.assertEqual(len(posts), 12, "every line is one alert; none may be dropped")
        for post in posts:
            snippet = post["body"].decode().splitlines()[0]
            with self.subTest(snippet=snippet):
                self.assertEqual(
                    post["headers"].get("click"),
                    "https://rawayana.ticketmundo.com.ve/",
                    "prose punctuation must not reach the tap target",
                )
                self.assertNotIn(
                    "NOT OFFICIAL",
                    post["body"].decode(),
                    "an official link followed by prose punctuation is still official",
                )

    def test_an_unlisted_link_is_named_without_its_prose_punctuation(self):
        post = self.page("punctuated-mixed")
        body = post["body"].decode()
        warning = body.splitlines()[-1]
        self.assertTrue(warning.startswith("NOT OFFICIAL"), warning)
        self.assertIn("https://reventa-caracas.example/t/9", warning)
        self.assertNotIn("t/9,", warning, "the named link must not carry the sentence's comma")
        self.assertIn("the tap opens the official link above", warning)
        self.assertEqual(post["headers"].get("click"), "https://rawayana.ticketmundo.com.ve/")

    def test_a_clean_url_with_a_path_and_query_is_clicked_unchanged(self):
        post = self.page("clean-path")
        self.assertEqual(
            post["headers"].get("click"),
            "https://rawayana.ticketmundo.com.ve/comprar?zona=a&n=2",
        )
        self.assertNotIn("NOT OFFICIAL", post["body"].decode())

    def test_a_hash_source_is_unaffected_by_an_allowlist(self):
        # A hash source never picks a link, so the allowlist must not reach it:
        # title, body and tap target stay the watched page, even when the page
        # it fetched carries an unlisted link.
        cfg = self.config(
            sources=[
                {
                    "name": "band-site",
                    "url": f"{self.base}/resale",
                    "extract": {"type": "hash"},
                }
            ],
            official_hosts=self.HOSTS,
        )

        tb.run_once(cfg, tb.State(self.state_path))

        posts = self.posts()
        self.assertEqual(len(posts), 1, "the hash alert must never be dropped")
        post = posts[0]
        body = post["body"].decode()
        self.assertEqual(post["headers"].get("title"), "band-site: page changed")
        self.assertEqual(body, f"band-site changed. {self.base}/resale")
        self.assertEqual(post["headers"].get("click"), f"{self.base}/resale")
        self.assertNotIn("NOT OFFICIAL", body)

    def test_a_lookalike_host_is_not_official(self):
        post = self.page("lookalike")
        self.assertIn("NOT OFFICIAL", post["body"].decode())
        self.assertEqual(post["headers"].get("click"), f"{self.base}/lookalike")

    def test_a_backslash_before_the_at_sign_is_not_official(self):
        # Browsers and the ntfy app open reventa-caracas.example here, so the
        # allowlisted host must not be read out of the userinfo lookalike.
        post = self.page("backslash")
        self.assertIn("NOT OFFICIAL", post["body"].decode())
        self.assertEqual(post["headers"].get("click"), f"{self.base}/backslash")

    def test_without_an_allowlist_links_are_passed_through_unflagged(self):
        post = self.page("resale", official_hosts=None)
        self.assertEqual(post["headers"].get("click"), "https://reventa-caracas.example/t/9")
        self.assertNotIn("NOT OFFICIAL", post["body"].decode())


class OfficialHostsValidation(unittest.TestCase):
    """A config that cannot match a host must fail loudly, not silently flag everything."""

    def config(self, official_hosts):
        return {
            "ntfy": {"server": "https://ntfy.sh", "topic": "t", "priority": "urgent"},
            "state_file": "unused.json",
            "official_hosts": official_hosts,
            "sources": [
                {"name": "s", "url": "https://example.com", "extract": {"type": "hash"}}
            ],
        }

    def test_a_full_url_is_a_config_error(self):
        with self.assertRaises(tb.ConfigError):
            tb.validate_config(self.config(["https://ticketmundo.com.ve/"]))

    def test_a_bare_top_level_domain_is_a_config_error(self):
        with self.assertRaises(tb.ConfigError):
            tb.validate_config(self.config(["com"]))

    def test_every_malformed_hostname_shape_is_a_config_error(self):
        # A character blacklist let the shapes without ':', '/', '?' or '#'
        # through, and each of them then matched no host at all: one typo
        # became "flag every genuine link".
        for bad in (
            "rawayana..com",
            "ra_wayana.com",
            "rawayana,com",
            "-rawayana.com",
            "rawayana-.com",
            ".com",
            "com",
            "https://rawayana.com/",
            "rawayana.com:443",
        ):
            with self.subTest(entry=bad):
                with self.assertRaises(tb.ConfigError):
                    tb.validate_config(self.config([bad]))

    def test_a_label_longer_than_63_characters_is_a_config_error(self):
        with self.assertRaises(tb.ConfigError):
            tb.validate_config(self.config([f"{'a' * 64}.com"]))

    def test_a_domain_longer_than_253_characters_is_a_config_error(self):
        # Four individually legal labels, but the whole name is too long.
        too_long = ".".join(["a" * 63] * 4) + ".com"
        self.assertGreater(len(too_long), 253)
        with self.assertRaises(tb.ConfigError):
            tb.validate_config(self.config([too_long]))

    def test_real_domains_are_accepted_and_normalized_to_bare_lowercase(self):
        hosts = tb.normalize_official_hosts(
            ["rawayana.com", "TicketMundo.com.ve", "58-nation.com", ".rawayana.com"]
        )
        self.assertEqual(
            hosts,
            ("rawayana.com", "ticketmundo.com.ve", "58-nation.com", "rawayana.com"),
        )

    def test_the_shipped_allowlists_still_validate_unchanged(self):
        here = Path(__file__).resolve().parent
        for name in ("config.gh.json", "config.example.json"):
            with self.subTest(config=name):
                cfg = json.loads((here / name).read_text(encoding="utf-8"))
                entries = cfg["official_hosts"]
                self.assertEqual(
                    tb.normalize_official_hosts(entries),
                    tuple(str(entry).lower() for entry in entries),
                )

    def test_a_host_with_a_port_or_path_is_a_config_error(self):
        for bad in ("ticketmundo.com.ve:443", "ticketmundo.com.ve/events"):
            with self.subTest(entry=bad):
                with self.assertRaises(tb.ConfigError):
                    tb.validate_config(self.config([bad]))

    def test_a_dotted_domain_is_accepted(self):
        tb.validate_config(self.config(["rawayana.com", "TicketMundo.com.ve"]))

    def test_run_once_rejects_a_string_allowlist_before_touching_any_source(self):
        cfg = self.config("ticketmundo.com.ve")
        with self.assertRaises(tb.ConfigError):
            tb.run_once(cfg, tb.State(Path(tempfile.mkdtemp()) / "seen.json"))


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


class TicketmundoLandingWatch(ServerCase):
    """Ticketmundo is a Next.js app and every discoverable event is its own
    landing subdomain, e.g. `https://losmesoneros.ticketmundo.com.ve/`.

    Two live findings pinned this design (2026-12-12):

    * Los Mesoneros is a concert linked from the HOMEPAGE but absent from
      the conciertos tab; its display name is not in the HTML at all -- only
      the href. A text pattern like `rawayana...` is blind to exactly this
      case, on either page.
    * De La Rose (`delarose.ticketmundo.com.ve`, a live event) is linked
      from NO server-rendered page at all: not the homepage, not the
      conciertos tab, not the sitemap (static pages only), and the site
      search renders client-side. No listing watch can catch that case.
      What can: a canary on the candidate landing itself. Ticketmundo has
      no wildcard DNS (a random subdomain does not resolve), so
      `rawayana.ticketmundo.com.ve` fails as a named, expected failure
      every run until the landing is created -- then the `hash` source sees
      real bytes and buzzes, possibly before any listing links it. Plain
      artist-name slugs are the common case (delarose, losmesoneros,
      carlosjelambi) but not guaranteed (moratenvenezuela, lasso2027).

    So each watched page is keyed on landing links, not names:
    `https://<slug>.ticketmundo.com.ve/`. A new link on either page means a
    new event landing, and the match *is* the link to open. No `hash` source
    works anywhere on Ticketmundo: every page embeds a server-render clock
    (`\"$D2026-12-11T16:18:11.484Z\"`), so the whole body churns on every
    rebuild and a hash would buzz on the clock, not on events. The canary
    therefore keys on the band's name once the candidate landing exists --
    its own page is the one place the name is guaranteed, and a new match
    (e.g. an \"on sale\" line appearing) re-buzzes on the day it matters.
    """

    HOME = (
        '<a href="https://moratenvenezuela.ticketmundo.com.ve/"><article>Morat</article></a>'
        '<a href="https://conciertos.ticketmundo.com.ve/">conciertos</a>'
    )
    HOME_WITH_MESONEROS = (
        HOME
        + '<a href="https://losmesoneros.ticketmundo.com.ve/"><article></article></a>'
    )
    CONCIERTOS = (
        '<a href="https://moratenvenezuela.ticketmundo.com.ve/"><figure></figure></a>'
    )
    CONCIERTOS_NEW_LANDING = (
        CONCIERTOS
        + '<a href="https://rawayanaenvenezuela.ticketmundo.com.ve/"><figure></figure></a>'
    )

    HOME_URL = "https://ticketmundo.com.ve/"
    CONCIERTOS_URL = "https://conciertos.ticketmundo.com.ve/"
    CANDIDATE_URL = "https://rawayana.ticketmundo.com.ve/"
    home_body = ""
    listing_body = ""
    candidate_body = ""
    routes = {
        "/home": (200, lambda captured: TicketmundoLandingWatch.home_body),
        "/listing": (200, lambda captured: TicketmundoLandingWatch.listing_body),
        "/tix-test": (200, "ok"),
    }

    def shipped_sources(self):
        root = Path(__file__).resolve().parent
        shipped = json.loads((root / "config.gh.json").read_text(encoding="utf-8"))
        return [s for s in shipped["sources"] if "ticketmundo" in s["name"]]

    def watch_config(self):
        routes_by_url = {
            self.HOME_URL: f"{self.base}/home",
            self.CONCIERTOS_URL: f"{self.base}/listing",
            self.CANDIDATE_URL: f"{self.base}/candidate",
        }
        sources = [
            dict(s, url=routes_by_url.get(s["url"], f"{self.base}/listing"))
            for s in self.shipped_sources()
        ]
        return self.config(sources=sources)

    def bodies(self):
        return [c["body"].decode() for c in self.posts()]

    def test_ships_landing_watch_on_home_and_conciertos_plus_hash_fallback(self):
        found = self.shipped_sources()

        self.assertEqual(
            len(found), 3, "two listing pages, plus the candidate-landing canary"
        )
        by_url = {}
        for source in found:
            by_url.setdefault(source["url"], []).append(source["extract"]["type"])
        self.assertEqual(
            by_url.get(self.HOME_URL), ["regex"],
            "the homepage links events (Los Mesoneros) the conciertos tab misses",
        )
        self.assertEqual(
            by_url.get(self.CONCIERTOS_URL), ["regex"],
            "every card carries a landing link: that is the one stable anchor",
        )
        self.assertEqual(
            by_url.get(self.CANDIDATE_URL), ["regex"],
            "the candidate landing is watched on its own content: a hash would "
            "buzz on the embedded render clock",
        )
        for source in found[:2]:
            self.assertIn(
                "ticketmundo", source["extract"]["pattern"],
                "key on landing links, not names: names are not in the bytes",
            )
        self.assertIn(
            "rawayana", found[2]["extract"]["pattern"],
            "the canary keys on the band's name, guaranteed on the band's own landing",
        )

    def test_a_new_home_landing_alerts_with_its_link(self):
        cfg = self.watch_config()
        type(self).home_body = self.HOME
        type(self).listing_body = self.CONCIERTOS
        tb.run_once(cfg, tb.State(self.state_path), seed=True)
        self.assertEqual(self.posts(), [], "seeding must never publish")

        type(self).home_body = self.HOME_WITH_MESONEROS
        tb.run_once(cfg, tb.State(self.state_path))

        bodies = self.bodies()
        self.assertEqual(
            len(bodies), 1,
            "a new landing on the homepage must buzz exactly once (the Los Mesoneros case)",
        )
        self.assertIn(
            "losmesoneros.ticketmundo.com.ve", bodies[0],
            "the match is the link: the alert must carry the landing to open",
        )

    def test_a_new_concerts_tab_landing_alerts(self):
        cfg = self.watch_config()
        type(self).home_body = self.HOME
        type(self).listing_body = self.CONCIERTOS
        tb.run_once(cfg, tb.State(self.state_path), seed=True)
        self.assertEqual(self.posts(), [])

        type(self).listing_body = self.CONCIERTOS_NEW_LANDING
        tb.run_once(cfg, tb.State(self.state_path))

        bodies = self.bodies()
        self.assertEqual(
            len(bodies), 1, "a new landing on the conciertos tab buzzes exactly once"
        )
        self.assertIn(
            "rawayanaenvenezuela.ticketmundo.com.ve", bodies[0],
            "the match is the link: the alert must carry the landing to open",
        )

    def test_the_dead_candidate_landing_does_not_block_real_alerts(self):
        cfg = self.watch_config()
        type(self).home_body = self.HOME
        type(self).listing_body = self.CONCIERTOS
        tb.run_once(cfg, tb.State(self.state_path), seed=True)
        self.assertEqual(self.posts(), [], "seeding must never publish")

        # /candidate is not in routes: the fixture server 404s it, which is
        # what the real subdomain does until Ticketmundo creates it.
        type(self).home_body = self.HOME_WITH_MESONEROS
        result = tb.run_once(cfg, tb.State(self.state_path))

        bodies = self.bodies()
        self.assertEqual(len(bodies), 1, "a dead canary must not block live sources")
        self.assertTrue(
            result.failures[0].startswith("ticketmundo rawayana landing"),
            f"the dead canary is an expected, named failure: {result.failures}",
        )

    def test_a_live_candidate_landing_alerts(self):
        cfg = self.watch_config()
        type(self).home_body = self.HOME
        type(self).listing_body = self.CONCIERTOS
        tb.run_once(cfg, tb.State(self.state_path), seed=True)
        self.assertEqual(self.posts(), [])

        # Flip the canary from dead (404) to live, the way the real
        # subdomain appears: DNS starts resolving and serving the landing.
        _Handler.routes["/candidate"] = (
            200, lambda captured: TicketmundoLandingWatch.candidate_body
        )
        type(self).candidate_body = (
            "<h1>Rawayana: Caracas</h1>"
            "<a href=\"https://rawayana.ticketmundo.com.ve/comprar\">Comprar entradas</a>"
        )
        tb.run_once(cfg, tb.State(self.state_path))

        bodies = self.bodies()
        self.assertTrue(bodies, "the landing appearing must buzz")
        self.assertTrue(
            any("Rawayana: Caracas" in b for b in bodies),
            "the buzz carries the band's own text",
        )
        for body in bodies:
            self.assertIn(
                f"{self.base}/candidate", body, "every alert must carry the landing to open"
            )

    def test_unchanged_pages_are_silent(self):
        cfg = self.watch_config()
        type(self).home_body = self.HOME_WITH_MESONEROS
        type(self).listing_body = self.CONCIERTOS_NEW_LANDING
        tb.run_once(cfg, tb.State(self.state_path), seed=True)

        tb.run_once(cfg, tb.State(self.state_path))

        self.assertEqual(
            self.posts(), [], "static pages must never buzz on their own bytes"
        )


class DnsClassification(unittest.TestCase):
    """A missing hostname is told apart from every other fetch failure."""

    def test_a_dns_miss_is_a_dns_error_and_other_failures_are_not(self):
        miss = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        with patch("urllib.request.urlopen", side_effect=miss):
            with self.assertRaises(tb.DnsError):
                tb.fetch("https://rawayana.ticketmundo.com.ve/")
        with patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.HTTPError("https://x/", 500, "boom", {}, None),
        ):
            with self.assertRaises(tb.FetchError) as caught:
                tb.fetch("https://example.com/")
        self.assertNotIsInstance(caught.exception, tb.DnsError)


class FailureMonitoring(ServerCase):
    """Warns on Telegram after repeated source failures and on any publish failure."""

    routes = {
        "/page": (200, "TICKETS ON SALE https://ex.com/t/1"),
        "/dead": (500, "boom"),
        "/tix-test": (200, "ok"),
        "/botTEST-TOKEN/sendMessage": (200, '{"ok":true}'),
    }

    def _source(self, name="dead", path="/dead"):
        return {
            "name": name,
            "url": f"{self.base}{path}",
            "timeout_seconds": 2,
            "extract": {"type": "regex", "pattern": r"TICKETS[^<\n]*"},
        }

    def _monitor(self, token="TEST-TOKEN"):
        health = tb.Health(Path(self.tmp.name) / "health.json")
        return tb.Monitor(health, self.base, token, "chat-1")

    def _alerts(self):
        return [c for c in self.posts() if c["path"].endswith("/sendMessage")]

    def _health(self):
        path = Path(self.tmp.name) / "health.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _run(self, cfg, **kwargs):
        return tb.run_once(cfg, tb.State(self.state_path), monitor=self._monitor(), **kwargs)

    def test_third_consecutive_failure_warns_once_and_the_count_persists(self):
        cfg = self.config(sources=[self._source()])
        for _ in range(4):
            self.assertEqual(len(self._run(cfg).failures), 1)

        alerts = self._alerts()
        self.assertEqual(len(alerts), 1, "warn on the third failure, never on every run")
        self.assertIn("dead", alerts[0]["body"].decode())
        self.assertEqual(self._health()["sources"]["dead"]["consecutive"], 4)

    def test_a_success_resets_the_streak_so_the_next_outage_warns_again(self):
        cfg = self.config(sources=[self._source()])
        for _ in range(2):
            self._run(cfg)
        self.assertEqual(self._alerts(), [], "two failures must stay quiet")

        _Handler.routes["/dead"] = (200, "TICKETS ON SALE https://ex.com/t/1")
        self._run(cfg)
        _Handler.routes["/dead"] = (500, "boom")
        for _ in range(3):
            self._run(cfg)
        self.assertEqual(len(self._alerts()), 1, "a recovered source starts a fresh streak")

    def test_a_publish_failure_warns_immediately_once_and_keeps_the_item(self):
        _Handler.routes["/tix-test"] = (500, "boom")
        cfg = self.config(sources=[self._source("band-site", "/page")])
        for _ in range(3):
            self.assertEqual(len(self._run(cfg).failures), 1)
        self.assertEqual(self.state(), {}, "a failed publish must still be retried")
        self.assertEqual(len(self._alerts()), 1, "one warning per outage, not per run")
        self.assertIn("ntfy", self._alerts()[0]["body"].decode().lower())

        _Handler.routes["/tix-test"] = (200, "ok")
        self._run(cfg)
        self.assertEqual(len(self.state()), 1, "recovery publishes the kept item")

        _Handler.routes["/page"] = (200, "TICKETS AGAIN https://ex.com/t/2")
        _Handler.routes["/tix-test"] = (500, "boom")
        self._run(cfg)
        self.assertEqual(len(self._alerts()), 2, "a new outage after recovery warns again")

    def test_only_the_known_missing_dns_host_is_suppressed(self):
        def dns_miss(url, timeout):
            raise tb.DnsError(f"cannot resolve {tb.url_host(url)}: missing")

        known = self.config(sources=[self._source("ticketmundo rawayana landing", "/x")])
        known["sources"][0]["url"] = "https://rawayana.ticketmundo.com.ve/"
        env = {k: v for k, v in os.environ.items() if not k.startswith("TICKET_BUZZ_")}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(len(tb.run_once(known, tb.State(self.state_path), fetcher=dns_miss).failures), 1)
        for _ in range(3):
            result = self._run(known, fetcher=dns_miss)
            self.assertEqual(result.failures, [], "the expected miss must not fail the run")
            self.assertEqual(len(result.warnings), 1)
        self.assertEqual(self._alerts(), [], "an expected DNS miss never warns")
        self.assertEqual(self._health(), {}, "and it is not counted as a failure")

        other = self.config(sources=[self._source("other", "/x")])
        other["sources"][0]["url"] = "https://gone.example.com/"
        for _ in range(3):
            self.assertEqual(len(self._run(other, fetcher=dns_miss).failures), 1)
        self.assertEqual(len(self._alerts()), 1, "only the known host is suppressed")

    def test_a_failed_telegram_warning_leaks_no_token_and_is_retried(self):
        _Handler.routes["/botSECRET-TOKEN/sendMessage"] = (500, "nope")
        cfg = self.config(sources=[self._source()])
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            for _ in range(3):
                tb.run_once(cfg, tb.State(self.state_path), monitor=self._monitor("SECRET-TOKEN"))
        self.assertEqual(len(self._alerts()), 1)
        self.assertNotIn("SECRET-TOKEN", stderr.getvalue(), "the token must never be logged")
        self.assertNotIn("SECRET-TOKEN", json.dumps(self._health()))
        self.assertFalse(self._health()["sources"]["dead"]["alerted"], "unsent alerts retry")

        _Handler.routes["/botSECRET-TOKEN/sendMessage"] = (200, '{"ok":true}')
        tb.run_once(cfg, tb.State(self.state_path), monitor=self._monitor("SECRET-TOKEN"))
        self.assertEqual(len(self._alerts()), 2)
        self.assertTrue(self._health()["sources"]["dead"]["alerted"])

    def test_without_the_optional_secrets_nothing_is_sent_or_written(self):
        cfg = self.config(sources=[self._source()])
        env = {k: v for k, v in os.environ.items() if not k.startswith("TICKET_BUZZ_")}
        with patch.dict(os.environ, env, clear=True):
            for _ in range(3):
                self.assertEqual(len(tb.run_once(cfg, tb.State(self.state_path)).failures), 1)
        self.assertEqual(self._alerts(), [])
        self.assertFalse((Path(self.tmp.name) / "health.json").exists())

    def test_the_actions_secrets_wire_the_monitor_beside_the_state_file(self):
        cfg = self.config(sources=[self._source()])
        env = {k: v for k, v in os.environ.items() if not k.startswith("TICKET_BUZZ_")}
        with patch.dict(os.environ, env, clear=True):
            self.assertIsNone(tb.monitor_from_env(self.state_path.with_name("health.json")))
        env.update(
            {"TICKET_BUZZ_TELEGRAM_BOT_TOKEN": "TEST-TOKEN", "TICKET_BUZZ_TELEGRAM_CHAT_ID": "chat-1"}
        )
        with patch.dict(os.environ, env, clear=True), patch.object(tb, "TELEGRAM_API", self.base):
            for _ in range(3):
                self.assertEqual(len(tb.run_once(cfg, tb.State(self.state_path)).failures), 1)
        self.assertEqual(len(self._alerts()), 1)
        self.assertEqual(self._health()["sources"]["dead"]["consecutive"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
