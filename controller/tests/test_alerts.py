import subprocess

import pytest

from solstead.alerts import (
    SendError,
    SmsAlerter,
    SmsSettings,
    TwilioSettings,
    describe,
    message,
    modem_send,
)
from solstead.config import Config, ConfigError
from tests.test_config import GOOD
from tests.test_events import Scenario

TWILIO = TwilioSettings("AC123", "secret", "+12045550100")
SETTINGS = SmsSettings(("+17055550123",), cooldown_seconds=60, twilio=TWILIO)
SMS = {
    "twilio_account_sid": "AC123",
    "twilio_auth_token": "secret",
    "sms_from": "+12045550100",
    "sms_to": ["+17055550123"],
}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def make(send=None, reports=None):
    sent = []
    clock = Clock()
    alerter = SmsAlerter(
        SETTINGS,
        "Cabin",
        senders=[("modem", send or (lambda to, body: sent.append((to, body))))],
        report=lambda level, text: (reports if reports is not None else []).append((level, text)),
        clock=clock,
    )
    alerter._thread = object()  # deliver by hand instead of on a thread
    return alerter, sent, clock


def drain(alerter):
    while not alerter._queue.empty():
        alerter.deliver(alerter._queue.get_nowait(), retry_seconds=0)


@pytest.mark.parametrize(
    ("trigger", "label"),
    [
        ("person", "Person"),
        ("animal", "Animal"),
        ("vehicle", "Vehicle"),
        ("tns1:RuleEngine/CellMotionDetector/Motion", "Motion"),
        ("motion", "Motion"),
    ],
)
def test_describe_names_recognised_kinds(trigger, label):
    assert describe(trigger) == label


def test_message_names_the_kind():
    assert message("Cabin", "person", 0).startswith("Cabin: Person detected at ")
    assert message("Cabin", "animal", 0).startswith("Cabin: Animal detected at ")
    assert message("Cabin", "motion", 0).startswith("Cabin: Motion at ")


def test_each_kind_texts_once_per_cooldown():
    alerter, sent, clock = make()
    assert alerter.event_started(clock.now, "person")
    assert alerter.event_started(clock.now, "animal")  # a different kind is news
    clock.now += 30
    assert not alerter.event_started(clock.now, "person")
    clock.now += 31
    assert alerter.event_started(clock.now, "person")
    drain(alerter)
    assert [body.split(" at ")[0] for _, body in sent] == [
        "Cabin: Person detected",
        "Cabin: Animal detected",
        "Cabin: Person detected",
    ]
    assert all(to == "+17055550123" for to, _ in sent)
    assert alerter.status()["sent"] == 3 and alerter.status()["skipped"] == 1


def test_failed_send_is_retried_then_reported():
    calls = []
    reports = []

    def flaky(to, body):
        calls.append(body)
        if len(calls) <= 3:
            raise RuntimeError("Could not reach Twilio: URLError")

    alerter, _, clock = make(send=flaky, reports=reports)
    alerter.event_started(clock.now, "person")
    drain(alerter)
    assert len(calls) == 2 and alerter.last_error.startswith("Could not reach")
    assert reports == [("warning", "Text alert failed: Could not reach Twilio: URLError")]
    clock.now += 61
    alerter.event_started(clock.now, "person")
    drain(alerter)  # third call fails, retry succeeds
    assert alerter.last_error is None and alerter.sent == 1
    assert reports[-1] == ("info", "Text alerts are being delivered again")


def test_disabled_without_settings():
    alerter = SmsAlerter(None)
    assert not alerter.enabled and not alerter.event_started(0, "person")


def test_recorder_calls_on_start_once_per_event(tmp_path):
    s = Scenario(tmp_path)
    started = []
    s.recorder.on_start = lambda at, trigger: started.append((at, trigger))
    s.recorder.motion(True, s.now, "person")
    s.recorder.motion(True, s.now + 1, "animal")  # same event, extended
    assert started == [(s.now, "person")]


def test_recorder_survives_a_failing_alert(tmp_path):
    s = Scenario(tmp_path)

    def boom(at, trigger):
        raise RuntimeError("no")

    s.recorder.on_start = boom
    s.recorder.motion(True, s.now, "person")
    assert s.recorder.active


