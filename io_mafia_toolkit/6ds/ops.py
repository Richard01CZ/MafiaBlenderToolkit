"""Moving a model's shadow in and out of Blender.

A .6ds sits beside the .4ds of the same name and holds the coarse mesh the
engine casts from - one piece per frame of the model, far simpler than the
geometry it stands in for.
"""

import os

import bpy
from bpy.props import BoolProperty, StringProperty
from bpy_extras.io_utils import ExportHelper, ImportHelper

from ..common import describe
from ..common import report as report_module

#: One zero byte, spelled out so the escape survives every editing pass.
PAD = bytes(1)
from . import io as shadow_io
from .codec import (
    ShadowError, Shadow, ShadowGroup, read_shadow_file, validate_shadow,
    write_shadow_file,
)


def load_shadow(filepath, context, result, parent_to_frames=False):
    """Build a scene's worth of shadow pieces. Returns how many arrived."""
    try:
        shadow = read_shadow_file(filepath)
    except ShadowError as problem:
        result.error(str(problem), fix=problem.fix)
        return None
    except OSError as problem:
        # By the file's own name, not the whole path Python puts in it.
        result.error(f"Could not read '{os.path.basename(filepath)}': "
                     f"{problem.strerror or problem}.",
                     fix="Check that the file is there and that it can be "
                         "opened.")
        return None

    # The file holds no hierarchy of its own: each piece's vertices are local
    # to the frame of the model whose name it carries, which the engine looks
    # up and multiplies by. Hanging the pieces off those frames is therefore
    # what puts them where the game draws them - offered rather than done,
    # since it only makes sense with that model already in the scene.
    stem = os.path.splitext(os.path.basename(filepath))[0]
    collection = bpy.data.collections.new(stem)
    context.scene.collection.children.link(collection)

    built = 0
    homeless = []
    left = []
    total = len(shadow.groups)
    for index, group in enumerate(shadow.groups, start=1):
        result.item("Piece", index, total, describe.shadow_line(
            group.name or "shadow piece", len(group.vertices),
            len(group.faces)))
        mesh = shadow_io.build_mesh(group, group.name or "shadow piece")
        piece = bpy.data.objects.new(group.name or "shadow piece", mesh)
        setattr(piece, shadow_io.SHADOW_FLAG, True)
        collection.objects.link(piece)
        if parent_to_frames and group.name:
            if not shadow_io.hang_from_frame(piece, context.scene,
                                             group.name):
                homeless.append(group.name)
        elif group.name:
            left.append((piece, group.name))
        built += 1

    # Left at the origin with its frame in the scene, a piece shows away from
    # where the game casts it. Its numbers are still the file's, and they are
    # what the export writes.
    off_frame = []
    for piece, name in left:
        offset = shadow_io.cast_offset(
            piece, shadow_io.find_frame(context.scene, name, piece))
        if offset is not None and offset > shadow_io.CAST_TOLERANCE:
            off_frame.append(name)

    # The stamp cannot be worked out from the geometry and the game never
    # reads it, but it is what the file holds, so it is kept rather than
    # replaced with a fresh one on the way back out.
    context.scene.ls3d_shadow_timestamp = shadow.timestamp.hex()
    result.info(f"{built} piece(s), {shadow.vertex_count} vertices, "
                f"{shadow.index_count // 3} triangle(s)")
    if homeless:
        result.warn(
            f"{len(homeless)} piece(s) found no frame of their name to hang "
            f"from, starting with '{homeless[0]}', so they sit at the origin.",
            fix="Import the model this shadow belongs to first - each piece "
                "is placed by the frame whose name it carries.")
    elif off_frame:
        if len(off_frame) == 1:
            said = (f"Shadow piece '{off_frame[0]}' shows at the scene "
                    f"origin, away from the object or joint it casts for, "
                    f"which is in the scene: the viewport does not show where "
                    f"the game casts it. It is still written as the file has "
                    f"it.")
            them = "it"
        else:
            said = (f"{len(off_frame)} shadow pieces, starting with "
                    f"'{off_frame[0]}', show at the scene origin, away from "
                    f"the objects or joints they cast for, which are in the "
                    f"scene: the viewport does not show where the game casts "
                    f"them. They are still written as the file has them.")
            them = "them"
        result.warn(
            said,
            fix=f"To see {them} where the game casts {them}, delete what this "
                f"import added (in the Outliner, right-click its collection "
                f"'{collection.name}' and pick Delete Hierarchy), then import "
                f"the shadow again with Hang On Model Frames ticked.")
    elif not parent_to_frames:
        result.info("The pieces sit at the origin, which is where the file "
                    "puts them: each one's coordinates are local to the frame "
                    "it is named after.")
    return built


