"""Building what hangs off a frame: geometry, morphs,
and the frame kinds that are not meshes at all.

Split out of :mod:`.exporter` for size; these are methods of the exporter
and only make sense mixed into it.
"""

import os
import re

import bmesh
import bpy
from mathutils import Quaternion, Vector

from ..common import constants as C
from ..common import convert
from .codec.types import (Billboard, Dummy, Frame, Geometry, Glow, Joint, LOD,
                          LensFlare, Light, Mirror, Morph, MorphLOD,
                          MorphRegion, Occluder, Portal, Projector, Sector,
                          Target)
from . import influence
from .codec.material import has_alpha_texture
from .mesh import (_f32, build_lod, target_shading, bounds_center, bounds_radius,
                   joint_parents, portal_plane, split_causes)
from .ops_lensflare import glow_entries
from .export_util import (_DUPLICATE_SUFFIX_RE, _IDENTITY_TRANSFORM, _LOD_RE,
                          _MATERIALLESS_FRAME_TYPES, _PORTAL_RE, _RESERVED_RE,
                          _empty_skin_lod, _float_prop, _int_prop,
                          _triangulated, evaluated_mesh, in_frame,
                          undeformed_mesh)
from .joint_space import share_group, shares_of
from .validation import (validate_light, validate_mirror_facing,
                         validate_mirror_view_box, validate_occluder,
                         validate_portal_flags, validate_portal_on_hull,
                         validate_portal_outline, validate_sector,
                         validate_sector_flags)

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


#: The rotation axis a billboard stores, by the identifier the panel uses.
#: A plain lookup rather than one with a fallback: a value outside this is not
#: something to guess a substitute for.
BILLBOARD_AXES = {"1": 0, "2": 1, "3": 2}

#: How close to identity a sector's world matrix counts as identity.
SECTOR_IDENTITY_TOLERANCE = 1e-6

#: The most a single-byte count holds: a target's links, a lens flare's
#: elements and a sector's portals are each counted in one.
MOST_IN_A_BYTE = 0xFF


def _material_look(material):
    """What the file holds of *material*: two that hold the same look alike.

    The same values the material is written from, so two materials of
    different names - the game's files have such twins - count as one.
    """
    if material is None:
        return None
    return (material.ls3d_material_flags & 0xFFFFFFFF,
            tuple(material.ls3d_ambient_color),
            tuple(material.ls3d_diffuse_color),
            tuple(material.ls3d_emission_color),
            material.ls3d_opacity, material.ls3d_env_amount,
            texture_filename(material.ls3d_env_tex),
            texture_filename(material.ls3d_diffuse_tex),
            texture_filename(material.ls3d_alpha_tex),
            material.ls3d_anim_frames, material.ls3d_anim_period,
            material.ls3d_anim_loop_start, material.ls3d_env_anim_frames,
            material.ls3d_env_anim_period, material.ls3d_env_anim_loop_start)


def _drawn_otherwise(theirs, mine):
    """How two copies of the same faces are drawn differently, or ``None``.

    Each maps a face to ``(material, texture places, normals)``. ``None``
    where every face is drawn the same in both, so the two look like one.
    """
    looks = [(theirs[face], mine[face]) for face in mine
             if theirs[face] != mine[face]]
    if not looks:
        return None
    if any(a[0] != b[0] for a, b in looks):
        return "with different materials"
    if any(a[1] != b[1] for a, b in looks):
        return "with the texture laid on differently"
    return "shaded differently"


