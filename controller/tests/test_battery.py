import json

import pytest

from solstead.battery import AGM, LIFEPO4, Battery


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(tmp_path=None, chemistry="lifepo4", boot="boot-1", clock=None):
    path = tmp_path / "battery.json" if tmp_path else None
    return Battery(chemistry, 100, path, clock=clock or Clock(), boot=lambda: boot)


def test_lifepo4_curve_is_flat_in_the_middle_and_steep_at_the_ends():
    assert LIFEPO4.soc_at(9.0) == 0
    assert LIFEPO4.soc_at(14.4) == 100
    assert LIFEPO4.soc_at(13.15) == pytest.approx(55)
    # 0.1 V across the plateau is 30 points; across the knee it is 3.
    assert LIFEPO4.soc_at(13.2) - LIFEPO4.soc_at(13.1) == pytest.approx(30)
    assert LIFEPO4.soc_at(12.9) - LIFEPO4.soc_at(12.8) == pytest.approx(3)
    assert AGM.soc_at(12.0) == 25 and AGM.soc_at(12.6) == 85


def test_voltage_estimate_needs_rest_and_gives_a_range():
    battery = make()
    battery.update(13.15, -0.8, "off")
    assert battery.estimate()["method"] is None  # not resting long enough yet
    battery.clock.now += 400
    battery.update(13.15, -0.8, "off")
    estimate = battery.estimate()
    assert estimate["method"] == "voltage" and estimate["soc_percent"] == 55
    assert (estimate["soc_low"], estimate["soc_high"]) == (40, 70)
    assert battery.soc is None  # the plateau never anchors the count
    battery.update(13.6, 5.0, "bulk")
    assert battery.estimate()["method"] is None  # charging voltage is not believed


def test_float_anchors_full_and_current_is_counted():
    battery = make()
    battery.update(13.5, 0.5, "float")
    assert battery.soc == 100 and battery.anchor == "full"
    for _ in range(360):  # one hour at -1 A, a reading every 10 s
        battery.clock.now += 10
        battery.update(13.25, -1.0, "off")
    assert battery.soc == pytest.approx(99, abs=0.01)
    estimate = battery.estimate()
    assert estimate["method"] == "counted" and estimate["soc_percent"] == 99
    assert estimate["usable_wh"] == round(89 * 12.8)  # 10% kept in reserve
    # Charging counts in, less the charge efficiency, and never past full.
    battery.clock.now += 120
    battery.update(13.8, 40.0, "bulk")
    assert battery.soc == 100


def test_knee_voltage_corrects_a_count_that_drifted_high():
    battery = make()
    battery.update(13.5, 0.5, "float")
    battery.clock.now += 10
    battery.update(12.85, -0.5, "off")
    battery.clock.now += 400
    battery.update(12.85, -0.5, "off")
    assert battery.anchor == "voltage" and battery.soc == pytest.approx(18.5)


def test_a_long_gap_drops_the_count():
    battery = make()
    battery.update(13.5, 0.5, "float")
    battery.clock.now += 3600
    battery.update(13.2, -1.0, "off")
    assert battery.soc is None


def test_count_survives_a_restart_but_not_a_reboot(tmp_path):
    battery = make(tmp_path)
    battery.update(13.5, 0.5, "float")
    saved = json.loads((tmp_path / "battery.json").read_text())
    assert saved["ah"] == 100 and saved["boot_id"] == "boot-1"
    assert make(tmp_path).soc == 100
    assert make(tmp_path, boot="boot-2").soc is None  # the Pi may have been off a long time
    assert make(tmp_path, chemistry="agm").soc is None  # a different battery


def test_unknown_chemistry_is_refused():
    with pytest.raises(ValueError):
        Battery("nicad")
