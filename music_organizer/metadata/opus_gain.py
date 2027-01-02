"""How loud an opus file is, changed without encoding it again (docs/files.md, Normalizing).

An opus file is a row of Ogg pages. The first has only its header (OpusHead), with one value the player makes the whole sound
louder by ("output gain", RFC 7845), in steps of 1/256 dB. Only that value changes, and the page's checksum."""
from __future__ import annotations

import struct
import zlib

from music_organizer.metadata.mp3_gain import GainError

_GAIN = 16  # where the value is in OpusHead
_FIRST = 2  # the flag of a page that starts a stream


def _crc(page: bytes | bytearray) -> int:
    """The checksum of an Ogg page, whose own four bytes count as zeros."""
    crc = 0
    for byte in bytes(page[:22]) + bytes(4) + bytes(page[26:]):
        crc ^= byte << 24
        for _bit in range(8):
            crc = (crc << 1 ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
    return crc


class Opus:
    """The gain value of an opus file in memory, used like mp3_gain.Mp3."""
    step = 1 / 256  # dB

    def __init__(self, data: bytes):
        self.data = bytearray(data)
        pages = self._pages()
        first = next(pages, None)
        if first is None or self.data[first[1]:first[1] + 8] != b"OpusHead" or first[2] - first[1] < 19:
            raise GainError("it isn't understood from its start on")
        self.end, self.at = first[2], first[1] + _GAIN
        if int.from_bytes(self.data[22:26], "little") != _crc(self.data[:self.end]):
            raise GainError("a checksum in it is wrong")
        self.sounds: list[tuple[int, int]] = []  # where the sound is
        tags = True
        for start, body, end in pages:
            if self.data[start + 5] & _FIRST:
                raise GainError("it has more than one part")
            if not tags:
                self.sounds.append((body, end))
            elif any(size < 255 for size in self.data[start + 27:body]):  # (the tags end with a page)
                tags = False
        if not self.sounds:
            raise GainError("it has no sound")

    def _pages(self):
        """(start, where its content starts, end) of every page; one that is cut off at the end is left out."""
        data, at = self.data, 0
        while data[at:at + 4] == b"OggS" and at + 27 <= len(data):
            body = at + 27 + data[at + 26]
            end = body + sum(data[at + 27:body])
            if end > len(data):
                return
            yield at, body, end
            at = end

    def _get(self) -> int:
        return struct.unpack_from("<h", self.data, self.at)[0]

    def room(self) -> tuple[int, int]:
        """By how many steps it can be changed at most: (down, up)."""
        return -32768 - self._get(), 32767 - self._get()

    def change(self, steps: int) -> None:
        down, up = self.room()
        if not down <= steps <= up:
            raise GainError("its gain can't be changed that far")
        if steps:
            struct.pack_into("<h", self.data, self.at, self._get() + steps)
            self.data[22:26] = _crc(self.data[:self.end]).to_bytes(4, "little")

    def sound(self) -> int:
        """A number for the sound and its gain: the same whatever the tags say."""
        crc, view = zlib.crc32(memoryview(self.data)[self.at:self.at + 2]), memoryview(self.data)
        for start, end in self.sounds:
            crc = zlib.crc32(view[start:end], crc)
        return crc
