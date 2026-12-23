"""Pure-Python reader and writer for the LS3D ``.6ds`` shadow format.

Like the rest of this package, nothing here imports ``bpy``: it converts
between raw bytes and the plain dataclasses below, so it can be exercised
against the game's own shadows without launching Blender.

A shadow is the coarse mesh the engine casts from, one piece per frame of the
model it belongs to. The file is a short header, then every piece's vertices
end to end, then every piece's triangles end to end, then a table saying how
many of each belong to which piece.

Triangle indices count from the start of the piece that owns them rather than
from the start of the file, so a piece can be drawn on its own.
"""

import struct
from dataclasses import dataclass, field
from typing import List, Tuple

from ..common.constants import STRING_ENCODING

Vec3 = Tuple[float, float, float]
Face = Tuple[int, int, int]

#: What the first four bytes of a shadow say, the null included.
FILE_MAGIC = b"6DS\x00"
#: The only version the game will load.
SHADOW_VERSION = 2
#: Magic (4) + version (2) + timestamp (8) + three counts (6).
HEADER_SIZE = 20
#: The counts are 16-bit, so this is as large as a shadow can be.
MAX_U16 = 0xFFFF
#: A piece's name is measured by a single byte.
MAX_NAME_BYTES = 0xFF


#: What to do about a shadow that is cut short or damaged.
DAMAGED_SHADOW_FIX = "Use an undamaged copy, or export the shadow again."


class ShadowError(Exception):
    """The bytes are not a shadow this add-on can read.

    *fix* is what the person can do about it, in words, shown right under the
    message.
    """

    def __init__(self, message="", fix=DAMAGED_SHADOW_FIX):
        super().__init__(message)
        self.fix = fix


@dataclass
class ShadowGroup:
    """One piece of the shadow, cast by one frame of the model.

    Its triangles index its own vertices, counting from zero, which is how the
    file stores them and how the engine draws them.
    """

    name: str = ""
    vertices: List[Vec3] = field(default_factory=list)
    faces: List[Face] = field(default_factory=list)
    #: The Blender object the piece was made from, for what the checks say.
    #: Its name can differ from the piece's - 'crate.001' casts for 'crate' -
    #: and the person looks for the object. Never written.
    source: str = field(default="", compare=False, repr=False)


@dataclass
class Shadow:
    """A whole ``.6ds``: the pieces, and the stamp the game checks."""

    #: The model's write time. The game compares it against the .4ds so a
    #: stale shadow is refused rather than cast against new geometry.
    timestamp: bytes = b"\x00" * 8
    groups: List[ShadowGroup] = field(default_factory=list)

    @property
    def vertex_count(self):
        return sum(len(group.vertices) for group in self.groups)

    @property
    def index_count(self):
        return sum(len(group.faces) for group in self.groups) * 3


#: How the add-on's other files start, so a file picked by mistake is named for
#: what it is, with the menu entry that opens it.
_OTHER_FILES = {
    b"4DS\x00": ("a 4DS model", "4DS Mafia Model (.4ds)"),
    b"5DS\x00": ("a 5DS animation", "5DS Mafia Animation (.5ds)"),
}


def _called(name):
    """How a message names the shadow: by its own name, or as "the file"."""
    return f"'{name}'" if name else "The file"


def _cut_short(name):
    return ShadowError(f"{_called(name)} ends in the middle of a shadow "
                       f"piece, so it cannot be read: the file is cut short or "
                       f"damaged.")


def _damaged(name, what):
    return ShadowError(f"{_called(name)} is damaged: {what}, so it cannot be "
                       f"read.")


