"""Turning shadow pieces into Blender meshes, and reading them back.

A shadow piece is a plain triangle mesh with nothing else on it - no
materials, no UVs, no normals worth keeping - so the conversion is only the
axis swap and the winding that comes with it.
"""

import re

import bpy

from ..common import convert

#: The switch that says a mesh is part of the shadow rather than the model.
SHADOW_FLAG = "ls3d_is_shadow"


def is_shadow_piece(obj):
    """True when *obj* is a mesh belonging to the shadow, not the model."""
    return bool(obj and obj.type == "MESH"
                and getattr(obj, SHADOW_FLAG, False))


def shadow_pieces(scene, objects=None):
    """Every shadow piece, in the order they would be written."""
    return [obj for obj in (scene.objects if objects is None else objects)
            if is_shadow_piece(obj)]


def build_mesh(group, name):
    """One shadow piece as a Blender mesh, or ``None`` when it has no faces."""
    mesh = bpy.data.meshes.new(name)
    positions = [convert.to_blender_vector(vertex) for vertex in group.vertices]
    faces = [convert.face_to_blender(face) for face in group.faces]
    mesh.from_pydata(positions, [], faces)
    mesh.update()
    return mesh


#: Blender's uniquifying suffix, e.g. "base.001". A shadow piece is named
#: after a frame of the model, so with that model loaded every piece collides
#: with the frame it belongs to and picks one up.
_DUPLICATE_SUFFIX = re.compile(r"\.\d{3}$")


def frame_name(obj):
    """The frame a piece belongs to: its name, without Blender's suffix."""
    return _DUPLICATE_SUFFIX.sub("", obj.name)


# ── The frame a piece casts for ───────────────────────────────────────────────
# The game puts each piece on the frame of the model whose name it carries,
# exactly and case and all, by multiplying the piece by that frame's world
# matrix. So the file holds every piece in its frame's own space, and the
# import and the export have to agree on what that space is.

def find_frame(scene, name, piece=None):
    """The frame called *name*: ``(object, None)``, ``(armature, bone)``, or
    ``None`` when the scene has no such frame.

    A model's frames arrive as objects, except its joints, which arrive as
    bones. Another shadow piece is never a frame, and nor is anything a model
    cannot hold as one.
    """
    frame = scene.objects.get(name)
    if (frame is not None and frame is not piece
            and frame.type in ("MESH", "EMPTY")
            and not is_shadow_piece(frame)):
        return frame, None
    for candidate in scene.objects:
        if candidate.type != "ARMATURE":
            continue
        bone = candidate.data.bones.get(name)
        if bone is not None:
            return candidate, bone
    return None


def _module(path):
    from ..packages import module
    return module(path)


def _skin_holder(frame):
    """The armature whose place is *frame*'s, for a skinned mesh, or ``None``.

    A skinned mesh's frame is where its armature stands, wherever the mesh
    object itself sits, so a piece casting for the mesh is measured from the
    armature.
    """
    joint_space = _module("4ds.joint_space")
    if not joint_space.is_skinned_mesh(frame):
        return None
    return joint_space.find_armature(frame)


def _sits_on(obj, holder):
    """True where *obj* sits exactly on *holder*, as an imported body does."""
    return (obj.parent is holder and obj.parent_type == "OBJECT"
            and _is_identity(obj.matrix_parent_inverse)
            and _is_identity(obj.matrix_basis))


def _is_identity(matrix):
    return all(matrix[row][column] == (1.0 if row == column else 0.0)
               for row in range(4) for column in range(4))


#: How far a piece may be from its frame's own space, in any of the sixteen
#: numbers of the matrix between them, and still count as in it - the rounding
#: of working that matrix out, never anything put there. Within it a piece is
#: written as its mesh holds it, so a shadow that came in goes out to the bit.
_SAME_SPACE = 1e-5


def _near_identity(matrix):
    return all(abs(matrix[row][column] - (1.0 if row == column else 0.0))
               <= _SAME_SPACE for row in range(4) for column in range(4))


def hang_from_frame(piece, scene, name=None):
    """Put *piece* in the space of the frame whose name it carries.

    The engine multiplies a piece by the world matrix of the frame it matched,
    so hung there with nothing in between, the piece shows where the game
    casts it. Returns True when a frame was found.
    """
    from mathutils import Matrix

    # Named explicitly where it is known, since Blender may already have
    # renamed the piece to avoid colliding with the very frame it wants.
    found = find_frame(scene, name or frame_name(piece), piece)
    if found is None:
        return False
    frame, bone = found
    if bone is None:
        holder = _skin_holder(frame)
        if holder is not None and not _sits_on(frame, holder):
            frame = holder
        piece.parent = frame
        piece.matrix_parent_inverse = Matrix.Identity(4)
        return True

    piece.parent = frame
    piece.parent_type = "BONE"
    piece.parent_bone = bone.name
    # Blender hangs a bone-parented child off the bone's tail; the frame's own
    # space starts at its head, so that length is taken back out. A joint's
    # own scale is not on its bone, so on a scaled joint the piece shows a
    # little off where the game casts it; its numbers are the file's either
    # way.
    piece.matrix_parent_inverse = Matrix.Translation((0.0, -bone.length, 0.0))
    return True


