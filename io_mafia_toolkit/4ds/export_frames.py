"""Putting a model's frames in the order the file wants,
numbering them, and building each one.

Split out of :mod:`.exporter` for size; these are methods of the exporter
and only make sense mixed into it.
"""

import math
import os
import re

import bpy
from mathutils import Matrix, Quaternion, Vector

from ..common import constants as C
from ..common import convert
from .codec.types import Frame, Geometry, Morph, Skin
from .ops_lensflare import glow_entries
from .viewport import carries_frame, own_look
from .joint_space import (NO_DELTA, JointSpace, delta_channels,
                          mesh_frame_channels, numbered_joints,
                          posed_matrices, skinned_mesh_of)
from .export_util import (_DUPLICATE_SUFFIX_RE, _IDENTITY_TRANSFORM, _LOD_RE,
                          _MATERIALLESS_FRAME_TYPES, _PORTAL_RE, _RESERVED_RE,
                          _int_prop)
from .validation import (find_armature, validate_character_name,
                         validate_lens_flare, validate_morph_groups,
                         validate_projector, validate_skin_weights,
                         validate_skinned_mesh, validate_vertex_groups)

_LOD_RE = re.compile(C.LOD_SUFFIX_PATTERN, re.IGNORECASE)
_PORTAL_RE = re.compile(C.PORTAL_SUFFIX_PATTERN, re.IGNORECASE)
_RESERVED_RE = re.compile(C.RESERVED_MATERIAL_PATTERN)
#: Frame types written as bare geometry - a hull or an occlusion volume, with
#: no face groups to carry a material id. A material left on one of these used
#: to enter the file's material table anyway, so the game loaded its texture
#: for something that can never draw it.
_MATERIALLESS_FRAME_TYPES = (C.FRAME_SECTOR, C.FRAME_OCCLUDER)

#: Blender's uniquifying suffix, e.g. "WOOD.BMP.001".
_DUPLICATE_SUFFIX_RE = re.compile(r"\.\d{3}$")

#: (location, rotation, scale) for a frame that carries no transform.
_IDENTITY_TRANSFORM = (Vector((0.0, 0.0, 0.0)),
                       Quaternion((1.0, 0.0, 0.0, 0.0)),
                       Vector((1.0, 1.0, 1.0)))


class ExportError(Exception):
    """Raised when the scene cannot be exported. Nothing has been written."""


def texture_filename(image):
    """The name to write for *image*.

    Prefers the real file name over the datablock name: Blender appends ``.001``
    when a name collides, and writing ``WOOD.BMP.001`` gives the engine a
    texture it cannot find.
    """
    if image is None:
        return ""
    if image.filepath:
        base = os.path.basename(image.filepath_from_user() or image.filepath)
        if base:
            return base.upper()
    return _DUPLICATE_SUFFIX_RE.sub("", image.name).upper()


#: How far a transform worked out through matrices may be from the object's own
#: location, rotation and scale and still be those, rounded.
CHANNEL_TOLERANCE = 1e-5


def _channels(obj):
    """An object's own location, rotation and scale, exactly as set.

    Its Delta Transform counts too, added the way Blender adds it: an object
    with an animation keeps where it rests there, beneath the channels the
    animation keys. With no delta, the channels are written as they are.
    """
    if obj.rotation_mode == "QUATERNION":
        rotation = obj.rotation_quaternion.copy()
    elif obj.rotation_mode == "AXIS_ANGLE":
        angle, *axis = obj.rotation_axis_angle
        rotation = Quaternion(Vector(axis), angle)
    else:
        rotation = obj.rotation_euler.to_quaternion()
    location, scale = obj.location.copy(), obj.scale.copy()
    delta_location, delta_rotation, delta_scale = delta_channels(obj)
    if (delta_location, delta_rotation, delta_scale) == NO_DELTA:
        return location, rotation, scale
    return (Vector(delta_location) + location,
            Quaternion(delta_rotation) @ rotation,
            Vector(tuple(a * b for a, b in zip(delta_scale, scale))))


def _is_identity(matrix):
    return all(matrix[row][column] == (1.0 if row == column else 0.0)
               for row in range(4) for column in range(4))


#: How many steps of single precision a matrix worked out from two others may
#: stray by and still be no move at all. Blender keeps its matrices in single
#: precision, and a product or an inverse rounds each number by up to half a
#: step, a few times over; a real move of a millimeter is eight steps even
#: 2 km from the origin.
_ROUNDING_STEPS = 4


def _single_step(value):
    """The gap between *value* and the next number single precision holds."""
    value = abs(value)
    if value == 0.0:
        return 0.0
    return 2.0 ** (math.frexp(value)[1] - 24)


def _no_move(offset, *factors):
    """True when *offset* is no offset, up to the rounding of its *factors*.

    Its turn and size are measured against one, and its move against the
    rounding of the largest move any of the matrices it was worked out from
    carries - single precision rounds a number at 1.5 km to an eighth of a
    millimeter.
    """
    turn_step = _ROUNDING_STEPS * _single_step(1.0)
    if any(abs(offset[row][column] - (1.0 if row == column else 0.0))
           > turn_step for row in range(3) for column in range(3)):
        return False
    reach = max(abs(matrix[row][3]) for matrix in factors for row in range(3))
    move_step = _ROUNDING_STEPS * _single_step(reach)
    return all(abs(offset[row][3]) <= move_step for row in range(3))


def _own_channels_if_same(obj, worked_out):
    """*worked_out*, or the object's own values when they are the same.

    The parent compensation a transform is worked out through leaves the
    result a bit or two away from the values it came from. Where it lands on
    the object's own location, rotation and scale, those are written instead.
    """
    return _channels_if_same(_channels(obj), worked_out)


def _channels_if_same(own, worked_out):
    """*worked_out*, or *own* - values as set - when the two are the same."""
    location, rotation, scale = worked_out
    own_location, own_rotation, own_scale = own
    if own_rotation.magnitude == 0.0:
        return worked_out
    turned = own_rotation.normalized().rotation_difference(rotation).angle
    turned = min(turned, 2.0 * 3.141592653589793 - turned)
    if ((location - own_location).length <= CHANNEL_TOLERANCE
            and (scale - own_scale).length <= CHANNEL_TOLERANCE
            and turned <= CHANNEL_TOLERANCE
            and abs(own_rotation.magnitude - 1.0) <= CHANNEL_TOLERANCE):
        return own_location, own_rotation, own_scale
    return worked_out


#: How far, in meters, a frame may stand off where Blender shows it at its
#: corners before the skew it lost is worth saying. Splitting a matrix that has
#: none leaves rounding a thousand times smaller than this, even on a mission.
SKEW_TOLERANCE = 1e-3


def _corners_of(obj):
    """The corners of what *obj* carries, in its own space.

    A mesh's bounds; a dummy's box; any other empty's cube, which is what it
    is drawn as.
    """
    if obj.type == "EMPTY":
        low, high = Vector(obj.bbox_min), Vector(obj.bbox_max)
        if not (low.length_squared or high.length_squared):
            size = obj.empty_display_size
            low, high = Vector((-size,) * 3), Vector((size,) * 3)
        return [Vector((low[0] if not index & 1 else high[0],
                        low[1] if not index & 2 else high[1],
                        low[2] if not index & 4 else high[2]))
                for index in range(8)]
    return [Vector(corner) for corner in obj.bound_box]


def _listed(items, shown=4):
    """``'a', 'b' and 'c'``, or the first few and how many more."""
    items = list(items)
    if len(items) > shown:
        return f"{', '.join(items[:shown])} and {len(items) - shown} more"
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _quoted(names):
    return [f"'{name}'" for name in names]


#: What an object that cannot be a frame is, in words.
_KIND_NAMES = {
    "CURVE": "a curve", "SURFACE": "a surface", "META": "a metaball",
    "FONT": "a text", "LIGHT": "a Blender light", "CAMERA": "a camera",
    "LATTICE": "a lattice", "SPEAKER": "a speaker",
    "LIGHT_PROBE": "a light probe", "GPENCIL": "a grease pencil drawing",
    "GREASEPENCIL": "a grease pencil drawing", "CURVES": "hair curves",
    "POINTCLOUD": "a point cloud", "VOLUME": "a volume",
}


def _kind_of(obj):
    return _KIND_NAMES.get(obj.type, f"a {obj.type.lower().replace('_', ' ')}")


def _frame_type_or_none(obj):
    """*obj*'s frame type, or ``None`` where it cannot be read.

    For what is only said, not written: the planning the object panel runs
    goes through here too, and must not stop on a value the export itself
    will stop on, with its own words, when it gets there.
    """
    return _int_or_none(obj, "ls3d_frame_type")


def _int_or_none(obj, name, unreadable=None):
    """The number *obj* holds in *name*, or *unreadable* - for messages only."""
    try:
        return int(getattr(obj, name))
    except (AttributeError, TypeError, ValueError):
        return unreadable


def _shown_collection(obj):
    """The collection an empty shows as an instance of, or ``None``."""
    if obj.type != "EMPTY" or obj.instance_type != "COLLECTION":
        return None
    return obj.instance_collection