def read_shadow(raw, name=None):
    """Parse *raw* into a :class:`Shadow`.

    *name* is the file's own name, used in what an error says.
    """
    called = _called(name)
    start = bytes(raw[:len(FILE_MAGIC)])
    if start != FILE_MAGIC:
        if not raw:
            raise ShadowError(f"{called} is empty, so there is no shadow in "
                              f"it.")
        other = _OTHER_FILES.get(start)
        if other is not None:
            what, menu = other
            raise ShadowError(
                f"{called} is not a shadow: it starts the way {what} does.",
                fix=f"Import it with File > Import > {menu}, or pick the "
                    f"right .6ds file.")
        raise ShadowError(
            f"{called} is not a shadow: it does not start the way one does.",
            fix="Pick the right .6ds file. If this is one, it is damaged: use "
                "an undamaged copy, or export the shadow again.")
    if len(raw) < HEADER_SIZE:
        raise _cut_short(name)
    version = struct.unpack_from("<H", raw, 4)[0]
    if version != SHADOW_VERSION:
        raise ShadowError(
            f"{called} is a shadow of version {version}, and the game reads "
            f"version {SHADOW_VERSION} only and refuses the rest.",
            fix="Export the shadow again from Blender, which writes the "
                "version the game reads.")

    shadow = Shadow(timestamp=bytes(raw[6:14]))
    vertex_count, index_count, group_count = struct.unpack_from("<3H", raw, 14)

    offset = HEADER_SIZE
    if offset + 12 * vertex_count + 2 * index_count > len(raw):
        raise _cut_short(name)
    vertices = [struct.unpack_from("<3f", raw, offset + 12 * index)
                for index in range(vertex_count)]
    offset += 12 * vertex_count
    indices = struct.unpack_from(f"<{index_count}H", raw, offset)
    offset += 2 * index_count

    # The table at the end says how the two arrays above divide up.
    at_vertex = at_index = 0
    for _ in range(group_count):
        if offset + 9 > len(raw):
            raise _cut_short(name)
        group_vertices, group_faces = struct.unpack_from("<2i", raw, offset)
        offset += 8
        length = raw[offset]
        offset += 1
        if group_vertices < 0 or group_faces < 0:
            raise _damaged(name, "one of its pieces says it has fewer than "
                                 "no vertices or triangles")
        if (at_vertex + group_vertices > vertex_count
                or at_index + 3 * group_faces > index_count):
            # Read on, the piece would take what the file does not hold - or,
            # past the last, nothing - and come in with broken triangles.
            raise _damaged(name, "its pieces say they hold more vertices or "
                                 "triangles than the file does")
        if offset + length > len(raw):
            raise _cut_short(name)
        group = ShadowGroup(
            name=raw[offset:offset + length].decode(STRING_ENCODING,
                                                    errors="replace"))
        offset += length
        group.vertices = vertices[at_vertex:at_vertex + group_vertices]
        at_vertex += group_vertices
        for face in range(group_faces):
            start = at_index + 3 * face
            corners = tuple(indices[start:start + 3])
            if any(corner >= group_vertices for corner in corners):
                raise _damaged(name, f"a triangle of the piece "
                                     f"'{group.name}' names a vertex the "
                                     f"piece does not have")
            group.faces.append(corners)
        at_index += 3 * group_faces
        shadow.groups.append(group)

    return shadow


def read_shadow_file(path):
    import os
    with open(path, "rb") as handle:
        # Messages name the file by its own name, never the whole path.
        return read_shadow(handle.read(), name=os.path.basename(path))


def write_shadow(shadow):
    """Serialize *shadow* back to bytes.

    Every count is worked out from the pieces themselves rather than kept, so
    a shadow that has been edited writes the shape it actually has.
    """
    out = bytearray()
    out += FILE_MAGIC
    out += struct.pack("<H", SHADOW_VERSION)
    out += shadow.timestamp[:8].ljust(8, b"\x00")
    out += struct.pack("<3H", shadow.vertex_count, shadow.index_count,
                       len(shadow.groups))

    for group in shadow.groups:
        for vertex in group.vertices:
            out += struct.pack("<3f", *vertex)
    for group in shadow.groups:
        for face in group.faces:
            out += struct.pack("<3H", *face)
    for group in shadow.groups:
        out += struct.pack("<2i", len(group.vertices), len(group.faces))
        encoded = group.name.encode(STRING_ENCODING, errors="replace")
        out += struct.pack("<B", len(encoded))
        out += encoded
    return bytes(out)


def write_shadow_file(shadow, path):
    """Write *shadow* to *path*, leaving any existing file alone on failure."""
    data = write_shadow(shadow)
    temporary = f"{path}.tmp"
    with open(temporary, "wb") as handle:
        handle.write(data)
    import os
    os.replace(temporary, path)
    return len(data)


# -- Rules --------------------------------------------------------------------
#: Simplifying a shadow, said once for every limit it can run into.
_SIMPLIFY_FIX = ("Simplify the shadow pieces (a Decimate modifier does it): "
                 "they are meant to be far coarser than the model they stand "
                 "in for.")


