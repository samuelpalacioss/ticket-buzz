#!/usr/bin/env python3
"""ticket-buzz — poll ticket sources, push to a phone, let Air Relay buzz the Fitbit Air.

Chain:  sources (web pages / band social)  ->  ntfy push  ->  Air Relay  ->  wrist

Why this exists: the Fitbit Air has no vibration API and mirrors no notifications.
Air Relay reverses the band's BLE haptic-strength setting so a phone notification
can buzz it, and ntfy is the cheapest way to get a cloud agent's find onto the
phone. This script is the missing first hop.

Hard rule: notifications the phone keeps SILENT stay silent on the Air, and ntfy
treats min/low priority as silent. So low priority is rejected at config time
instead of failing quietly at the wrist.

Usage:
    python ticket_buzz.py run --once            # single pass (cron / Task Scheduler)
    python ticket_buzz.py run                   # keep polling on each source's interval
    python ticket_buzz.py test-notify           # send one real test push
    python ticket_buzz.py diag                  # verify publish -> readable on server

Exit codes: 0 ok, 1 a source or publish failed, 2 invalid config.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT = 15
DEFAULT_INTERVAL = 120
MAX_STATE_ENTRIES = 5000
USER_AGENT = "ticket-buzz/1.0 (+personal ticket watcher)"

# Monitoring is opt-in: it needs both Telegram Actions secrets and stays silent
# (previous behaviour) without them. It never publishes through ntfy, because an
# unreachable ntfy is one of the incidents it reports.
TELEGRAM_API = "https://api.telegram.org"
SOURCE_FAILURE_THRESHOLD = 3
# Hosts known to be permanently absent. A DNS miss for one of these is expected,
# so it stays a warning and neither fails every run nor pages anyone.
EXPECTED_DNS_HOSTS = ("rawayana.ticketmundo.com.ve",)

# Phase 1 automatic Grok webhook delivery (opt-in, disabled by default).
# Matches the verified manual test contract: HTTPS only, Bearer auth, no
# redirects, any 2xx accepted, bounded timeout and bounded retries.
WEBHOOK_DEFAULT_TIMEOUT = 15.0
WEBHOOK_MIN_TIMEOUT = 1.0
WEBHOOK_MAX_TIMEOUT = 30.0
WEBHOOK_TRANSIENT_ATTEMPTS = 3
WEBHOOK_RETRY_DELAYS = (1.0, 2.0)
WEBHOOK_TRANSIENT_STATUSES = frozenset({408, 429})
WEBHOOK_PERSISTENT_FAILURE_RUNS = 2
WEBHOOK_MAX_FAILED_RUNS = 6
WEBHOOK_MAX_PENDING = 50
WEBHOOK_MAX_HISTORY = 500
WEBHOOK_SOURCE_POLICIES = frozenset({"always", "rawayana", "never"})
WEBHOOK_PAYLOAD_FIELDS = ("event_id", "type", "url", "source", "detected_at", "note")
WEBHOOK_TRUTHY = frozenset({"1", "true", "yes", "on"})
WEBHOOK_FALSY = frozenset({"0", "false", "no", "off"})
RAWAYANA_RE = re.compile(r"rawayana", re.IGNORECASE)

# ntfy priority names mapped to their numeric level.
# 1 min and 2 low are silent on Android -> Air Relay never buzzes, so they are refused.
PRIORITIES = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5, "max": 5}
SILENT_PRIORITIES = {"min", "low"}

URL_RE = re.compile(r"https?://[^\s<>\"')]+")
# Punctuation prose leaves stuck to the end of a link. URL_RE already stops before
# ' " < > and ), so the rest are trimmed after the match: an official link written
# as "see https://rawayana.ticketmundo.com.ve/," would otherwise carry the comma
# into the host and be flagged as unofficial. Only trailing characters go; a path
# or query never loses a character it still needs.
URL_TRAILING_PUNCT = ".,;:!?)]}>'\""
# scheme, optional userinfo, host. The port, path, query and fragment are dropped.
HOST_RE = re.compile(r"^https?://(?:[^/?#@]*@)?([^/?#:]+)", re.IGNORECASE)
# Prefix kept stable so a keyword rule and a person can both spot it at a glance.
NOT_OFFICIAL_PREFIX = "NOT OFFICIAL"
# A DNS hostname label: 1-63 chars of a-z, 0-9 and '-', never starting or ending
# with a hyphen. Labels are validated for real instead of against a character
# blacklist: a blacklist let "rawayana..com", "ra_wayana.com", "rawayana,com"
# and "-rawayana.com" through, and every one of them then matched no host at all,
# so one typo flagged every genuine official link as unofficial. Non-ASCII is
# refused too: a URL parser hands back the punycoded (xn--) form, which a raw
# unicode label can never equal.
LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
MAX_HOST_LEN = 253


class ConfigError(Exception):
    """Configuration is unusable; retrying would not help."""


class FetchError(Exception):
    """A source could not be read."""


class DnsError(FetchError):
    """A source hostname does not resolve."""


class RateLimited(FetchError):
    """A source asked us to slow down. Transient: the next run retries it."""


class NotifyError(Exception):
    """The push could not be published."""


@dataclass(frozen=True)
class Item:
    key: str
    source: str
    title: str
    body: str
    url: str


@dataclass
class RunResult:
    notified: list[Item] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dry_run_skipped: int = 0
    seeded: int = 0
    webhook_sent: list[str] = field(default_factory=list)
    webhook_pending: int = 0
    webhook_failed: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- config
def _apply_env_overrides(cfg: dict[str, Any]) -> None:
    """Secrets come from the environment (GitHub Actions), never from a committed file.

    TICKET_BUZZ_NTFY_TOPIC and TICKET_BUZZ_NTFY_SERVER, when set and non-empty,
    override the file values. Local runs without them behave exactly as before.
    """
    ntfy = cfg.get("ntfy") if isinstance(cfg, dict) else None
    if not isinstance(ntfy, dict):
        return
    topic = os.environ.get("TICKET_BUZZ_NTFY_TOPIC", "").strip()
    if topic:
        ntfy["topic"] = topic
    server = os.environ.get("TICKET_BUZZ_NTFY_SERVER", "").strip()
    if server:
        ntfy["server"] = server


def load_config(path: str | os.PathLike[str]) -> dict[str, Any]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    try:
        cfg = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config is not valid JSON: {exc}") from exc
    _apply_env_overrides(cfg)
    validate_config(cfg)
    return cfg


def validate_config(cfg: dict[str, Any]) -> None:
    if not isinstance(cfg, dict):
        raise ConfigError("config must be a JSON object")

    ntfy = cfg.get("ntfy")
    if not isinstance(ntfy, dict):
        raise ConfigError("config needs an 'ntfy' object")
    for key in ("server", "topic"):
        if not str(ntfy.get(key) or "").strip():
            raise ConfigError(f"ntfy.{key} is required")
    if not str(ntfy["server"]).startswith(("http://", "https://")):
        raise ConfigError("ntfy.server must start with http:// or https://")

    priority = str(ntfy.get("priority", "urgent")).strip().lower()
    if priority not in PRIORITIES:
        raise ConfigError(
            f"ntfy.priority {priority!r} is not one of {sorted(PRIORITIES)}"
        )
    if priority in SILENT_PRIORITIES:
        raise ConfigError(
            f"ntfy.priority {priority!r} makes the phone notification silent, and a "
            "silent notification never buzzes the Air - use 'high' or 'urgent'"
        )

    sources = cfg.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ConfigError("config needs a non-empty 'sources' array")
    for index, source in enumerate(sources):
        where = f"sources[{index}]"
        if not isinstance(source, dict):
            raise ConfigError(f"{where} must be an object")
        if not str(source.get("name") or "").strip():
            raise ConfigError(f"{where}.name is required")
        url = str(source.get("url") or "")
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"{where}.url must start with http:// or https://")
        extract = source.get("extract")
        if not isinstance(extract, dict):
            raise ConfigError(f"{where}.extract is required")
        kind = extract.get("type")
        if kind not in {"regex", "hash"}:
            raise ConfigError(f"{where}.extract.type must be 'regex' or 'hash'")
        if kind == "regex" and not str(extract.get("pattern") or "").strip():
            raise ConfigError(f"{where}.extract.pattern is required for regex")
        if "grok_webhook" in source:
            policy = source.get("grok_webhook")
            if not isinstance(policy, str) or policy not in WEBHOOK_SOURCE_POLICIES:
                raise ConfigError(
                    f"{where}.grok_webhook must be one of {sorted(WEBHOOK_SOURCE_POLICIES)}"
                )

    official_hosts = cfg.get("official_hosts")
    if official_hosts is not None:
        normalize_official_hosts(official_hosts)

    grok_webhook = cfg.get("grok_webhook")
    if grok_webhook is not None:
        if not isinstance(grok_webhook, dict):
            raise ConfigError("grok_webhook must be a JSON object")
        for forbidden in ("url", "key", "token", "secret"):
            if forbidden in grok_webhook:
                raise ConfigError(
                    f"grok_webhook.{forbidden} must come from environment secrets, not config"
                )
        if "enabled" in grok_webhook and not isinstance(grok_webhook["enabled"], bool):
            raise ConfigError("grok_webhook.enabled must be a boolean")
        if "timeout_seconds" in grok_webhook:
            raw_timeout = grok_webhook["timeout_seconds"]
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
                raise ConfigError("grok_webhook.timeout_seconds must be a number of seconds")
            if not WEBHOOK_MIN_TIMEOUT <= float(raw_timeout) <= WEBHOOK_MAX_TIMEOUT:
                raise ConfigError(
                    f"grok_webhook.timeout_seconds must be between "
                    f"{int(WEBHOOK_MIN_TIMEOUT)} and {int(WEBHOOK_MAX_TIMEOUT)} seconds"
                )


# ---------------------------------------------------------------------------- fetch
def fetch(url: str, timeout: float = DEFAULT_TIMEOUT) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status == 429:
                raise RateLimited(f"HTTP 429 for {url}: rate limited, retrying next run")
            if response.status >= 400:
                raise FetchError(f"HTTP {response.status} for {url}")
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        # Throttling is the site asking for less traffic, not a broken source.
        if exc.code == 429:
            raise RateLimited(f"HTTP 429 for {url}: rate limited, retrying next run") from exc
        raise FetchError(f"HTTP {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        # A hostname that does not exist is retried like any other outage, but it
        # is classified apart so an expected one can stay quiet.
        if isinstance(getattr(exc, "reason", None), socket.gaierror):
            raise DnsError(f"cannot resolve {url_host(url) or url}: {exc.reason}") from exc
        raise FetchError(f"cannot reach {url}: {exc}") from exc
    except (TimeoutError, OSError) as exc:
        raise FetchError(f"cannot reach {url}: {exc}") from exc


# ------------------------------------------------------------------------- extract
def normalize_official_hosts(value: Any) -> tuple[str, ...]:
    """Validate the allowlist into bare, lowercase domains.

    An entry that can never match a parsed host is a config error, not a silent
    no-op: a full URL or a typo would otherwise mark every genuine official link
    as unofficial and quietly send every tap to the watched page.
    """
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ConfigError("official_hosts must be an array of domains")
    hosts: list[str] = []
    for entry in value:
        host = str(entry or "").strip().lower().lstrip(".").rstrip(".")
        if not host:
            raise ConfigError("official_hosts entries must be non-empty domains")
        if "://" in host or "/" in host:
            raise ConfigError(
                f"official_hosts entry {entry!r} must be a bare domain, "
                "with no scheme, port or path"
            )
        if "." not in host:
            raise ConfigError(
                f"official_hosts entry {entry!r} needs a dot, so it cannot allow "
                "every host under a top-level domain"
            )
        if len(host) > MAX_HOST_LEN:
            raise ConfigError(
                f"official_hosts entry {entry!r} is longer than {MAX_HOST_LEN} characters"
            )
        for label in host.split("."):
            if not LABEL_RE.match(label):
                raise ConfigError(
                    f"official_hosts entry {entry!r} is not a hostname: "
                    f"{label!r} is not a valid label of 1-63 letters, digits or "
                    "inner hyphens"
                )
        hosts.append(host)
    return tuple(hosts)


def url_host(url: str) -> str:
    """Host of an http(s) URL, lowercased, without userinfo or port.

    A link containing a backslash is refused rather than parsed: WHATWG parsers
    (every browser, and the ntfy app handing the click to the OS) treat a
    backslash as a slash in http(s), so
    https://reventa.example\\@ticketmundo.com.ve/ opens reventa.example. A naive
    userinfo split reads the allowlisted host there.
    """
    if "\\" in (url or ""):
        return ""
    match = HOST_RE.match(url or "")
    return (match.group(1) if match else "").lower().rstrip(".")


def expected_dns_failure(url: str, exc: BaseException) -> bool:
    """True only for a DNS miss on a host we know is not live yet."""
    return isinstance(exc, DnsError) and url_host(url) in EXPECTED_DNS_HOSTS


def host_is_official(host: str, official_hosts: list[str] | tuple[str, ...] = ()) -> bool:
    """True when the host is an allowlisted domain or one of its subdomains.

    Matching is dot-anchored, so "ticketmundo.com.ve" allows
    "rawayana.ticketmundo.com.ve" but never "ticketmundo.com.ve.evil.example".
    """
    if not host:
        return False
    for entry in official_hosts or ():
        allowed = str(entry).strip().lower().lstrip(".").rstrip(".")
        if allowed and (host == allowed or host.endswith("." + allowed)):
            return True
    return False


def _trim_url(url: str) -> str:
    """Drop the prose punctuation a URL regex catches at the end of a link."""
    return url.rstrip(URL_TRAILING_PUNCT)


def choose_url(
    text: str, official_hosts: list[str] | tuple[str, ...] = ()
) -> tuple[str, list[str]]:
    """Pick the link to open and collect every unlisted (resale/scam) link.

    Returns (official_url, unlisted_urls). An allowlisted link anywhere in the
    text beats an earlier unlisted one, because pages routinely put a resale
    banner above the official link. With no allowlist configured the first link
    is treated as the one to open and nothing is flagged, so existing configs
    behave exactly as before. Trailing prose punctuation is trimmed before the
    host is read and before the link is handed back as a tap target.
    """
    urls = [_trim_url(match.group(0)) for match in URL_RE.finditer(text)]
    if not urls:
        return "", []
    if not official_hosts:
        return urls[0], []
    official = ""
    unlisted: list[str] = []
    for url in urls:
        if host_is_official(url_host(url), official_hosts):
            official = official or url
        elif url not in unlisted:
            unlisted.append(url)
    return official, unlisted


def unofficial_warning(unlisted_urls: list[str], official_url: str) -> str:
    """Name the untrusted links and say what a tap actually does.

    Naming the links matters: when the tap target is a separate official link, a
    bare "this link" reads as if it were accusing that good link instead.
    """
    named = ", ".join(unlisted_urls)
    action = (
        "the tap opens the official link above"
        if official_url
        else "the tap opens the watched page, not this link"
    )
    return f"{NOT_OFFICIAL_PREFIX}: {named} is not on the official host list - {action}"


def extract_items(
    text: str, source: dict[str, Any], official_hosts: list[str] | tuple[str, ...] = ()
) -> list[Item]:
    spec = source["extract"]
    name = source["name"]

    if spec["type"] == "hash":
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()
        return [
            Item(
                key=digest,
                source=name,
                title=f"{name}: page changed",
                body=f"{name} changed. {source['url']}",
                url=source["url"],
            )
        ]

    flags = re.IGNORECASE if spec.get("ignore_case", True) else 0
    pattern = re.compile(spec["pattern"], flags)
    group = int(spec.get("group", 0))
    items: list[Item] = []
    for match in pattern.finditer(text):
        snippet = " ".join((match.group(group) or "").split())
        if not snippet:
            continue
        # Key on the snippet alone, not the source name: rawayana.com/tour
        # currently serves the identical body as the homepage, and the same
        # news seen via two sources must alert once, not twice.
        key = hashlib.sha1(snippet.encode("utf-8")).hexdigest()
        official_url, unlisted_urls = choose_url(snippet, official_hosts)
        # Never drop the alert: a silent miss on the day tickets drop is the
        # failure this script exists to prevent. Flag the resale links instead,
        # and keep the tap on an official page when one is present.
        open_url = official_url or source["url"]
        body = f"{snippet}\n{open_url}"
        if unlisted_urls:
            body = f"{snippet}\n{open_url}\n{unofficial_warning(unlisted_urls, official_url)}"
        items.append(
            Item(
                key=key,
                source=name,
                title=f"{name}: ticket alert",
                body=body,
                url=open_url,
            )
        )
    return items


# --------------------------------------------------------------------------- state
class State:
    """Remembered item keys, written atomically so a crash cannot lose or duplicate."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._seen: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self._seen = {}
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._seen = {}
            return
        self._seen = {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def seen(self, key: str) -> bool:
        return key in self._seen

    def mark(self, key: str) -> None:
        self._seen[key] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if len(self._seen) > MAX_STATE_ENTRIES:
            ordered = sorted(self._seen.items(), key=lambda kv: kv[1])
            self._seen = dict(ordered[-MAX_STATE_ENTRIES:])
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._seen, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def __len__(self) -> int:
        return len(self._seen)


# ------------------------------------------------------------------------- publish
def _auth_header(ntfy: dict[str, Any]) -> dict[str, str]:
    token = str(ntfy.get("token") or "").strip()
    if token:
        return {"Authorization": f"Bearer {token}"}
    user = str(ntfy.get("username") or "").strip()
    password = str(ntfy.get("password") or "")
    if user:
        raw = base64.b64encode(f"{user}:{password}".encode()).decode()
        return {"Authorization": f"Basic {raw}"}
    return {}


def publish(ntfy: dict[str, Any], item: Item, timeout: float | None = None) -> None:
    url = f"{str(ntfy['server']).rstrip('/')}/{ntfy['topic']}"
    headers = {
        "User-Agent": USER_AGENT,
        "Title": item.title,
        "Priority": str(ntfy.get("priority", "urgent")),
    }
    tags = ntfy.get("tags")
    if tags:
        headers["Tags"] = ",".join(tags) if isinstance(tags, list) else str(tags)
    if item.url:
        headers["Click"] = item.url
    headers.update(_auth_header(ntfy))

    request = urllib.request.Request(
        url, data=item.body.encode("utf-8"), headers=headers, method="POST"
    )
    wait = timeout or float(ntfy.get("timeout_seconds", DEFAULT_TIMEOUT))
    try:
        with urllib.request.urlopen(request, timeout=wait) as response:
            if response.status >= 300:
                raise NotifyError(f"push rejected with HTTP {response.status}")
    except urllib.error.HTTPError as exc:
        raise NotifyError(f"push rejected with HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NotifyError(f"cannot reach {url}: {exc}") from exc


# --------------------------------------------------------------------- monitor
class Health:
    """Consecutive failure counts persisted so separate Actions runs add up.

    Saved next to the seen-item state and committed by the workflow. It holds only
    source names, counts and whether a warning was already sent: no errors or secrets.
    """

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.sources: dict[str, dict[str, Any]] = {}
        self.publish_alerted = False
        self._dirty = False
        self.load()

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        data = data if isinstance(data, dict) else {}
        for name, entry in (data.get("sources") or {}).items():
            if isinstance(entry, dict):
                self.sources[str(name)] = {
                    "consecutive": int(entry.get("consecutive") or 0),
                    "alerted": bool(entry.get("alerted")),
                }
        self.publish_alerted = bool((data.get("publish") or {}).get("alerted"))

    def save(self) -> None:
        if not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {"sources": self.sources, "publish": {"alerted": self.publish_alerted}}
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)
        self._dirty = False

    def source_failed(self, name: str) -> bool:
        """Count an unexpected failure; True only when a new warning is due."""
        entry = self.sources.setdefault(name, {"consecutive": 0, "alerted": False})
        entry["consecutive"] += 1
        self._dirty = True
        return entry["consecutive"] >= SOURCE_FAILURE_THRESHOLD and not entry["alerted"]

    def source_warned(self, name: str) -> None:
        self.sources[name]["alerted"] = True
        self._dirty = True

    def source_recovered(self, name: str) -> None:
        if self.sources.pop(name, None) is not None:
            self._dirty = True

    def publish_warned(self) -> None:
        self.publish_alerted = True
        self._dirty = True

    def publish_recovered(self) -> None:
        if self.publish_alerted:
            self.publish_alerted = False
            self._dirty = True


class TelegramError(Exception):
    """A monitoring alert could not be delivered."""


class Monitor:
    """Turns health state into at most one direct Telegram warning per incident.

    Direct Bot API, not ntfy: an unreachable ntfy is one of the incidents reported.
    """

    def __init__(self, health: Health, api: str, token: str, chat_id: str):
        self.health = health
        self.api = api
        self.token = token
        self.chat_id = chat_id

    def _send(self, text: str) -> bool:
        url = f"{self.api.rstrip('/')}/bot{self.token}/sendMessage"
        data = urllib.parse.urlencode({"chat_id": self.chat_id, "text": text}).encode()
        request = urllib.request.Request(
            url, data=data, headers={"User-Agent": USER_AGENT}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT) as response:
                status = response.status
            if status >= 300:
                print(f"[warn] telegram rejected the alert with HTTP {status}", file=sys.stderr)
                return False
            print("[warn] telegram alert sent")
            return True
        except urllib.error.HTTPError as exc:
            error = f"telegram rejected the alert with HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Anything echoed from the request URL must not carry the token.
            error = f"cannot reach telegram: {str(exc).replace(self.token, '<redacted>')}"
        print(f"[warn] telegram alert not delivered: {error}", file=sys.stderr)
        return False

    def source_failed(self, name: str, error: str) -> None:
        if not self.health.source_failed(name):
            return
        text = (
            f"ticket-buzz: source {name!r} keeps failing, so a ticket drop "
            f"could be missed.\n{error}"
        )
        if self._send(text):
            self.health.source_warned(name)

    def source_recovered(self, name: str) -> None:
        self.health.source_recovered(name)

    def publish_failed(self) -> None:
        if self.health.publish_alerted:
            return
        text = (
            "ticket-buzz: publishing to ntfy failed, so no ticket alert can reach "
            "the phone. Check the ntfy topic/server and the Actions log."
        )
        if self._send(text):
            self.health.publish_warned()

    def publish_recovered(self) -> None:
        self.health.publish_recovered()

    def send_alert(self, text: str) -> bool:
        """Send a direct Telegram warning using the existing redacted Bot API path."""
        return self._send(text)

    def close(self) -> None:
        try:
            self.health.save()
        except OSError as exc:
            print(f"[warn] could not save failure counts: {exc}", file=sys.stderr)


def monitor_from_env(health_path: Path) -> Monitor | None:
    """Opt-in: both Actions secrets present, otherwise previous quiet behaviour."""
    token = os.environ.get("TICKET_BUZZ_TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TICKET_BUZZ_TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return None
    return Monitor(Health(health_path), TELEGRAM_API, token, chat_id)


# ---------------------------------------------------------------- grok webhook
def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _grok_webhook_enabled(cfg: dict[str, Any]) -> bool:
    """Explicit enable/disable switch, disabled by default and fail-closed."""
    raw = os.environ.get("TICKET_BUZZ_GROK_WEBHOOK_ENABLED", "").strip()
    if raw:
        lowered = raw.lower()
        if lowered in WEBHOOK_TRUTHY:
            return True
        if lowered in WEBHOOK_FALSY:
            return False
        print(
            "[warn] ignoring unrecognized TICKET_BUZZ_GROK_WEBHOOK_ENABLED value; "
            "grok webhook remains disabled",
            file=sys.stderr,
        )
        return False
    block = cfg.get("grok_webhook")
    return bool(block.get("enabled", False)) if isinstance(block, dict) else False


def _grok_webhook_timeout(cfg: dict[str, Any]) -> tuple[float | None, str]:
    raw_env = os.environ.get("GROK_WEBHOOK_TIMEOUT_SECONDS", "").strip()
    if raw_env:
        try:
            value = float(raw_env)
        except ValueError:
            return None, "GROK_WEBHOOK_TIMEOUT_SECONDS must be a number of seconds"
    else:
        block = cfg.get("grok_webhook")
        raw_cfg = block.get("timeout_seconds", WEBHOOK_DEFAULT_TIMEOUT) if isinstance(block, dict) else WEBHOOK_DEFAULT_TIMEOUT
        if isinstance(raw_cfg, bool) or not isinstance(raw_cfg, (int, float)):
            return None, "grok_webhook.timeout_seconds must be a number of seconds"
        value = float(raw_cfg)
    if not WEBHOOK_MIN_TIMEOUT <= value <= WEBHOOK_MAX_TIMEOUT:
        return (
            None,
            f"grok webhook timeout must be between {int(WEBHOOK_MIN_TIMEOUT)} and "
            f"{int(WEBHOOK_MAX_TIMEOUT)} seconds",
        )
    return value, ""


def is_trusted_official_https_url(
    url: str, official_hosts: list[str] | tuple[str, ...] = ()
) -> bool:
    """True only for a clean https:// URL on an allowlisted official host."""
    if not url or not official_hosts:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    if "\\" in url or not url.startswith("https://"):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    parsed_host = (parsed.hostname or "").lower().rstrip(".")
    host = url_host(url)
    if not host or parsed_host != host or len(host) > MAX_HOST_LEN:
        return False
    if not all(LABEL_RE.match(label) for label in host.split(".")):
        return False
    return host_is_official(host, official_hosts)


def eligible_for_grok_webhook(
    item: Item, source: dict[str, Any], official_hosts: list[str] | tuple[str, ...] = ()
) -> bool:
    """Decide whether a new detection should wake Grok.

    Credit-consumption safeguard: excludes generic page-hash changes, untrusted
    or non-HTTPS URLs, explicitly disabled sources, and unrelated concerts on
    multi-artist pages.
    """
    spec = source.get("extract") or {}
    if spec.get("type") != "regex":
        return False
    policy = source.get("grok_webhook", "rawayana")
    if policy == "never":
        return False
    if not is_trusted_official_https_url(item.url, official_hosts):
        return False
    if policy == "always":
        return True
    if policy == "rawayana":
        snippet = item.body.splitlines()[0] if item.body else ""
        return bool(RAWAYANA_RE.search(snippet) or RAWAYANA_RE.search(item.url))
    return False


def make_grok_webhook_event(item: Item, detected_at: str | None = None) -> dict[str, str]:
    """Build a prompt-injection-safe ticket_change event with a stable event_id.

    Never includes raw scraped webpage text: only trusted poller metadata and
    the verified official URL.
    """
    return {
        "event_id": f"ticket-buzz-{item.key}",
        "type": "ticket_change",
        "url": item.url,
        "source": item.source,
        "detected_at": detected_at or _utc_now(),
        "note": (
            f"New relevant Rawayana ticket change detected by ticket-buzz on "
            f"configured source '{item.source}'. Verify directly on the official URL."
        ),
    }


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every HTTP redirect so auth headers and payloads never leave the endpoint."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _is_transient_webhook_status(status: int) -> bool:
    return status in WEBHOOK_TRANSIENT_STATUSES or 500 <= status < 600


def _is_valid_webhook_endpoint_url(url: str) -> bool:
    """Validate GROK_WEBHOOK_URL syntax up front so malformed secrets never raise or leak."""
    if not url or not url.startswith("https://"):
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


def post_grok_webhook(
    url: str,
    key: str,
    payload: dict[str, Any],
    timeout: float = WEBHOOK_DEFAULT_TIMEOUT,
) -> tuple[bool, int | None, str, bool]:
    """POST one ticket_change event to Grok's webhook.

    Returns (accepted, http_status, safe_error, is_transient).
    Never logs or echoes the webhook URL or Bearer key, and never follows redirects.
    """
    clean_url = (url or "").strip()
    clean_key = (key or "").strip()
    if not _is_valid_webhook_endpoint_url(clean_url):
        return False, None, "GROK_WEBHOOK_URL must be an https:// URL", False
    if not clean_key:
        return False, None, "GROK_WEBHOOK_KEY is not set", False
    if not WEBHOOK_MIN_TIMEOUT <= timeout <= WEBHOOK_MAX_TIMEOUT:
        return (
            False,
            None,
            f"grok webhook timeout must be between {int(WEBHOOK_MIN_TIMEOUT)} and "
            f"{int(WEBHOOK_MAX_TIMEOUT)} seconds",
            False,
        )

    wire_payload = {field: payload[field] for field in WEBHOOK_PAYLOAD_FIELDS}
    body = json.dumps(wire_payload).encode("utf-8")
    request = urllib.request.Request(
        clean_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {clean_key}",
            "User-Agent": USER_AGENT,
        },
    )

    try:
        with urllib.request.build_opener(_NoRedirects).open(request, timeout=timeout) as response:
            status = response.status
        if 200 <= status < 300:
            return True, status, "", False
        return False, status, f"HTTP {status}", _is_transient_webhook_status(status)
    except urllib.error.HTTPError as exc:
        # Redirects (3xx) also land here and are reported, never followed.
        status = exc.code
        return False, status, f"HTTP {status}", _is_transient_webhook_status(status)
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        ValueError,
    ) as exc:
        # Report exception type names only; urllib/http.client messages can include the URL.
        error = type(exc).__name__
        reason = getattr(exc, "reason", None)
        if reason is not None:
            error += f": {type(reason).__name__}"
        transient = not isinstance(exc, (ValueError, http.client.InvalidURL))
        return False, None, error, transient


