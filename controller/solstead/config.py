"""Controller configuration loaded from a JSON file."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .alerts import PHONE, SmsSettings, TwilioSettings

MIN_TOKEN_LENGTH = 32
CAMERA_SCHEMES = ("rtsp://", "rtsps://", "http://", "https://")
DEFAULT_PORT = 8443


class ConfigError(ValueError):
    """The configuration file is missing something or contains a bad value."""


@dataclass(frozen=True)
class Config:
    storage_path: Path
    api_token: str
    tls_cert: Path
    tls_key: Path
    name: str = "Solstead"
    bind: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    camera_url: str | None = None
    clip_seconds: int = 10
    snapshot_width: int = 960
    min_free_bytes: int = 2 * 1024**3
    storage_require_mount: bool = True
    # Event recording (needs camera_url and camera_onvif_url).
    camera_onvif_url: str | None = None
    camera_user: str = ""
    camera_password: str = ""
    motion_topics: tuple[str, ...] = ("Motion",)
    # "infrared": the controller keeps the camera's white lights off so night vision is infrared
    # only (VIGI web API, same account as ONVIF). "camera": leave lighting to the camera's settings.
    camera_night_light: str = "infrared"
    event_pre_seconds: int = 10
    event_post_seconds: int = 30
    event_hold_seconds: int = 10
    event_max_seconds: int = 300
    segment_seconds: int = 2
    buffer_seconds: int = 60
    # Plaintext video (the pre-event buffer and clips being assembled) stays in RAM; unset means
    # /dev/shm. Only sealed recordings are written to the SSD once keys are enrolled.
    buffer_path: Path | None = None
    events_allocation_bytes: int = 20 * 1024**3
    # Live view (uses camera_url when camera_live_url is unset).
    camera_live_url: str | None = None
    live_segment_seconds: int = 1
    live_idle_seconds: int = 20
    live_path: str | None = None
    # Owner-adjustable settings (time-lapse) are stored beside config.json.
    settings_path: Path | None = None
    # Public keys recordings are sealed to, enrolled from the owner's phone.
    recipients_path: Path | None = None
    # Owner-chosen telemetry retention, also beside config.json.
    telemetry_settings_path: Path | None = None
    # The owner's Victron solar charger and its Instant Readout key (mode 0600), beside config.json.
    charger_settings_path: Path | None = None
    # The battery behind the solar charger: "lifepo4" or "agm", and its rated amp-hours.
    battery_chemistry: str = "lifepo4"
    battery_capacity_ah: float = 100.0
    # The battery's counted state of charge, beside config.json.
    battery_state_path: Path | None = None
    # The owner's preferred uplink (Wi-Fi or cellular), beside config.json.
    uplink_settings_path: Path | None = None
    # Owner-drawn motion areas and shadow filtering, beside config.json.
    motion_settings_path: Path | None = None
    # The owner's pause of automatic recording and its end time, beside config.json.
    pause_path: Path | None = None
    # A small stream the controller checks motion on; unset uses camera_live_url, then camera_url.
    camera_motion_url: str | None = None
    # Person/vehicle recognition model (deploy/fetch-model.sh puts it beside config.json).
    recognition_model_path: Path | None = None
    # Text alerts when motion opens an event: through the cellular modem, then optionally Twilio.
    sms_to: tuple[str, ...] = ()
    sms_cooldown_seconds: int = 60
    sms_via_modem: bool = True
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    sms_from: str = ""  # the Twilio number

    @property
    def sms(self) -> SmsSettings | None:
        if not self.sms_to:
            return None
        twilio = None
        if self.twilio_account_sid:
            twilio = TwilioSettings(self.twilio_account_sid, self.twilio_auth_token, self.sms_from)
        return SmsSettings(self.sms_to, self.sms_cooldown_seconds, self.sms_via_modem, twilio)

    @property
    def night_light_managed(self) -> bool:
        return bool(
            self.camera_night_light == "infrared" and self.camera_onvif_url and self.camera_user
        )

    @property
    def events_enabled(self) -> bool:
        return bool(self.camera_url and self.camera_onvif_url)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Config:
        for key in ("storage_path", "api_token", "tls_cert", "tls_key"):
            if not data.get(key):
                raise ConfigError(f"{key} is required")
        if len(data["api_token"]) < MIN_TOKEN_LENGTH:
            raise ConfigError(f"api_token must contain at least {MIN_TOKEN_LENGTH} characters")
        port = data.get("port", DEFAULT_PORT)
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise ConfigError("port must be an integer between 1 and 65535")
        clip_seconds = data.get("clip_seconds", 10)
        if not isinstance(clip_seconds, int) or not 1 <= clip_seconds <= 300:
            raise ConfigError("clip_seconds must be an integer between 1 and 300")
        camera_url = data.get("camera_url") or None
        if camera_url is not None and not camera_url.startswith(CAMERA_SCHEMES):
            raise ConfigError("camera_url must be an rtsp:// or http:// stream URL")
        live_url = data.get("camera_live_url") or None
        if live_url is not None and not live_url.startswith(CAMERA_SCHEMES):
            raise ConfigError("camera_live_url must be an rtsp:// or http:// stream URL")
        motion_url = data.get("camera_motion_url") or None
        if motion_url is not None and not motion_url.startswith(CAMERA_SCHEMES):
            raise ConfigError("camera_motion_url must be an rtsp:// or http:// stream URL")
        onvif_url = data.get("camera_onvif_url") or None
        if onvif_url is not None and not onvif_url.startswith(("http://", "https://")):
            raise ConfigError("camera_onvif_url must be an HTTP URL")
        for key, low, high in (
            ("event_pre_seconds", 0, 60),
            ("event_post_seconds", 0, 300),
            ("event_hold_seconds", 0, 120),
            ("event_max_seconds", 10, 3600),
            ("segment_seconds", 1, 10),
            ("buffer_seconds", 10, 600),
            ("live_segment_seconds", 1, 10),
            ("live_idle_seconds", 5, 600),
        ):
            value = data.get(key)
            if value is not None and (not isinstance(value, int) or not low <= value <= high):
                raise ConfigError(f"{key} must be an integer between {low} and {high}")
        night_light = data.get("camera_night_light", "infrared")
        if night_light not in ("infrared", "camera"):
            raise ConfigError('camera_night_light must be "infrared" or "camera"')
        chemistry = data.get("battery_chemistry", "lifepo4")
        if chemistry not in ("lifepo4", "agm"):
            raise ConfigError('battery_chemistry must be "lifepo4" or "agm"')
        capacity_ah = data.get("battery_capacity_ah", 100)
        if (
            isinstance(capacity_ah, bool)
            or not isinstance(capacity_ah, int | float)
            or not 1 <= capacity_ah <= 2000
        ):
            raise ConfigError("battery_capacity_ah must be a number of amp-hours, 1 to 2000")
        capacity_ah = float(capacity_ah)
        topics = data.get("motion_topics", ["Motion"])
        if not isinstance(topics, list) or not all(isinstance(t, str) and t for t in topics):
            raise ConfigError("motion_topics must be a list of strings")
        sms_to = data.get("sms_to") or []
        if isinstance(sms_to, str):
            sms_to = [sms_to]
        if not isinstance(sms_to, list) or not all(
            isinstance(n, str) and PHONE.match(n) for n in sms_to
        ):
            raise ConfigError("sms_to must list phone numbers like +17055551234")
        sms_from = str(data.get("sms_from") or "")
        sid = str(data.get("twilio_account_sid") or "")
        auth = str(data.get("twilio_auth_token") or "")
        if (sid or auth or sms_from) and not (
            PHONE.match(sms_from) and sid.startswith("AC") and auth
        ):
            raise ConfigError(
                "Twilio needs all of sms_from (+E.164), twilio_account_sid (AC…) and "
                "twilio_auth_token"
            )
        via_modem = data.get("sms_via_modem", True)
        if not isinstance(via_modem, bool):
            raise ConfigError("sms_via_modem must be true or false")
        if sms_to and not (via_modem or sid):
            raise ConfigError("sms_to needs sms_via_modem or a Twilio account to send through")
        cooldown = data.get("sms_cooldown_seconds", 60)
        if not isinstance(cooldown, int) or not 0 <= cooldown <= 86400:
            raise ConfigError("sms_cooldown_seconds must be an integer between 0 and 86400")
        return cls(
            storage_path=Path(data["storage_path"]),
            api_token=data["api_token"],
            tls_cert=Path(data["tls_cert"]),
            tls_key=Path(data["tls_key"]),
            name=str(data.get("name", "Solstead")),
            bind=str(data.get("bind", "127.0.0.1")),
            port=port,
            camera_url=camera_url,
            clip_seconds=clip_seconds,
            snapshot_width=int(data.get("snapshot_width", 960)),
            min_free_bytes=int(data.get("min_free_bytes", 2 * 1024**3)),
            storage_require_mount=bool(data.get("storage_require_mount", True)),
            camera_onvif_url=onvif_url,
            camera_user=str(data.get("camera_user", "")),
            camera_password=str(data.get("camera_password", "")),
            motion_topics=tuple(topics),
            camera_night_light=night_light,
            event_pre_seconds=int(data.get("event_pre_seconds", 10)),
            event_post_seconds=int(data.get("event_post_seconds", 30)),
            event_hold_seconds=int(data.get("event_hold_seconds", 10)),
            event_max_seconds=int(data.get("event_max_seconds", 300)),
            segment_seconds=int(data.get("segment_seconds", 2)),
            buffer_seconds=int(data.get("buffer_seconds", 60)),
            events_allocation_bytes=int(data.get("events_allocation_bytes", 20 * 1024**3)),
            camera_live_url=live_url,
            live_segment_seconds=int(data.get("live_segment_seconds", 1)),
            live_idle_seconds=int(data.get("live_idle_seconds", 20)),
            live_path=data.get("live_path") or None,
            settings_path=Path(data["settings_path"]) if data.get("settings_path") else None,
            buffer_path=Path(data["buffer_path"]) if data.get("buffer_path") else None,
            recipients_path=(
                Path(data["recipients_path"]) if data.get("recipients_path") else None
            ),
            telemetry_settings_path=(
                Path(data["telemetry_settings_path"])
                if data.get("telemetry_settings_path")
                else None
            ),
            charger_settings_path=(
                Path(data["charger_settings_path"]) if data.get("charger_settings_path") else None
            ),
            uplink_settings_path=(
                Path(data["uplink_settings_path"]) if data.get("uplink_settings_path") else None
            ),
            battery_chemistry=chemistry,
            battery_capacity_ah=capacity_ah,
            battery_state_path=(
                Path(data["battery_state_path"]) if data.get("battery_state_path") else None
            ),
            motion_settings_path=(
                Path(data["motion_settings_path"]) if data.get("motion_settings_path") else None
            ),
            pause_path=Path(data["pause_path"]) if data.get("pause_path") else None,
            camera_motion_url=motion_url,
            recognition_model_path=(
                Path(data["recognition_model_path"]) if data.get("recognition_model_path") else None
            ),
            twilio_account_sid=sid,
            twilio_auth_token=auth,
            sms_from=sms_from,
            sms_to=tuple(sms_to),
            sms_cooldown_seconds=cooldown,
            sms_via_modem=via_modem,
        )

    @classmethod
    def load(cls, path: Path | str) -> Config:
        path = Path(path)
        try:
            data = json.loads(path.read_text())
        except OSError as error:
            raise ConfigError(f"Cannot read configuration: {error}") from None
        except json.JSONDecodeError as error:
            raise ConfigError(f"Configuration is not valid JSON: {error}") from None
        if not isinstance(data, dict):
            raise ConfigError("Configuration must be a JSON object")
        # Provisioning writes these as null; either way they live beside config.json.
        data["settings_path"] = data.get("settings_path") or str(path.with_name("timelapse.json"))
        data["recipients_path"] = data.get("recipients_path") or str(
            path.with_name("recipients.json")
        )
        data["telemetry_settings_path"] = data.get("telemetry_settings_path") or str(
            path.with_name("telemetry.json")
        )
        data["charger_settings_path"] = data.get("charger_settings_path") or str(
            path.with_name("charger.json")
        )
        data["battery_state_path"] = data.get("battery_state_path") or str(
            path.with_name("battery.json")
        )
        data["uplink_settings_path"] = data.get("uplink_settings_path") or str(
            path.with_name("uplink.json")
        )
        data["motion_settings_path"] = data.get("motion_settings_path") or str(
            path.with_name("motion.json")
        )
        data["pause_path"] = data.get("pause_path") or str(path.with_name("pause.json"))
        data["recognition_model_path"] = data.get("recognition_model_path") or str(
            path.with_name("ssd_mobilenet_v1_12.onnx")
        )
        return cls.from_dict(data)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in (
            "storage_path", "tls_cert", "tls_key", "settings_path", "buffer_path",
            "recipients_path", "telemetry_settings_path", "charger_settings_path",
            "uplink_settings_path", "motion_settings_path", "recognition_model_path", "pause_path",
            "battery_state_path",
        ):  # fmt: skip
            if data[key] is not None:
                data[key] = str(data[key])
        data["motion_topics"] = list(self.motion_topics)
        data["sms_to"] = list(self.sms_to)
        return data
