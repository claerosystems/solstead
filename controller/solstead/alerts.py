"""Text-message alerts when motion opens an event, naming what recognition saw.

Texts go out through the controller's own cellular modem (ModemManager's mmcli), so they need no
outside service and still arrive when Wi-Fi is down. If the owner also configures a Twilio account,
Twilio is tried whenever the modem cannot send (no signal, modem unplugged), over whichever
internet link is up. Sending runs on a thread of its own so it never holds up recording. Numbers and
any Twilio credentials live in config.json (mode 0600), never in the code. A failed send is retried
once and then reported in the status and health log; recording carries on regardless.
"""

from __future__ import annotations

import base64
import json
import logging
import queue
import re
import subprocess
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
MODEM_SMS_PATH = re.compile(r"/org/freedesktop/ModemManager1/SMS/\d+")
TIMEOUT_SECONDS = 15
MODEM_SEND_SECONDS = 60  # a modem waiting for the network can take a while to give up
RETRY_SECONDS = 5
MAX_QUEUED = 10


@dataclass(frozen=True)
class TwilioSettings:
    account_sid: str
    auth_token: str
    sender: str  # the Twilio number texts come from, +E.164


@dataclass(frozen=True)
class SmsSettings:
    recipients: tuple[str, ...]  # +E.164
    cooldown_seconds: int = 60  # at most one text per kind in this many seconds
    modem: bool = True  # send through the controller's own cellular modem first
    twilio: TwilioSettings | None = None  # optional: used when the modem cannot send


def describe(trigger: str) -> str:
    """Person, animal or vehicle from recognition; anything else (a camera topic) is motion."""
    return LABELS.get(trigger, "Motion")


def message(name: str, trigger: str, at: float) -> str:
    when = time.strftime("%-I:%M %p", time.localtime(at))
    what = describe(trigger)
    detected = "Motion" if what == "Motion" else f"{what} detected"
    return f"{name}: {detected} at {when}. Recording."


class SendError(RuntimeError):
    pass


def modem_send(to: str, body: str, runner=subprocess.run) -> None:
    """Send one text through the first modem ModemManager knows; raises SendError on failure."""
    # mmcli parses key='value' pairs, so the text itself must not contain a quote.
    text = body.replace("'", "").replace('"', "")

    def mmcli(*args: str, timeout: float = TIMEOUT_SECONDS) -> str:
        try:
            result = runner(["mmcli", *args], capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise SendError("ModemManager (mmcli) is not installed") from None
        except subprocess.TimeoutExpired:
            raise SendError("The modem did not answer in time") from None
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            raise SendError("Modem could not send: " + (detail[-1] if detail else "mmcli failed"))
        return result.stdout

    created = mmcli("-m", "any", f"--messaging-create-sms=text='{text}',number='{to}'")
    path = MODEM_SMS_PATH.search(created)
    if not path:
        raise SendError("Modem did not create the text")
    try:
        mmcli("-s", path.group(0), "--send", timeout=MODEM_SEND_SECONDS)
    finally:
        try:  # don't let sent texts pile up in the modem's storage
            mmcli("-m", "any", f"--messaging-delete-sms={path.group(0)}")
        except SendError:
            pass


def twilio_send(settings: TwilioSettings, to: str, body: str) -> None:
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
        raise SendError(f"Twilio refused the text ({error.code}) {detail}".strip()) from None
    except (urllib.error.URLError, OSError) as error:
        raise SendError(f"Could not reach Twilio: {type(error).__name__}") from None


class SmsAlerter:
    """Queues a text for each new event and sends them on a background thread."""

    def __init__(self, settings: SmsSettings | None, name: str = "Solstead",
                 senders: list[tuple[str, Callable[[str, str], None]]] | None = None,
                 report: Callable[[str, str], None] | None = None,
                 clock: Callable[[], float] = time.time):  # fmt: skip
        self.settings = settings
        self.name = name
        if senders is None:
            senders = []
            if settings and settings.modem:
                senders.append(("modem", modem_send))
            if settings and settings.twilio:
                twilio = settings.twilio
                senders.append(("twilio", lambda to, body: twilio_send(twilio, to, body)))
        self.senders = senders  # tried in order until one sends
        self.last_via: str | None = None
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
                errors = []
                for via, send in self.senders:
                    try:
                        send(to, body)
                        self.last_via = via
                        break
                    except Exception as error:  # noqa: BLE001 - alerts must never stop the thread
                        errors.append(str(error))
                else:
                    if attempt == 1:
                        time.sleep(retry_seconds)
                        continue
                    ok = False
                    error = "; ".join(errors) or "No way to send texts"
                    if self.last_error != error:
                        self.report("warning", f"Text alert failed: {error}")
                    self.last_error = error
                    log.warning("SMS to recipient failed: %s", error)
                break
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
            "via": [via for via, _ in self.senders],
            "last_via": self.last_via,
            "sent": self.sent,
            "skipped": self.skipped,
            "last_sent_unix": self.last_sent_unix,
            "last_error": self.last_error,
        }