def _safe_nonneg_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed >= 0 else 0


class GrokWebhookState:
    """Pending deliveries, delivered IDs, and alert latch persisted across Actions runs.

    Holds only event payloads (official URL + trusted metadata) and delivery
    counters — never secrets, never the webhook URL, never raw scraped content.
    """

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.pending: list[dict[str, Any]] = []
        self.delivered: dict[str, str] = {}
        self.expired: dict[str, str] = {}
        self.alerted: bool = False
        self._dirty: bool = False
        self.load()

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        pending = data.get("pending")
        if isinstance(pending, list):
            for entry in pending:
                if isinstance(entry, dict) and isinstance(entry.get("payload"), dict):
                    payload = entry["payload"]
                    if all(isinstance(payload.get(k), str) for k in WEBHOOK_PAYLOAD_FIELDS):
                        self.pending.append(
                            {
                                "payload": {k: payload[k] for k in WEBHOOK_PAYLOAD_FIELDS},
                                "attempts": _safe_nonneg_int(entry.get("attempts")),
                                "runs_failed": _safe_nonneg_int(entry.get("runs_failed")),
                                "last_status": str(entry.get("last_status") or ""),
                                "last_error": str(entry.get("last_error") or ""),
                                "last_attempt_at": str(entry.get("last_attempt_at") or ""),
                            }
                        )
        delivered = data.get("delivered")
        if isinstance(delivered, dict):
            self.delivered = {str(k): str(v) for k, v in delivered.items()}
        expired = data.get("expired")
        if isinstance(expired, dict):
            self.expired = {str(k): str(v) for k, v in expired.items()}
        self.alerted = bool(data.get("alerted"))

    def has_event(self, event_id: str) -> bool:
        if event_id in self.delivered or event_id in self.expired:
            return True
        return any(entry["payload"]["event_id"] == event_id for entry in self.pending)

    def enqueue(self, payload: dict[str, str]) -> bool:
        event_id = payload["event_id"]
        if self.has_event(event_id):
            return False
        if len(self.pending) >= WEBHOOK_MAX_PENDING:
            dropped = self.pending.pop(0)
            self.expired[dropped["payload"]["event_id"]] = _utc_now()
            self._prune_history()
        self.pending.append(
            {
                "payload": {k: payload[k] for k in WEBHOOK_PAYLOAD_FIELDS},
                "attempts": 0,
                "runs_failed": 0,
                "last_status": "",
                "last_error": "",
                "last_attempt_at": "",
            }
        )
        self._dirty = True
        return True

    def mark_delivered(self, event_id: str) -> None:
        self.pending = [e for e in self.pending if e["payload"]["event_id"] != event_id]
        self.delivered[event_id] = _utc_now()
        self.alerted = False
        self._prune_history()
        self._dirty = True

    def mark_expired(self, event_id: str) -> None:
        self.pending = [e for e in self.pending if e["payload"]["event_id"] != event_id]
        self.expired[event_id] = _utc_now()
        self._prune_history()
        self._dirty = True

    def mark_dirty(self) -> None:
        self._dirty = True

    def _prune_history(self) -> None:
        for bucket in (self.delivered, self.expired):
            if len(bucket) > WEBHOOK_MAX_HISTORY:
                ordered = sorted(bucket.items(), key=lambda kv: kv[1])
                bucket.clear()
                bucket.update(ordered[-WEBHOOK_MAX_HISTORY:])

    def save(self) -> None:
        if not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {
            "pending": self.pending,
            "delivered": self.delivered,
            "expired": self.expired,
            "alerted": self.alerted,
        }
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)
        self._dirty = False


