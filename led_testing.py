#!/usr/bin/env python3
"""
Radxa Dragon Q6A Dual-SPI WS2812B Continuous Green Breathing Test
Breathes ALL LEDs (including LED 0) GREEN continuously until Ctrl+C:
- Strip A (5 LEDs): Header Pin 5  (SPI6_MOSI  / /dev/spidev6.0)
- Strip B (7 LEDs): Header Pin 22 (SPI14_MOSI / /dev/spidev14.0)

Run with:
  sudo /opt/kiosk-venv/bin/python3 ~/Kiosk/led_testing.py
"""

import os
import sys
import time

try:
    import spidev
except ImportError:
    print("[ERROR] spidev is not installed. Run with: sudo /opt/kiosk-venv/bin/python3 ~/Kiosk/led_testing.py")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
SPI_BUS_A = (6, 0)    # Pin 5  -> /dev/spidev6.0
LED_COUNT_A = 5

SPI_BUS_B = (14, 0)   # Pin 22 -> /dev/spidev14.0
LED_COUNT_B = 7

BRIGHTNESS = 0.5      # 0.0 to 1.0
OFF = (0, 0, 0)


class NeoPixelSPI_Q6A:
    """Drives WS2812B/NeoPixel strips (GRB) over Linux spidev at 6.4 MHz."""

    def __init__(self, bus: int, device: int, n: int, brightness: float = 0.5):
        dev_path = f"/dev/spidev{bus}.{device}"
        if not os.path.exists(dev_path):
            raise FileNotFoundError(
                f"{dev_path} not found — enable SPI6/SPI14 in 'sudo rsetup' -> Overlays and reboot."
            )
        self.n = n
        self.brightness = max(0.0, min(1.0, brightness))
        self.pixels = [OFF] * n
        self._closed = False

        self.spi = spidev.SpiDev()
        self.spi.open(bus, device)
        self.spi.max_speed_hz = 6400000
        self.spi.mode = 0

    def __setitem__(self, index: int, color):
        self.pixels[index] = color

    def fill(self, color):
        self.pixels = [color] * self.n

    def show(self):
        if self._closed:
            return
        tx = bytearray()
        for r, g, b in self.pixels:
            r = int(r * self.brightness)
            g = int(g * self.brightness)
            b = int(b * self.brightness)
            for channel in (g, r, b):
                for bit in range(7, -1, -1):
                    tx.append(0xF0 if (channel & (1 << bit)) else 0xC0)
        tx.extend([0x00] * 80)
        self.spi.xfer3(list(tx))

    def off(self):
        self.fill(OFF)
        for _ in range(5):
            self.show()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.spi.close()
        except Exception:
            pass


def set_strips_color(strip_a: NeoPixelSPI_Q6A, strip_b: NeoPixelSPI_Q6A, color):
    """Set ALL LEDs (including LED 0) on both Strip A and Strip B."""
    strip_a.fill(color)
    strip_b.fill(color)
    strip_a.show()
    strip_b.show()


def main():
    strip_a = None
    strip_b = None

    try:
        print("Initializing LED strips...")
        strip_a = NeoPixelSPI_Q6A(*SPI_BUS_A, n=LED_COUNT_A, brightness=BRIGHTNESS)
        print("  ✓ Strip A (/dev/spidev6.0, Pin 5, 5 LEDs) ready")

        strip_b = NeoPixelSPI_Q6A(*SPI_BUS_B, n=LED_COUNT_B, brightness=BRIGHTNESS)
        print("  ✓ Strip B (/dev/spidev14.0, Pin 22, 7 LEDs) ready")

        print("\nBreathing ALL LEDs GREEN continuously (including LED 0). Press Ctrl+C to stop...")
        steps = list(range(0, 256, 8)) + list(range(255, -1, -8))
        while True:
            for val in steps:
                set_strips_color(strip_a, strip_b, (0, val, 0))
                time.sleep(0.025)

    except KeyboardInterrupt:
        print("\nInterrupted by user.")
    except Exception as e:
        print(f"\n[ERROR] {type(e).__name__}: {e}")
    finally:
        for s in (strip_a, strip_b):
            if s is not None:
                s.off()
                s.close()
        print("All LEDs turned OFF.")


if __name__ == "__main__":
    main()