def _letters_not_held(text):
    """The letters of *text* a name in the file cannot hold, each once.

    Names are stored in the Central European Windows character set, which
    holds the Latin letters and the Central European ones and nothing else.
    """
    missing = []
    for letter in text:
        try:
            letter.encode(STRING_ENCODING)
        except UnicodeEncodeError:
            if letter not in missing:
                missing.append(letter)
    return missing


def _piece(group):
    """How a message names a piece: by the object it came from, where known,
    since that is what the person can find and rename."""
    shown = group.source or group.name or "(no name)"
    if len(shown) > 60:
        shown = shown[:57] + "..."
    return f"'{shown}'"


def validate_shadow(shadow, fail, warn):
    """Check a shadow against what the game's own reader will accept."""
    if not shadow.groups:
        fail("A shadow with no pieces casts nothing.",
             fix="Give the shadow at least one mesh to cast from.")

    if shadow.vertex_count > MAX_U16:
        fail(f"The shadow has {shadow.vertex_count:,} vertices in all, and a "
             f"shadow holds at most {MAX_U16:,}.",
             fix=_SIMPLIFY_FIX)
    if shadow.index_count > MAX_U16:
        fail(f"The shadow has {shadow.index_count // 3:,} triangles in all, "
             f"and a shadow holds at most {MAX_U16 // 3:,}.",
             fix=_SIMPLIFY_FIX)
    if len(shadow.groups) > MAX_U16:
        fail(f"The shadow has {len(shadow.groups):,} pieces, and a shadow "
             f"holds at most {MAX_U16:,}.",
             fix="Join pieces that cast for the same object or joint: the "
                 "game uses one piece for each.")

    by_name = {}
    for group in shadow.groups:
        by_name.setdefault(group.name, []).append(group)
        label = _piece(group)
        missing = _letters_not_held(group.name)
        if missing:
            # Written as question marks, the name matches no frame, and two
            # pieces can come to share one.
            fail(f"The name of shadow piece {label} has letters a file of "
                 f"this kind cannot store ({', '.join(missing)}): names are "
                 f"stored in the Central European Windows character set, so "
                 f"they would be written as question marks, and the game "
                 f"finds the object or joint a piece casts for by its name.",
                 fix="Rename it using Latin letters, digits and common "
                     "punctuation; Central European letters such as č or ř "
                     "are fine. Rename the object or joint it belongs to with "
                     "it.")
        length = len(group.name.encode(STRING_ENCODING, errors="replace"))
        if length > MAX_NAME_BYTES:
            fail(f"Shadow piece {label} has a name {length} letters long, and "
                 f"a shadow holds names of up to {MAX_NAME_BYTES} letters.",
                 fix=f"Shorten it to {MAX_NAME_BYTES} letters or fewer, and "
                     f"the name of the object or joint it belongs to with it.")
        if not group.name:
            warn("A shadow piece has no name, so the game cannot match it to "
                 "an object or joint of the model.",
                 fix="Name it after the object or joint it casts for.")

        if not group.faces:
            warn(f"Shadow piece {label} has no triangles, so it casts nothing.",
                 fix=f"Give {label} faces, or clear Use As Shadow Piece on "
                     f"it.")
        limit = len(group.vertices)
        for face in group.faces:
            if any(corner >= limit for corner in face):
                fail(f"Shadow piece {label} has a triangle naming a vertex "
                     f"outside its own {limit} "
                     f"{'vertex' if limit == 1 else 'vertices'}: a piece's "
                     f"triangles count from its own first vertex, so the file "
                     f"would be damaged.",
                     fix="Rebuild the piece's triangles so they name only its "
                         "own vertices.")
                break

    # The game looks for each object's piece down the list and takes the
    # first of its name, so a second piece of that name is never cast.
    for name, groups in by_name.items():
        if len(groups) < 2 or not name:
            continue
        labels = [_piece(group) for group in groups]
        listed = (", ".join(labels[:-1]) + f" and {labels[-1]}")
        pair = len(groups) == 2
        warn(f"Shadow pieces {listed} are {'both' if pair else 'all'} written "
             f"as '{name}', and the game casts from the first piece of a name "
             f"only, so {labels[-1] if pair else 'the others'} "
             f"{'casts' if pair else 'cast'} nothing.",
             fix="Join them into one piece (select them, then Object > "
                 "Join), or rename each after the object or joint it "
                 "belongs to.")