def _flush_grok_webhooks(
    cfg: dict[str, Any],
    webhook_state: GrokWebhookState,
    official_hosts: tuple[str, ...],
    result: RunResult,
    monitor: Monitor | None,
    *,
    sender=post_grok_webhook,
    sleeper=time.sleep,
) -> None:
    """Deliver pending Grok webhook events after ntfy alerts have already completed."""
    url = os.environ.get("GROK_WEBHOOK_URL", "")
    key = os.environ.get("GROK_WEBHOOK_KEY", "")
    timeout, timeout_err = _grok_webhook_timeout(cfg)

    for entry in list(webhook_state.pending):
        payload = entry["payload"]
        event_id = payload["event_id"]
        source_name = payload["source"]

        if not is_trusted_official_https_url(payload.get("url", ""), official_hosts):
            webhook_state.mark_expired(event_id)
            msg = f"grok webhook dropped {event_id}: URL is not on official_hosts"
            result.warnings.append(msg)
            print(f"[warn] {msg}", file=sys.stderr)
            continue

        accepted = False
        status: int | None = None
        error = ""
        transient = False
        attempts_this_run = 0

        if timeout is None:
            error = timeout_err
            transient = False
        else:
            for attempt in range(WEBHOOK_TRANSIENT_ATTEMPTS):
                attempts_this_run += 1
                accepted, status, error, transient = sender(url, key, payload, timeout)
                if accepted or not transient:
                    break
                if attempt < len(WEBHOOK_RETRY_DELAYS):
                    sleeper(WEBHOOK_RETRY_DELAYS[attempt])

        entry["attempts"] += attempts_this_run
        entry["last_attempt_at"] = _utc_now()
        shown_status = "none" if status is None else str(status)

        if accepted:
            webhook_state.mark_delivered(event_id)
            result.webhook_sent.append(event_id)
            print(
                f"[webhook] sent event_id={event_id} http_status={shown_status} "
                f"source={source_name}"
            )
            continue

        entry["runs_failed"] += 1
        entry["last_status"] = shown_status
        entry["last_error"] = error
        webhook_state.mark_dirty()

        summary = f"grok webhook failed for {event_id} ({source_name}): {error}"
        result.webhook_failed.append(summary)
        result.warnings.append(summary)
        print(
            f"[warn] grok webhook failed event_id={event_id} http_status={shown_status} "
            f"error={error} runs_failed={entry['runs_failed']}",
            file=sys.stderr,
        )

        persistent = (not transient) or entry["runs_failed"] >= WEBHOOK_PERSISTENT_FAILURE_RUNS
        if persistent and not webhook_state.alerted and monitor is not None:
            warning_text = (
                f"ticket-buzz: Grok webhook delivery keeps failing "
                f"(event {event_id}, source {source_name!r}, {error}). "
                f"ntfy wrist alerts are unaffected; check GROK_WEBHOOK_URL, "
                f"GROK_WEBHOOK_KEY and the Actions log."
            )
            if monitor.send_alert(warning_text):
                webhook_state.alerted = True
                webhook_state.mark_dirty()

        if entry["runs_failed"] >= WEBHOOK_MAX_FAILED_RUNS:
            webhook_state.mark_expired(event_id)
            print(
                f"[warn] grok webhook expired event_id={event_id} "
                f"after {entry['runs_failed']} failed runs",
                file=sys.stderr,
            )

    result.webhook_pending = len(webhook_state.pending)
    try:
        webhook_state.save()
    except OSError as exc:
        print(f"[warn] could not save grok webhook state: {exc}", file=sys.stderr)


