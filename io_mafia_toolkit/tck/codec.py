"""Pure-Python reader and writer for the LS3D ``.tck`` motion track.

A ``.tck`` is the world placement that goes with a ``.5ds``: where the actor
travels while the animation plays, kept out of the joint animation so the game
can move the character through the level. Every one the game ships sits beside
an animation of the same name, and 272 of the 283 run for exactly as long.

Unlike an animation it stores no key times. It is a flat array sampled every
``key_period`` milliseconds, which the game indexes by time and interpolates
between neighbors::

    index = time / key_period
    value = (keys[index + 1] * (time % key_period)
             + keys[index] * (key_period - time % key_period)) / key_period

The period is usually 20 ms - twice as dense as the animation's own 40 ms
frames - so a track does not map one key to one Blender frame.

Direction keys are unit vectors, not rotations: the actor faces along them.
Every one of them is horizontal and exactly unit length.
"""

import struct
from dataclasses import dataclass, field
from typing import List

Vec3 = tuple

#: The only version the game will load - it checks for this exactly and
#: refuses anything else, five of its own files included.
TRACK_VERSION = 4

#: Milliseconds between samples, where a file does not say otherwise. Most of
#: the game's tracks use this; the animation's own frames are 40 ms apart.
DEFAULT_KEY_PERIOD = 20


class TrackError(Exception):
    """The bytes are not a motion track this addon can read.

    *fix* says what to do about it, worked out where the cause is known.
    """

    def __init__(self, message, fix=None):
        super().__init__(message)
        self.fix = fix


#: What to do about a track that is cut short or otherwise damaged.
DAMAGED_FIX = ("Use an undamaged copy (the game's own tracks are in its anims "
               "folder), or export it again from its .blend.")

#: How the add-on's other files start, so a file picked by mistake is named for
#: what it is, with the File > Import entry that opens it: ``(first bytes,
#: what it is, menu entry)``.
_OTHER_FORMATS = (
    (b"5DS\x00", "a 5DS animation", "5DS Mafia Animation (.5ds)"),
    (b"4DS\x00", "a 4DS model", "4DS Mafia Model (.4ds)"),
    (b"6DS\x00", "a 6DS shadow", "6DS Mafia Shadow (.6ds)"),
)


def _damaged(name):
    return TrackError(
        f"'{name}' is too short to be a movement track: the file is cut "
        f"short or damaged.", fix=DAMAGED_FIX)


@dataclass
class MotionTrack:
    """A whole ``.tck`` file."""

    version: int = TRACK_VERSION
    #: Anchor points the game uses when one animation hands over to the next.
    #: Both are positions despite the second one's name in the engine.
    base_position: Vec3 = (0.0, 0.0, 0.0)
    base_direction: Vec3 = (0.0, 0.0, 0.0)
    #: How long the track runs, in milliseconds.
    duration: int = 0
    #: Milliseconds between one sample and the next.
    key_period: int = DEFAULT_KEY_PERIOD
    positions: List[Vec3] = field(default_factory=list)
    #: Unit facing vectors, one per sample, or empty for a track that only
    #: moves. 147 of the game's tracks have them, 141 do not.
    directions: List[Vec3] = field(default_factory=list)
    #: Whatever follows the two key arrays. The game stops reading there and
    #: closes the file, so this is data it never looks at - 59 of its own
    #: tracks carry some. Kept so a file comes back out as it went in.
    trailing: bytes = b""

    @property
    def has_direction(self):
        return bool(self.directions)

    @property
    def expected_key_count(self):
        """How many samples the duration and period call for."""
        if self.key_period <= 0:
            return 0
        return self.duration // self.key_period + 1


