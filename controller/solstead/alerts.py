"""Text-message alerts when motion opens an event, naming what recognition saw.

Sent through Twilio's REST API with the standard library, on a thread of its own so a slow or
absent network never holds up recording. The owner's Twilio account and phone numbers live in
config.json (mode 0600), never in the code. A failed send is retried once and then reported in the
status and health log; recording carries on regardless.
"""

from __future__ import annotations

import base64
import json
import logging
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger("solstead")

TWILIO_URL = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
PHONE = re.compile(r"^\+[1-9]\d{6,14}$")  # E.164
LABELS = {"person": "Person", "animal": "Animal", "vehicle": "Vehicle"}
TIMEOUT_SECONDS = 15
RETRY_SECONDS = 5
MAX_QUEUED = 10


@dataclass(frozen=True)
class SmsSettings:
    account_sid: str
    auth_token: str
    sender: str  # the Twilio number texts come from, +E.164
    recipients: tuple[str, ...]  # +E.164
    cooldown_seconds: int = 60  # at most one text per kind in this many seconds


def describe(trigger: str) -> str:
    """Person, animal or vehicle from recognition; anything else (a camera topic) is motion."""
    return LABELS.get(trigger, "Motion")


def message(name: str, trigger: str, at: float) -> str:
    when = time.strftime("%-I:%M %p", time.localtime(at))
    what = describe(trigger)
    detected = "Motion" if what == "Motion" else f"{what} detected"
    return f"{name}: {detected} at {when}. Recording."


def twilio_send(settings: SmsSettings, to: str, body: str) -> None:
    """POST one message; raises on any failure."""
    data = urllib.parse.urlencode({"To": to, "From": settings.sender, "Body": body}).encode()
    credentials = f"{settings.account_sid}:{settings.auth_token}".encode()
    request = urllib.request.Request(
        TWILIO_URL.format(sid=urllib.parse.quote(settings.account_sid)), data=data, method="POST",
        headers={"Authorization": "Basic " + base64.b64encode(credentials).decode()},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            response.read()
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read()).get("message", "")
        except (ValueError, OSError, AttributeError):
            detail = ""
        raise RuntimeError(f"Twilio refused the text ({error.code}) {detail}".strip()) from None
    except (urllib.error.URLError, OSError) as error:
        raise RuntimeError(f"Could not reach Twilio: {type(error).__name__}") from None


class SmsAlerter:
    """Queues a text for each new event and sends them on a background thread."""

    def __init__(self, settings: SmsSettings | None, name: str = "Solstead",
                 send: Callable[[SmsSettings, str, str], None] = twilio_send,
                 report: Callable[[str, str], None] | None = None,
                 clock: Callable[[], float] = time.time):  # fmt: skip
        self.settings = settings
        self.name = name
        self.send = send
        self.report = report or (lambda level, text: None)
        self.clock = clock
        self.sent = 0
        self.skipped = 0  # inside the cooldown
        self.last_error: str | None = None
        self.last_sent_unix: int | None = None
        self._last_by_kind: dict[str, float] = {}
        self._queue: queue.Queue[str] = queue.Queue(MAX_QUEUED)
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.settings is not None

    def event_started(self, at: float, trigger: str) -> bool:
        """The recorder opened an event. Returns whether a text was queued."""
        if not self.settings:
            return False
        kind = describe(trigger)
        now = self.clock()
        last = self._last_by_kind.get(kind)
        if last is not None and now - last < self.settings.cooldown_seconds:
            self.skipped += 1
            return False
        try:
            self._queue.put_nowait(message(self.name, trigger, at))
        except queue.Full:  # the network has been down a while; don't pile up old alerts
            self.skipped += 1
            return False
        self._last_by_kind[kind] = now
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="sms", daemon=True)
            self._thread.start()
        return True

    def deliver(self, body: str, retry_seconds: float = RETRY_SECONDS) -> bool:
        """Send one body to every recipient, retrying each once (used by the thread and tests)."""
        ok = True
        for to in self.settings.recipients:
            for attempt in (1, 2):
                try:
                    self.send(self.settings, to, body)
                    break
                except Exception as error:  # noqa: BLE001 - an alert must never stop the thread
                    if attempt == 2:
                        ok = False
                        if self.last_error != str(error):
                            self.report("warning", f"Text alert failed: {error}")
                        self.last_error = str(error)
                        log.warning("SMS to recipient failed: %s", error)
                    else:
                        time.sleep(retry_seconds)
        if ok:
            if self.last_error:
                self.report("info", "Text alerts are being delivered again")
            self.last_error = None
            self.sent += 1
            self.last_sent_unix = int(self.clock())
        return ok

    def _run(self) -> None:
        while True:  # a daemon thread that lives as long as the controller
            self.deliver(self._queue.get())

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "recipients": len(self.settings.recipients) if self.settings else 0,
            "sent": self.sent,
            "skipped": self.skipped,
            "last_sent_unix": self.last_sent_unix,
            "last_error": self.last_error,
        }