def _collection_paths(view_layer):
    """``{object name: [(excluded by, disabled by, render off), ...]}``.

    One entry for every way an object is reached from the view layer's top
    collection, since an object can sit in several collections at once.
    *excluded by* and *disabled by* name the collection that excludes it from
    the view layer or disables it in viewports, or are ``None``; *render off*
    says whether some collection on the way switches it off for renders.
    """
    paths = {}

    def walk(layer, excluded, disabled, render_off):
        collection = layer.collection
        if excluded is None and layer.exclude:
            excluded = collection.name
        if disabled is None and collection.hide_viewport:
            disabled = collection.name
        render_off = render_off or collection.hide_render
        for obj in collection.objects:
            paths.setdefault(obj.name, []).append(
                (excluded, disabled, render_off))
        for child in layer.children:
            walk(child, excluded, disabled, render_off)

    walk(view_layer.layer_collection, None, None, False)
    return paths



#: Object kinds that are only ever there for Blender itself: left out of a
#: model and said in the console, unless something hangs from them.
_ONLY_FOR_BLENDER = frozenset(("CAMERA", "LIGHT", "LIGHT_PROBE", "SPEAKER"))


class FramesMixin:
    """Part of :class:`~.exporter.Exporter`."""

    # ── frame ordering ────────────────────────────────────────────────────────
    def _is_skin_mesh(self, obj):
        return (obj.type == "MESH"
                and _int_prop(obj, "ls3d_frame_type") == C.FRAME_VISUAL
                and _int_prop(obj, "visual_type") in C.SKINNED_VISUAL_TYPES)

    def _armature_of(self, obj):
        return find_armature(obj)

    def _order_frames(self):
        """Put every frame in write order: see :meth:`_walk_frames`."""
        scene_names = {o.name for o in bpy.context.scene.objects}
        candidates = [
            obj for obj in self.source_objects
            if obj.name in scene_names
            and obj.type in ("MESH", "EMPTY", "ARMATURE")
            and obj not in self.lod_members
            and not self._is_portal(obj)
            and not self._is_motion_track(obj)
            and not self._is_shadow(obj)
            and carries_frame(obj)
        ]
        candidate_set = set(candidates)

        # An empty whose shape names no frame is a helper somebody put in the
        # scene. Left out rather than guessed at - it used to be written as a
        # dummy, which put a box in the model for something that was never
        # meant to be in it.
        passed_by = sorted(
            obj.name for obj in self.source_objects
            if obj.name in scene_names and obj.type == "EMPTY"
            and obj not in candidate_set and not carries_frame(obj)
            and not self._is_motion_track(obj)
            and _shown_collection(obj) is None)
        if passed_by:
            listed = ", ".join(f"'{name}'" for name in passed_by[:4])
            if len(passed_by) > 4:
                listed += f" and {len(passed_by) - 4} more"
            self.report.warn(
                f"{len(passed_by)} empty(s) were left out: {listed}. An empty "
                f"stands for a frame by its shape, and theirs names none.",
                fix="Set Display As to Cube for a dummy, Sphere for a lens "
                    "flare, Arrows for a projector, or Plain Axes for a target.")
        self._say_what_stays_out(candidate_set, scene_names)
        self._check_visibility(candidate_set, scene_names)

        # Frames go out in the order the scene holds them. Blender keeps a
        # collection's objects in the order they were added, so anything built
        # afterwards follows what was there. The order decides which of several
        # objects sharing a mesh is written first: an instance can only point
        # backwards, and sorting 'SCTR_0psch' ahead of 'SCTR_hlhala' by name cost
        # MISE08-HOTEL a whole duplicated LOD chain.
        LAST = 1 << 30
        scene_order = {obj: i for i, obj
                       in enumerate(bpy.context.scene.objects)}
        ordered = sorted(candidates,
                         key=lambda obj: (scene_order.get(obj, LAST), obj.name))

        skin_meshes = [o for o in ordered if self._is_skin_mesh(o)]

        # A mesh named in the one-skinned-mesh refusal is not told separately
        # to bind itself: binding it is the very thing that refusal forbids.
        named = self._refuse_extra_skins(skin_meshes)
        for mesh in skin_meshes:
            if mesh in named:
                continue
            kind = C.VISUAL_TYPE_NAMES[_int_prop(mesh, 'visual_type')]
            armature = self._armature_of(mesh)
            if armature is None:
                keyed = (mesh.data.shape_keys is not None
                         and len(mesh.data.shape_keys.key_blocks) > 1)
                self.fail(
                    f"'{mesh.name}' is set to {kind} but is not bound to an "
                    f"armature.",
                    fix="Give it an Armature modifier pointing at the "
                        "character's armature, or change its visual type to "
                        + ("Morph, which keeps its shape keys (Object would "
                           "leave them out)." if keyed else "Object."))
            elif armature not in candidate_set:
                # Its joints are written with the armature, so without it the
                # mesh goes out as a skin with no joints at all, and no part
                # of it bends in game.
                where = ("is not selected" if armature.name in scene_names
                         else "is not in this scene")
                self.fail(
                    f"'{mesh.name}' is a {kind} bound to '{armature.name}', but "
                    f"'{armature.name}' {where}, so its joints would be left "
                    f"out and no part of '{mesh.name}' would bend in game.",
                    fix=(f"Select '{armature.name}' as well, or turn off "
                         f"Selected Objects Only."
                         if armature.name in scene_names else
                         f"Link '{armature.name}' into this scene along with "
                         f"'{mesh.name}', or bind '{mesh.name}' to an armature "
                         f"that is in it."))

        self.ordered = ordered
        self._candidate_set = set(ordered)
        self.frame_order = self._walk_frames(ordered)
        self._promote_instance_sources(self.frame_order)

    def _refuse_extra_skins(self, skin_meshes):
        """A model holds one skinned mesh: refuse more, and show the way.

        The second one is nearly always a part of the character - eyes, a
        hat - that moves with one joint and is built as a rigid piece hung on
        that joint, or a part that bends with the body and belongs in it. The
        one kept is the body: the mesh called 'base', else the first one bound
        to an armature. Two bound to different armatures are two characters,
        which go to two files. The meshes named, so nothing else is said of
        them.
        """
        if len(skin_meshes) < 2:
            return set()
        bound = {mesh: self._armature_of(mesh) for mesh in skin_meshes}
        keep = (next((mesh for mesh in skin_meshes
                      if mesh.name == C.CHARACTER_MESH_NAME and bound[mesh]),
                     None)
                or next((mesh for mesh in skin_meshes if bound[mesh]),
                        skin_meshes[0]))
        listed = _listed([f"'{mesh.name}'" + (f" (bent by '{bound[mesh].name}')"
                                              if bound[mesh] else "")
                          for mesh in skin_meshes], shown=6)
        armatures = {armature for armature in bound.values() if armature}
        # Ctrl+P > Bone leaves a part where it stands only if it hung from
        # nothing before; one already hung from something jumps by that
        # parent's offset unless Keep Transform is ticked.
        keep_place = (", then tick Keep Transform in the Adjust Last "
                      "Operation panel, or it moves"
                      if any(mesh.parent is not None for mesh in skin_meshes
                             if mesh is not keep) else "")
        if len(armatures) > 1:
            fix = (f"A model holds one character, so write each to a file of "
                   f"its own: select one character's mesh and armature, and "
                   f"export with Selected Objects Only. A piece that is not a "
                   f"character's body is an Object instead, parented to the "
                   f"joint it moves with (Ctrl+P > Bone{keep_place}).")
        else:
            fix = (f"Keep '{keep.name}' as the one skinned mesh. A part that "
                   f"moves with one joint, such as eyes or a hat, is an Object "
                   f"- or a Morph, to keep its shape keys - parented to that "
                   f"joint: set its visual type, select it, then the "
                   f"armature, pick the joint in Pose Mode ('neck' for the "
                   f"head) and press Ctrl+P > Bone{keep_place}. A part that "
                   f"bends with the body is joined into '{keep.name}': select "
                   f"it, then '{keep.name}', and press Ctrl+J.")
        self.fail(
            f"A model holds one skinned mesh, and {len(skin_meshes)} are set "
            f"to Single Mesh or Single Morph: {listed}.",
            fix=fix)
        return set(skin_meshes)

    def _say_what_stays_out(self, candidates, scene_names):
        """Name what the scene shows that the model will not hold.

        Only meshes, empties and armatures can be frames. Anything else - a
        curve, a text, one of Blender's own lights - is left out, and whatever
        hangs from it is written hanging from nothing, where it stands. A
        collection instance is an empty, so it is written as one, without the
        collection it shows. Neither used to be said at all.
        """
        in_scene = [obj for obj in self.source_objects if obj.name in scene_names]

        left_out = [obj for obj in in_scene
                    if obj.type not in ("MESH", "EMPTY", "ARMATURE")]
        loose = [obj for obj in in_scene
                 if obj in candidates and obj.parent in left_out]
        # A camera or one of Blender's own lights is in every new scene and
        # only ever there for Blender, so on its own it is said in the console
        # alone: a warning would make every export from a fresh scene one
        # "with warnings". Once something hangs from it, that something moves,
        # and it is a warning again.
        quiet = [obj for obj in left_out
                 if obj.type in _ONLY_FOR_BLENDER
                 and not any(child.parent is obj for child in loose)]
        if quiet:
            self.report.info(
                "Left out, as a model has no place for them: "
                + _listed([f"'{obj.name}' ({_kind_of(obj)})" for obj in quiet])
                + ". A game light is added from Add > 4DS > Light.")
        left_out = [obj for obj in left_out if obj not in quiet]
        if left_out:
            listed = _listed([f"'{obj.name}' ({_kind_of(obj)})"
                              for obj in left_out])
            message = (f"{len(left_out)} object(s) were left out because a "
                       f"model has no place for them: {listed}.")
            if len(loose) == 1:
                message += (f" '{loose[0].name}' hung from "
                            f"'{loose[0].parent.name}' and is written where "
                            f"it stands, hanging from nothing.")
            elif loose:
                message += (f" {_listed(_quoted(o.name for o in loose))} hung "
                            f"from them and are written where they stand, "
                            f"hanging from nothing.")
            types = {obj.type for obj in left_out}
            fixes = []
            if types & {"CURVE", "SURFACE", "META", "FONT"}:
                fixes.append("To keep a curve or a text, convert it to a mesh "
                             "(Object > Convert > Mesh).")
            if "LIGHT" in types:
                fixes.append("For a light the game uses, add one from "
                             "Add > 4DS > Light.")
            if loose:
                fixes.append("Parent what hung from them to a frame of the "
                             "model if it should follow one.")
            fixes.append("Nothing needs doing for what is only there for "
                         "Blender" + (", such as a camera." if "CAMERA" in types
                                      else "."))
            self.report.warn(message, fix=" ".join(fixes))

        for obj in in_scene:
            shown = _shown_collection(obj)
            if shown is None:
                continue
            if obj in candidates:
                kind = C.FRAME_TYPE_NAMES.get(
                    _frame_type_or_none(obj), "frame").lower()
                written = (f"so only the empty itself is written, as a "
                           f"{kind}, and nothing the collection holds is in "
                           f"the model")
            else:
                written = ("so it is left out, and nothing the collection "
                           "holds is in the model")
            self.report.warn(
                f"'{obj.name}' shows the collection '{shown.name}', which a "
                f"model cannot hold, {written}.",
                fix=f"Make it real (Object > Apply > Make Instances Real), or "
                    f"delete '{obj.name}' if it is not part of the model.")

        # A mesh marked as a shadow piece is written into the shadow and left
        # out of the model. Marking the object itself rather than a copy of it
        # takes it out of the model, and leaves the shadow nothing to follow.
        # A piece has no use for a material, and one read from a shadow file
        # has none, so a material is what gives away an object of the model.
        # A piece named after a frame of another model - a weapon the game
        # hangs on this one - has nothing of this model to follow, and needs
        # none.
        from ..packages import module
        frame_name = module("6ds.io").frame_name
        joints = {bone.name for obj in candidates if obj.type == "ARMATURE"
                  for bone in obj.data.bones}
        for obj in in_scene:
            if (not self._is_shadow(obj) or frame_name(obj) != obj.name
                    or obj.name in joints):
                continue
            material = next((slot.material for slot in obj.material_slots
                             if slot.material is not None), None)
            if material is None:
                continue
            self.report.warn(
                f"'{obj.name}' has Shadow Piece on, so it is left out of the "
                f"model and written only into its shadow, and the model has "
                f"no '{obj.name}' for that shadow to follow. It carries the "
                f"material '{material.name}', which a shadow piece never "
                f"draws, so it looks like an object of the model.",
                fix=f"If '{obj.name}' belongs in the model, turn off Shadow "
                    f"Piece in the 4DS Object Properties panel, then copy it "
                    f"(Shift+D) and press Use As Shadow Piece on the copy. If "
                    f"it is only a shadow, name it after the object whose "
                    f"shadow it is. Nothing needs doing if '{obj.name}' is an "
                    f"object of another model the game hangs on this one, "
                    f"such as a weapon.")

        # A portal is told apart by its frame type, its name and its parent
        # together. Named as one under a sector but left as some other type,
        # it is written as that - a visible mesh, as often as not - and the
        # sector gets no portal.
        for obj in in_scene:
            parent = obj.parent
            if (obj not in candidates or obj.type != "MESH"
                    or not _PORTAL_RE.search(obj.name) or parent is None
                    or parent.type != "MESH"
                    or _frame_type_or_none(parent) != C.FRAME_SECTOR):
                continue
            frame_type = _frame_type_or_none(obj)
            if frame_type == C.FRAME_SECTOR:
                continue
            kind = C.FRAME_TYPE_NAMES.get(frame_type, "another type")
            written = ("a visible mesh" if frame_type == C.FRAME_VISUAL
                       else f"a {kind.lower()} frame")
            self.report.warn(
                f"'{obj.name}' is named as a portal of '{parent.name}', but "
                f"its frame type is {kind}, so it is written as {written} and "
                f"'{parent.name}' gets no portal.",
                fix=f"Set the frame type of '{obj.name}' to Sector in the 4DS "
                    f"Object Properties panel.")

    def _check_visibility(self, candidates, scene_names):
        """Say what is written although Blender hides it, or cannot read it.

        The export writes the scene's objects whether or not they can be seen,
        and hiding one in Blender does not hide it in game. That much is a
        warning. An object Blender has stopped working out is another matter:
        in an excluded collection, or with modifiers while it is disabled in
        viewports, its modifiers are not applied, so it would be written in a
        shape Blender never shows. That is refused.
        """
        written = set(candidates)
        for base in candidates:
            written.update(self.lods.get(base, ()))
        written.update(obj for obj in self.source_objects
                       if obj.name in scene_names and self._is_portal(obj)
                       and obj.parent in candidates)
        if not written:
            return
        view_layer = bpy.context.view_layer
        paths = _collection_paths(view_layer)
        in_layer = {obj.name for obj in view_layer.objects}

        excluded = {}           # collection name -> [object name]
        disabled = {}           # collection name or None -> [object name]
        keyed = set()           # of those, the ones whose modifiers cannot
        #                         be applied, as they have shape keys
        hidden = []             # hidden in the viewport
        render_off = []         # shown there, but switched off for renders
        for obj in sorted(written, key=lambda o: o.name):
            routes = paths.get(obj.name, [])
            if obj.name not in in_layer:
                by = next((route[0] for route in routes if route[0]), None)
                excluded.setdefault(by, []).append(obj.name)
                continue
            routes = [route for route in routes if not route[0]]
            if obj.hide_viewport or (routes and all(r[1] for r in routes)):
                if self._applied_modifiers(obj):
                    by = (None if obj.hide_viewport
                          else next(r[1] for r in routes))
                    disabled.setdefault(by, []).append(obj.name)
                    if obj.data.shape_keys is not None:
                        keyed.add(obj.name)
                    continue
            if (obj not in candidates or obj.type not in ("MESH", "EMPTY")
                    or _frame_type_or_none(obj)
                    not in (C.FRAME_VISUAL, C.FRAME_LIGHT)):
                # Sectors, portals, dummies and the rest are not drawn in game,
                # and a level of detail hides whenever another one shows; a
                # hidden one is only out of the way while working.
                continue
            if not _int_or_none(obj, "cull_flags", 0) & C.CF_ENABLED:
                continue        # switched off in game as well
            if not obj.visible_get():
                hidden.append(obj)
            elif obj.hide_render or (routes and all(r[2] for r in routes)):
                render_off.append(obj)

        for collection, names in excluded.items():
            where = (f"the collection '{collection}', which is excluded from "
                     f"the view layer" if collection else
                     "no collection of the view layer")
            if len(names) == 1:
                head = f"'{names[0]}' is in {where}."
            else:
                head = (f"{len(names)} object(s) are in {where}: "
                        f"{_listed(_quoted(names))}.")
            them = "it" if len(names) == 1 else "they"
            self.fail(
                f"{head} Blender does not keep an excluded collection's "
                f"objects up to date - their modifiers are not applied and "
                f"their place in the world is not worked out - so {them} "
                f"would be written as Blender last worked {them} out, not as "
                f"{them} {'is' if them == 'it' else 'are'} set.",
                fix=(f"Tick the checkbox of '{collection}' in the Outliner to "
                     f"include it again, or take what it holds out of the "
                     f"scene if it is not part of the model." if collection
                     else "Link it into a collection of the scene, or take it "
                          "out of the scene if it is not part of the model."))

        for collection, names in disabled.items():
            listed = _listed(_quoted(names))
            # Blender will not apply a modifier to a mesh with shape keys, so
            # that way out is offered only where it can be taken.
            apply = ("" if keyed & set(names) else "apply the modifiers, ")
            if collection is None:
                self.fail(
                    f"{listed} {'is' if len(names) == 1 else 'are'} disabled "
                    f"in viewports, and Blender does not apply the modifiers "
                    f"of an object disabled in viewports, so "
                    f"{'it' if len(names) == 1 else 'they'} would be written "
                    f"without them.",
                    fix=f"Turn Show In Viewports back on (Object properties > "
                        f"Visibility), {apply}or take the object out of the "
                        f"scene if it is not part of the model.")
            else:
                self.fail(
                    f"{listed} {'is' if len(names) == 1 else 'are'} in the "
                    f"collection '{collection}', which is disabled in "
                    f"viewports, and Blender does not apply the modifiers of "
                    f"what a disabled collection holds, so "
                    f"{'it' if len(names) == 1 else 'they'} would be written "
                    f"without them.",
                    fix=f"Enable '{collection}' in viewports again: in the "
                        f"Outliner, right-click it and pick Visibility > "
                        f"Enable in Viewports, or click its monitor icon (if "
                        f"the icons are not shown, turn them on in the "
                        f"Outliner's Filter menu under Restriction Toggles). "
                        f"You can also {apply}{'or ' if apply else ''}take "
                        f"the object out of the scene if it is not part of "
                        f"the model.")

        if hidden or render_off:
            said = []
            for objs, what in ((hidden, "hidden object"),
                               (render_off, "object switched off for renders")):
                if not objs:
                    continue
                one = len(objs) == 1
                if not one:
                    what = what.replace("object", "objects", 1)
                said.append(
                    f"{len(objs)} {what} {'is' if one else 'are'} written "
                    f"into the model: "
                    f"{_listed(_quoted(obj.name for obj in objs))}.")
            doing = ("Hiding something in Blender" if not render_off else
                     "Switching something off for renders" if not hidden else
                     "Hiding something in Blender, or switching it off for "
                     "renders,")
            named = hidden + render_off
            one = len(named) == 1
            # Selected Objects Only leaves out only what is not selected, and
            # helps only where it is not already in use.
            whole_scene = scene_names <= {obj.name
                                          for obj in self.source_objects}
            narrow = (", or export with Selected Objects Only"
                      if whole_scene and any(not obj.select_get()
                                             for obj in named) else "")
            self.report.warn(
                f"{' '.join(said)} {doing} does not hide it in game.",
                fix=(f"Delete {'it' if one else 'them'} or take "
                     f"{'it' if one else 'them'} out of the scene if "
                     f"{'it is' if one else 'they are'} not part of the "
                     f"model{narrow}. To have {'it' if one else 'one'} start "
                     f"switched off in game, turn Enable off under Frame "
                     f"Flags in the 4DS Object Properties panel."))

    def _applied_modifiers(self, obj):
        """The modifiers the export reads *obj* through, as Blender shows it.

        One switched off in the viewport never is. A skinned mesh, and every
        level of it, is read at rest from its own data with its Armature
        modifiers left off, unless its skeleton is posed, when the pose
        bends it; on anything else an Armature modifier bends the mesh like
        any other.
        """
        if obj.type != "MESH":
            return []
        base = getattr(self, "lod_bases", {}).get(obj, obj)
        armature = None
        if (_frame_type_or_none(base) == C.FRAME_VISUAL
                and _int_or_none(base, "visual_type")
                in C.SKINNED_VISUAL_TYPES):
            armature = self._armature_of(base)
        at_rest = armature is not None and armature not in self.posed
        return [modifier for modifier in obj.modifiers
                if modifier.show_viewport
                and not (at_rest and modifier.type == "ARMATURE")]

    def _parent_entry(self, obj):
        """The frame *obj* hangs from, as the walk names it, or ``None``.

        A joint is ``(armature, bone name)``. A skinned mesh hangs from what
        its armature hangs from - nothing, or a joint of another armature. Only
        frames that are being written count.
        """
        armature = self._skin_armature(obj)
        if armature is not None:
            return self._parent_entry(armature)
        parent = self._level_base(obj) or obj.parent
        if parent is None or parent not in self._candidate_set:
            return None
        if obj.parent_type == "BONE" and obj.parent_bone:
            return self._bone_entry(parent, obj.parent_bone)
        if parent.type == "ARMATURE":
            # Hung on the armature object rather than on one of its bones.
            # The file has no frame for an armature: it stands for its skinned
            # mesh's frame, which is where it stands, so that is what the
            # object hangs from - when that mesh is being written.
            return self._armature_frame(parent)
        return parent

    def _armature_frame(self, armature):
        """The skinned mesh *armature* stands for, if it is written, or ``None``."""
        skin = self._joint_space(armature).skin
        if (skin is not None and skin in self._candidate_set
                and self._skin_armature(skin) is armature):
            return skin
        return None

    def _bone_entry(self, armature, bone_name):
        if armature.data.bones.get(bone_name) is None:
            return None
        return (armature, bone_name)

    def _level_base(self, obj):
        """The base *obj* hangs from by way of one of its levels of detail.

        A level is not a frame of its own - the game draws it as part of its
        base - so what is hung on one hangs from the base's frame, and is
        measured against it. ``None`` for anything not hung on a level.
        """
        if obj.parent is None or obj.parent_type != "OBJECT":
            return None
        return getattr(self, "lod_bases", {}).get(obj.parent)

    def _lod_offset(self, base, level):
        """What takes a level's own vertices into its base's terms, or ``None``.

        The game draws every level where the base's frame is. A level standing
        on its base - hung on it with nothing in between, the way a model
        opened from a file has it, or placed where the base is - goes out as
        it is, to the bit. One that stands anywhere else is brought over, so
        the game draws it where the viewport shows it rather than where the
        base is: an origin is free to be anywhere.

        On its base means up to the rounding of Blender's own matrices. A
        level parented to its base where it stood (Ctrl+P), or set to the
        base's place, lands a step or two of single precision off it, and far
        from the origin a step is a tenth of a millimeter; moved by that, its
        vertices would only pick up the noise. Hung on its base, it is
        measured by what the hanging adds, without a trip through the world.
        """
        if level is base:
            return None
        if level.parent is base and level.parent_type == "OBJECT":
            if (_is_identity(level.matrix_parent_inverse)
                    and _is_identity(level.matrix_basis)):
                return None
            offset = level.matrix_parent_inverse @ level.matrix_basis
            factors = (level.matrix_parent_inverse, level.matrix_basis)
        else:
            if level.matrix_world == base.matrix_world:
                return None
            inverse = base.matrix_world.inverted()
            offset = inverse @ level.matrix_world
            factors = (inverse, base.matrix_world, level.matrix_world)
        if _no_move(offset, *factors):
            return None
        return offset

    def _level_offset(self, base, level):
        """What takes a level's own space into its base's frame, or ``None``.

        For a skinned mesh, the frame is where its armature stands, and its
        levels ride on that the way its vertices do.
        """
        armature = self._skin_armature(base)
        if armature is not None:
            return self._joint_space(armature).mesh_offset(level)
        return self._lod_offset(base, level)

    def _walk_frames(self, ordered):
        """Every frame in write order: objects, and a joint for every bone.

        Down the scene's own order, a frame goes out as soon as the frame it
        hangs from has. Whatever hangs from a frame follows it straight away -
        its joints first, in the armature's order, then the objects the walk
        has already passed, in the scene's order - so a frame is never written
        before its parent and never waits longer than it has to. Joints hanging
        from nothing go out where their armature sits in the scene.

        The game's files keep to exactly this: laid out in the scene the way
        the import lays them out, all 290 of its models with joints come out
        in the order they shipped in.
        """
        written = set()
        reached = set()
        order = []
        joint_children = {}
        object_children = {}
        roots = {}

        for armature in (o for o in ordered if o.type == "ARMATURE"):
            space = self._joint_space(armature)
            anchor = self._parent_entry(armature)
            for bone in space.joints():
                entry = (armature, bone.name)
                parent = space.parent_of[bone.name]
                if parent is None and anchor is not None:
                    # An armature hung on a frame hangs its free joints there.
                    joint_children.setdefault(anchor, []).append(entry)
                elif parent is None:
                    roots.setdefault(armature, []).append(entry)
                elif parent[0] == "mesh":
                    if space.skin in self._candidate_set:
                        joint_children.setdefault(space.skin, []).append(entry)
                    else:
                        roots.setdefault(armature, []).append(entry)
                else:
                    joint_children.setdefault((armature, parent[1]),
                                              []).append(entry)
        for obj in ordered:
            if obj.type == "ARMATURE":
                continue
            parent = self._parent_entry(obj)
            if parent is not None:
                object_children.setdefault(parent, []).append(obj)

        def write(entry):
            stack = [entry]
            while stack:
                current = stack.pop()
                if current in written:
                    continue
                written.add(current)
                order.append(current)
                follow = [child for child in joint_children.get(current, ())
                          if child not in written]
                follow += [child for child in object_children.get(current, ())
                           if child in reached and child not in written]
                stack.extend(reversed(follow))

        for obj in ordered:
            if obj.type == "ARMATURE":
                for root in roots.get(obj, ()):
                    write(root)
                continue
            reached.add(obj)
            parent = self._parent_entry(obj)
            if parent is None or parent in written:
                write(obj)

        # Anything still waiting hangs from something that never went out,
        # which a scene can only do through a parenting loop. Written last
        # rather than dropped.
        for obj in ordered:
            if obj.type != "ARMATURE" and obj not in written:
                write(obj)
        return order

    def _promote_instance_sources(self, ordered):
        """Put the LOD-richest user of a shared mesh ahead of the others.

        An instance reference borrows the source frame's whole LOD chain and can
        only point backwards, so whichever object is written first owns the
        geometry. If a plain copy happens to be ordered before the object that
        carries the LODs, that copy becomes the source, the LOD-carrying object
        has to be written out in full, and one instance is lost. Moving the
        richest user to the first slot its group occupies fixes that — unless
        the move would place it before its own parent, in which case the group
        is left alone rather than producing a forward parent reference.
        """
        position = {obj: i for i, obj in enumerate(ordered)}
        groups = {}
        for obj in ordered:
            if isinstance(obj, tuple) or obj.type != "MESH" or not self._is_instanceable(obj):
                continue
            chain = self.lods.get(obj, [obj])
            groups.setdefault(chain[0].data, []).append(obj)

        for members in groups.values():
            if len(members) < 2:
                continue
            depth = lambda o: len(self.lods.get(o, [o]))
            richest = max(members, key=lambda o: (depth(o), -position[o]))
            earliest = min(members, key=lambda o: position[o])
            if richest is earliest or depth(richest) <= depth(earliest):
                continue

            target = position[earliest]
            parent = self._parent_entry(richest)
            if parent is not None and position.get(parent, -1) >= target:
                parent_name = parent[1] if isinstance(parent, tuple) else parent.name
                self.report.warn(
                    f"'{richest.name}' carries {depth(richest)} LODs and shares "
                    f"its mesh with {len(members) - 1} other object(s), but its "
                    f"parent '{parent_name}' forces it later in the file than "
                    f"'{earliest.name}'. '{earliest.name}' carries a copy of "
                    f"the mesh, with the same LOD levels, and the others "
                    f"reference that.",
                    fix=f"Parent '{richest.name}' to something earlier if you "
                        f"want a single copy of the mesh in the file.")
                # That frame is going to own the geometry whether we like it or
                # not, so hand it the full LOD chain. Without this it writes
                # only its own single level and every frame referencing it
                # inherits one LOD - four of the five 'sloupk' pillars in
                # MISE08-HOTEL used to drop from six levels to one.
                self.lods[earliest] = list(self.lods[richest])
                continue

            ordered.remove(richest)
            ordered.insert(target, richest)
            position = {obj: i for i, obj in enumerate(ordered)}

    def _is_instanceable(self, obj):
        # Visual frames only, and that is load-bearing rather than tidy: the
        # game resolves an instance by casting the source frame to a mesh
        # object and reading the pointer at its own mesh offset. An emitor
        # keeps its mesh somewhere else entirely, so naming one as a source
        # would have the game read a particle setting as a mesh pointer.
        if _int_prop(obj, "ls3d_frame_type") != C.FRAME_VISUAL:
            return False
        visual_type = _int_prop(obj, "visual_type")
        if not (visual_type in C.GEOMETRY_VISUAL_TYPES
                and visual_type not in C.SKINNED_VISUAL_TYPES
                and visual_type not in C.MORPH_VISUAL_TYPES):
            return False
        if obj.type != "MESH" or obj.data is None:
            return False
        # An instance repeats its source exactly, so an object whose modifiers
        # or own materials make it look different is written in full, from
        # what it shows, and is never a source for the others either.
        if own_look(obj) is not None:
            return False
        # The game takes an instance's mesh from its source frame without
        # asking whether there is one, and a frame written with no levels has
        # none. So a mesh with nothing in it, and no levels of its own to
        # write, is never shared: each of its users goes out as a frame with
        # no mesh.
        if not obj.data.vertices and len(self.lods.get(obj, [obj])) == 1:
            return False
        return True

    def _is_portal(self, obj):
        return bool(
            obj.type == "MESH"
            and _int_prop(obj, "ls3d_frame_type") == C.FRAME_SECTOR
            and obj.parent
            and _int_prop(obj.parent, "ls3d_frame_type") == C.FRAME_SECTOR
            and _PORTAL_RE.search(obj.name))

    def _is_motion_track(self, obj):
        """The movement empty is an authoring aid, never a frame of its own."""
        from ..packages import module
        is_motion_track = module("tck.io").is_motion_track
        return is_motion_track(obj)

    def _is_shadow(self, obj):
        """Shadow pieces belong to the .6ds, and the empty holding them.

        The shadow stands in for the model when the engine casts from it, so
        writing those meshes into the model as well would draw them twice.
        """
        from ..packages import module
        return module("6ds.io").is_shadow_piece(obj)

    # ── frame ids ─────────────────────────────────────────────────────────────
    def _joint_space(self, armature):
        """The file's view of *armature*'s joints, worked out once per export."""
        space = self._joint_spaces.get(armature)
        if space is None:
            skin = skinned_mesh_of(armature, self.ordered or self.source_objects)
            # Hung on a joint of another armature: that joint's world, worked
            # out as exactly as its own armature's joints are.
            holder = armature.parent
            anchor = (self._joint_space(holder).model_frame(armature.parent_bone)
                      if holder is not None and holder.type == "ARMATURE"
                      and armature.parent_type == "BONE"
                      and armature.parent_bone in holder.data.bones else None)
            space = JointSpace(armature, skin, self.rest.get(armature), anchor)
            self._joint_spaces[armature] = space
        return space

    def _skin_armature(self, obj):
        """The exported armature whose joints *obj* skins with, or ``None``."""
        if not self._is_skin_mesh(obj):
            return None
        armature = self._armature_of(obj)
        return armature if armature in self.ordered else None

    def _assign_frame_ids(self):
        """Number every frame in write order, and every skin's joints.

        A skin numbers the joints hanging from its mesh in the order of the
        mesh's vertex groups - the game's files do not number them in the order
        of the skeleton - and any such joint with no vertex group after those,
        in the armature's order.
        """
        for frame_id, entry in enumerate(self.frame_order, start=1):
            self.frame_ids[entry] = frame_id
        for armature in (o for o in self.ordered if o.type == "ARMATURE"):
            space = self._joint_space(armature)
            if space.skin is None or space.skin not in self._candidate_set:
                self.joint_maps[armature] = {}
                continue
            self.joint_maps[armature] = numbered_joints(space)
        self.report.info(f"Frames: {len(self.frame_order)}")

    def _bone_frame_id(self, armature, bone_name):
        """The frame a bone stands for."""
        return self.frame_ids.get((armature, bone_name), 0)

    def _parent_id(self, obj):
        armature = self._skin_armature(obj)
        if armature is not None:
            # The mesh hangs from what its armature hangs from.
            return self._parent_id(armature)
        parent = self._level_base(obj) or obj.parent
        if parent is None:
            return 0
        if obj.parent_type == "BONE" and obj.parent_bone:
            return self._bone_frame_id(parent, obj.parent_bone)
        if parent.type == "ARMATURE":
            # The armature itself is not a frame; it stands for its skinned
            # mesh's, when that is written (see _parent_entry).
            skin = self._armature_frame(parent)
            return self.frame_ids.get(skin, 0) if skin is not None else 0
        return self.frame_ids.get(parent, 0)

    def _scaled_bone_world(self, armature, bone_name):
        """A bone's world matrix the way the format chains it: T@R@S per joint.

        Blender keeps bones at their scale-free rest position so the skeleton
        reads cleanly, so its own bone matrix is not what a child is measured
        against. Cached per armature - the walk is the same one the bind
        matrices use.
        """
        world = self._joint_space(armature).worlds.get(bone_name)
        if world is None:
            return None
        return armature.matrix_world @ world

    def _bone_anchor(self, armature, bone_name, bone):
        """Where a bone's children hang from: its rest, or its pose.

        A skeleton nobody has posed keeps its rest, which is read exactly and
        writes back exactly. A posed one hands over the pose, so that what
        hangs off a bone goes into the file where the viewport shows it.
        """
        if armature not in self.posed:
            return bone.matrix_local
        posed = self._posed_matrices.get(armature)
        if posed is None:
            posed = posed_matrices(armature)
            self._posed_matrices[armature] = posed
        return posed.get(bone_name, bone.matrix_local)

    def _placed_beside_body(self, obj, armature, bone):
        """Where *obj* stands beside the body, if not where its joint says.

        A constraint on the joint - the Track To a target link is shown by -
        turns it in Blender, and the joint is written as it rests. Whatever
        hangs on it goes into the file in the place it keeps against that
        joint, turn left out, and so does the body it sits on, when the body
        bends with the joint: the two were seen turned together, and come out
        resting together.

        A body that bends with none of the turned joints in the part's chain
        - its own, those above it, those below it - is drawn as it rests
        there, and something hung on the turned joint keeping its place -
        Ctrl+P does - was put in place against that resting body. Measured against
        the joint it would come out turned away from it by the whole turn, so
        it is taken from where Blender shows it instead. ``None`` when the
        place it keeps against the joint is the one to write.
        """
        drawn = getattr(self, "drawn_bones", {}).get(armature, {}).get(bone.name)
        turned = self._turned_bones(armature)
        if drawn is None or bone.name not in turned:
            return None
        body = self._drawn_body(armature)
        if body is None:
            return None
        # The turn reaches the joint from itself or from a joint above it,
        # and goes on to every joint below it; the body bends with it through
        # any of them that it is painted to.
        chain = [*bone.parent_recursive, bone, *bone.children_recursive]
        if any(self._bends_with(body, armature, link)
               for link in chain if link.name in turned):
            return None
        tail = Matrix.Translation((0.0, bone.length, 0.0))
        said = self.__dict__.setdefault("_said_beside_body", set())
        if obj.name not in said:
            said.add(obj.name)
            self.report.info(
                f"'{obj.name}' hangs on the joint '{bone.name}', which a "
                f"constraint turns in Blender while '{body.name}' is drawn as "
                f"it rests there, so '{obj.name}' is written where it is "
                f"shown beside '{body.name}'.")
        return (armature.matrix_world @ drawn @ tail
                @ obj.matrix_parent_inverse @ obj.matrix_basis)

    def _turned_bones(self, armature):
        """The bones a constraint turns in Blender: drawn away from where the
        joint is written."""
        known = self.__dict__.setdefault("_turned_by_constraint", {})
        if armature not in known:
            drawn = getattr(self, "drawn_bones", {}).get(armature, {})
            turned = set()
            for name, matrix in drawn.items():
                bone = armature.data.bones.get(name)
                if bone is None:
                    continue
                anchor = self._bone_anchor(armature, name, bone)
                if not _no_move(anchor.inverted() @ matrix, anchor, matrix):
                    turned.add(name)
            known[armature] = turned
        return known[armature]

    def _drawn_body(self, armature):
        """The skinned mesh on *armature*, exported or not - the body is drawn
        the same either way."""
        body = self._joint_space(armature).skin
        if body is not None:
            return body
        for obj in bpy.context.scene.objects:
            if self._is_skin_mesh(obj) and self._armature_of(obj) is armature:
                return obj
        return None

    def _bends_with(self, body, armature, bone):
        """Whether Blender draws *body* bent by *bone*.

        It is, through an Armature modifier on that skeleton shown in the
        viewport, by a vertex group of the joint's name holding some weight
        or by the bone's envelope. Influence boxes bend it only in game.
        """
        known = self.__dict__.setdefault("_bent_by", {})
        key = (body.name, armature.name, bone.name)
        if key not in known:
            known[key] = self._drawn_bent(body, armature, bone)
        return known[key]

    @staticmethod
    def _drawn_bent(body, armature, bone):
        for modifier in body.modifiers:
            if modifier.type != "ARMATURE" or modifier.object is not armature:
                continue
            if not modifier.show_viewport:
                continue
            if modifier.use_bone_envelopes and bone.use_deform:
                return True
            if not modifier.use_vertex_groups:
                continue
            group = body.vertex_groups.get(bone.name)
            if group is None:
                continue
            index = group.index
            if any(slot.group == index and slot.weight > 0.0
                   for vertex in body.data.vertices for slot in vertex.groups):
                return True
        return False

    def _local_transform(self, obj):
        """The frame's transform relative to its parent frame.

        Where the object's own location, rotation and scale are that transform
        they are written as they are - to the bit, with the rotation's sign and
        length as set. Worked out through matrices instead, the same transform
        comes back a bit or two off and with its rotation turned positive.
        """
        armature = self._skin_armature(obj)
        if armature is not None:
            # The skinned mesh's frame is where its armature stands; where the
            # mesh object itself sits makes no difference.
            return self._mesh_frame_local(armature)
        parent = obj.parent
        if parent is None:
            return _channels(obj)
        base = self._level_base(obj)
        if base is not None and base in self.frame_ids:
            # Hung on a level of detail, so hanging from its base's frame and
            # measured through the level - which stands exactly on that frame
            # unless it was moved off it, and then the way is through where
            # it stands.
            offset = self._level_offset(base, parent)
            if offset is None and _is_identity(obj.matrix_parent_inverse):
                return _channels(obj)
            local = obj.matrix_parent_inverse @ obj.matrix_basis
            frame_world = parent.matrix_world
            if offset is not None:
                local = offset @ local
                frame_world = frame_world @ offset.inverted()
            return self._decomposed(obj, local, frame_world)
        held = self._skin_armature(parent)
        if obj.parent_type in ("VERTEX", "VERTEX_3"):
            # Blender hangs it on one vertex of its parent, or on three, and
            # a frame can only hang from its parent as a whole. So it is
            # measured from where it is shown, and written there.
            self._placed_as_shown.add(obj)
            if self._parent_entry(obj) is None:
                return self._decomposed(obj, obj.matrix_world,
                                        Matrix.Identity(4))
            frame_world = parent.matrix_world
            if held is not None:
                offset = self._joint_space(held).mesh_offset(parent)
                if offset is not None:
                    frame_world = frame_world @ offset.inverted()
            return self._decomposed(
                obj, frame_world.inverted() @ obj.matrix_world, frame_world)
        if held is not None and obj.parent_type == "OBJECT":
            # Hung on a skinned mesh, so hanging from its frame - which is
            # where the mesh object sits only if it sits on it exactly.
            offset = self._joint_space(held).mesh_offset(parent)
            if offset is not None:
                return self._decomposed(
                    obj, offset @ obj.matrix_parent_inverse @ obj.matrix_basis,
                    parent.matrix_world @ offset.inverted())
        if obj.parent_type == "BONE" and obj.parent_bone:
            # Measured against the joint's *scaled* world, which is what the
            # engine chains the child onto. Against Blender's unscaled bone the
            # child lands short by the accumulated joint scale - on TommyHIGH
            # every hand and weapon dummy exported at scale 1.0 instead of
            # 0.95184, and up to 40 mm out of position.
            bone = parent.data.bones.get(obj.parent_bone)
            world = self._scaled_bone_world(parent, obj.parent_bone)
            if world is not None and bone is not None:
                # Built from the object's own transform rather than read off
                # matrix_world: the add-on hangs Track To constraints on the
                # objects a target frame links to, and matrix_world has those
                # baked in. Tommy's eyes track a target and would otherwise
                # export rotated 2.8 degrees off their authored rest.
                #
                # Off the same bone the joint itself is written from - posed
                # where the skeleton is posed. Measured against the bone's
                # rest while the joint went out posed, a weapon dummy would
                # land where the hand no longer is.
                anchor = self._bone_anchor(parent, obj.parent_bone, bone)
                placed = (parent.matrix_world @ anchor
                          @ Matrix.Translation((0.0, bone.length, 0.0))
                          @ obj.matrix_parent_inverse @ obj.matrix_basis)
                drawn = self._placed_beside_body(obj, parent, bone)
                if drawn is not None:
                    placed = drawn
                return self._decomposed(obj, world.inverted() @ placed, world)
            if bone is not None:
                return (Matrix.Translation((0.0, bone.length, 0.0))
                        @ obj.matrix_parent_inverse
                        @ obj.matrix_basis).decompose()
            return (obj.matrix_parent_inverse @ obj.matrix_basis).decompose()
        if parent.type == "ARMATURE" or parent in self.frame_ids:
            # The object's own transform, not a world round trip: inverting the
            # parent's world matrix and decomposing the product loses about
            # 80 um on a mission scene, and bakes in any constraint the add-on
            # put on the object.
            if _is_identity(obj.matrix_parent_inverse):
                return _channels(obj)
            return self._decomposed(
                obj, obj.matrix_parent_inverse @ obj.matrix_basis,
                parent.matrix_world)
        self._placed_as_shown.add(obj)
        return self._decomposed(obj, obj.matrix_world, Matrix.Identity(4),
                                own=False)

    @property
    def _placed_as_shown(self):
        """Frames written from where Blender shows them, constraints and all."""
        return self.__dict__.setdefault("_shown_placements", set())

    def _decomposed(self, obj, matrix, parent_world, own=True):
        """*matrix* as the location, rotation and scale a frame holds.

        With *own*, the object's own channels where they come to the same.

        A frame holds no skew, and Blender's parenting can give one: an object
        turned inside a parent scaled unevenly takes a slant its own location,
        rotation and scale cannot say. Splitting the matrix drops it, so the
        frame stands in game a little off where Blender shows it - which is
        said, measured at the corners of what the frame carries.
        """
        location, rotation, scale = matrix.decompose()
        kept = Matrix.LocRotScale(location, rotation, scale)
        lost = [(kept[row][column] - matrix[row][column])
                for row in range(3) for column in range(3)]
        if any(abs(value) > SKEW_TOLERANCE * 1e-3 for value in lost):
            self._warn_about_skew(obj, matrix, kept, parent_world)
        if own:
            return _own_channels_if_same(obj, (location, rotation, scale))
        return location, rotation, scale

    def _warn_about_skew(self, obj, matrix, kept, parent_world):
        warned = self.__dict__.setdefault("_skew_said", set())
        if obj in warned:
            return
        linear = parent_world.to_3x3()
        difference = kept.to_3x3() - matrix.to_3x3()
        off = max(((linear @ (difference @ corner)).length
                   for corner in _corners_of(obj)), default=0.0)
        if off <= SKEW_TOLERANCE:
            return
        warned.add(obj)
        parent = obj.parent
        if obj.parent_type == "BONE" and obj.parent_bone:
            holder = f"the joint '{obj.parent_bone}'"
            fix = (f"Give the joint '{obj.parent_bone}' the same Joint Scale "
                   f"on all three axes, or turn '{obj.name}' square with it.")
        else:
            holder = f"'{parent.name}'"
            fix = (f"Clear the parent of '{obj.name}' keeping its place "
                   f"(Alt+P > Clear and Keep Transformation), apply the scale "
                   f"of '{parent.name}' (Object > Apply > Scale), and parent "
                   f"'{obj.name}' to it again.")
        size = parent_world.to_scale()
        uneven = max(size) - min(size) > 1e-4 * max(abs(v) for v in size)
        why = (f"{holder}, which is scaled unevenly ({size[0]:.3g}, "
               f"{size[1]:.3g}, {size[2]:.3g}), so its place there is skewed"
               if uneven else f"{holder}, and its place there is skewed")
        self.report.warn(
            f"'{obj.name}' is turned inside {why}. A frame holds a place, a "
            f"turn and a size but no skew, so in game '{obj.name}' stands up "
            f"to {off:.3g} m off at its corners from where Blender shows it.",
            fix=fix)

    def _mesh_frame_local(self, armature):
        """A skinned mesh's frame, as the file holds it.

        It is where the armature stands, which the armature keeps in its Delta
        Transform - its own location, rotation and scale are at rest, the
        check has seen to that. Those values are written as they are set; an
        armature hung on a joint is worked out against that joint's world, and
        still gives them back where it sits on it as the import hangs it.
        """
        location, rotation, scale = mesh_frame_channels(armature)
        own = (Vector(location), Quaternion(rotation), Vector(scale))
        if self._parent_entry(armature) is None:
            return own
        return _channels_if_same(own, self._local_transform(armature))

    # ── frame construction ────────────────────────────────────────────────────
    def _warn_if_turned_inside_out(self, obj, scale):
        """Say so where a frame's size turns the thing on it around.

        A size with an odd number of negative numbers in it turns every face
        around with it: what the faces say is their front becomes their back,
        and the game goes by the faces. So the model lights from the wrong
        side, is seen through from the wrong side, and takes a projector's
        paint on the wrong side - and turning the faces over in Blender does
        not help, because the size turns them straight back. The value is
        written as it is set; this only says what it will do.
        """
        negatives = sum(1 for value in scale if value < 0.0)
        if negatives % 2 == 0:
            return
        self.report.warn(
            f"'{obj.name}' is sized by a negative number "
            f"({scale[0]:.4g}, {scale[1]:.4g}, {scale[2]:.4g}), which turns "
            f"every one of its faces around. In game it lights from the wrong "
            f"side and takes a projector's paint on the wrong side, and "
            f"flipping the faces in Blender will not help - the size turns "
            f"them straight back.",
            fix=f"In Object Mode use Object > Apply > Scale on '{obj.name}', "
                f"then in Edit Mode use Mesh > Normals > Recalculate Outside.")

    def _warn_about_constraints(self, obj):
        """Say where a constraint puts an object somewhere the file cannot.

        A frame is written from the object's own transform, so whatever a
        constraint does on top of it - Copy Location, Child Of and the like -
        is not in the model. The Track To the add-on hangs on what a target
        links to is the exception: the link is written, and the game does the
        turning. A Track To made by hand toward a target frame is said apart,
        since the link it looks like is not there.
        """
        from .ops_target import CONSTRAINT_PREFIX
        active = [c for c in obj.constraints
                  if not c.mute and c.influence > 0.0
                  and not c.name.startswith(CONSTRAINT_PREFIX)]
        if not active:
            return
        rest = []
        for constraint in active:
            if not self._warn_about_hand_made_aim(
                    constraint, f"'{obj.name}'", obj.name,
                    lambda entry: entry.target_object == obj):
                rest.append(constraint)
        if not rest:
            return
        shown = obj.matrix_world
        own = self._unconstrained_world(obj)
        if own is None:
            return
        moved = (shown.translation - own.translation).length
        turned = shown.to_quaternion().rotation_difference(
            own.to_quaternion()).angle
        turned = min(turned, 2.0 * math.pi - turned)
        if any(c.name.startswith(CONSTRAINT_PREFIX) and not c.mute
               for c in obj.constraints):
            # The add-on's own Track To turns it too, and that turn is the
            # game's to make; only the rest can be told apart.
            turned = 0.0
        sized = (shown.to_scale() - own.to_scale()).length
        parts = []
        if moved > 1e-4:
            parts.append(f"{moved:.3g} m from where it is shown")
        if turned > 1e-4:
            parts.append(f"turned {math.degrees(turned):.3g} degrees from how "
                         f"it is shown")
        if sized > 1e-4 and not parts:
            parts.append("at another size than it is shown")
        if not parts:
            return
        kinds = _listed(sorted({
            c.bl_rna.properties["type"].enum_items[c.type].name
            for c in rest}))
        self.report.warn(
            f"'{obj.name}' is placed by a {kinds} constraint, which the model "
            f"cannot hold, so it is written where its own transform puts it, "
            f"{' and '.join(parts)}.",
            fix="Apply the constraint from the arrow menu in its header "
                "(Object Constraint properties), or parent the object instead "
                "of constraining it.")

    def _unconstrained_world(self, obj):
        """Where *obj* would stand with no constraint of its own, or ``None``."""
        parent = obj.parent
        if parent is None:
            holder = Matrix.Identity(4)
        elif obj.parent_type == "BONE":
            pose_bone = (parent.pose.bones.get(obj.parent_bone)
                         if parent.pose else None)
            if pose_bone is None:
                return None
            holder = (parent.matrix_world @ pose_bone.matrix
                      @ Matrix.Translation((0.0, pose_bone.length, 0.0)))
        elif obj.parent_type in ("VERTEX", "VERTEX_3"):
            return None
        else:
            holder = parent.matrix_world
        return holder @ obj.matrix_parent_inverse @ obj.matrix_basis

    def _warn_about_hand_made_aim(self, constraint, who, name, listed_by):
        """A Track To made by hand toward a target frame that does not link it.

        Target links are the target's to keep: its list is what is written,
        and the add-on makes the Track To that shows each link in Blender. One
        made by hand turns the object in Blender only. Returns True when it
        was such a constraint, said or not.
        """
        target = getattr(constraint, "target", None)
        if (constraint.type != "TRACK_TO" or target is None
                or target.type != "EMPTY"
                or _int_prop(target, "ls3d_frame_type") != C.FRAME_TARGET):
            return False
        if any(listed_by(entry) for entry in target.ls3d_target_objects):
            return True
        self.report.warn(
            f"{who} has a Track To aimed at the target '{target.name}', but "
            f"'{target.name}' does not link it, so in game it does not turn "
            f"to follow.",
            fix=f"Under Target in the 4DS Object Properties panel of "
                f"'{target.name}', add '{name}' to its targeted objects, "
                f"which makes the "
                f"constraint for you, then remove this one.")
        return True

    def _warn_if_off_the_body(self, obj):
        """A visual hung straight on a skinned mesh follows no joint.

        The skinned mesh's frame is the body as a whole, which an animation
        carries about; a head turns through its joints. So eyes or a hat hung
        on the body mesh stay put while the head turns under them. A part
        with an animation track of its own - the game's hen flaps its wings
        that way - is moved by that, and is fine where it is; the warning
        cannot tell the two apart, so it says both. Which joint a part should
        follow is not guessed: the nearest by distance is the neck for a
        hen's wing.
        """
        parent = obj.parent
        if (parent is None or obj.parent_type != "OBJECT"
                or _int_prop(obj, "ls3d_frame_type") != C.FRAME_VISUAL
                or _int_prop(obj, "visual_type") in C.SKINNED_VISUAL_TYPES):
            return
        armature = self._skin_armature(parent)
        if (armature is None or parent not in self._candidate_set
                or not armature.data.bones):
            return
        example = (" ('neck' for something on the head)"
                   if armature.data.bones.get("neck") is not None else "")
        self.report.warn(
            f"'{obj.name}' hangs from the body mesh '{parent.name}', so in "
            f"game it follows no joint: it moves with the body as a whole, "
            f"and by its own animation if it has one.",
            fix=f"Leave it as it is if its own animation moves it. To have it "
                f"turn with a joint, parent it to that joint: select "
                f"'{obj.name}', then '{armature.name}', pick the joint in Pose "
                f"Mode{example}, press Ctrl+P > Bone, and tick Keep Transform "
                f"in the Adjust Last Operation panel, or it moves.")

    def _build_frame(self, obj):
        if isinstance(obj, tuple):
            return self._build_joint_frame(*obj)
        frame_type = _int_prop(obj, "ls3d_frame_type")
        if frame_type == C.FRAME_SECTOR:
            # Sector and portal geometry is written in world space, so the frame
            # transform must stay identity or the engine would offset it twice.
            # This matches every sector frame in the shipping missions.
            location, rotation, scale = _IDENTITY_TRANSFORM
        else:
            location, rotation, scale = self._local_transform(obj)

        self._warn_if_turned_inside_out(obj, scale)
        # A sector is written where Blender shows it, constraint and all, as
        # is anything measured from where it is shown; and a skinned mesh's
        # frame is its armature's. None of them is placed by its own
        # transform.
        if (frame_type != C.FRAME_SECTOR and self._skin_armature(obj) is None
                and obj not in self._placed_as_shown):
            self._warn_about_constraints(obj)
        self._warn_if_off_the_body(obj)

        frame = Frame(
            frame_type=frame_type,
            parent_id=self._parent_id(obj),
            position=convert.to_mafia_vector(location),
            scale=convert.to_mafia_vector(scale),
            rotation=convert.to_mafia_quaternion(rotation),
            cull_flags=_int_prop(obj, "cull_flags") & 0xFF,
            name=obj.name,
            user_props=obj.ls3d_user_props,
        )

        if frame_type == C.FRAME_VISUAL:
            frame.visual_type = _int_prop(obj, "visual_type")
            frame.render_flags = _int_prop(obj, "render_flags") & 0xFF
            frame.render_flags2 = _int_prop(obj, "render_flags2") & 0xFF
            # The bit says the visual is one of the engine's object family, so
            # it follows from the type rather than from a choice: every visual
            # the game ships carries it except its mirrors and projectors. Getting
            # it wrong is worse than cosmetic - the game would read the frame's
            # own fields as if they were an object's mesh pointer, and follow
            # whatever that lands on. Mirrors and projectors are the two visual
            # kinds outside that family.
            if frame.visual_type in (C.VISUAL_MIRROR, C.VISUAL_PROJECTOR):
                frame.render_flags2 &= ~C.LF_IS_MESH_OBJECT
            else:
                frame.render_flags2 |= C.LF_IS_MESH_OBJECT
            self._build_visual_payload(frame, obj)
        elif frame_type == C.FRAME_SECTOR:
            frame.sector = self._build_sector(obj)
        elif frame_type == C.FRAME_DUMMY:
            frame.dummy = self._build_dummy(obj)
        elif frame_type == C.FRAME_TARGET:
            frame.target = self._build_target(obj)
        elif frame_type == C.FRAME_OCCLUDER:
            frame.occluder = self._build_occluder(obj)
        elif frame_type == C.FRAME_EMITOR:
            frame.geometry = self._build_emitor(obj)
        elif frame_type == C.FRAME_LIGHT:
            frame.light = self._build_light(obj)
        elif frame_type in C.PAYLOADLESS_FRAME_TYPES:
            pass                # the header the frame already carries is all
        else:
            self.fail(f"'{obj.name}' has frame type "
                      f"{C.FRAME_TYPE_NAMES.get(frame_type, frame_type)}, "
                      f"which cannot be written.")
        return frame

    def _build_visual_payload(self, frame, obj):
        visual_type = frame.visual_type

        if visual_type == C.VISUAL_LENSFLARE:
            validate_lens_flare(obj, glow_entries(obj), self.fail,
                                self.report.warn)
            frame.lens_flare = self._build_lens_flare(obj)
            return
        if visual_type == C.VISUAL_MIRROR:
            frame.mirror = self._build_mirror(obj)
            return
        if visual_type == C.VISUAL_PROJECTOR:
            validate_projector(obj, self.fail, self.report.warn)
            frame.projector = self._build_projector(obj)
            return
        if visual_type not in C.GEOMETRY_VISUAL_TYPES:
            self.fail(f"'{obj.name}' has visual type "
                      f"{C.VISUAL_TYPE_NAMES.get(visual_type, visual_type)}, "
                      f"which cannot be written.",
                      fix=f"Pick another visual type for '{obj.name}' in the "
                          f"4DS Object Properties panel.")
            return

        chain = self.lods.get(obj, [obj])

        # Only a morph holds shape keys. On anything else they are left out
        # of the file, and the mesh goes out in its basis shape - the sliders
        # are held at zero while it is read - whatever the viewport shows.
        # A Single Mesh with them is refused by its own check below.
        if visual_type not in C.MORPH_VISUAL_TYPES | C.SKINNED_VISUAL_TYPES:
            for lod_obj in chain:
                keys = (lod_obj.data.shape_keys
                        if lod_obj.type == "MESH" else None)
                count = len(keys.key_blocks) - 1 if keys else 0
                if count > 0:
                    kind = C.VISUAL_TYPE_NAMES.get(visual_type, "visual")
                    basis = keys.reference_key.name
                    shown = [(block.name, block.value)
                             for block in keys.key_blocks
                             if block.name != basis
                             and block.value > 0.0 and not block.mute]
                    active = lod_obj.active_shape_key
                    if (lod_obj.show_only_shape_key and active is not None
                            and active.name != basis):
                        shown = [(active.name, 1.0)]
                    message = (f"'{lod_obj.name}' has {count} shape key(s), "
                               f"but its visual type, {kind}, holds none, so "
                               f"it is written in its '{basis}' shape.")
                    if shown:
                        listed = _listed([f"'{name}' at {value:.2f}"
                                          for name, value in shown], 3)
                        message += (f" The viewport shows {listed}, and that "
                                    f"shape is not in the file.")
                    # A level is drawn as its base's type, so the type to
                    # change is the base's.
                    whose = ("its visual type" if lod_obj is obj
                             else f"the visual type of '{obj.name}'")
                    self.report.warn(
                        message,
                        fix=f"To keep the shape you see, use Apply All in the "
                            f"Shape Keys menu (the arrow beside the list). To "
                            f"have '{lod_obj.name}' change shape in game, set "
                            f"{whose} to Morph in the 4DS Object Properties "
                            f"panel and add morph groups in the 4DS Morph "
                            f"tab. Otherwise delete the shape keys.")

        if visual_type in C.SKINNED_VISUAL_TYPES:
            readable = validate_skinned_mesh(
                obj, visual_type == C.VISUAL_SINGLEMORPH,
                C.VISUAL_TYPE_NAMES.get(visual_type, "Skinned mesh"), self.fail)
            # Blender gives a name to one object only, so where another
            # object holds 'base' the rename the warning asks for cannot
            # happen until that one is renamed.
            holder = bpy.data.objects.get(C.CHARACTER_MESH_NAME)
            name_taken = None
            if holder is not None and holder is not obj:
                name_taken = (
                    [collection.name for collection in holder.users_collection],
                    holder.name in bpy.context.scene.objects)
            validate_character_name(
                obj, C.VISUAL_TYPE_NAMES.get(visual_type, "Skinned mesh"),
                self.report.warn, name_taken)
            # A binding that cannot be read has been said once; gone through
            # vertex by vertex, it would only be said again for each of them.
            if readable:
                validate_vertex_groups(obj, self._armature_of(obj),
                                       self.report.warn, self.report.info)
                # The weight rules are checked and nothing more: putting them
                # right is Fix Weights' job, in the scene, where it can be
                # seen. Every level is read against the base's armature, the
                # one it is written against, and a level whose binding
                # cannot be read is refused the way its base would be.
                for lod_obj in chain:
                    validate_skin_weights(lod_obj, self.report, self.fail,
                                          base=obj)

        # Objects sharing a mesh datablock are the same geometry, and the format
        # can say so with an instance reference instead of a second copy. The
        # first frame to use a chain owns it; later frames point at that id and
        # carry no payload of their own. Skinned and morph frames are excluded
        # because their skin and morph blocks are per-frame and an instance
        # reference leaves no room for them.
        # An instance reference reuses the source frame's geometry whole, LOD
        # chain included, so it is only safe for an object that has no LODs of
        # its own. An object with its own LOD children is written out in full
        # even if its base mesh is shared.
        if visual_type not in C.SKINNED_VISUAL_TYPES:
            self._warn_if_doubled(obj)
        if self._is_instanceable(obj):
            key = chain[0].data
            source = self.instance_sources.get(key)
            if source is not None and len(chain) == 1:
                frame.geometry = Geometry(instance_id=source)
                if visual_type == C.VISUAL_BILLBOARD:
                    # The billboard block belongs to the frame, not the mesh, so
                    # an instanced billboard still carries its own axis.
                    frame.billboard = self._build_billboard(obj)
                return
            if source is None:
                self.instance_sources[key] = self.frame_ids[obj]

        armature = self._armature_of(obj) if visual_type in C.SKINNED_VISUAL_TYPES else None
        geometry, mappings, skin_lods = self._build_geometry(obj, chain, armature)
        frame.geometry = geometry

        if visual_type in C.SKINNED_VISUAL_TYPES:
            frame.skin = Skin(lods=skin_lods)
        if visual_type in C.MORPH_VISUAL_TYPES:
            validate_morph_groups(
                obj, chain, C.VISUAL_TYPE_NAMES.get(visual_type, "Morph"),
                self.fail, self.report.warn)
            self._refuse_posed_morph(obj, armature)
            frame.morph = self._build_morph(obj, chain, mappings, geometry.lods)
        if visual_type == C.VISUAL_BILLBOARD:
            frame.billboard = self._build_billboard(obj)
