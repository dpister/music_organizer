"""How loud an mp3 is, changed without encoding it again (docs/files.md, Normalizing).

An mp3 is a row of short frames. In each, every part of the sound (granule, channel) has an 8 bit gain value the decoder
multiplies by: one step is 1.5 dB. The same number added to all of them makes the song louder or quieter, and subtracted again
gives the same bytes. A file that isn't understood from the first frame to the last is refused (GainError), never changed in part."""
from __future__ import annotations

import zlib

STEP = 1.5  # dB

_BITRATES = {  # kbit/s by the header's index (layer III)
    1: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}  # by the version's bits


class GainError(ValueError):
    pass


def _header(data: bytes | bytearray, at: int) -> tuple[int, int, int] | None:
    """(the frame's length, its version's bits, its channels) of the layer III frame at this place; None: there is none."""
    if at + 4 > len(data) or data[at] != 0xFF or data[at + 1] & 0xE6 != 0xE2:
        return None
    version, bitrate, rate = data[at + 1] >> 3 & 3, data[at + 2] >> 4, data[at + 2] >> 2 & 3
    if version == 1 or bitrate in (0, 15) or rate == 3:
        return None
    kbit = _BITRATES[1 if version == 3 else 2][bitrate]
    length = (144 if version == 3 else 72) * kbit * 1000 // _RATES[version][rate] + (data[at + 2] >> 1 & 1)
    return length, version, 1 if data[at + 3] >> 6 == 3 else 2


def _crc(data: bytes | bytearray, at: int, side: int) -> int:
    """The checksum of a frame: over the last two bytes of its header and its side info."""
    crc = 0xFFFF
    for byte in bytes(data[at + 2:at + 4]) + bytes(data[at + 6:at + 6 + side]):
        crc ^= byte << 8
        for _bit in range(8):
            crc = (crc << 1 ^ 0x8005 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc


def _start(data: bytes | bytearray) -> int:
    """Where the sound begins: after the ID3 tags (and the zeros some programs leave there)."""
    at = 0
    while data[at:at + 3] == b"ID3" and len(data) >= at + 10:
        size = data[at + 6] << 21 | data[at + 7] << 14 | data[at + 8] << 7 | data[at + 9]
        at += 10 + size + (10 if data[at + 5] & 0x10 else 0)
    while at < len(data) and data[at] == 0:
        at += 1
    return at


def _end(data: bytes | bytearray) -> int:
    """Where it ends: before the tags at the end (ID3v1, Lyrics3 is rare and refused, APE)."""
    end = len(data)
    if data[max(0, end - 128):max(0, end - 125)] == b"TAG":
        end -= 128
    if data[max(0, end - 32):max(0, end - 24)] == b"APETAGEX":
        size = int.from_bytes(data[end - 20:end - 16], "little")
        end -= size + (32 if data[end - 9] & 0x80 else 0)
    return end


class Mp3:
    """The gain values of an mp3 in memory: change(steps), then .data is the changed file."""
    step = STEP

    def __init__(self, data: bytes):
        self.data = bytearray(data)
        self.start, self.end = _start(data), _end(data)
        self.places: list[tuple[int, int]] = []  # (byte, bits to shift) of every gain value whose part has sound
        self.sums: list[tuple[int, int]] = []    # (frame, its side info's length) of the frames with a checksum
        self.frames = 0
        self._read()

    def _read(self) -> None:
        data, at, first = self.data, self.start, None
        while at < self.end:
            head = _header(data, at)
            if head is None:
                if self.frames and not any(data[at:self.end]):  # (only zeros follow)
                    break
                raise GainError(f"it isn't understood from byte {at} on")
            length, version, channels = head
            kind = (version, channels, data[at + 2] >> 2 & 3)
            if first is not None and (kind[0], kind[2]) != (first[0], first[2]):
                raise GainError("its parts are of different kinds")
            if at + length > self.end:  # the last one is cut off: players skip it
                if not self.frames:
                    raise GainError("it has no whole frame")
                break
            side = (32 if channels == 2 else 17) if version == 3 else (17 if channels == 2 else 9)
            summed = not data[at + 1] & 1
            info = at + (6 if summed else 4)
            if first is None:
                first = kind
                if data[info + side:info + side + 4] in (b"Xing", b"Info") or data[at + 36:at + 40] == b"VBRI":
                    at += length  # what it says about the file, no sound
                    continue
            if summed:
                if int.from_bytes(data[at + 4:at + 6], "big") != _crc(data, at, side):
                    raise GainError("a checksum in it is wrong")
                self.sums.append((at, side))
            self._places_of(info, version, channels)
            self.frames += 1
            at += length
        if not self.frames:
            raise GainError("it has no sound")

    def _places_of(self, info: int, version: int, channels: int) -> None:
        if version == 3:
            bit, parts, size = (18 if channels == 1 else 20), 2 * channels, 59
        else:
            bit, parts, size = (9 if channels == 1 else 10), channels, 63
        for n in range(parts):
            b = info * 8 + bit + n * size
            # part2_3_length (12 bits) 0: nothing of this part is stored, it is silent and its gain value says nothing
            word = int.from_bytes(self.data[b >> 3:(b >> 3) + 3], "big")
            if word >> 12 - (b & 7) & 0xFFF:
                self.places.append((b + 21 >> 3, b + 21 & 7))

    def _get(self, place: tuple[int, int]) -> int:
        at, shift = place
        return (self.data[at] << 8 | self.data[at + 1]) >> 8 - shift & 0xFF

    def room(self) -> tuple[int, int]:
        """By how many steps it can be changed at most and taken back again: (down, up)."""
        values = [self._get(p) for p in self.places]
        return (-min(values), 255 - max(values)) if values else (0, 0)

    def change(self, steps: int) -> None:
        down, up = self.room()
        if not down <= steps <= up:
            raise GainError("its gain can't be changed that far")
        if not steps:
            return
        data = self.data
        for at, shift in self.places:
            word = data[at] << 8 | data[at + 1]
            value = (word >> 8 - shift & 0xFF) + steps
            word = word & ~(0xFF << 8 - shift) | value << 8 - shift
            data[at], data[at + 1] = word >> 8, word & 0xFF
        for at, side in self.sums:
            data[at + 4:at + 6] = _crc(data, at, side).to_bytes(2, "big")

    def sound(self) -> int:
        """A number for the sound alone: the same whatever the tags say."""
        return zlib.crc32(memoryview(self.data)[self.start:self.end])