def _stamp(scene):
    """The stamp to write: the one that came in, or now for a new shadow."""
    kept = getattr(scene, "ls3d_shadow_timestamp", "")
    if kept:
        try:
            return bytes.fromhex(kept)[:8].rjust(8, PAD)
        except ValueError:
            pass
    from ..packages import module
    filetime = module("4ds.codec.document").current_filetime()
    return int(filetime).to_bytes(8, "little")


def build_shadow(scene, result, objects=None):
    """The scene's shadow pieces as a :class:`Shadow`, or ``None``."""
    pieces = shadow_io.shadow_pieces(scene, objects)
    if not pieces:
        result.error("Nothing in the scene is marked as a shadow piece.",
                     fix="Mark the coarse meshes with Use As Shadow Piece in "
                         "the 4DS panel, or import a .6ds to start from.")
        return None

    shadow = Shadow(timestamp=_stamp(scene))
    unmatched = []
    off_frame = []
    total = len(pieces)
    for index, obj in enumerate(pieces, start=1):
        name = shadow_io.frame_name(obj)
        # A piece hung on the frame it casts for goes out where it stands on
        # it; any other by its own location, rotation and scale, which is how
        # a shadow imported with its pieces at the origin goes out unchanged
        # (see piece_in_frame).
        found = shadow_io.find_frame(scene, name, obj)
        if found is None:
            unmatched.append(obj)
        else:
            offset = shadow_io.cast_offset(obj, found)
            if offset is not None and offset > shadow_io.CAST_TOLERANCE:
                off_frame.append((obj, found, offset))
        vertices, faces = shadow_io.read_mesh(
            obj, shadow_io.piece_in_frame(obj, found))
        result.item("Piece", index, total,
                    describe.shadow_line(name, len(vertices), len(faces)))
        shadow.groups.append(ShadowGroup(name=name, vertices=vertices,
                                         faces=faces, source=obj.name))
    if unmatched:
        _warn_unmatched(scene, unmatched, result)
    if off_frame:
        _warn_off_frame(off_frame, result)
    return shadow


def _shown(obj):
    """A piece by its object's name, and the name it is written under where
    that differs."""
    name = shadow_io.frame_name(obj)
    if name == obj.name:
        return f"'{obj.name}'"
    return f"'{obj.name}' (written as '{name}')"


def _distance(meters):
    """A distance in words: "1.50 m", or millimeters for a small one."""
    if meters >= 0.005:
        return f"{meters:.2f} m"
    return f"{meters * 1000.0:.0f} mm"


#: For a piece that came in from a shadow file left at the origin, the way
#: that keeps the file's numbers.
_IMPORTED_FIX = ("written as the file has {them}; to see {them} where the game "
                 "casts {them} instead, delete the pieces that import added "
                 "and import the shadow again with Hang On Model Frames "
                 "ticked.")


