"""Driver frame parsing and checksums, with the serial port and I2C bus faked.

Reference frames come from the datasheets where they give one, so these
don't just check the drivers against themselves.
"""
import struct

import pytest

from drivers import gy21, mhz19b, sps30


class FakeSerial:
    """A serial port that answers each write with the next queued reply.

    reset_input_buffer() really drops pending bytes, the way stale bytes from
    an earlier exchange would be dropped on the real port.
    """

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.rx = bytearray()
        self.tx = bytearray()

    def __call__(self, *args, **kwargs):  # stands in for serial.Serial(...)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def reset_input_buffer(self):
        self.rx.clear()

    def write(self, data):
        self.tx += data
        if self.replies:
            self.rx += self.replies.pop(0)
        return len(data)

    def flush(self):
        pass

    def read(self, n=1):
        out = bytes(self.rx[:n])
        del self.rx[:n]
        return out

    def close(self):
        pass


# --- MH-Z19B -------------------------------------------------------------------

def co2_frame(ppm, checksum=None):
    body = bytes([0xFF, 0x86, ppm >> 8, ppm & 0xFF, 0x47, 0, 0, 0])
    if checksum is None:
        checksum = (0xFF - (sum(body[1:8]) & 0xFF) + 1) & 0xFF
    return body + bytes([checksum])


def test_mhz19b_read_command_matches_datasheet():
    assert mhz19b.READ_CO2.hex(" ") == "ff 01 86 00 00 00 00 00 79"
    assert mhz19b._checksum(mhz19b.READ_CO2) == 0x79


@pytest.mark.parametrize("ppm", [400, 612, 4999])
def test_mhz19b_reads_ppm(monkeypatch, ppm):
    port = FakeSerial([co2_frame(ppm)])
    monkeypatch.setattr(mhz19b.serial, "Serial", port)
    assert mhz19b.read_co2_ppm("/dev/fake") == ppm
    assert bytes(port.tx) == mhz19b.READ_CO2


@pytest.mark.parametrize(
    "reply,match",
    [
        (co2_frame(612, checksum=0x00), "checksum"),
        (b"\xff\x99" + co2_frame(612)[2:], "bad header"),
        (co2_frame(612)[:5], "short response"),
        (b"", "short response"),
    ],
)
def test_mhz19b_rejects_bad_frames(monkeypatch, reply, match):
    monkeypatch.setattr(mhz19b.serial, "Serial", FakeSerial([reply]))
    with pytest.raises(mhz19b.MHZ19BError, match=match):
        mhz19b.read_co2_ppm("/dev/fake")


# --- SPS30 (SHDLC) -------------------------------------------------------------

def test_sps30_request_frames_match_datasheet():
    assert sps30._build_frame(sps30.CMD_START, bytes([0x01, 0x03])).hex(" ") == "7e 00 00 02 01 03 f9 7e"
    assert sps30._build_frame(sps30.CMD_STOP).hex(" ") == "7e 00 01 00 fe 7e"
    assert sps30._build_frame(sps30.CMD_READ).hex(" ") == "7e 00 03 00 fc 7e"


def test_sps30_byte_stuffing():
    raw = bytes([0x01, 0x7E, 0x7D, 0x11, 0x13, 0x02])
    stuffed = sps30._stuff(raw)
    assert stuffed.hex(" ") == "01 7d 5e 7d 5d 7d 31 7d 33 02"
    assert sps30._unstuff(stuffed) == raw


@pytest.mark.parametrize("bad,match", [(b"\x7d", "dangling"), (b"\x7d\x00", "invalid escape")])
def test_sps30_rejects_bad_escapes(bad, match):
    with pytest.raises(sps30.SPS30Error, match=match):
        sps30._unstuff(bad)


_ESC = {0x7E: b"\x7d\x5e", 0x7D: b"\x7d\x5d", 0x11: b"\x7d\x31", 0x13: b"\x7d\x33"}


def miso(cmd, data=b"", state=0, length=None, checksum=None):
    """A device-to-host frame, built independently of the driver."""
    length = len(data) if length is None else length
    inner = bytes([0x00, cmd, state, length]) + data
    if checksum is None:
        checksum = (~sum(inner)) & 0xFF
    stuffed = b"".join(_ESC.get(b, bytes([b])) for b in inner + bytes([checksum]))
    return b"\x7e" + stuffed + b"\x7e"


def device(monkeypatch, *replies):
    port = FakeSerial(replies)
    monkeypatch.setattr(sps30.serial, "Serial", port)
    return sps30.SPS30("/dev/fake"), port


def test_sps30_start_reply_from_datasheet(monkeypatch):
    dev, port = device(monkeypatch, bytes.fromhex("7e 00 00 00 00 ff 7e"))
    dev.start()
    assert bytes(port.tx).hex(" ") == "7e 00 00 02 01 03 f9 7e"


# 15.88... has big-endian bytes 41 7E 11 13: three of them must be stuffed.
STUFFY = struct.unpack(">f", b"\x41\x7e\x11\x13")[0]
VALUES = (0.5, STUFFY, 2.25, 3.0, 10.0, 11.0, 12.0, 13.0, 14.0, 0.6)


