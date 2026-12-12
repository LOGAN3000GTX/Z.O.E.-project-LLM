#!/usr/bin/env python3
"""Two positional SG90 servos on Raspberry Pi 5 GPIO; no controller board.

Wing angles are tilts from horizontal: 0 = level with the nose, positive = up,
negative = down.

Moves are smooth (small steps) to reduce current spikes. After a move the pulses can be
released (HOLD_AFTER = False) so the servo stops buzzing and heating when idle.
"""

import argparse
from dataclasses import dataclass
import math
import os
import time


@dataclass(frozen=True)
class ServoConfig:
    gpio: int
    # Servo command range, in degrees. These are nominal command angles, not measured shaft positions.
    min_angle: float = 0
    max_angle: float = 180
    min_pulse: float = 0.001
    max_pulse: float = 0.002
    # Wing tilt convention: 0 = horizontal, facing the nose; positive = up.
    neutral: float = 90      # Servo command that holds the wing horizontal. Verify on the aircraft.
    direction: int = 1       # +1: a larger servo command lifts the wing; -1: reversed mounting.
    max_tilt: float = 30     # Allowed tilt in each direction, in degrees.


# BCM GPIO numbers, NOT physical header pin numbers.
SERVOS = {
    1: ServoConfig(gpio=17),  # Physical pin 11.
    2: ServoConfig(gpio=27),  # Physical pin 13.
}

# Add names only after deciding their exact servo/angle meaning.
# Example (disabled): "forward plane": [{"servo": 1, "angle": 100}]
PRESETS = {}

SETTLE_SECONDS = 0.5   # A delay for travel, not position feedback.
STEP_DEG = 2           # Size of one movement step, in servo command degrees.
STEP_DELAY = 0.02      # Pause between steps, in seconds.
HOLD_AFTER = True      # True: keep holding the position. False: release pulses after the move
                       # (less buzzing and heat, but a wing may droop under its own weight).