def _warn_off_frame(off_frame, result):
    """Say which pieces the game casts away from where they stand.

    A piece not hung on its frame is written by its own location, rotation
    and scale, and the game puts those numbers on the frame, so with that
    frame anywhere but the scene origin it casts somewhere else than the
    viewport shows. That is how a shadow imported with its pieces at the
    origin keeps the file's numbers, so it is said, not changed.
    """
    object_steps = ("select the piece, then the object, and press Ctrl+P > "
                    "Object (Keep Transform)")
    joint_steps = ("select the piece, then the armature, pick the joint in "
                   "Pose Mode, press Ctrl+P > Bone and tick Keep Transform in "
                   "the Adjust Last Operation panel")
    if len(off_frame) == 1:
        obj, found, offset = off_frame[0]
        frame, bone = found
        if bone is not None:
            what = f"the joint '{bone.name}' of '{frame.name}'"
            onto = "the joint"
            steps = (f"select '{obj.name}', then '{frame.name}', pick "
                     f"'{bone.name}' in Pose Mode, press Ctrl+P > Bone and "
                     f"tick Keep Transform in the Adjust Last Operation panel")
        else:
            place = shadow_io.hang_target(found)
            what = (f"'{frame.name}'" if place is frame else
                    f"'{place.name}', the armature of the body "
                    f"'{frame.name}'")
            onto = f"'{place.name}'"
            steps = (f"select '{obj.name}', then '{place.name}', and press "
                     f"Ctrl+P > Object (Keep Transform)")
        result.warn(
            f"Shadow piece {_shown(obj)} is not hung on {what}, which it "
            f"casts for, so it is written by its own location, rotation and "
            f"scale, which the game takes as relative to {onto}: in game it "
            f"casts {_distance(offset)} from where it stands.",
            fix=(f"To have it cast where it stands, hang it on {onto} keeping "
                 f"its place: {steps}. If it came in from a shadow file "
                 f"imported without Hang On Model Frames, it is "
                 + _IMPORTED_FIX.format(them="it")))
        return

    listed = ", ".join(f"{_shown(obj)} {_distance(offset)}"
                       for obj, _found, offset in off_frame[:4])
    if len(off_frame) > 4:
        furthest = max(offset for _obj, _found, offset in off_frame)
        listed += (f" and {len(off_frame) - 4} more, up to "
                   f"{_distance(furthest)}")
    joints = any(found[1] is not None for _obj, found, _o in off_frame)
    objects = any(found[1] is None for _obj, found, _o in off_frame)
    if joints and objects:
        onto = "object or joint"
        steps = f"for an object, {object_steps}; for a joint, {joint_steps}"
    elif joints:
        onto, steps = "joint", joint_steps
    else:
        onto, steps = "object", object_steps
    result.warn(
        f"{len(off_frame)} shadow pieces are not hung on the objects or "
        f"joints they cast for, so each is written by its own location, "
        f"rotation and scale, which the game takes as relative to its object "
        f"or joint. In game they cast this far from where they stand: "
        f"{listed}.",
        fix=(f"To have a piece cast where it stands, hang it on its {onto} "
             f"keeping its place: {steps}. Pieces that came in from a shadow "
             f"file imported without Hang On Model Frames are "
             + _IMPORTED_FIX.format(them="them")))


def _renamed_frame(scene, name):
    """The object a frame called *name* came in as, where Blender gave it an
    ending because a shadow piece already had the name, or ``None``."""
    numbered = sorted(obj.name for obj in scene.objects
                      if obj.type in ("MESH", "EMPTY")
                      and not shadow_io.is_shadow_piece(obj)
                      and obj.name != name
                      and shadow_io.frame_name(obj) == name)
    return numbered[0] if numbered else None


def _warn_unmatched(scene, unmatched, result):
    """Say which pieces are named after no object or joint in the scene.

    The game casts a piece from the frame whose name it carries, exactly, case
    and all, found among the model's own frames and those of any model hung
    on it while the game runs - the man's shadow carries pieces for the
    weapons put in his hand. So a piece with no frame here is not certainly
    wrong, but nothing in the scene says where it goes, and unless a frame of
    its name turns up in game it is never cast.

    A model imported after its shadow is the other way round: its frame came
    in with an ending, because the piece already had the name, and that is
    said on its own.
    """
    renamed = []
    rest = []
    for obj in unmatched:
        name = shadow_io.frame_name(obj)
        came_in_as = _renamed_frame(scene, name)
        if came_in_as is not None:
            renamed.append((name, came_in_as))
        else:
            rest.append(obj)
    if renamed:
        _warn_renamed(renamed, result)
    if not rest:
        return
    unmatched = rest

    rule = ("the game casts a piece only from a frame of exactly its name - "
            "one of the model's own, or of a model the game hangs on it, such "
            "as a weapon in a hand. Blender's .001 endings are left off for "
            "you")
    if len(unmatched) == 1:
        obj = unmatched[0]
        example = _likely_frame(scene, shadow_io.frame_name(obj))
        result.warn(
            f"Shadow piece {_shown(obj)} is named after no object or joint in "
            f"the scene, so it is written by its own location, rotation and "
            f"scale, and {rule}.",
            fix=(f"Rename it after the object or joint it belongs to"
                 + (f", for example '{example}'" if example else "")
                 + ", or import the model it belongs to into this scene "
                   "first."))
        return
    listed = ", ".join(_shown(obj) for obj in unmatched[:4])
    if len(unmatched) > 4:
        listed += f" and {len(unmatched) - 4} more"
    result.warn(
        f"{len(unmatched)} shadow pieces are named after no object or joint in "
        f"the scene: {listed}. Each is written by its own location, rotation "
        f"and scale, and {rule}.",
        fix="Rename each after the object or joint it belongs to, or import "
            "the model they belong to into this scene first.")