def test_sps30_reads_all_ten_floats(monkeypatch):
    frame = miso(sps30.CMD_READ, struct.pack(">10f", *VALUES))
    assert b"\x7d\x5e" in frame  # the stuffed 0x7E really is in there
    dev, _ = device(monkeypatch, frame)
    got = dev.read()
    assert got["pm1_0_ug_m3"] == 0.5
    assert got["pm2_5_ug_m3"] == STUFFY
    assert got["pm10_ug_m3"] == 3.0
    assert got["typical_size_um"] == pytest.approx(0.6)
    assert len(got) == 10


def test_sps30_skips_noise_before_the_start_delimiter(monkeypatch):
    frame = b"\x00\x13\x55" + miso(sps30.CMD_READ, struct.pack(">10f", *VALUES))
    dev, _ = device(monkeypatch, frame)
    assert dev.read()["pm1_0_ug_m3"] == 0.5


@pytest.mark.parametrize(
    "frame,match",
    [
        (miso(sps30.CMD_READ, struct.pack(">10f", *VALUES), checksum=0x00), "checksum"),
        # Length byte promises 40 data bytes, frame carries 10.
        (miso(sps30.CMD_READ, struct.pack(">10f", *VALUES)[:10], length=40), "length"),
        # Length byte says 2, frame carries 40.
        (miso(sps30.CMD_READ, struct.pack(">10f", *VALUES), length=2), "length"),
        (miso(sps30.CMD_READ, state=0x43), "state 0x43"),
        (miso(sps30.CMD_STOP), "reply cmd"),
        (miso(sps30.CMD_READ, b"\x00" * 20), "expected 40 bytes"),
        (b"\x7e\x00\x03\x7e", "too short"),
        (b"", "timeout"),
    ],
    ids=["checksum", "length-too-big", "length-too-small", "device-state",
         "wrong-cmd", "short-data", "too-short", "silent"],
)
def test_sps30_rejects_bad_frames(monkeypatch, frame, match):
    dev, _ = device(monkeypatch, frame)
    with pytest.raises(sps30.SPS30Error, match=match):
        dev.read()


# --- GY-21 (Si7021 / SHT21 / HTU21D) ----------------------------------------------

class FakeBus:
    """smbus2 stand-in: each measurement command queues the next 3-byte reply."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.commands = []
        self.pending = None

    def __call__(self, bus_num):  # stands in for SMBus(bus_num)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def write_byte(self, addr, cmd):
        self.commands.append((addr, cmd))
        self.pending = self.replies.pop(0)

    def i2c_rdwr(self, msg):
        msg.data = self.pending[: msg.n]


class FakeRead:
    def __init__(self, addr, n):
        self.addr, self.n, self.data = addr, n, b""

    def __bytes__(self):
        return bytes(self.data)


class FakeMsg:
    read = FakeRead


@pytest.fixture
def bus(monkeypatch):
    def install(*replies):
        b = FakeBus(replies)
        monkeypatch.setattr(gy21, "SMBus", b)
        monkeypatch.setattr(gy21, "i2c_msg", FakeMsg)
        monkeypatch.setattr(gy21.time, "sleep", lambda s: None)
        return b
    return install


# The HTU21D datasheet's CRC examples (CRC-8, polynomial 0x31, init 0x00;
# the Si7021 and SHT21 datasheets specify the same CRC).
@pytest.mark.parametrize("data,crc", [("dc", 0x79), ("683a", 0x7C), ("4e85", 0x6B)])
def test_gy21_crc_matches_datasheet_examples(data, crc):
    assert gy21._crc8(bytes.fromhex(data)) == crc


def test_gy21_temperature(bus):
    b = bus(bytes.fromhex("68 3a 7c"))
    # The low 2 bits are status, masked off: 0x6838.
    assert gy21.read_temperature_c() == pytest.approx(-46.85 + 175.72 * 0x6838 / 65536)
    assert b.commands == [(0x40, gy21.CMD_TEMP_NOHOLD)]


def test_gy21_humidity(bus):
    b = bus(bytes.fromhex("4e 85 6b"))
    assert gy21.read_humidity_pct() == pytest.approx(-6 + 125 * 0x4E84 / 65536)
    assert b.commands == [(0x40, gy21.CMD_RH_NOHOLD)]


@pytest.mark.parametrize("reply", ["68 3a 7d", "68 3b 7c", "e8 3a 7c"])
def test_gy21_rejects_a_bad_crc(bus, reply):
    # One flipped bit anywhere, data or CRC byte, must be caught.
    bus(bytes.fromhex(reply))
    with pytest.raises(gy21.GY21Error, match="CRC"):
        gy21.read_temperature_c()


def test_gy21_rejects_a_short_read(bus):
    bus(bytes.fromhex("68 3a"))
    with pytest.raises(gy21.GY21Error, match="expected 3 bytes"):
        gy21.read_temperature_c()
