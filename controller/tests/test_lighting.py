import base64
import hashlib

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from solstead.config import Config, ConfigError
from solstead.lighting import CameraLights, LightsError, NightLights, needs_change
from tests.test_config import GOOD

KEY = rsa.generate_private_key(public_exponent=65537, key_size=1024)
PUBLIC = base64.b64encode(
    KEY.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
).decode()


class FakeVigi:
    """The camera's web API as far as the controller uses it."""

    def __init__(self, password="secret", mode="wtl_night_vision", wtl="auto"):
        self.password = password
        self.image = {
            "switch": {"night_vision_mode": mode, "flip_type": "off"},
            "common": {"wtl_type": wtl, "inf_type": "auto", "brightness": "50"},
        }
        self.calls = []
        self.stok = "abc123"
        self.ignore_sets = False
        self.down = False

    def __call__(self, url, payload, timeout):
        if self.down:
            raise LightsError("Camera unreachable: TimeoutError")
        self.calls.append((url, payload))
        if url == "https://192.168.0.127/":
            if "user_management" in payload:
                return {"error_code": -40401, "data": {"nonce": "N1", "key": PUBLIC}}
            sealed = base64.b64decode(payload["login"]["password"])
            plain = KEY.decrypt(sealed, padding.PKCS1v15()).decode()
            hashed = hashlib.md5(f"TPCQ75NF2Y:{self.password}".encode()).hexdigest().upper()
            if plain != f"{hashed}:N1" or payload["login"]["username"] != "admin":
                return {"error_code": -40210}
            return {"error_code": 0, "stok": self.stok}
        if url != f"https://192.168.0.127/stok={self.stok}/ds":
            return {"error_code": -40401}
        if payload["method"] == "get":
            name = payload["image"]["name"]
            return {"error_code": 0, "image": {name: dict(self.image[name])}}
        if not self.ignore_sets:
            for section, values in payload["image"].items():
                self.image[section].update(values)
        return {"error_code": 0}


def keeper(camera):
    reports = []
    lights = CameraLights("192.168.0.127", "admin", camera.password, poster=camera)
    return NightLights(lights, lambda *r: reports.append(r)), reports


def test_turns_white_lights_off_and_keeps_infrared():
    camera = FakeVigi()
    night, reports = keeper(camera)
    assert night.check()
    assert camera.image["switch"]["night_vision_mode"] == "inf_night_vision"
    assert camera.image["common"]["wtl_type"] == "off"
    assert camera.image["common"]["inf_type"] == "auto"
    assert camera.image["common"]["brightness"] == "50"  # other settings untouched
    assert [r[0] for r in reports] == ["info"] and "infrared only" in reports[0][2]
    assert night.status()["camera"]["common"]["wtl_type"] == "off"


def test_already_infrared_only_changes_nothing():
    camera = FakeVigi(mode="inf_night_vision", wtl="off")
    night, reports = keeper(camera)
    assert night.check()
    assert [p["method"] for _, p in camera.calls if "method" in p and "image" in p] == [
        "get",
        "get",
    ]
    assert reports == [] and night.checked_unix is not None


def test_logs_in_again_when_session_expires():
    camera = FakeVigi(mode="inf_night_vision", wtl="off")
    night, _ = keeper(camera)
    night.check()
    camera.stok = "fresh"  # camera restarted
    assert night.check()
    logins = [p for _, p in camera.calls if "login" in p]
    assert len(logins) == 2


def test_wrong_password_reported_once():
    camera = FakeVigi()
    night, reports = keeper(camera)
    camera.password = "changed"
    assert not night.check() and not night.check()
    assert len(reports) == 1 and reports[0][0] == "warning"
    assert "secret" not in reports[0][2] and "refused the login" in reports[0][2]
    camera.password = "secret"
    assert night.check()
    assert reports[-1] == ("info", "camera", "Camera lights are under control again")


def test_camera_that_ignores_the_change_is_a_warning():
    camera = FakeVigi()
    camera.ignore_sets = True
    night, reports = keeper(camera)
    assert not night.check()
    assert reports[0][0] == "warning" and night.last_error


def test_unreachable_camera():
    camera = FakeVigi()
    camera.down = True
    night, reports = keeper(camera)
    assert not night.check()
    assert "unreachable" in night.last_error


def test_needs_change():
    assert needs_change({})
    assert not needs_change(
        {"switch": {"night_vision_mode": "inf_night_vision"},
         "common": {"wtl_type": "off", "inf_type": "auto"}}
    )  # fmt: skip


def test_config_night_light():
    onvif = {"camera_url": "rtsp://cam/1", "camera_onvif_url": "http://cam:2020/onvif/device_service",
             "camera_user": "admin", "camera_password": "pw"}  # fmt: skip
    config = Config.from_dict({**GOOD, **onvif})
    assert config.camera_night_light == "infrared" and config.night_light_managed
    assert Config.from_dict(config.to_dict()) == config
    assert not Config.from_dict(
        {**GOOD, **onvif, "camera_night_light": "camera"}
    ).night_light_managed
    assert not Config.from_dict(GOOD).night_light_managed
    with pytest.raises(ConfigError):
        Config.from_dict({**GOOD, "camera_night_light": "white"})


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_default_poster_reads_the_body_of_a_401(monkeypatch):
    import io
    import json
    import urllib.error

    from solstead import lighting

    handshake = {"error_code": -40401, "data": {"code": -40407, "nonce": "N1", "key": PUBLIC}}

    def urlopen(request, timeout, context):
        if b"get_encrypt_info" in request.data:
            raise urllib.error.HTTPError(
                request.full_url,
                401,
                "Unauthorized",
                {},
                io.BytesIO(json.dumps(handshake).encode()),
            )
        raise urllib.error.HTTPError(request.full_url, 500, "Error", {}, io.BytesIO(b"<html>"))

    monkeypatch.setattr(lighting.urllib.request, "urlopen", urlopen)
    url = "https://192.168.0.127/"
    assert (
        lighting.default_poster(url, {"user_management": {"get_encrypt_info": None}}, 1)
        == handshake
    )
    with pytest.raises(LightsError, match="HTTP 500"):
        lighting.default_poster(url, {"method": "do"}, 1)


def test_default_poster_returns_json(monkeypatch):
    from solstead import lighting

    monkeypatch.setattr(
        lighting.urllib.request, "urlopen", lambda *a, **k: FakeResponse(b'{"error_code": 0}')
    )
    assert lighting.default_poster("https://cam/", {}, 1) == {"error_code": 0}