def _warn_renamed(renamed, result):
    """Say which of the model's frames came in with an ending because a
    shadow piece imported before it already had the name. Written that way,
    the model holds nothing of the piece's name for the game to cast it for.
    """
    if len(renamed) == 1:
        name, came_in_as = renamed[0]
        said = (f"The model's '{name}' came in as '{came_in_as}', because the "
                f"shadow piece already had the name.")
        fix = f"Rename '{came_in_as}' back to '{name}'."
    else:
        pairs = [f"'{name}' came in as '{came_in_as}'"
                 if index == 0 else f"'{name}' as '{came_in_as}'"
                 for index, (name, came_in_as) in enumerate(renamed[:4])]
        if len(renamed) > 4:
            pairs.append(f"{len(renamed) - 4} more")
        said = ("The model's " + ", ".join(pairs[:-1]) + f" and {pairs[-1]}, "
                "because shadow pieces already had the names.")
        steps = [f"'{came_in_as}' back to '{name}'"
                 for name, came_in_as in renamed]
        fix = ("Rename " + ", ".join(steps[:-1]) + f" and {steps[-1]}.")
    result.warn(
        said + " The game casts a piece only from an object or joint of "
        "exactly its name, and the model is written with the names it has "
        "now.",
        fix=fix + (" Blender then gives the shadow piece the ending instead, "
                   "and it is written without it." if len(renamed) == 1 else
                   " Blender then gives the shadow pieces the endings "
                   "instead, and they are written without them."))


def _likely_frame(scene, name):
    """The object or joint a piece called *name* was most likely meant for:
    one whose name differs from it only in case, or begins it - 'crate' for
    'crate_shadow'. ``None`` where nothing comes close."""
    names = [obj.name for obj in scene.objects
             if obj.type in ("MESH", "EMPTY")
             and not shadow_io.is_shadow_piece(obj)]
    names += [bone.name for obj in scene.objects if obj.type == "ARMATURE"
              for bone in obj.data.bones]
    lowered = name.lower()
    for candidate in names:
        if candidate.lower() == lowered:
            return candidate
    starts = [candidate for candidate in names
              if candidate and lowered.startswith(candidate.lower())]
    return max(starts, key=len) if starts else None


class Import6DS(bpy.types.Operator, ImportHelper):
    """Import an LS3D .6ds shadow"""

    bl_idname = "import_scene.6ds"
    bl_label = "Import 6DS"
    bl_options = {"REGISTER", "UNDO"}
    filename_ext = ".6ds"
    filter_glob: StringProperty(default="*.6ds", options={"HIDDEN"})

    parent_to_frames: BoolProperty(
        name="Hang On Model Frames",
        description=("Parent each piece to the frame of the model whose name "
                     "it carries, which is what puts it where the game draws "
                     "it. Off leaves every piece at the origin, which is "
                     "literally what the file holds. Needs the model open"),
        default=False)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        box = layout.box()
        box.label(text="Placing", icon="MOD_CAST")
        box.prop(self, "parent_to_frames")
        note = box.column()
        note.scale_y = 0.8
        if self.parent_to_frames:
            note.label(text="Import the model first, or the pieces")
            note.label(text="have nothing to hang from.")
        else:
            note.label(text="Every piece lands at the origin: its")
            note.label(text="coordinates are local to the frame")
            note.label(text="it is named after.")

    def execute(self, context):
        filename = os.path.basename(self.filepath)
        result = report_module.Report().begin(f"Importing {filename}", "6DS")
        built = load_shadow(self.filepath, context, result,
                            parent_to_frames=self.parent_to_frames)
        if built is None:
            result.finish(f"Import FAILED: {filename}")
            result.show()
            return {"CANCELLED"}
        status = "with warnings" if result.warning_count else "OK"
        result.finish(f"Import {status}: {filename}")
        result.show()
        return {"FINISHED"}