def test_config_reads_sms_settings():
    config = Config.from_dict({**GOOD, **SMS, "sms_cooldown_seconds": 0})
    assert config.sms == SmsSettings(("+17055550123",), 0, True, TWILIO)
    assert Config.from_dict(GOOD).sms is None
    modem_only = Config.from_dict({**GOOD, "sms_to": ["+17055550123"]}).sms
    assert modem_only == SmsSettings(("+17055550123",), 60, True, None)
    assert Config.from_dict({**GOOD, **SMS, "sms_to": "+17055550123"}).sms_to == ("+17055550123",)
    assert Config.from_dict({**GOOD, **SMS}).to_dict()["sms_to"] == ["+17055550123"]


@pytest.mark.parametrize(
    "bad",
    [
        {"sms_to": ["7055550123"]},
        {"sms_from": ""},
        {"twilio_account_sid": "x"},
        {"twilio_auth_token": ""},
        {"sms_cooldown_seconds": -1},
        {"twilio_account_sid": "", "twilio_auth_token": "", "sms_from": "", "sms_via_modem": False},
    ],
)
def test_config_rejects_incomplete_sms_settings(bad):
    with pytest.raises(ConfigError, match="sms|Twilio"):
        Config.from_dict({**GOOD, **SMS, **bad})


def test_twilio_request_shape(monkeypatch):
    import urllib.parse

    from solstead import alerts

    seen = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def urlopen(request, timeout):
        seen["url"], seen["data"] = request.full_url, request.data
        seen["auth"] = request.get_header("Authorization")
        return Response()

    monkeypatch.setattr(alerts.urllib.request, "urlopen", urlopen)
    alerts.twilio_send(TWILIO, "+17055550123", "Cabin: Person detected")
    assert seen["url"] == "https://api.twilio.com/2010-04-01/Accounts/AC123/Messages.json"
    assert urllib.parse.parse_qs(seen["data"].decode()) == {
        "To": ["+17055550123"],
        "From": ["+12045550100"],
        "Body": ["Cabin: Person detected"],
    }
    assert seen["auth"] == "Basic QUMxMjM6c2VjcmV0"


class Mmcli:
    def __init__(self, fail_send=False):
        self.calls = []
        self.fail_send = fail_send

    def __call__(self, args, capture_output, text, timeout):
        self.calls.append(args)
        if "--send" in args and self.fail_send:
            return subprocess.CompletedProcess(args, 1, "", "error: couldn't send: no service\n")
        out = ""
        if any(a.startswith("--messaging-create-sms") for a in args):
            out = "Successfully created new SMS: /org/freedesktop/ModemManager1/SMS/3\n"
        return subprocess.CompletedProcess(args, 0, out, "")


def test_modem_send_creates_sends_and_deletes():
    mmcli = Mmcli()
    modem_send("+17055550123", "Craig's cabin: Person detected", runner=mmcli)
    assert mmcli.calls == [
        ["mmcli", "-m", "any",
         "--messaging-create-sms=text='Craigs cabin: Person detected',number='+17055550123'"],
        ["mmcli", "-s", "/org/freedesktop/ModemManager1/SMS/3", "--send"],
        ["mmcli", "-m", "any", "--messaging-delete-sms=/org/freedesktop/ModemManager1/SMS/3"],
    ]  # fmt: skip


def test_modem_send_failure_still_deletes_and_raises():
    mmcli = Mmcli(fail_send=True)
    with pytest.raises(SendError, match="no service"):
        modem_send("+17055550123", "x", runner=mmcli)
    assert mmcli.calls[-1][-1].startswith("--messaging-delete-sms=")


def test_modem_send_without_modemmanager():
    def missing(*args, **kwargs):
        raise FileNotFoundError

    with pytest.raises(SendError, match="not installed"):
        modem_send("+17055550123", "x", runner=missing)


def test_falls_back_to_twilio_when_the_modem_cannot_send():
    sent = []

    def modem(to, body):
        raise SendError("Modem could not send: no service")

    alerter = SmsAlerter(
        SETTINGS, "Cabin",
        senders=[("modem", modem), ("twilio", lambda to, body: sent.append(to))],
    )  # fmt: skip
    assert alerter.deliver("hi", retry_seconds=0)
    assert sent == ["+17055550123"] and alerter.last_via == "twilio"
    assert alerter.status()["via"] == ["modem", "twilio"]


def test_default_senders_follow_settings():
    assert [v for v, _ in SmsAlerter(SETTINGS).senders] == ["modem", "twilio"]
    modem_only = SmsSettings(("+17055550123",))
    assert [v for v, _ in SmsAlerter(modem_only).senders] == ["modem"]
