"""Keep the camera's white lights off at night so it uses infrared only.

The VIGI S445 has both infrared and white LEDs. ONVIF does not expose the white lights, so this
uses the camera's own web API (the JSON one its web page and app use, HTTPS on port 443): log in,
read the image settings, and set infrared night vision with the white lights off whenever the
camera reports anything else. The camera keeps the setting itself; checking again every half hour
puts it back after a factory reset or a change made in the VIGI app.

The API is unpublished. Field names follow what the camera's web page sends; see
https://github.com/yetanothercarbot/vigi_camera_lighting for the same calls on other VIGI models.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding

CHECK_SECONDS = 30 * 60
RETRY_SECONDS = 5 * 60
TIMEOUT_SECONDS = 10
PASSWORD_PREFIX = "TPCQ75NF2Y:"  # fixed salt the camera's web page puts before the password

# What "infrared only" means to the camera: night vision by infrared, white lights never on,
# infrared switched by the camera's light sensor.
INFRARED_ONLY = {
    "switch": {"night_vision_mode": "inf_night_vision"},
    "common": {"wtl_type": "off", "inf_type": "auto"},
}

Poster = Callable[[str, dict, float], dict]
log = logging.getLogger("solstead")


class LightsError(Exception):
    """The camera could not be reached or refused a request. Never contains credentials."""


def camera_context() -> ssl.SSLContext:
    # The camera is on the controller's own isolated Ethernet link and has a self-signed
    # certificate nobody can check against; the login itself is RSA-encrypted to the camera.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        context.set_ciphers("DEFAULT:AES256-GCM-SHA384")
    except ssl.SSLError:
        pass
    return context


def default_poster(url: str, payload: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json; charset=UTF-8", "Accept": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=camera_context()) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as error:
        # The camera answers its login handshake (and a refused login) with HTTP 401 whose JSON
        # body is the real answer, so read it; callers judge success by its error_code.
        try:
            answer = json.loads(error.read() or b"")
        except (ValueError, OSError):
            answer = None
        if isinstance(answer, dict):
            return answer
        raise LightsError(f"Camera answered HTTP {error.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as error:
        raise LightsError(f"Camera unreachable: {type(error).__name__}") from None


def encrypt_password(password: str, nonce: str, key: str) -> str:
    hashed = hashlib.md5((PASSWORD_PREFIX + password).encode()).hexdigest().upper()
    try:
        public_key = serialization.load_der_public_key(base64.b64decode(urllib.parse.unquote(key)))
        sealed = public_key.encrypt(f"{hashed}:{nonce}".encode(), padding.PKCS1v15())
    except (ValueError, TypeError) as error:
        raise LightsError("Camera sent an unusable login key") from error
    return base64.b64encode(sealed).decode()


def needs_change(image: dict) -> bool:
    return any(
        image.get(section, {}).get(name) != value
        for section, wanted in INFRARED_ONLY.items()
        for name, value in wanted.items()
    )


class CameraLights:
    """Login and image settings over the camera's web API."""

    def __init__(self, host: str, user: str, password: str, poster: Poster = default_poster):
        self.base = f"https://{host}"
        self.user = user or "admin"
        self.password = password
        self.poster = poster
        self._stok: str | None = None

    def login(self) -> None:
        info = self.poster(
            self.base + "/", {"method": "do", "user_management": {"get_encrypt_info": None}},
            TIMEOUT_SECONDS,
        )  # fmt: skip
        data = info.get("data") or {}
        if not data.get("nonce") or not data.get("key"):
            raise LightsError("Camera did not offer a login key")
        answer = self.poster(
            self.base + "/",
            {
                "method": "do",
                "login": {
                    "username": self.user,
                    "password": encrypt_password(self.password, data["nonce"], data["key"]),
                    "passwdType": "md5",
                    "encrypt_type": "2",
                },
            },
            TIMEOUT_SECONDS,
        )
        if answer.get("error_code") != 0 or not answer.get("stok"):
            raise LightsError(f"Camera refused the login (error {answer.get('error_code')})")
        self._stok = str(answer["stok"])

    def _call(self, payload: dict) -> dict:
        for _attempt in (1, 2):
            if self._stok is None:
                self.login()
            answer = self.poster(f"{self.base}/stok={self._stok}/ds", payload, TIMEOUT_SECONDS)
            if answer.get("error_code") == 0:
                return answer
            self._stok = None  # session expired or camera restarted: log in once more
        raise LightsError(f"Camera refused the request (error {answer.get('error_code')})")

    def read(self) -> dict:
        settings = {}
        for section in INFRARED_ONLY:
            answer = self._call({"method": "get", "image": {"name": section}})
            settings[section] = dict((answer.get("image") or {}).get(section) or {})
        return settings

    def set_infrared_only(self) -> None:
        for section, values in INFRARED_ONLY.items():
            self._call({"method": "set", "image": {section: values}})


class NightLights:
    """Checks the camera every half hour and turns the white lights back off if they were on."""

    def __init__(self, lights: CameraLights, report: Callable[[str, str, str], None]):
        self.lights = lights
        self.report = report  # health.record(level, source, text)
        self.checked_unix: int | None = None
        self.camera: dict | None = None
        self.last_error: str | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def check(self) -> bool:
        """Read the camera and correct it. True when it now reports infrared only."""
        try:
            self.camera = self.lights.read()
            if needs_change(self.camera):
                self.lights.set_infrared_only()
                before = self.camera
                self.camera = self.lights.read()
                if needs_change(self.camera):
                    raise LightsError(f"Camera kept its lights at {self.camera}")
                self.report(
                    "info", "camera",
                    "White lights turned off; the camera uses infrared only at night "
                    f"(was {before})",
                )  # fmt: skip
            self.checked_unix = int(time.time())
            if self.last_error:
                self.report("info", "camera", "Camera lights are under control again")
            self.last_error = None
            return True
        except LightsError as error:
            if str(error) != self.last_error:
                self.report("warning", "camera", f"Could not keep the white lights off: {error}")
            self.last_error = str(error)
            return False

    def start(self) -> None:
        if self._thread:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="night-lights", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(TIMEOUT_SECONDS * 2)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                ok = self.check()
            except Exception:  # never let an unexpected answer end the thread
                log.exception("Night lights check failed")
                ok = False
            self._stop.wait(CHECK_SECONDS if ok else RETRY_SECONDS)

    def status(self) -> dict:
        return {
            "night_light": "infrared",
            "checked_unix": self.checked_unix,
            "camera": self.camera,
            "last_error": self.last_error,
        }