def read_track(raw, name="<track>"):
    """Parse *raw* into a :class:`MotionTrack`.

    *name* is the file's own name, which every message names it by.
    """
    if not raw:
        raise TrackError(f"'{name}' is empty, so there is no movement track "
                         f"in it.", fix=DAMAGED_FIX)
    for magic, what, menu in _OTHER_FORMATS:
        if bytes(raw[:4]) == magic:
            raise TrackError(
                f"'{name}' is not a movement track: it starts the way {what} "
                f"does.",
                fix=f"Import it with File > Import > {menu}, or pick the "
                    f"right .tck file.")
    if len(raw) < 40:
        raise _damaged(name)
    version = struct.unpack_from("<i", raw, 0)[0]
    if version != TRACK_VERSION:
        # A track starts with nothing but its version, so a number nowhere
        # near one is a file of some other kind rather than another version.
        if not 0 < version < 100:
            raise TrackError(
                f"'{name}' is not a movement track: it does not start the way "
                f"one does.",
                fix=f"Pick the right .tck file. If this is one, it is "
                    f"damaged: {DAMAGED_FIX[0].lower()}{DAMAGED_FIX[1:]}")
        raise TrackError(
            f"'{name}' is a version {version} movement track, and the game "
            f"reads version {TRACK_VERSION} only and refuses the rest.",
            fix=f"Use a version {TRACK_VERSION} track - the ones in the "
                f"game's anims folder.")
    try:
        return _read_samples(raw, name, version)
    except struct.error:
        raise _damaged(name) from None


def _read_samples(raw, name, version):
    """The samples of a track whose header has been checked."""
    offset = 4
    base_position = struct.unpack_from("<3f", raw, offset)
    offset += 12
    base_direction = struct.unpack_from("<3f", raw, offset)
    offset += 12
    duration, key_period = struct.unpack_from("<Ii", raw, offset)
    offset += 8

    track = MotionTrack(version=version, base_position=base_position,
                        base_direction=base_direction, duration=duration,
                        key_period=key_period)

    for into in (track.positions, track.directions):
        count = struct.unpack_from("<i", raw, offset)[0]
        offset += 4
        if count < 0 or offset + 12 * count > len(raw):
            raise _damaged(name)
        for index in range(count):
            into.append(struct.unpack_from("<3f", raw, offset + 12 * index))
        offset += 12 * count
    track.trailing = bytes(raw[offset:])
    return track


def read_track_file(path):
    import os
    with open(path, "rb") as handle:
        return read_track(handle.read(), name=os.path.basename(str(path)))


def write_track(track):
    """Serialize *track* back to bytes."""
    out = bytearray()
    out += struct.pack("<i", track.version)
    out += struct.pack("<3f", *track.base_position)
    out += struct.pack("<3f", *track.base_direction)
    out += struct.pack("<Ii", track.duration, track.key_period)
    for keys in (track.positions, track.directions):
        out += struct.pack("<i", len(keys))
        for value in keys:
            out += struct.pack("<3f", *value)
    out += track.trailing
    return bytes(out)


def write_track_file(track, path):
    """Write *track* to *path*, leaving any existing file alone on failure."""
    data = write_track(track)
    temporary = f"{path}.tmp"
    with open(temporary, "wb") as handle:
        handle.write(data)
    import os
    os.replace(temporary, path)
    return len(data)


def validate_track(track, fail, warn):
    """Check a track against what the game's reader will accept."""
    if track.key_period <= 0:
        fail(f"A motion track samples every so many milliseconds, and this one "
             f"says {track.key_period}.",
             fix="Set the key period to a positive number - the game's own "
                 "tracks use 10, 20 or 40.")
        return
    if not track.positions:
        fail("A motion track with no position samples moves nothing.",
             fix="Key the motion, or leave the track out of the export.")
        return

    # Every facing the game ships is unit length. One that is not says the
    # rotation it came from was scaled, and it is written as it stands rather
    # than quietly rescaled.
    stretched = [index for index, facing in enumerate(track.directions)
                 if abs(sum(axis * axis for axis in facing) - 1.0) > 1e-3]
    if stretched:
        warn(f"{len(stretched)} facing sample(s) are not unit length, the "
             f"first at sample {stretched[0]}. They are written as they "
             f"stand.",
             fix="Clear the scale on the movement track so its rotation is a "
                 "plain turn.")

    expected = track.expected_key_count
    if len(track.positions) != expected:
        warn(f"This track holds {len(track.positions)} position sample(s) but "
             f"its length and period call for {expected}. The game reads it by "
             f"time, so the tail would never be reached.",
             fix="Match the duration to the samples, or the period to both.")
    # Facings that are not unit length were said above, once; a second word
    # per sample would only repeat it without a fix.
    if track.directions and len(track.directions) != len(track.positions):
        fail(f"A movement track carries one facing for every position, and "
             f"this one has {len(track.directions):,} facings against "
             f"{len(track.positions):,} positions.",
             fix="Export the movement track again from its empty, which "
                 "samples both together.")
