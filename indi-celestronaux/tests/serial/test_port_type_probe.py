"""
Serial port-type probing tests for indi_celestron_aux.

A fake device sits on a pseudo-terminal and the driver runs under a private indiserver.
Fake replies follow Celestron's NexStar hand controller serial protocol:
  'V'                         -> chr(major) chr(minor) '#'
  'P' len dest id d1 d2 d3 n  -> n data bytes then '#'   (AUX passthrough)

Run:  INDI_DRIVER_PATH=<build>/indi_celestron_aux pytest -v tests/serial
"""

import os
import pty
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time

import pytest

DEVICE = "Celestron AUX"
DRIVER = os.environ.get("INDI_DRIVER_PATH", os.path.abspath("build/indi_celestron_aux"))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeDevice(threading.Thread):
    """Serves one end of a pty. mode 'hc' answers like a hand controller; 'noise' streams junk forever."""

    def __init__(self, mode):
        super().__init__(daemon=True)
        self.mode = mode
        self.master, slave = pty.openpty()
        self.path = os.ttyname(slave)
        self.slave = slave  # keep open so the pty survives driver close/reopen
        self.received = bytearray()
        self.stop = False

    def run(self):
        buf = bytearray()
        while not self.stop:
            r, _, _ = select.select([self.master], [], [], 0.05)
            if self.mode == "noise":
                try:
                    os.write(self.master, b"\x00" * 16)
                except OSError:
                    pass
            if not r:
                continue
            try:
                data = os.read(self.master, 256)
            except OSError:
                continue
            self.received += data
            if self.mode != "hc":
                continue
            buf += data
            while buf:
                if buf[0] == ord("V"):
                    os.write(self.master, b"\x05\x16#")
                    del buf[0]
                elif buf[0] == ord("P"):
                    if len(buf) < 8:
                        break
                    n = buf[7]
                    os.write(self.master, b"\x01" * n + b"#")
                    del buf[:8]
                else:
                    # A hand controller ignores bytes it does not understand, such as raw AUX packets.
                    del buf[0]


@pytest.fixture
def server():
    assert os.path.exists(DRIVER), f"driver not found: {DRIVER}"
    port = free_port()
    cfgdir = tempfile.mkdtemp()
    env = dict(os.environ, INDICONFIG=os.path.join(cfgdir, "caux.xml"))
    proc = subprocess.Popen(["indiserver", "-p", str(port), DRIVER], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 10
    while time.time() < deadline and not getprop(port, "DRIVER_INFO.DRIVER_NAME"):
        time.sleep(0.2)
    yield port
    proc.terminate()
    proc.wait(5)
    shutil.rmtree(cfgdir, ignore_errors=True)


def setprop(port, prop):
    subprocess.run(["indi_setprop", "-p", str(port), f"{DEVICE}.{prop}"], check=True)


def getprop(port, prop):
    r = subprocess.run(["indi_getprop", "-p", str(port), "-t", "2", f"{DEVICE}.{prop}"],
                       capture_output=True, text=True)
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def connect(port, dev, port_type, timeout=40):
    setprop(port, "DEVICE_AUTO_SEARCH.INDI_DISABLED=On")
    setprop(port, f"DEVICE_PORT.PORT={dev.path}")
    setprop(port, f"PORT_TYPE.{port_type}=On")
    started = time.time()
    setprop(port, "CONNECTION.CONNECT=On")
    deadline = started + timeout
    while time.time() < deadline:
        # The CONNECTION switch reports On only after Handshake() succeeded, and Alert once it failed.
        if getprop(port, "CONNECTION.CONNECT").get(f"{DEVICE}.CONNECTION.CONNECT") == "On":
            return True, time.time() - started
        if getprop(port, "CONNECTION._STATE").get(f"{DEVICE}.CONNECTION._STATE") == "Alert":
            return False, time.time() - started
        time.sleep(0.5)
    return False, time.time() - started


def test_hand_controller_found_when_port_type_says_aux(server):
    """Saved port type is AUX/PC but the cable goes to the hand controller: connect anyway and save USB/HC."""
    dev = FakeDevice("hc")
    dev.start()
    ok, _ = connect(server, dev, "PORT_AUX_PC")
    dev.stop = True
    assert ok, "driver did not connect through the hand controller"
    assert b"V" in dev.received
    assert getprop(server, "PORT_TYPE.PORT_HC_USB").get(f"{DEVICE}.PORT_TYPE.PORT_HC_USB") == "On"


def test_noisy_line_fails_without_hanging(server):
    """A device that never stops sending non-AUX bytes must end in a failed connect, not a hung driver."""
    dev = FakeDevice("noise")
    dev.start()
    ok, _ = connect(server, dev, "PORT_AUX_PC", timeout=45)
    dev.stop = True
    assert not ok
    # The driver must still answer clients after the failed attempt.
    assert getprop(server, "CONNECTION.CONNECT"), "driver stopped answering after a noisy connect"
