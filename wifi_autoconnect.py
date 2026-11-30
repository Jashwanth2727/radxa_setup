#!/usr/bin/env python3
import logging
import subprocess
import time
from pathlib import Path

SSID = "OHealth"
PASSWORD = "123456789"
LOG_FILE = Path(__file__).resolve().parent / "wifi_autoconnect.log"

logging.basicConfig(
    filename=str(LOG_FILE),
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)


def detect_wifi_interface():
    res = subprocess.run(
        ["nmcli", "-t", "-f", "DEVICE,TYPE", "device", "status"],
        capture_output=True,
        text=True,
    )
    for line in res.stdout.splitlines():
        parts = line.split(":")
        if len(parts) >= 2 and parts[1] == "wifi":
            return parts[0]
    return "wlan0"


def current_connection(interface):
    result = subprocess.run(
        ["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", interface],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def connect_to_wifi(interface):
    logging.info("Trying to connect to %s on %s", SSID, interface)
    result = subprocess.run(
        ["nmcli", "device", "wifi", "connect", SSID, "password", PASSWORD, "ifname", interface],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        logging.info("Connected successfully to %s", SSID)
    else:
        logging.error("Connection failed: %s", result.stderr.strip())


def main():
    logging.info("wifi_autoconnect.py started")
    while True:
        iface = detect_wifi_interface()
        connection = current_connection(iface)
        if connection == SSID:
            logging.info("Already connected to %s on %s", SSID, iface)
        else:
            logging.info("Current connection on %s: '%s'. %s is not active.", iface, connection, SSID)
            connect_to_wifi(iface)
        time.sleep(30)


if __name__ == "__main__":
    main()