def frame_place(found):
    """The object whose place is the frame's, for an object frame: the frame
    itself, or for a skinned body its armature - the body's frame is where its
    armature stands."""
    frame, _bone = found
    holder = _skin_holder(frame)
    return holder if holder is not None else frame


def hang_target(found):
    """The object to hang a piece on, for an object frame: the frame itself,
    unless it is a skinned body standing off its armature, whose place the
    armature is."""
    frame, _bone = found
    place = frame_place(found)
    return frame if place is frame or _sits_on(frame, place) else place


def _hanging(piece, found):
    """Where *piece* stands in its frame's space, read off its hanging, or
    ``None`` where it does not hang on the frame it casts for.

    Hung on the frame's object (or on the body that sits exactly on its
    armature), or on the joint, the piece is where the hanging puts it,
    however it was hung - by the import, or by Ctrl+P keeping its place.
    """
    from mathutils import Matrix

    if found is None:
        return None
    frame, bone = found
    if bone is None:
        place = frame_place(found)
        on_place = piece.parent is place or (
            piece.parent is frame and _sits_on(frame, place))
        if piece.parent_type == "OBJECT" and on_place:
            return piece.matrix_parent_inverse @ piece.matrix_basis
        return None
    if (piece.parent is frame and piece.parent_type == "BONE"
            and piece.parent_bone == bone.name):
        return (Matrix.Translation((0.0, bone.length, 0.0))
                @ piece.matrix_parent_inverse @ piece.matrix_basis)
    return None


def piece_in_frame(piece, found):
    """What takes *piece*'s own coordinates to the numbers written for it,
    or ``None`` where they go out as the mesh holds them.

    A piece hung on the frame it casts for is written where it stands on
    that frame, so hung keeping its place, it casts where it stands. Any
    other piece - with no frame of its name in the scene, or not hung on it -
    is written by its own location, rotation and scale, which the game takes
    as relative to its frame (see :func:`cast_offset`). A shadow imported
    with its pieces left at the origin therefore goes out as the file had it.
    """
    hung = _hanging(piece, found)
    if hung is None:
        basis = piece.matrix_basis
        return None if _is_identity(basis) else basis.copy()
    return None if _near_identity(hung) else hung


def _frame_world(found):
    """Where the game puts a piece's numbers for *found*: the frame's world,
    as the scene shows it."""
    frame, bone = found
    if bone is None:
        return frame_place(found).matrix_world
    pose_bone = frame.pose.bones.get(bone.name) if frame.pose else None
    posed = pose_bone.matrix if pose_bone is not None else bone.matrix_local
    return frame.matrix_world @ posed


#: How far, in meters, a piece may cast from where it stands and still count
#: as casting there: a millimeter, far below anything a shadow shows.
CAST_TOLERANCE = 0.001


def cast_offset(piece, found):
    """How far, in meters, the game casts *piece* from where it stands: the
    furthest any of its vertices lands from where the viewport shows it.

    ``None`` where the piece hangs on the frame it casts for, which puts it
    where it stands, or where the scene has no such frame and nothing says
    where it goes.
    """
    if found is None or _hanging(piece, found) is not None:
        return None
    cast = _frame_world(found) @ piece.matrix_basis
    stands = piece.matrix_world
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated = piece.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        furthest = max((((cast @ vertex.co) - (stands @ vertex.co)).length
                        for vertex in mesh.vertices), default=None)
    finally:
        evaluated.to_mesh_clear()
    if furthest is None:
        furthest = (cast.translation - stands.translation).length
    return furthest


def read_mesh(obj, matrix=None):
    """A piece's vertices and triangles, in the file's axes and winding.

    The mesh is read as the viewport shows it, modifiers and all, and a face
    with more than three corners is cut into triangles the way the model's
    export cuts them, since a shadow holds nothing else. *matrix* takes the
    vertices into the space of the frame the piece casts for (see
    :func:`piece_in_frame`); ``None`` writes them as the mesh holds them.

    Returns ``(vertices, faces)``.
    """
    depsgraph = bpy.context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        if matrix is None:
            vertices = [convert.to_mafia_vector(tuple(vertex.co))
                        for vertex in mesh.vertices]
        else:
            vertices = [convert.to_mafia_vector(tuple(matrix @ vertex.co))
                        for vertex in mesh.vertices]
        if all(len(polygon.vertices) == 3 for polygon in mesh.polygons):
            faces = [convert.face_to_mafia(tuple(polygon.vertices))
                     for polygon in mesh.polygons]
        else:
            faces = _triangles(mesh)
    finally:
        evaluated.to_mesh_clear()
    return vertices, faces


def _triangles(mesh):
    """Every face of *mesh* as triangles, its vertices kept in their order."""
    import bmesh

    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bmesh.ops.triangulate(bm, faces=list(bm.faces))
        bm.verts.index_update()
        return [convert.face_to_mafia(tuple(vertex.index
                                            for vertex in face.verts))
                for face in bm.faces]
    finally:
        bm.free()