class Export6DS(bpy.types.Operator, ExportHelper):
    """Export the scene's shadow pieces as an LS3D .6ds file"""

    bl_idname = "export_scene.6ds"
    bl_label = "Export 6DS"
    filename_ext = ".6ds"
    filter_glob: StringProperty(default="*.6ds", options={"HIDDEN"})

    selection_only: BoolProperty(
        name="Selected Objects Only",
        description=("Write the shadow pieces among the selection alone. Off "
                     "writes every piece in the scene"),
        default=False)

    @classmethod
    def poll(cls, context):
        return bool(shadow_io.shadow_pieces(context.scene))

    def chosen(self, context):
        """The objects this export may look at, or ``None`` for the scene."""
        return list(context.selected_objects) if self.selection_only else None

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        box = layout.box()
        box.label(text="What To Write", icon="RESTRICT_SELECT_OFF")
        box.prop(self, "selection_only")

        pieces = shadow_io.shadow_pieces(context.scene, self.chosen(context))
        box = layout.box()
        box.label(text="Shadow", icon="MOD_CAST")
        note = box.column()
        note.scale_y = 0.8
        if pieces:
            # A face of n corners goes out as n - 2 triangles. Modifiers are
            # not run here, so this stays a guess.
            triangles = sum(len(polygon.vertices) - 2 for obj in pieces
                            for polygon in obj.data.polygons)
            note.label(text=f"{len(pieces)} piece(s), about {triangles} "
                            f"triangle(s).", icon="BLANK1")
        else:
            note.label(text="Nothing here is marked as a shadow piece.",
                       icon="ERROR")

    def execute(self, context):
        filename = os.path.basename(self.filepath)
        result = report_module.Report().begin(f"Exporting {filename}", "6DS")

        chosen = self.chosen(context)
        if chosen is not None:
            result.info(f"Selected objects: {len(chosen)} of "
                        f"{len(context.scene.objects)} in the scene")
        shadow = build_shadow(context.scene, result, chosen)
        if shadow is None:
            result.finish(f"Export FAILED: {filename}")
            result.show()
            return {"CANCELLED"}

        refused = []
        validate_shadow(shadow,
                        lambda message, fix=None: (refused.append(message),
                                                   result.error(message, fix)),
                        result.warn)
        if refused:
            result.finish(f"Export FAILED: {filename}")
            result.show()
            return {"CANCELLED"}

        try:
            size = write_shadow_file(shadow, self.filepath)
        except OSError as problem:
            # By the file's own name, not the whole path Python puts in it.
            result.error(f"Could not write '{filename}': "
                         f"{problem.strerror or problem}.",
                         fix="Check that the folder is there and that the "
                             "file is not read-only or open in another "
                             "program.")
            result.finish(f"Export FAILED: {filename}")
            result.show()
            return {"CANCELLED"}

        result.info(f"Wrote {size} bytes: {len(shadow.groups)} piece(s), "
                    f"{shadow.vertex_count} vertices, "
                    f"{shadow.index_count // 3} triangle(s)")
        status = "with warnings" if result.warning_count else "OK"
        result.finish(f"Export {status}: {filename}")
        result.show()
        return {"FINISHED"}


class LS3D_OT_MarkShadowPiece(bpy.types.Operator):
    """Use this mesh as part of the model's shadow, or stop using it"""

    bl_idname = "ls3d.mark_shadow_piece"
    bl_label = "Use As Shadow Piece"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == "MESH"

    def execute(self, context):
        obj = context.object
        marked = not shadow_io.is_shadow_piece(obj)
        setattr(obj, shadow_io.SHADOW_FLAG, marked)
        self.report({"INFO"},
                    f"'{obj.name}' is {'now' if marked else 'no longer'} a "
                    f"shadow piece.")
        return {"FINISHED"}


def menu_func_import(self, context):
    self.layout.operator(Import6DS.bl_idname, text="6DS Mafia Shadow (.6ds)")


def menu_func_export(self, context):
    self.layout.operator(Export6DS.bl_idname, text="6DS Mafia Shadow (.6ds)")


CLASSES = (Import6DS, Export6DS, LS3D_OT_MarkShadowPiece)
