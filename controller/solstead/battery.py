"""Battery state of charge from the solar charger's readings.

The battery is a 12 V pack whose chemistry and size the owner sets in config.json. All of the
system's loads hang off the Victron's load output, so the charger's battery current is the net
current into or out of the battery. That makes coulomb counting possible: amp-hours are added
up from every reading, and the count is anchored whenever the battery is known to be full (the
charger has finished absorption) or the resting voltage is on a steep, readable part of the curve.

Voltage alone says little about a LiFePO4 battery: it rests between about 13.0 and 13.3 V from
roughly 30% to 90%, so a 0.05 V error moves the answer by tens of percent. A voltage-only
estimate is therefore given with a range (`soc_low`..`soc_high`), and is only made while the
battery is resting (not charging, light load), because charging lifts the voltage well above
its resting value for a while afterwards. The 10.0-12.0 V and 13.3-13.6 V ends of the curve are
steep enough to read to within a few percent; there the count is (re)anchored.

Lead-acid (AGM) remains available as a profile for the old bench bank.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("solstead")

SAVE_SECONDS = 300  # write the count to disk this often
MAX_STEP_SECONDS = 120  # a longer gap between readings is not integrated
LOST_SECONDS = 1800  # a longer gap loses the count: the battery may have charged unseen
REST_SECONDS = 300  # not charging for this long before the resting voltage is believed
VOLTAGE_MARGIN_V = 0.05  # reading error plus temperature and load: sets the voltage range
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
FULL_STATES = ("float", "storage")


@dataclass(frozen=True)
class Profile:
    chemistry: str
    # Resting (open-circuit) voltage -> state of charge, rising.
    curve: tuple[tuple[float, float], ...]
    usable_fraction: float  # of nominal capacity, for the usable energy remaining
    charge_efficiency: float  # amp-hours stored per amp-hour put in
    low_soc: float  # warn at or below this
    recovered_soc: float  # all clear at or above this
    critical_v: float  # any reading below this is an error: the load disconnect is close
    anchor_low_soc: float  # resting voltage at or below this SoC is precise enough to anchor
    anchor_high_soc: float  # and at or above this
    nominal_v: float = 12.8

    def soc_at(self, volts: float) -> float:
        curve = self.curve
        if volts <= curve[0][0]:
            return curve[0][1]
        for (v0, s0), (v1, s1) in zip(curve, curve[1:], strict=False):
            if volts <= v1:
                return s0 + (s1 - s0) * (volts - v0) / (v1 - v0)
        return curve[-1][1]


# 12.8 V (4S) LiFePO4 at rest, about 25 °C. Flat from about 13.0 to 13.3 V.
LIFEPO4 = Profile(
    chemistry="lifepo4",
    # fmt: off
    curve=(
        (10.0, 0),
        (12.0, 9),
        (12.5, 14),
        (12.8, 17),
        (12.9, 20),
        (13.0, 30),
        (13.1, 40),
        (13.2, 70),
        (13.25, 80),
        (13.3, 90),
        (13.4, 99),
        (13.6, 100),
    ),
    # fmt: on
    usable_fraction=0.9,
    charge_efficiency=0.99,
    low_soc=20,  # about 12.9 V at rest; a 100 Ah battery still holds roughly 1.5 days at 10 W
    recovered_soc=40,
    critical_v=12.2,  # below the knee; the charger's load disconnect should be set at 12.0 V
    anchor_low_soc=20,
    anchor_high_soc=99,
)

# 12 V AGM at rest, about 25 °C.
AGM = Profile(
    chemistry="agm",
    # fmt: off
    curve=(
        (11.5, 0),
        (11.8, 10),
        (12.0, 25),
        (12.2, 45),
        (12.4, 65),
        (12.6, 85),
        (12.8, 100),
    ),
    # fmt: on
    usable_fraction=0.5,
    charge_efficiency=0.85,
    low_soc=25,  # 12.0 V, the old threshold
    recovered_soc=85,  # 12.6 V
    critical_v=11.9,
    anchor_low_soc=0,  # lead-acid voltage is readable throughout; anchor only when full
    anchor_high_soc=101,
)

PROFILES = {p.chemistry: p for p in (LIFEPO4, AGM)}


def boot_id() -> str | None:
    try:
        return BOOT_ID.read_text().strip()
    except OSError:
        return None


class Battery:
    """Coulomb counter plus resting-voltage estimate for one battery."""

    def __init__(
        self,
        chemistry: str = "lifepo4",
        capacity_ah: float = 100.0,
        path: Path | None = None,
        clock=time.monotonic,
        boot=boot_id,
    ) -> None:
        if chemistry not in PROFILES:
            raise ValueError(f"Unknown battery chemistry {chemistry!r}")
        self.profile = PROFILES[chemistry]
        self.capacity_ah = float(capacity_ah)
        self.path = path
        self.clock = clock
        self.boot = boot
        self.ah: float | None = None  # amp-hours in the battery, when the count is anchored
        self.anchor: str | None = None  # "full" or "voltage"
        self.anchored_unix: float | None = None
        self.volts: float | None = None
        self.amps: float | None = None
        self.voltage_soc: float | None = None  # last resting-voltage estimate
        self._last: float | None = None
        self._resting_since: float | None = None
        self._saved = clock()
        self._load()

    # ---- readings ------------------------------------------------------------------------

    def update(self, volts: float | None, amps: float | None, state: str | None) -> None:
        now = self.clock()
        if self._last is not None and self.ah is not None:
            gap = now - self._last
            if gap > LOST_SECONDS:
                self._lose("gap")
            elif gap <= MAX_STEP_SECONDS and amps is not None:
                efficiency = self.profile.charge_efficiency if amps > 0 else 1.0
                self.ah += amps * efficiency * gap / 3600
                self.ah = min(max(self.ah, 0.0), self.capacity_ah)
        self._last = now
        self.volts, self.amps = volts, amps

        if state in FULL_STATES:
            self._set_anchor(self.capacity_ah, "full")
        resting = amps is not None and amps <= 0.1 and amps >= -0.05 * self.capacity_ah
        if not resting:
            self._resting_since = None
            if amps is not None and amps > 0.1:
                self.voltage_soc = None  # charging lifts the voltage; wait for rest again
        elif self._resting_since is None:
            self._resting_since = now
        if volts is not None and self._resting_since is not None:
            if now - self._resting_since >= REST_SECONDS:
                self._from_rest(volts)
        if now - self._saved >= SAVE_SECONDS:
            self.save()

    def _from_rest(self, volts: float) -> None:
        profile = self.profile
        self.voltage_soc = profile.soc_at(volts)
        soc = self.voltage_soc
        readable = soc <= profile.anchor_low_soc or soc >= profile.anchor_high_soc
        if not readable:
            return
        counted = self.soc
        # Anchor when nothing is counted yet, or the count has drifted from a voltage that can
        # be trusted. On the low end only a count that is too high is corrected eagerly, because
        # that is the dangerous direction.
        if counted is None or abs(counted - soc) > 10:
            self._set_anchor(self.capacity_ah * soc / 100, "voltage")

    def _set_anchor(self, ah: float, how: str) -> None:
        changed = self.ah is None or abs(self.ah - ah) > 0.01 * self.capacity_ah
        self.ah, self.anchor = ah, how
        self.anchored_unix = time.time()
        if changed:
            self.save()

    def _lose(self, why: str) -> None:
        log.info("Battery count dropped (%s); waiting for a full charge or a readable voltage", why)
        self.ah = None
        self.anchor = None

    # ---- estimate ------------------------------------------------------------------------

    @property
    def soc(self) -> float | None:
        """Counted state of charge, percent, or None until anchored."""
        if self.ah is None:
            return None
        return 100 * self.ah / self.capacity_ah

    def estimate(self) -> dict:
        """The best current estimate, with how it was made and how precise it is."""
        profile = self.profile
        base = {
            "chemistry": profile.chemistry,
            "capacity_ah": self.capacity_ah,
            "battery_v": self.volts,
            "battery_a": self.amps,
            "anchor": self.anchor,
            "anchored_unix": self.anchored_unix,
        }
        if self.soc is not None:
            soc = self.soc
            low = high = soc
            method = "counted"
        elif self.voltage_soc is not None and self.volts is not None:
            soc = self.voltage_soc
            low = profile.soc_at(self.volts - VOLTAGE_MARGIN_V)
            high = profile.soc_at(self.volts + VOLTAGE_MARGIN_V)
            method = "voltage"
        else:
            return {**base, "method": None, "soc_percent": None, "soc_low": None,
                    "soc_high": None, "usable_wh": None}  # fmt: skip
        # Usable energy above the reserve that the usable fraction leaves untouched.
        reserve = 100 * (1 - profile.usable_fraction)
        usable_ah = max(0.0, (soc - reserve) / 100 * self.capacity_ah)
        return {
            **base,
            "method": method,
            "soc_percent": round(soc),
            "soc_low": round(low),
            "soc_high": round(high),
            "usable_wh": round(usable_ah * profile.nominal_v),
        }

    # ---- persistence ---------------------------------------------------------------------

    def save(self) -> None:
        self._saved = self.clock()
        if self.path is None:
            return
        data = {
            "chemistry": self.profile.chemistry,
            "capacity_ah": self.capacity_ah,
            "ah": self.ah,
            "anchor": self.anchor,
            "anchored_unix": self.anchored_unix,
            "unix": time.time(),
            "boot_id": self.boot(),
        }
        temp = self.path.with_suffix(".tmp")
        try:
            temp.write_text(json.dumps(data))
            os.replace(temp, self.path)
        except OSError as error:
            log.warning("Cannot save battery state: %s", error)

    def _load(self) -> None:
        """Keep a saved count only across a restart of the service. A new boot means the Pi may
        have lost power (the load disconnect), and the battery may have charged meanwhile; the
        Pi's clock cannot say how long it was off."""
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        same_battery = (
            data.get("chemistry") == self.profile.chemistry
            and data.get("capacity_ah") == self.capacity_ah
        )
        current_boot = self.boot()
        fresh = time.time() - float(data.get("unix", 0)) < LOST_SECONDS
        if not (same_battery and fresh and current_boot and data.get("boot_id") == current_boot):
            return
        if isinstance(data.get("ah"), int | float):
            self.ah = min(max(float(data["ah"]), 0.0), self.capacity_ah)
            self.anchor = data.get("anchor")
            self.anchored_unix = data.get("anchored_unix")
            self._last = self.clock()
