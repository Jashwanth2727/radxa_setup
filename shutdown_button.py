#!/usr/bin/env python3
"""
O-Health Kiosk Hardware Shutdown Button — Radxa Dragon Q6A (No External Resistor Needed)

Wiring (adjacent pins on 40-pin header):
  - Button terminal 1 -> Physical Pin 13 (GPIO_0 on /dev/gpiochip4)
  - Button terminal 2 -> Physical Pin 14 (GND)

Uses `gpioget --bias=pull-up gpiochip4 0`, verified to read HIGH (1) at rest
without any external pull-up resistor. Includes a startup arming guard so it
never shuts down on boot if the pin is not yet HIGH.
"""

import subprocess
import sys
import time

GPIO_CHIP = "gpiochip4"
SHUTDOWN_GPIO_LINE = "0"   # Physical Pin 13 (GPIO_0), adjacent to Pin 14 (GND)
HOLD_SECS = 2.0
POLL_SECS = 0.1


def read_pin_high() -> bool | None:
    """Return True if Pin 13 (GPIO_0) is HIGH (1), False if LOW (0), None on error."""
    res = subprocess.run(
        ["gpioget", "--bias=pull-up", GPIO_CHIP, SHUTDOWN_GPIO_LINE],
        capture_output=True,
        text=True,
        timeout=2,
    )
    if res.returncode != 0:
        return None
    val = res.stdout.strip()
    if val == "1":
        return True
    if val == "0":
        return False
    return None


def main():
    print(f"[*] Initializing Shutdown Button on {GPIO_CHIP} line {SHUTDOWN_GPIO_LINE} (Pin 13 -> GND Pin 14)")
    armed = False
    pressed_since = None
    warned = False

    try:
        while True:
            pin_high = read_pin_high()
            if pin_high is None:
                if not warned:
                    print("[WARN] Failed to read GPIO_0 via gpioget — retrying...")
                    warned = True
                time.sleep(1.0)
                continue

            if not armed:
                if pin_high:
                    armed = True
                    print("[*] Pin 13 (GPIO_0) reads HIGH — shutdown button armed.")
                elif not warned:
                    print("[WARN] Pin 13 (GPIO_0) is LOW on startup — waiting for HIGH before arming.")
                    warned = True
                time.sleep(0.2)
                continue

            now = time.monotonic()
            if not pin_high:
                if pressed_since is None:
                    pressed_since = now
                elif (now - pressed_since) >= HOLD_SECS:
                    print("[!] Shutdown button held for 2 seconds. Safely halting Radxa Dragon Q6A...")
                    subprocess.run(["shutdown", "-h", "now"], check=False)
                    break
            else:
                pressed_since = None

            time.sleep(POLL_SECS)
    except KeyboardInterrupt:
        print("\n[+] Shutdown listener terminated.")


if __name__ == "__main__":
    main()
