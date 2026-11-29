import time

from smbus2 import SMBus, i2c_msg

ADDR = 0x40
CMD_RESET = 0xFE
CMD_TEMP_NOHOLD = 0xF3
CMD_RH_NOHOLD = 0xF5

_MEASURE_WAIT_S = 0.06


class GY21Error(Exception):
    pass


def _crc8(data: bytes) -> int:
    """CRC-8 with polynomial x^8 + x^5 + x^4 + 1 (0x31), initial value 0x00.

    The Si7021, SHT21 and HTU21D datasheets all specify this CRC over the
    measurement's two bytes, status bits included.
    """
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def _read_word(bus_num: int, cmd: int) -> int:
    with SMBus(bus_num) as bus:
        bus.write_byte(ADDR, cmd)
        time.sleep(_MEASURE_WAIT_S)
        read = i2c_msg.read(ADDR, 3)
        bus.i2c_rdwr(read)
        data = bytes(read)
    if len(data) != 3:
        raise GY21Error(f"expected 3 bytes, got {len(data)}")
    # A loose wire or terminal can corrupt a bit instead of failing the read.
    # Flipping bit 10, 11 or 12 moves the temperature by 2.7, 5.5 or 11 degC,
    # which still looks like a real reading.
    if _crc8(data[:2]) != data[2]:
        raise GY21Error(f"CRC mismatch (raw={data.hex()})")
    raw = (data[0] << 8) | data[1]
    return raw & 0xFFFC


def soft_reset(bus_num: int = 1) -> None:
    with SMBus(bus_num) as bus:
        bus.write_byte(ADDR, CMD_RESET)
    time.sleep(0.02)


def read_temperature_c(bus_num: int = 1) -> float:
    raw = _read_word(bus_num, CMD_TEMP_NOHOLD)
    return -46.85 + 175.72 * raw / 65536.0


def read_humidity_pct(bus_num: int = 1) -> float:
    raw = _read_word(bus_num, CMD_RH_NOHOLD)
    return -6.0 + 125.0 * raw / 65536.0