# ------------------------------------------------------------------------- run
def run_once(
    cfg: dict[str, Any],
    state: State,
    *,
    fetcher=fetch,
    publisher=publish,
    dry_run: bool = False,
    seed: bool = False,
    monitor: Monitor | None = None,
    webhook_sender=post_grok_webhook,
    sleeper=time.sleep,
) -> RunResult:
    result = RunResult()
    # Health sits beside the seen-item state so each Actions run adds to the same counts.
    if monitor is None:
        monitor = monitor_from_env(state.path.with_name("health.json"))
    ntfy = cfg["ntfy"]
    # Validate here too: run_once is the public entry point for callers that skip
    # load_config, and a bad allowlist must fail instead of silently flagging
    # every genuine link as unofficial.
    official_hosts = normalize_official_hosts(cfg.get("official_hosts"))
    webhook_enabled = _grok_webhook_enabled(cfg)
    queued_webhooks: list[dict[str, str]] = []

    for source in cfg["sources"]:
        timeout = float(source.get("timeout_seconds", cfg.get("timeout_seconds", DEFAULT_TIMEOUT)))
        try:
            text = fetcher(source["url"], timeout)
        except RateLimited as exc:
            result.warnings.append(f"{source['name']}: {exc}")
            print(f"[warn] {exc}", file=sys.stderr)
            continue
        except FetchError as exc:
            if monitor is not None and expected_dns_failure(source["url"], exc):
                result.warnings.append(f"{source['name']}: {exc}")
                print(f"[warn] {exc} (expected: host is not live yet)", file=sys.stderr)
                continue
            result.failures.append(f"{source['name']}: {exc}")
            print(f"[warn] {exc}", file=sys.stderr)
            if monitor is not None:
                monitor.source_failed(source["name"], str(exc))
            continue
        if monitor is not None:
            monitor.source_recovered(source["name"])

        for item in extract_items(text, source, official_hosts):
            if state.seen(item.key):
                continue
            if seed:
                state.mark(item.key)
                result.seeded += 1
                continue
            if dry_run:
                result.dry_run_skipped += 1
                print(f"[dry-run] would notify: {item.body.splitlines()[0][:100]}")
                continue
            ntfy_ok = True
            try:
                publisher(ntfy, item)
            except NotifyError as exc:
                ntfy_ok = False
                result.failures.append(f"{item.source}: {exc}")
                print(f"[warn] {exc}", file=sys.stderr)
                if monitor is not None:
                    monitor.publish_failed()
            if ntfy_ok:
                if monitor is not None:
                    monitor.publish_recovered()
                state.mark(item.key)
                result.notified.append(item)
                print(f"[sent] {item.body.splitlines()[0][:100]}")
            # Queue eligible Grok webhook events after the ntfy attempt completes;
            # network delivery runs only after all sources and ntfy alerts finish.
            if webhook_enabled and eligible_for_grok_webhook(item, source, official_hosts):
                queued_webhooks.append(make_grok_webhook_event(item))

    if webhook_enabled and not seed and not dry_run:
        webhook_state = GrokWebhookState(state.path.with_name("grok_webhook.json"))
        for event in queued_webhooks:
            webhook_state.enqueue(event)
        if webhook_state.pending:
            _flush_grok_webhooks(
                cfg,
                webhook_state,
                official_hosts,
                result,
                monitor,
                sender=webhook_sender,
                sleeper=sleeper,
            )
        else:
            webhook_state.save()

    if monitor is not None:
        monitor.close()
    return result