class ServoController:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.config = dict(SERVOS)
        self.last_tilt = {sid: None for sid in SERVOS}   # last commanded tilt; None = unknown
        self._devices = {}
        self._factory = None
        self._closed = False
        pins = []
        for cfg in self.config.values():
            if type(cfg.gpio) is not int or not 2 <= cfg.gpio <= 27:
                raise ValueError("Use a BCM GPIO number between 2 and 27.")
            pins.append(cfg.gpio)
            numbers = (cfg.min_angle, cfg.max_angle, cfg.min_pulse,
                       cfg.max_pulse, cfg.neutral, cfg.max_tilt)
            if any(type(n) not in (int, float) or not math.isfinite(n) for n in numbers):
                raise ValueError("Servo calibration must contain finite numbers.")
            if not (cfg.max_tilt > 0
                    and cfg.min_angle <= cfg.neutral - cfg.max_tilt
                    and cfg.neutral + cfg.max_tilt <= cfg.max_angle):
                raise ValueError("Tilt limits must lie within the servo's command range.")
            if cfg.direction not in (1, -1):
                raise ValueError("Direction must be 1 or -1.")
            if not 0 < cfg.min_pulse < cfg.max_pulse < 0.020:
                raise ValueError("Servo pulse widths must be in seconds, below 0.020.")
        if len(set(pins)) != len(pins):
            raise ValueError("Each servo needs a different GPIO pin.")
        # No GPIO device is opened and no movement is commanded here.

    def catalog(self):
        """Give the LLM the available targets and limits, without touching GPIO."""
        return {
            "convention": "Tilt from horizontal in degrees: 0 is level with the nose, "
                          "positive is up, negative is down.",
            "servos": [
                {"servo": sid, "minimum_angle": -cfg.max_tilt, "maximum_angle": cfg.max_tilt}
                for sid, cfg in self.config.items()
            ],
            "presets": PRESETS,
        }

    def validate_actions(self, actions):
        """Validate the ENTIRE list before any servo can be moved."""
        if not isinstance(actions, list) or len(actions) > 2:
            raise ValueError("Use at most two servo actions per request.")
        validated = []
        seen = set()
        for action in actions:
            if not isinstance(action, dict) or set(action) != {"servo", "angle"}:
                raise ValueError("Each action must contain only servo and angle.")
            sid, angle = action["servo"], action["angle"]
            if type(sid) is not int or sid not in self.config:
                raise ValueError("Choose servo 1 or servo 2.")
            if sid in seen:
                raise ValueError("Only one target angle per servo is allowed per request.")
            if type(angle) not in (int, float) or not math.isfinite(angle):
                raise ValueError("The angle must be a finite number.")
            cfg = self.config[sid]
            if not -cfg.max_tilt <= angle <= cfg.max_tilt:
                raise ValueError(
                    f"Servo {sid} accepts -{cfg.max_tilt:g} to +{cfg.max_tilt:g} degrees of tilt."
                )
            seen.add(sid)
            validated.append({"servo": sid, "angle": float(angle)})
        return validated

    def _command(self, sid, tilt):
        """Convert a tilt from horizontal (degrees) into a servo command angle."""
        cfg = self.config[sid]
        return cfg.neutral + cfg.direction * tilt

    def _device(self, sid):
        if sid not in self._devices:
            try:
                from gpiozero import AngularServo
                from gpiozero.pins.lgpio import LGPIOFactory
            except ImportError as error:
                raise RuntimeError(
                    "Install gpiozero and lgpio in the Python environment used by ZOE."
                ) from error
            if self._factory is None:
                # Current GPIO Zero detects Pi 5 gpiochip0/gpiochip4 automatically.
                # An override is available for older OS/library combinations.
                chip = os.getenv("ZOE_GPIO_CHIP")
                self._factory = LGPIOFactory(**({"chip": int(chip)} if chip else {}))
            cfg = self.config[sid]
            self._devices[sid] = AngularServo(
                cfg.gpio, initial_angle=None,
                min_angle=cfg.min_angle, max_angle=cfg.max_angle,
                min_pulse_width=cfg.min_pulse, max_pulse_width=cfg.max_pulse,
                frame_width=0.020, pin_factory=self._factory,
            )
        return self._devices[sid]

    def rotate(self, servo, angle):
        """Tilt one wing to an absolute angle from horizontal, in small steps.

        Positive angles tilt the wing up, negative angles tilt it down, and 0 is level.
        """
        if self._closed:
            raise RuntimeError("The servo controller has been closed.")
        action = self.validate_actions([{"servo": servo, "angle": angle}])[0]
        target = action["angle"]
        if self.dry_run:
            print(f"DRY RUN: servo {servo} -> {target:+g} degrees tilt; no GPIO output.", flush=True)
            return f"Simulation: servo {servo} would tilt to {target:+g} degrees."

        device = self._device(servo)
        start = self.last_tilt.get(servo)
        if start is None:                 # unknown position: go straight to the target
            start = target
        start_cmd = self._command(servo, start)
        target_cmd = self._command(servo, target)
        steps = max(1, int(abs(target_cmd - start_cmd) / STEP_DEG))
        for i in range(1, steps + 1):
            device.angle = start_cmd + (target_cmd - start_cmd) * i / steps
            time.sleep(STEP_DELAY)
        self.last_tilt[servo] = target
        time.sleep(SETTLE_SECONDS)        # travel time, not position feedback
        if not HOLD_AFTER:
            device.value = None           # release pulses: no buzzing or heating while idle
        # An SG90 provides no shaft-position feedback to this program.
        return f"Servo {servo} tilted to {target:+g} degrees (0 = horizontal)."

    def close(self):
        """Stop pulses and release GPIO; this does not return servos to level."""
        self._closed = True
        devices, self._devices = self._devices, {}
        for device in devices.values():
            try:
                device.close()
            except Exception as error:
                print(f"GPIO cleanup error: {error}", flush=True)
        if self._factory is not None:
            factory, self._factory = self._factory, None
            factory.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("servo", type=int, choices=(1, 2))
    parser.add_argument("angle", type=float,
                        help="Wing tilt from horizontal in degrees: +30 up, -30 down, 0 level.")
    parser.add_argument("--dry-run", action="store_true", help="Print only; do not access GPIO.")
    args = parser.parse_args()
    try:
        with ServoController(dry_run=args.dry_run) as servos:
            print(servos.rotate(args.servo, args.angle))
            if not args.dry_run:
                input("Holding the target. Press Enter to release GPIO and exit: ")
        return 0
    except (KeyboardInterrupt, EOFError):
        return 0
    except Exception as error:
        print(f"Servo error: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())