class PayloadsMixin:
    """Part of :class:`~.exporter.Exporter`."""

    # ── geometry ──────────────────────────────────────────────────────────────
    def _build_geometry(self, obj, chain, armature):
        geometry = Geometry()
        mappings = []
        skin_lods = []

        joint_map = self.joint_maps.get(armature) if armature else None
        skin_matrix = None
        bone_worlds = None
        parents = None
        if armature is not None and armature in self.ordered:
            space = self._joint_space(armature)
            skin_matrix = space.model_mesh_frame
            bone_worlds = {bone.name: space.model_frame(bone.name)
                           for bone in space.joints()}
            if joint_map is not None:
                parents = joint_parents(armature, joint_map)

        # A skinned mesh is written at rest, and at rest the armature moves
        # nothing - so it is read straight from its own data rather than run
        # through a rest pose that only rounds it. A posed skeleton is another
        # matter: the model is what is on screen, so the mesh goes out bent
        # the way the pose bends it.
        posed = armature is not None and armature in self.posed
        for level, lod_obj in enumerate(chain):
            # A skinned mesh's vertices are written in its frame's terms,
            # wherever the mesh object's origin happens to be. Any other
            # level is drawn where its base is, so one standing anywhere else
            # is brought over to it.
            offset = (self._joint_space(armature).mesh_offset(lod_obj)
                      if armature is not None and armature in self.ordered
                      else self._lod_offset(chain[0], lod_obj))
            with (undeformed_mesh(lod_obj) if armature is not None and not posed
                  else evaluated_mesh(lod_obj,
                                      None if posed else armature,
                                      unconstrained=armature if posed
                                      else None)) as read, \
                    in_frame(read, offset) as mesh:
                if mesh is None or not mesh.vertices:
                    # The format has two kinds of empty: a frame with no LOD
                    # blocks at all and a frame with a LOD that holds nothing.
                    # They look the same in Blender. A mesh with nothing in it
                    # and no further levels is written as the first, the way
                    # 35 of the game's 40 empty meshes are; an empty level in
                    # a chain of them as the second.
                    if len(chain) == 1:
                        self._warn_empty_mesh(lod_obj)
                    else:
                        self._warn_empty_level(chain, level)
                        geometry.lods.append(
                            LOD(distance=_float_prop(lod_obj, "ls3d_lod_dist")))
                    mappings.append({})
                    continue

                box_weights = (self._box_weights(lod_obj, mesh, armature,
                                                 joint_map, parents)
                               if armature is not None and joint_map else None)
                lod, mapping, skin_lod = build_lod(
                    lod_obj, mesh,
                    distance=_float_prop(lod_obj, "ls3d_lod_dist"),
                    material_index_of=lambda slot: self._slot_material_id(lod_obj, slot),
                    joint_map=joint_map,
                    skin_mesh_matrix=skin_matrix,
                    bone_world_matrices=bone_worlds,
                    parents=parents,
                    weight_override=box_weights,
                )
                self._warn_past_last_slot(lod_obj, mesh)
                self._warn_what_is_left_out(lod_obj, mesh, mapping)
                if len(lod.vertices) > C.MAX_VERTICES_PER_LOD:
                    self._refuse_vertex_count(lod_obj, mesh, len(lod.vertices))

            self._check_triangle_limits(lod_obj, lod)
            if armature is not None and joint_map and skin_lod is not None:
                self._check_bound(lod_obj, armature, joint_map, lod, skin_lod)

            geometry.lods.append(lod)
            mappings.append(mapping)
            skin_lods.append(skin_lod or _empty_skin_lod())

        return geometry, mappings, skin_lods

    def _check_triangle_limits(self, obj, lod):
        """A mesh holds at most 65,535 triangles of one material.

        Blender counts faces and the file counts triangles, so a four-sided
        face is two of them: 34,004 quads are 68,008 triangles, already too
        many.
        """
        if len(lod.face_groups) > C.MAX_MATERIALS_PER_MESH:
            self.fail(
                f"'{obj.name}' uses {len(lod.face_groups)} materials, and one "
                f"mesh can hold at most {C.MAX_MATERIALS_PER_MESH}.",
                fix=f"Split '{obj.name}' into several objects, or join "
                    f"materials that look the same.")
        names = {}
        for slot in obj.material_slots:
            if slot.material is not None:
                names.setdefault(self._material_id(slot.material),
                                 slot.material.name)
        for group in lod.face_groups:
            count = len(group.faces)
            if count <= C.MAX_TRIANGLES_PER_MATERIAL:
                continue
            what = names.get(group.material_id)
            what = f"the material '{what}'" if what else "one material"
            self.fail(
                f"'{obj.name}' has {count:,} triangles using {what}, and a mesh "
                f"can hold at most {C.MAX_TRIANGLES_PER_MATERIAL:,} triangles "
                f"of one material. A four-sided face counts as two triangles. "
                f"The game's own models stay under 22,000.",
                fix=f"Reduce the polygon count of '{obj.name}', for instance "
                    f"with a Decimate modifier, or give part of its faces a "
                    f"copy of the material, so that each material keeps under "
                    f"{C.MAX_TRIANGLES_PER_MATERIAL:,} triangles.")

    def _slot_material_id(self, obj, slot):
        if 0 <= slot < len(obj.material_slots):
            return self._material_id(obj.material_slots[slot].material)
        return 0

    def _warn_past_last_slot(self, obj, mesh):
        """Faces set to a material slot the object does not have.

        They are written with no material at all, which the game draws plain.
        A mesh with no slots at all is left be: it has no material to lose.
        """
        slots = len(obj.material_slots)
        if not slots:
            return
        past = {}
        for triangle in mesh.loop_triangles:
            if triangle.material_index >= slots:
                past[triangle.material_index] = (
                    past.get(triangle.material_index, 0) + 1)
        if not past:
            return
        count = sum(past.values())
        numbers = [str(index + 1) for index in sorted(past)]
        which = (f"slot {numbers[0]}" if len(numbers) == 1 else
                 f"slots {', '.join(numbers[:-1])} and {numbers[-1]}")
        self.report.warn(
            f"{count} triangle(s) of '{obj.name}' use material {which}, and it "
            f"has only {slots} slot(s), so they are written with no material "
            f"and drawn untextured in game.",
            fix="Select those faces in Edit Mode and press Assign on the slot "
                "they should use in the Material panel.")

    def _warn_empty_mesh(self, obj):
        """A mesh with nothing in it, written as a frame with no mesh.

        Other objects often hang from such a frame, which is fine; said once
        for every mesh, naming each written object that shares it.
        """
        said = self.__dict__.setdefault("_empty_meshes_said", set())
        if obj.data in said:
            return
        said.add(obj.data)
        sharers = sorted(
            other.name for other in self.ordered
            if not isinstance(other, tuple) and other.type == "MESH"
            and other.data is obj.data
            and len(self.lods.get(other, [other])) == 1)
        if len(sharers) > 1:
            names = ", ".join(f"'{name}'" for name in sharers[:-1])
            self.report.warn(
                f"{names} and '{sharers[-1]}' share the mesh "
                f"'{obj.data.name}', which is empty, so each is written as a "
                f"frame with no mesh.",
                fix=f"Nothing needs doing if they only hold other objects; a "
                    f"Dummy from Add > 4DS > Dummy does that without a mesh. "
                    f"Otherwise give '{obj.data.name}' faces.")
            return
        self.report.warn(
            f"'{obj.name}' has no geometry and was written as a frame with no "
            f"mesh.",
            fix=f"Nothing needs doing if '{obj.name}' only holds other "
                f"objects; otherwise give it faces, or use a Dummy "
                f"(Add > 4DS > Dummy) as the holder.")

    def _warn_empty_level(self, chain, level):
        """A level of detail with nothing in it, written as an empty level."""
        obj = chain[level]
        if level == 0:
            fix = f"Give '{obj.name}' faces."
        else:
            fix = (f"Give '{obj.name}' faces, or delete it if '{chain[0].name}' "
                   f"should have one level fewer")
            fix += (", and rename the levels after it so they run on without "
                    "a gap." if level < len(chain) - 1 else ".")
        self.report.warn(
            f"'{obj.name}' has no geometry and was written as an empty level "
            f"of detail, so '{chain[0].name}' shows nothing at that distance.",
            fix=fix)

    def _warn_what_is_left_out(self, obj, mesh, mapping):
        """Say what the mesh has that the model cannot hold, and so loses.

        Points and edges that belong to no face, a modifier that works only
        for renders, every UV map but the one written, a color attribute -
        none of it is written, and nothing in Blender said so.
        """
        loose_points = len(mesh.vertices) - len(mapping)
        loose = [False] * len(mesh.edges)
        mesh.edges.foreach_get("is_loose", loose)
        loose_edges = sum(loose)
        if loose_points or loose_edges:
            parts = []
            if loose_points:
                parts.append(f"{loose_points:,} "
                             f"{'vertex' if loose_points == 1 else 'vertices'}")
            if loose_edges:
                parts.append(f"{loose_edges:,} "
                             f"{'edge' if loose_edges == 1 else 'edges'}")
            self.report.warn(
                f"'{obj.name}' has {' and '.join(parts)} that belong to no "
                f"face. A model holds faces only, so they are left out.",
                fix="Delete them if they are not needed (in Edit Mode, "
                    "Mesh > Clean Up > Delete Loose), or fill them into faces.")

        for modifier in obj.modifiers:
            if (modifier.type != "ARMATURE" and modifier.show_render
                    and not modifier.show_viewport):
                self.report.warn(
                    f"'{obj.name}': the modifier '{modifier.name}' is off in "
                    f"the viewport and on for renders, and the model is "
                    f"written as the viewport shows it, so it is left out.",
                    fix="Turn it on in the viewport if it belongs in the "
                        "model, or off for renders too.")

        uv_layers = obj.data.uv_layers
        written = mesh.uv_layers.active
        if len(uv_layers) > 1 and written is not None:
            others = [layer.name for layer in uv_layers
                      if layer.name != written.name]
            listed = ", ".join(f"'{name}'" for name in others)
            message = (f"'{obj.name}' has {len(uv_layers)} UV maps, and a "
                       f"model holds one: the active map, '{written.name}', is "
                       f"written and {listed} {'is' if len(others) == 1 else 'are'} "
                       f"left out.")
            drawn = next((layer for layer in uv_layers if layer.active_render),
                         None)
            if drawn is not None and drawn.name != written.name:
                message += (f" Blender draws the material with "
                            f"'{drawn.name}' (the one with the camera icon), so "
                            f"the game may lay the texture out differently "
                            f"from Blender.")
            self.report.warn(
                message,
                fix="If the texture is laid out on another map, make that one "
                    "active in Object Data > UV Maps. Delete the maps you do "
                    "not need, and this message goes away.")
        elif written is None:
            textured = self._textured_material(obj, mesh)
            if textured is not None:
                self.report.warn(
                    f"'{obj.name}' has no UV map, so every corner is written "
                    f"at the same spot of its texture, and the faces with "
                    f"material '{textured}' show one plain color in game "
                    f"instead of the texture.",
                    fix="Unwrap it in Edit Mode (UV > Unwrap Angle Based), or "
                        "turn off Use Diffuse Texture on the material if it is "
                        "meant to be one plain color.")

        colors = getattr(obj.data, "color_attributes", ())
        if len(colors):
            listed = ", ".join(f"'{layer.name}'" for layer in colors)
            self.report.info(
                f"'{obj.name}' has the color attribute(s) {listed}. A model "
                f"holds no vertex colors, so they are left out.")

    def _warn_if_doubled(self, obj):
        """Two switched-on meshes with the same faces in the same place.

        Usually a copy made to be switched on later and left switched on.
        Both are drawn, one into the other, and where the two are drawn
        differently the surface flickers between them. Found by their bounds
        first, and only meshes that share bounds have their faces compared.
        One drawn with Z-Bias is meant to lie on another, and wins it, so it
        is left be. Two drawn the same - with materials that hold the same,
        laid on and shaded the same way - look like one, so nothing is said
        of them; the game's missions have such twins.

        Measured where Blender shows them, which is where they are written
        unless a constraint has a say: one placed by a constraint, or hung
        from one that is, is written somewhere else - the constraint warning
        says where - and is left out here.
        """
        if (obj.type != "MESH" or obj.data is None or not obj.data.polygons
                or not _int_prop(obj, "cull_flags") & C.CF_ENABLED
                or _int_prop(obj, "render_flags2") & C.LF_ZBIAS
                or self._shown_elsewhere(obj)):
            return
        world = obj.matrix_world
        corners = [world @ Vector(corner) for corner in obj.bound_box]
        key = tuple(round(min(c[axis] for c in corners), 3) for axis in range(3))
        key += tuple(round(max(c[axis] for c in corners), 3)
                     for axis in range(3))
        placed = self.__dict__.setdefault("_placed_bounds", {})
        faces = self.__dict__.setdefault("_placed_faces", {})
        for other in placed.get(key, ()):
            theirs = self._world_faces(other, faces)
            mine = self._world_faces(obj, faces)
            if theirs.keys() != mine.keys():
                continue
            how = _drawn_otherwise(theirs, mine)
            if how is None:
                continue        # drawn the same: nothing can be seen
            self.report.warn(
                f"'{other.name}' and '{obj.name}' are both switched on and have "
                f"the same faces in the same place, {how}. Unless a mission "
                f"script switches one of them off, the game draws both there, "
                f"one into the other.",
                fix="Turn Enable off under Frame Flags in the 4DS Object "
                    "Properties panel on the one that should start hidden (a "
                    "mission script can switch it on), or move or delete one "
                    "of them. Leave them as they are if a mission script "
                    "switches one of them off.")
            break
        placed.setdefault(key, []).append(obj)

    def _shown_elsewhere(self, obj):
        """True where a constraint puts *obj* somewhere it is not written.

        A frame is written from its own transform and its parents', and a
        constraint on it or on anything it hangs from - an object or a
        joint - is not in the file. The Track To the add-on hangs on what a
        target links to is the game's to do, so it counts as written.
        """
        from .ops_target import CONSTRAINT_PREFIX

        def moves(constraints):
            return any(not c.mute and c.influence > 0.0
                       and not c.name.startswith(CONSTRAINT_PREFIX)
                       for c in constraints)

        seen = set()
        while obj is not None and obj not in seen:
            seen.add(obj)
            if moves(obj.constraints):
                return True
            if (obj.parent is not None and obj.parent_type == "BONE"
                    and obj.parent.pose is not None):
                bone = obj.parent.pose.bones.get(obj.parent_bone)
                while bone is not None:
                    if moves(bone.constraints):
                        return True
                    bone = bone.parent
            obj = obj.parent
        return False

    def _world_faces(self, obj, cache):
        """*obj*'s triangles where they stand, rounded to a millimeter.

        Each keeps the way it winds, started from its lowest corner: a copy
        wound the other way is the back of a two-sided surface, which is
        meant, and is not the same face. Each goes with how it is drawn: its
        material, and its corners' texture places and normals.
        """
        found = cache.get(obj)
        if found is None:
            world = obj.matrix_world
            turn = world.to_3x3().inverted_safe().transposed()
            slots = obj.material_slots
            found = {}
            with evaluated_mesh(obj) as mesh:
                if mesh is not None:
                    mesh.calc_loop_triangles()
                    points = [tuple(round(value, 3) for value in world @ vertex.co)
                              for vertex in mesh.vertices]
                    uv_layer = mesh.uv_layers.active
                    for tri in mesh.loop_triangles:
                        corners = [points[index] for index in tri.vertices]
                        first = corners.index(min(corners))
                        loops = list(tri.loops)
                        loops = loops[first:] + loops[:first]
                        index = tri.material_index
                        material = (slots[index].material
                                    if index < len(slots) else None)
                        texture_places = tuple(
                            tuple(round(value, 3)
                                  for value in uv_layer.data[loop].uv)
                            for loop in loops) if uv_layer else ()
                        normals = tuple(
                            tuple(round(value, 2) for value in
                                  (turn @ Vector(mesh.loops[loop].normal))
                                  .normalized())
                            for loop in loops)
                        found[tuple(corners[first:] + corners[:first])] = (
                            _material_look(material), texture_places, normals)
            cache[obj] = found
        return found

    def _textured_material(self, obj, mesh):
        """The name of a textured material the mesh's faces use, or ``None``."""
        slots = obj.material_slots
        for index in sorted({tri.material_index for tri in mesh.loop_triangles}):
            material = slots[index].material if index < len(slots) else None
            if material is None:
                continue
            flags = material.ls3d_material_flags & 0xFFFFFFFF
            if ((flags & C.MTL_DIFFUSE_ENABLE and material.ls3d_diffuse_tex)
                    or (has_alpha_texture(flags)
                        and material.ls3d_alpha_tex)):
                return material.name
        return None

    def _refuse_vertex_count(self, obj, mesh, needed):
        """Refuse a mesh that splits into more vertices than the file holds.

        Says how much of it is the mesh's own and how much what splitting
        adds, since the two are put right in different ways.
        """
        own, flat, sharp, seams = split_causes(mesh)
        limit = C.MAX_VERTICES_PER_LOD
        causes = [(count, words, fix) for count, words, fix in (
            (flat, "its flat-shaded faces",
             f"Shade '{obj.name}' smooth (Object > Shade Smooth)"),
            (sharp, "its sharp edges",
             "clear the sharp edges it does not need (in Edit Mode, "
             "Edge > Clear Sharp)"),
            (seams, "its UV seams",
             "join UV islands where the texture allows it, so fewer seams "
             "split its vertices")) if count > 0]
        causes.sort(key=lambda cause: -cause[0])
        named = [words for _, words, _ in causes]
        named = ("" if not named else named[0] if len(named) == 1 else
                 f"{', '.join(named[:-1])} and {named[-1]}")
        head = (f"'{obj.name}' needs {needed:,} vertices in the file, and a "
                f"mesh can hold at most {limit:,}.")
        if own > limit or not causes:
            if needed > own and named:
                tail = f" It has {own:,} of its own, and {named} add the rest."
            else:
                tail = (f" It has {own:,} of its own; corners that differ in "
                        f"normal or UV add none.")
            self.fail(head + tail,
                      fix=f"Reduce the polygon count of '{obj.name}', for "
                          f"instance with a Decimate modifier, or split it "
                          f"into several objects.")
            return
        fixes = [fix for _, _, fix in causes]
        fixes = [fixes[0]] + [fix[0].lower() + fix[1:] for fix in fixes[1:]]
        self.fail(
            head + f" It has {own:,} vertices of its own, and {named} add the "
                   f"rest, because the file gives a vertex a copy of itself "
                   f"for every different normal or UV its corners have.",
            fix="; ".join(fixes) + ", or reduce its polygon count.")

    # ── morphs ────────────────────────────────────────────────────────────────
    def _refuse_posed_morph(self, obj, armature):
        """A posed morph mesh would pop the moment a target blends.

        A morph target is written as whole positions, shaped against the mesh
        at rest. Bend the mesh with a pose and the two are in different places:
        the model would draw bent and snap back to its rest shape as soon as a
        target came in. Rather than write that, the export stops.
        """
        if armature is None or armature not in self.posed:
            return False
        if not len(obj.ls3d_morph_groups):
            return False
        self.fail(f"'{obj.name}' has morph groups and its armature is posed. "
                  f"Morph targets are shaped against the mesh at rest, so the "
                  f"posed mesh and its targets would not be in the same "
                  f"place.",
                  fix="Clear the pose before exporting, or apply it as the "
                      "rest pose so the targets are shaped against it.")
        return True

    def _morph_offset(self, obj, lod_obj):
        """What takes a LOD's shapes into its frame's terms.

        The same as its vertices are taken: a skinned LOD's into its mesh
        frame's, any other into its base's.
        """
        armature = self._skin_armature(obj)
        if armature is None:
            return self._lod_offset(self.lods.get(obj, [obj])[0], lod_obj)
        return self._joint_space(armature).mesh_offset(lod_obj)

    def _build_morph(self, obj, chain, mappings, lods):
        """Build the morph block from the object's morph groups.

        Every region is written with the same target count, so shorter groups
        are padded with their own basis. A group names the vertex group holding
        its region; one that names none takes the vertices its targets move,
        and a vertex moved by more than one such group goes to whichever moved
        it most: the engine applies regions in order and the last write wins,
        so overlapping regions would let a later region's basis overwrite an
        earlier region's pose.

        A Single Morph with no morph groups at all writes a morph block with no
        targets, as thirteen of the game's models do.
        """
        groups = obj.ls3d_morph_groups
        target_count = max((len(g.targets) for g in groups), default=0)
        if target_count == 0:
            return Morph()

        morph = Morph(target_count=target_count)
        all_positions = []

        for level, lod_obj in enumerate(chain):
            keys = lod_obj.data.shape_keys
            if keys is None:
                continue
            if not any(keys.key_blocks.get(t.shape_key_name)
                       for g in groups for t in g.targets):
                continue

            mapping = mappings[level] if level < len(mappings) else {}
            morph_lod, positions = self._build_morph_lod(
                lod_obj, groups, target_count, mapping, lods[level],
                self._morph_offset(obj, lod_obj))
            morph.lods.append(morph_lod)
            all_positions.extend(positions)

        if not morph.lods:
            return Morph()

        if all_positions:
            xs = [p[0] for p in all_positions]
            ys = [p[1] for p in all_positions]
            zs = [p[2] for p in all_positions]
            morph.bbox_min = (min(xs), min(ys), min(zs))
            morph.bbox_max = (max(xs), max(ys), max(zs))
            morph.center = bounds_center(morph.bbox_min, morph.bbox_max)
            morph.radius = bounds_radius(morph.bbox_min, morph.bbox_max)
        return morph

    def _build_morph_lod(self, lod_obj, groups, target_count, mapping, file_lod,
                         offset=None):
        mesh = lod_obj.data

        def placed(co):
            return offset @ co if offset is not None else co
        keys = mesh.shape_keys
        vertex_count = len(mesh.vertices)

        resolved = []       # per group: list of key blocks, padded to target_count
        movement = []       # per group: {vertex index: largest component delta}
        listed = []         # per group: vertices of its vertex group, or None

        for group in groups:
            basis = (keys.key_blocks.get(group.targets[0].shape_key_name)
                     if group.targets else None)
            # A target naming a shape key this level does not have is refused
            # by the morph group check, so nothing stands in for it here; a
            # group shorter than the longest is padded with its own basis, as
            # the format has every region carry the same number of targets.
            blocks = [keys.key_blocks.get(t.shape_key_name)
                      for t in group.targets]
            blocks += [basis] * (target_count - len(blocks))
            resolved.append(blocks)

            vertex_group = (lod_obj.vertex_groups.get(group.vertex_group)
                            if group.vertex_group else None)
            if vertex_group is not None:
                index = vertex_group.index
                listed.append({v.index for v in mesh.vertices
                               if any(g.group == index and g.weight > 0.0
                                      for g in v.groups)})
                movement.append({})
                continue
            listed.append(None)

            deltas = {}
            if basis is not None:
                for block in blocks[1:]:
                    if block is None or block is basis:
                        continue
                    for index in range(vertex_count):
                        reference = basis.data[index].co
                        moved = block.data[index].co
                        delta = max(abs(reference.x - moved.x),
                                    abs(reference.y - moved.y),
                                    abs(reference.z - moved.z))
                        if delta > 0.0 and delta > deltas.get(index, 0.0):
                            deltas[index] = delta
            movement.append(deltas)

        owner = {}
        for group_index, deltas in enumerate(movement):
            for vertex, delta in deltas.items():
                current = owner.get(vertex)
                if current is None or delta > movement[current].get(vertex, 0.0):
                    owner[vertex] = group_index

        members = [set() for _ in groups]
        for vertex, group_index in owner.items():
            members[group_index].add(vertex)
        for group_index, vertices in enumerate(listed):
            if vertices is not None:
                members[group_index] = vertices

        source_of = {}
        for vertex, file_indices in mapping.items():
            for file_index in file_indices:
                source_of.setdefault(file_index, vertex)

        morph_lod = MorphLOD()
        positions_seen = []

        # Every target's shape, all regions moved to it at once, in the file's
        # own vertices and faces; its normals are worked out from that.
        file_indices = [
            sorted({file_index for vertex in members[group_index]
                    for file_index in mapping.get(vertex, [])})
            for group_index in range(len(groups))]
        target_normals = []
        for target in range(target_count):
            positions = [vertex.position for vertex in file_lod.vertices]
            for group_index, blocks in enumerate(resolved):
                block = blocks[target]
                if block is None:
                    continue
                for file_index in file_indices[group_index]:
                    positions[file_index] = convert.to_mafia_vector(
                        placed(block.data[source_of[file_index]].co))
            target_normals.append(target_shading(file_lod, positions))

        for group_index, blocks in enumerate(resolved):
            region = MorphRegion()
            buffer_indices = sorted(
                {file_index
                 for vertex in members[group_index]
                 for file_index in mapping.get(vertex, [])})
            if not buffer_indices:
                morph_lod.regions.append(region)
                continue

            region.indices = buffer_indices
            region.positions = [[] for _ in range(target_count)]
            region.normals = [[] for _ in range(target_count)]

            for file_index in buffer_indices:
                vertex = source_of[file_index]
                for target, block in enumerate(blocks):
                    if block is not None:
                        position = convert.to_mafia_vector(
                            placed(block.data[vertex].co))
                    else:
                        position = convert.to_mafia_vector(
                            placed(mesh.vertices[vertex].co))
                    region.positions[target].append(position)
                    positions_seen.append(position)

                    # Each target shades as its own shape does, not as the
                    # mesh does: 154402 of the game's 156578 target normals
                    # differ between targets, by up to a full flip.
                    region.normals[target].append(target_normals[target][file_index])

            morph_lod.regions.append(region)

        return morph_lod, positions_seen

    # ── other payloads ────────────────────────────────────────────────────────
    def _build_billboard(self, obj):
        """Write both billboard fields.

        The axis is stored independently of the lock flag, so it must be written
        whichever rotation mode is selected: 127 billboard frames across 28
        shipping files carry axis 2 with the lock *clear*, which is the single
        most common combination in the game. Forcing the axis to 0 whenever the
        lock was clear silently rewrote all of them.
        """
        axis = BILLBOARD_AXES[obj.rot_axis]
        locked = obj.rot_mode == "2"
        return Billboard(axis=axis, axis_locked=locked)

    def _build_lens_flare(self, obj):
        """Write every element of the flare, in list order.

        Order is not cosmetic: the game draws the first element larger and at
        full brightness and dims the rest, so the list is written as it stands.
        """
        flare = LensFlare()
        for position, material in glow_entries(obj):
            flare.glows.append(Glow(
                position=position,
                material_id=self._material_id(material)))
        if len(flare.glows) > MOST_IN_A_BYTE:
            self.fail(
                f"Lens flare '{obj.name}' has {len(flare.glows)} elements, and "
                f"a lens flare can hold at most {MOST_IN_A_BYTE}.",
                fix=f"Remove elements from '{obj.name}' under Lens Flare in "
                    f"the 4DS Object Properties panel until {MOST_IN_A_BYTE} "
                    f"or fewer are left.")
        return flare

    def _build_projector(self, obj):
        """The projector's four bytes: its shape, its mode and its material.

        Nothing about the volume is written - the game rebuilds it from the
        frame's transform - so this is the whole payload.

        The material id is checked here as well as in the panel, because the
        two can disagree: a material can be picked and still miss the table,
        and a projector that names material 0 is not one that draws nothing.
        The game subtracts one and follows the result without a bounds check,
        so a 0 reads a pointer out of the word in front of the table and
        writes a reference count through it.
        """
        material = obj.ls3d_projector_material
        material_id = self._material_id(material)
        # A projector with no material at all is reported by the validation
        # pass, which has better words for it; this is the other way to end up
        # with a zero - a material that is picked but never reached the table.
        if material is not None and material_id < 1:
            self.fail(
                f"Projector '{obj.name}' uses material '{material.name}', "
                f"which did not reach the model's material table, so it would "
                f"be written as material {material_id}.",
                fix="Pick a material that this scene actually uses, or assign "
                    "it to a mesh as well.")
        return Projector(
            orthogonal=bool(obj.ls3d_projector_orthogonal),
            mode=_int_prop(obj, "ls3d_projector_mode") & 0xFF,
            material_id=material_id,
        )

    def _build_dummy(self, obj):
        """The dummy's box, kept as imported.

        An empty carries a single half-size, so anything derived from it is
        centered and cubic. 146 of the 19323 dummies the game ships are neither
        - one runs (-6.888, -13.131, -6.888) to (19.668, 13.131, 20.664) - and
        deriving the box puts that one 6.65 m out. Those are the ones the
        viewport outlines, since the empty cannot draw them either.
        """
        low = Vector(obj.bbox_min)
        high = Vector(obj.bbox_max)
        if low.length_squared == 0.0 and high.length_squared == 0.0:
            # Never imported and never edited: the box is taken from the
            # empty's size, which is all a box authored from scratch in
            # Blender can offer, and is what the viewport draws for it.
            size = obj.empty_display_size
            low = Vector((-size, -size, -size))
            high = Vector((size, size, size))
        else:
            self._warn_dummy_drawn_otherwise(obj, low, high)
        return Dummy(bbox_min=convert.to_mafia_vector(low),
                     bbox_max=convert.to_mafia_vector(high))

    def _warn_dummy_drawn_otherwise(self, obj, low, high):
        """A dummy whose own cube in the viewport is not its box.

        The empty draws a cube as big as its Size says, and the Size is never
        written: the box is. A centered, cubic box is one the cube can match,
        and the import makes it match; set to anything else, the viewport
        shows two boxes, and the bigger, plainer one is not the game's.
        """
        from .viewport import dummy_box_is_drawable
        side = high[0] - low[0]
        if side <= 0.0 or not dummy_box_is_drawable(obj):
            return
        size = obj.empty_display_size
        if abs(size * 2.0 - side) <= 1e-4 * side:
            return
        self.report.warn(
            f"Dummy '{obj.name}' is drawn by Blender as a cube "
            f"{size * 2.0:.3g} m across, but its box, which is what the game "
            f"uses and what the add-on outlines, is {side:.3g} m across.",
            fix=f"Set the empty's Size to {side / 2.0:.4g} so the two agree, "
                f"or, if the box is what is wrong, set its Min and Max under "
                f"Dummy in the 4DS Object Properties panel.")

    def _build_target(self, obj):
        target = Target(flags=_int_prop(obj, "ls3d_target_flags") & 0xFFFF)
        for entry in obj.ls3d_target_objects:
            if entry.target_armature and entry.bone_name:
                frame_id = self.frame_ids.get((entry.target_armature, entry.bone_name))
            else:
                linked = entry.target_object
                frame_id = self.frame_ids.get(linked) if linked else None
            if frame_id is None:
                self._say_why_link_dropped(obj, entry)
                continue
            target.links.append(frame_id)
        if len(target.links) > MOST_IN_A_BYTE:
            self.fail(
                f"Target '{obj.name}' links to {len(target.links)} objects, and "
                f"a target can link to at most {MOST_IN_A_BYTE}.",
                fix=f"Remove links from the Targeted objects of '{obj.name}' "
                    f"in the 4DS Object Properties panel, or spread them over "
                    f"two targets.")
        return target

    def _say_why_link_dropped(self, obj, entry):
        """Say why a target's link has no frame to point at, and what to do.

        A link is dropped rather than written to the wrong frame, and the
        reasons differ: a joint renamed since it was linked, an object deleted
        or left unselected, or one that never becomes a frame at all.
        """
        scene_names = {o.name for o in bpy.context.scene.objects}
        head = f"Target '{obj.name}' links to"
        relink = (f"Under Target in the 4DS Object Properties panel of "
                  f"'{obj.name}', remove the link")
        if entry.bone_name:
            armature = entry.target_armature
            if armature is None or armature.name not in scene_names:
                where = (f"of '{armature.name}', which is no longer in the "
                         f"scene" if armature is not None
                         else "of an armature that is no longer in the scene")
                self.report.warn(
                    f"{head} joint '{entry.bone_name}' {where}, so the link "
                    f"was dropped.",
                    fix=f"{relink}, or bring the armature back.")
            elif armature.type != "ARMATURE" or armature.data.bones.get(
                    entry.bone_name) is None:
                self.report.warn(
                    f"{head} joint '{entry.bone_name}' of '{armature.name}', "
                    f"and '{armature.name}' has no joint of that name any "
                    f"more, so the link was dropped.",
                    fix=f"{relink} and add the joint again by its new name, "
                        f"typed as '{armature.name}:<joint name>'.")
            elif armature not in self.source_objects:
                self.report.warn(
                    f"{head} joint '{entry.bone_name}' of '{armature.name}', "
                    f"which is not selected, so that link was left out.",
                    fix=f"Select '{armature.name}' as well, or turn off "
                        f"Selected Objects Only.")
            else:
                self.report.warn(
                    f"{head} joint '{entry.bone_name}' of '{armature.name}', "
                    f"which is not written into the model, so the link was "
                    f"dropped.",
                    fix=f"{relink}, or link a joint of the model instead.")
            return
        linked = entry.target_object
        if linked is None or linked.name not in scene_names:
            name = linked.name if linked is not None else entry.name
            self.report.warn(
                f"{head} '{name}', which is no longer in the scene, so the "
                f"link was dropped.",
                fix=f"{relink}, or add the object it should follow.")
            return
        if linked not in self.source_objects:
            self.report.warn(
                f"{head} '{linked.name}', which is not selected, so that link "
                f"was left out.",
                fix=f"Select '{linked.name}' as well, or turn off Selected "
                    f"Objects Only.")
            return
        if linked.type == "ARMATURE":
            why = ("an armature; only its joints are frames",
                   f"Link a joint of '{linked.name}' instead, typed as "
                   f"'{linked.name}:<joint name>'.")
        elif linked.type not in ("MESH", "EMPTY"):
            kind = {"CURVE": "a curve", "FONT": "a text",
                    "SURFACE": "a surface", "META": "a metaball",
                    "LIGHT": "a Blender light",
                    "CAMERA": "a camera"}.get(linked.type, "not a mesh")
            why = (f"{kind}, and only meshes, empties and joints become "
                   f"frames",
                   f"Link a frame instead, or convert '{linked.name}' to a "
                   f"mesh (Object > Convert > Mesh).")
        elif linked in self.lod_members:
            base = getattr(self, "lod_bases", {}).get(linked)
            why = ("a level of detail, which is drawn as part of its base "
                   "rather than being a frame of its own",
                   f"Link '{base.name}' instead." if base is not None
                   else "Link the level's base instead.")
        elif self._is_shadow(linked):
            why = ("marked as a Shadow Piece, so it is not in the model",
                   "Link the object it is the shadow of instead.")
        elif self._is_portal(linked):
            why = ("a portal, which is part of its sector rather than a frame "
                   "of its own",
                   "Link a frame of the model instead.")
        else:
            why = ("not written into the model",
                   "Link a frame of the model instead.")
        self.report.warn(
            f"{head} '{linked.name}', which is {why[0]}, so the link was "
            f"dropped.",
            fix=f"{relink}. {why[1]}")

    def _build_light(self, obj):
        """The light's forty bytes, exactly as the object carries them.

        Nothing here is derived. Where it shines from and which way it faces are
        the frame's transform, which is written like any other frame's.
        """
        light = Light(
            light_type=_int_prop(obj, "ls3d_light_type_value") & 0xFFFFFFFF,
            mode=_int_prop(obj, "ls3d_light_mode") & 0xFFFFFFFF,
            power=_float_prop(obj, "ls3d_light_power"),
            color=tuple(obj.ls3d_light_color),
            range_near=_float_prop(obj, "ls3d_light_range_near"),
            range_far=_float_prop(obj, "ls3d_light_range_far"),
            cone_inner=_float_prop(obj, "ls3d_light_cone_inner"),
            cone_outer=_float_prop(obj, "ls3d_light_cone_outer"),
        )
        validate_light(obj, light, self.report.warn)
        return light

    def _build_emitor(self, obj):
        """The particle mesh, in the same block a visual's geometry uses.

        No skin and no morph: an emitor is not one of the engine's object
        visuals and reads neither. It is never written as an instance either,
        for the reason on :meth:`_is_instanceable`.
        """
        geometry, _mappings, _skin = self._build_geometry(
            obj, self.lods.get(obj, [obj]), None)
        return geometry

    def _build_occluder(self, obj):
        occluder = Occluder()
        validate_occluder(obj, self.fail, self.report.warn)
        with evaluated_mesh(obj) as mesh:
            if mesh is None:
                return occluder
            triangulated = _triangulated(mesh)
            try:
                occluder.vertices = [convert.to_mafia_vector(v.co)
                                     for v in triangulated.verts]
                occluder.faces = [
                    convert.face_to_mafia(tuple(v.index for v in face.verts))
                    for face in triangulated.faces]
            finally:
                triangulated.free()
        self._check_vertex_limit(obj, len(occluder.vertices), "occluder")
        # The face count has its own ceiling, and it is not one the format
        # states: the silhouette walk indexes faces through a uint16 adjacency
        # table, and past that it follows the wrong neighbors without saying so.
        if len(occluder.faces) > C.MAX_OCCLUDER_FACES:
            self.fail(
                f"Occluder '{obj.name}' has {len(occluder.faces)} faces, over "
                f"the limit of {C.MAX_OCCLUDER_FACES}.",
                fix=f"Simplify '{obj.name}' - an occluder is a coarse blocking "
                    f"volume, not a copy of the geometry it hides.")
        return occluder

    def _build_mirror(self, obj):
        mirror = Mirror()
        # Kept in Blender space as well: which way a mirror points is checked
        # against its own local Y, and saying so in file axes would name an
        # axis that is not on screen.
        local_vertices = []
        local_faces = []
        with evaluated_mesh(obj) as mesh:
            if mesh is not None:
                triangulated = _triangulated(mesh)
                try:
                    local_vertices = [v.co.copy() for v in triangulated.verts]
                    local_faces = [tuple(v.index for v in face.verts)
                                   for face in triangulated.faces]
                finally:
                    triangulated.free()
        mirror.vertices = [convert.to_mafia_vector(v) for v in local_vertices]
        mirror.faces = [convert.face_to_mafia(f) for f in local_faces]

        self._check_vertex_limit(obj, len(mirror.vertices), "mirror")
        if not mirror.faces:
            self.fail(f"Mirror '{obj.name}' has no faces, so there is no "
                      f"surface to reflect in.",
                      fix="Give the mirror a flat mesh - a plane is enough.")

        if mirror.vertices:
            xs = [v[0] for v in mirror.vertices]
            ys = [v[1] for v in mirror.vertices]
            zs = [v[2] for v in mirror.vertices]
            mirror.bbox_min = (min(xs), min(ys), min(zs))
            mirror.bbox_max = (max(xs), max(ys), max(zs))
            mirror.center = bounds_center(mirror.bbox_min, mirror.bbox_max)
            mirror.radius = bounds_radius(mirror.bbox_min, mirror.bbox_max)

        validate_mirror_facing(obj, local_vertices, local_faces,
                               self.report.warn)

        # The view box, column by column, as the mirror holds it.
        center = tuple(obj.ls3d_mirror_box_center)
        x_axis = tuple(obj.ls3d_mirror_box_x)
        y_axis = tuple(obj.ls3d_mirror_box_y)
        z_axis = tuple(obj.ls3d_mirror_box_z)
        validate_mirror_view_box(obj, center, (x_axis, y_axis, z_axis),
                                 self.fail, self.report.warn)
        mirror.view_matrix = (
            x_axis[0], x_axis[2], x_axis[1], 0.0,
            z_axis[0], z_axis[2], z_axis[1], 0.0,
            y_axis[0], y_axis[2], y_axis[1], 0.0,
            center[0], center[2], center[1], 1.0)

        mirror.tint = tuple(obj.ls3d_mirror_color)
        mirror.draw_distance = _float_prop(obj, "ls3d_mirror_range")
        if mirror.draw_distance <= 0.0:
            self.report.warn(
                f"Mirror '{obj.name}' has a reflection range of "
                f"{mirror.draw_distance:g}, so it will never reflect - the "
                f"game measures the camera against it and gives up at any "
                f"distance past it.",
                fix=f"Set Active Range above 0. Every mirror the game ships "
                    f"uses {C.DEFAULT_MIRROR_RANGE:g}.")
        return mirror

    # ── sectors and portals ───────────────────────────────────────────────────
    def _build_sector(self, obj):
        if self._is_portal(obj):
            # Portals are written inside their parent sector, never standalone.
            return Sector()

        sector = Sector(flags1=_int_prop(obj, "ls3d_sector_flags1"),
                        flags2=_int_prop(obj, "ls3d_sector_flags2"))
        validate_sector(obj, self.fail, self.report.warn)
        validate_sector_flags(obj, _int_prop(obj, "ls3d_sector_flags1"),
                              self.fail)

        # Sector geometry is absolute, not relative to the frame. Every one of
        # the 1125 sector frames in the shipping missions has an identity
        # transform, and the single sector that does have a parent
        # ('sector Box01kr' in MISE04-MESTO, parented to a frame translated by
        # ~(202, 28, 1363)) stores vertices that ignore that translation
        # entirely. So world-space coordinates are written and the frame's own
        # transform is forced to identity by _build_frame.
        world = obj.matrix_world
        # A sector hanging from a frame cancels that frame's transform, and
        # the cancellation leaves a matrix a hair off identity. Its hull is in
        # world space already, so it is written as it is.
        if all(abs(world[row][column] - (1.0 if row == column else 0.0))
               <= SECTOR_IDENTITY_TOLERANCE
               for row in range(4) for column in range(4)):
            world = None
        with evaluated_mesh(obj) as mesh:
            if mesh is not None:
                triangulated = _triangulated(mesh)
                try:
                    sector.vertices = [convert.to_mafia_vector(
                                           v.co if world is None else world @ v.co)
                                       for v in triangulated.verts]
                    sector.faces = [
                        convert.face_to_mafia(tuple(v.index for v in face.verts))
                        for face in triangulated.faces]
                finally:
                    triangulated.free()

        self._check_vertex_limit(obj, len(sector.vertices), "sector")

        if sector.vertices:
            xs = [v[0] for v in sector.vertices]
            ys = [v[1] for v in sector.vertices]
            zs = [v[2] for v in sector.vertices]
            sector.bbox_min = (min(xs), min(ys), min(zs))
            sector.bbox_max = (max(xs), max(ys), max(zs))

        interior = None
        hull = []
        if sector.vertices:
            interior = tuple(sum(v[axis] for v in sector.vertices)
                             / len(sector.vertices) for axis in range(3))
            hull = [(sector.vertices[a], sector.vertices[b], sector.vertices[c])
                    for a, b, c in sector.faces
                    if max(a, b, c) < len(sector.vertices)]

        def portal_order(portal_obj):
            """Sort by the number in ``..._portalN``, not by the text.

            Sorting by name alone puts _portal10 between _portal1 and _portal2,
            which silently renumbers every portal in a sector that has ten or
            more - and mise17-vezeni has sectors with fifteen.
            """
            match = _PORTAL_RE.search(portal_obj.name)
            digits = re.search(r"(\d+)$", match.group(0)) if match else None
            return (int(digits.group(1)) if digits else 0, portal_obj.name)

        portals = sorted(
            [c for c in obj.children if self._is_portal(c)], key=portal_order)
        if len(portals) > MOST_IN_A_BYTE:
            self.fail(
                f"Sector '{obj.name}' has {len(portals)} portals, and a sector "
                f"holds at most {MOST_IN_A_BYTE}.",
                fix="Split the sector in two and share the portals between "
                    "them.")
        for portal_obj in portals:
            sector.portals.append(
                self._build_portal(portal_obj, interior, hull))
        return sector

    #: How far outside its sector a portal has to sit before the turnaround is
    #: worth mentioning. A portal whose sector's center lies all but on its own
    #: plane falls either side of zero on rounding alone - the game ships one
    #: at a hundred-thousandth of a meter - and there is nothing to report.
    PORTAL_FACING_EPSILON = 1e-3

    def _build_portal(self, obj, interior=None, hull=None):
        portal = Portal(
            flags=_int_prop(obj, "ls3d_portal_flags") & 0xFFFFFFFF,
            near_range=_float_prop(obj, "ls3d_portal_near"),
            far_range=_float_prop(obj, "ls3d_portal_far"),
        )
        vertices, normal = self._portal_outline(obj)
        if len(vertices) < 3:
            self.fail(
                f"Portal '{obj.name}' has fewer than 3 usable vertices.",
                fix="Give the portal a single flat face with at least 3 corners.")
            return portal

        if len(vertices) > C.MAX_PORTAL_VERTICES:
            self.fail(
                f"Portal '{obj.name}' has {len(vertices)} corners, over the "
                f"limit of {C.MAX_PORTAL_VERTICES}.",
                fix=f"Reduce the portal outline to at most "
                    f"{C.MAX_PORTAL_VERTICES} corners.")
            return portal

        validate_portal_outline(obj.name, vertices, normal, self.report.warn)
        validate_portal_on_hull(obj.name,
                                [convert.to_mafia_vector(v) for v in vertices],
                                hull, self.report.warn)
        validate_portal_flags(obj.name, portal.flags, self.report.warn)

        # Rewound on the way out for the same reason the importer rewinds on
        # the way in. The winding is the part that counts - the game derives
        # the portal's plane from it - so the ring and the plane written
        # beside it have to say the same thing.
        portal.vertices = [convert.to_mafia_vector(v)
                           for v in convert.flip_ring(vertices)]

        # Always recomputed from the current geometry, the way the game's files
        # have it: the normal is the cross product of the ring's first edge
        # and the edge back to its last corner, and the offset is measured at
        # that last corner, all in 32-bit arithmetic. That gives back 1469 of
        # the game's 2720 portal normals to the bit and 2362 of their offsets;
        # Blender's own face normal gives back 567.
        plane_normal, offset = portal_plane(portal.vertices)
        flat = plane_normal is None
        if flat:
            # An outline with no area has no plane of its own. The game meets
            # the same dead end and settles on a unit axis rather than a zero
            # plane, so the file gets one too - and it is rebuilt from the
            # corners on load either way, so which axis it is changes nothing.
            plane_normal = [0.0, 1.0, 0.0]
            offset = _f32(-sum(a * b for a, b in zip(plane_normal,
                                                     portal.vertices[-1])))

        # The game rebuilds this plane from the outline as the level loads and
        # sorts the sector's portals into front and back by the sign of
        # camera . n + d, so a portal wound to face out of its sector ends up
        # in the wrong list. 2767 of the 2770 usable portals the game ships
        # face into their own; the other three are written as they are.
        if interior is not None and not flat:
            reach = sum(a * b for a, b in zip(plane_normal, interior)) + offset
            if reach < -self.PORTAL_FACING_EPSILON:
                self.report.warn(
                    f"Portal '{obj.name}' faces out of its sector.",
                    fix="Flip the portal's face (Mesh > Normals > Flip) so "
                        "it points into the sector, the way its sector's "
                        "own faces do.")

        portal.plane_normal = tuple(plane_normal)
        portal.plane_offset = offset
        return portal

    def _portal_outline(self, obj):
        """Return the portal's outline vertices, wound around its normal."""
        with evaluated_mesh(obj) as mesh:
            if mesh is None or not mesh.vertices:
                return [], Vector((0.0, 0.0, 1.0))
            bm = bmesh.new()
            try:
                bm.from_mesh(mesh)
                bm.transform(obj.matrix_world)
                supplied = len(bm.verts)
                # Faces that touch merge into one n-gon here, bent or not, so
                # what survives to the next test is genuinely separate pieces.
                if len(bm.faces) > 1:
                    bmesh.ops.dissolve_faces(bm, faces=list(bm.faces))
                bm.faces.ensure_lookup_table()
                if not bm.faces:
                    return [], Vector((0.0, 0.0, 1.0))
                if len(bm.faces) > 1:
                    # Coplanar faces were merged above, so more than one left
                    # means the portal genuinely bends. The format has room for
                    # a single ring of corners, so there is no honest way to
                    # write this - picking one face would drop the rest without
                    # the shape ever looking wrong in Blender.
                    self.fail(
                        f"Portal '{obj.name}' is {len(bm.faces)} separate "
                        f"faces, and the format holds one outline.",
                        fix="Make the portal a single flat n-gon.")
                    return [], Vector((0.0, 0.0, 1.0))
                face = bm.faces[0]
                normal = face.normal.copy()
                # Face loops are already wound consistently with the normal, so
                # take them in order rather than re-sorting by angle.
                vertices = [v.co.copy() for v in face.verts]
                # The format stores a portal as one ring of corners, so a
                # vertex inside the outline - or floating loose - has nowhere
                # to go. Dropping it changes nothing about the opening, but it
                # is still the user's geometry going missing.
                if supplied > len(vertices):
                    self.report.warn(
                        f"Portal '{obj.name}' has {supplied - len(vertices)} "
                        f"vertex/vertices off its outline, which the format "
                        f"cannot hold.",
                        fix="Delete them, or move them onto the outline.")
                return vertices, normal
            finally:
                bm.free()

    def _check_vertex_limit(self, obj, count, kind):
        if count > C.MAX_VERTICES_PER_LOD:
            self.fail(
                f"{kind.capitalize()} '{obj.name}' has {count} vertices, over "
                f"the 4DS limit of {C.MAX_VERTICES_PER_LOD}.",
                fix=f"Split '{obj.name}' into several {kind}s.")

    # ── joints ────────────────────────────────────────────────────────────────
    def _boxes_of(self, armature):
        """``{bone name: box}`` for the joints carrying one, gathered once."""
        if armature not in self._influence_lists:
            self._influence_lists[armature] = influence.boxes_of(armature)
        return self._influence_lists[armature]

    def _influence_box(self, armature, bone_name):
        """A joint's influence box in its own space, as a Blender matrix.

        A joint with no box of its own - which only the joints painted by hand
        may be, and which the export says so about - is written the box a new
        joint is made with.
        """
        box = self._boxes_of(armature).get(bone_name)
        return box if box is not None else influence.box_from_file(
            C.DEFAULT_JOINT_BOX)

    def _influence_values(self, armature, bone_name):
        """A joint's sixteen numbers, the file's own where it has them."""
        values = influence.file_box(armature, bone_name)
        return values if values is not None else C.DEFAULT_JOINT_BOX

    def _box_weights(self, obj, mesh, armature, joint_map, parents):
        """Weights for the joints with none painted, made from their boxes.

        ``None`` when every joint of the skin is painted. A joint's painted
        weights are exported as they are; the boxes only weight what no
        painted weight decides.
        """
        space = self._joint_space(armature)
        painted, taken = influence.painted_joints(
            obj, mesh, set(joint_map), shares_of(obj, mesh, armature))
        wanting = [bone.name for bone in space.joints()
                   if bone.name in joint_map and bone.name not in painted]
        if not wanting:
            return None
        boxes = []
        for name in wanting:
            if self._boxes_of(armature).get(name) is None:
                continue        # neither box nor paint: the check already said so
            box = self._influence_box(armature, name)
            if influence.is_flat(box):
                self.fail(f"Joint '{name}' has no weights painted on "
                          f"'{obj.name}', and its influence box has an axis of "
                          f"no length, so no weights can be made from it.",
                          fix="Scale the joint's influence box out, or paint "
                              "the joint's weights.")
                return None
            boxes.append((name, influence.box_world(space, name, box)))
        if not boxes:
            return None
        # The mesh has already been brought into its frame's terms.
        weights = influence.box_weights(mesh, space.mesh_frame.matrix(), boxes,
                                        parents,
                                        influence.ancestors_of(armature), taken)
        # Said only when the boxes weighted something: a box that holds no
        # vertex the paint left free weights nothing, and saying it made
        # weights then hid a body that does not bend.
        if weights:
            self.report.info(
                f"'{obj.name}': {len(weights):,} vertices weighted from the "
                f"influence boxes of {len(boxes)} joint(s) with none painted")
        return weights

    def _check_bound(self, obj, armature, joint_map, lod, skin_lod):
        """A skinned mesh none of whose vertices follows a joint.

        Not one of the game's 530 skinned meshes is like that, and it loads as
        a body that moves only as a whole. Nothing breaks, so it is a warning,
        and it says which of the usual causes it is.
        """
        if not lod.vertices or any(group.unweighted_count
                                   or group.weighted_count
                                   for group in skin_lod.groups):
            return
        held = share_group(obj, armature)
        if held is not None and not held[1]:
            group = held[0]
            holds = any(entry.group == group.index and entry.weight > 0.0
                        for vertex in obj.data.vertices
                        for entry in vertex.groups)
            self.report.warn(
                f"'{obj.name}' binds no vertex to a joint, so in game it moves "
                f"only as a whole and never bends. Its Armature modifier names "
                f"the vertex group '{group.name}' in its Vertex Group field "
                f"with Invert off, and that lets a vertex follow the joints "
                f"only as far as it is in '{group.name}'"
                + (", which holds no vertices." if not holds else
                   ", so every vertex outside it stays with the mesh."),
                fix=f"Clear the Vertex Group field of the Armature modifier on "
                    f"'{obj.name}'. The field is only for vertices that stay "
                    f"partly with the mesh frame, and then Invert has to be on, "
                    f"the way the import sets it up.")
            return
        joints = sorted(joint_map)
        self.report.warn(
            f"'{obj.name}' binds no vertex to a joint, so in game it moves only "
            f"as a whole and never bends. None of its vertex groups with weight "
            f"in them is named after one of the {len(joints)} joints of "
            f"'{armature.name}', and no influence box holds a vertex.",
            fix=f"Name each vertex group after the joint it should follow "
                f"({', '.join(joints[:4])}...), or paint the weights again "
                f"on the joints' own groups.")

    def _build_joint_frame(self, armature, bone_name):
        """The joint frame one bone writes.

        Its transform is worked out from its bone, measured in the whole world
        of the frame it hangs from (see :mod:`.joint_space`); the frame standing
        for the mesh is the mesh itself and is not written here.

        A joint the skin does not number is numbered 0, as the game's own
        files number theirs: the game reads a joint's number only when it
        gathers the joints below a skinned mesh.
        """
        space = self._joint_space(armature)
        joint_map = self.joint_maps.get(armature, {})
        parent = space.parent_of[bone_name]
        if parent is None:
            # Whatever the armature itself hangs from, or nothing.
            parent_frame = self._parent_id(armature)
        elif parent[0] == "mesh":
            parent_frame = self.frame_ids.get(space.skin, 0)
        else:
            parent_frame = self.frame_ids[(armature, parent[1])]
        location, rotation, scale = space.locals[bone_name]

        pose_bone = armature.pose.bones.get(bone_name)
        if pose_bone is not None:
            from .ops_target import CONSTRAINT_PREFIX
            for constraint in pose_bone.constraints:
                if (constraint.mute or constraint.influence <= 0.0
                        or constraint.name.startswith(CONSTRAINT_PREFIX)):
                    continue
                self._warn_about_hand_made_aim(
                    constraint, f"Joint '{bone_name}'",
                    f"{armature.name}:{bone_name}",
                    lambda entry: (entry.target_armature == armature
                                   and entry.bone_name == bone_name))
        number = joint_map.get(bone_name)
        box = self._influence_values(armature, bone_name)
        # A rotation part that works out to nothing is written as a negative
        # zero, the way 15244 of the 15460 such parts in the game's joints are.
        rotation = tuple(-0.0 if _f32(part) == 0.0 else part
                         for part in convert.to_mafia_quaternion(rotation))
        return Frame(
            frame_type=C.FRAME_JOINT,
            parent_id=parent_frame,
            position=convert.to_mafia_vector(location),
            scale=convert.to_mafia_vector(scale),
            rotation=rotation,
            cull_flags=(pose_bone.cull_flags & 0xFF) if pose_bone else 0,
            name=bone_name,
            user_props=(pose_bone.user_props if pose_bone else ""),
            joint=Joint(
                matrix=box,
                joint_id=number - 1 if number else 0,
            ),
        )