def run_forever(cfg: dict[str, Any], state: State) -> int:
    intervals = {
        source["name"]: float(source.get("interval_seconds", DEFAULT_INTERVAL))
        for source in cfg["sources"]
    }
    next_due = {name: 0.0 for name in intervals}
    print(f"[run] polling {len(intervals)} source(s) — ctrl-c to stop")
    try:
        while True:
            now = time.time()
            due = [
                source
                for source in cfg["sources"]
                if next_due[source["name"]] <= now
            ]
            if due:
                run_once({**cfg, "sources": due}, state)
                for source in due:
                    next_due[source["name"]] = time.time() + intervals[source["name"]]
            sleep_for = max(1.0, min(next_due.values()) - time.time())
            time.sleep(min(sleep_for, 30.0))
    except KeyboardInterrupt:
        print("\n[stop] interrupted")
        return 0


# -------------------------------------------------------------------------- diag
def diag(cfg: dict[str, Any]) -> int:
    """Post a probe, then read the topic back. Tells apart the three failure hops."""
    ntfy = cfg["ntfy"]
    token = f"ticket-buzz-probe {int(time.time())} {secrets.token_hex(4)}"
    url = f"{str(ntfy['server']).rstrip('/')}/{ntfy['topic']}"

    print(f"1. publishing probe to {url}")
    try:
        publish(ntfy, Item(key=token, source="diag", title="ticket-buzz diag", body=token, url=""), 15)
    except NotifyError as exc:
        print(f"   FAIL publish: {exc}")
        return 1
    print("   OK   accepted by the server")

    print(f"2. reading {ntfy['topic']} back")
    # ntfy.sh cache propagation lags the publish by a few seconds; an immediate
    # read-back races it and reports a false failure, so retry briefly.
    feed = ""
    for attempt in range(6):
        try:
            feed = fetch(f"{url}/json?poll=1&since=all", 15)
        except FetchError:
            feed = ""
        if token in feed:
            break
        if attempt < 5:
            time.sleep(3)
    if token in feed:
        print("   OK   probe is readable on the topic")
    else:
        print("   FAIL probe missing from the topic (wrong topic, auth, or a very long lag; retried ~15s)")
        return 1

    print("3. phone hop — cannot be checked from here")
    print("   Check on the phone: ntfy received it, Air Relay has notification access,")
    print("   and Air Relay shows the buzz in its own history.")
    return 0


# --------------------------------------------------------------------------- cli
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Poll ticket sources and buzz a Fitbit Air.")
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="poll the configured sources")
    run_cmd.add_argument("--config", default="config.json")
    run_cmd.add_argument("--once", action="store_true", help="single pass instead of looping")
    run_cmd.add_argument("--dry-run", action="store_true", help="show hits without pushing")
    run_cmd.add_argument(
        "--seed",
        action="store_true",
        help="mark current items as seen without notifying (first-run baseline)",
    )

    test_cmd = sub.add_parser("test-notify", help="send one real test push")
    test_cmd.add_argument("--config", default="config.json")

    diag_cmd = sub.add_parser("diag", help="verify publish and read-back")
    diag_cmd.add_argument("--config", default="config.json")

    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2

    state = State(cfg.get("state_file", "state/seen.json"))

    if args.command == "diag":
        return diag(cfg)

    if args.command == "test-notify":
        try:
            publish(
                cfg["ntfy"],
                Item(
                    key="test",
                    source="test-notify",
                    title="ticket-buzz: test push",
                    body="If your wrist buzzes, the whole chain works.",
                    url="",
                ),
            )
        except NotifyError as exc:
            print(f"[error] {exc}", file=sys.stderr)
            return 1
        print("[sent] test push published - check the wrist, then Air Relay's history")
        return 0

    if args.once or args.seed:
        result = run_once(cfg, state, dry_run=args.dry_run, seed=args.seed)
        print(
            f"[done] notified={len(result.notified)} "
            f"failures={len(result.failures)} warnings={len(result.warnings)} "
            f"dry_run_skipped={result.dry_run_skipped} seeded={result.seeded} "
            f"webhook_sent={len(result.webhook_sent)} webhook_pending={result.webhook_pending}"
        )
        return 1 if result.failures else 0

    return run_forever(cfg, state)


if __name__ == "__main__":
    sys.exit(main())
