"""Choosing which materials and LODs a model writes.

Split out of :mod:`.exporter` for size; these are methods of the exporter
and only make sense mixed into it.
"""

import filecmp
import math
import os
import re

import bpy
from mathutils import Quaternion, Vector

from ..common import constants as C
from .codec.material import has_alpha_texture
from .codec.types import Material
from .materials import PREVIEW_LABEL_PREFIX
from .ops_lensflare import glow_entries
from .export_util import (_DUPLICATE_SUFFIX_RE, _IDENTITY_TRANSFORM, _LOD_RE,
                          _MATERIALLESS_FRAME_TYPES, _PORTAL_RE, _RESERVED_RE,
                          _float_prop, _int_prop, texture_filename)
from .validation import (animated_name_problem, texture_problems,
                         validate_text_length)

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


def texture_folder():
    """Where the addon has been told the game's textures live, or ``None``."""
    from .. import get_preferences
    preferences = get_preferences()
    folder = getattr(preferences, "textures_path", "") if preferences else ""
    return folder if folder and os.path.isdir(folder) else None


def texture_path(image, folder):
    """Where *image* actually is on disk, or ``None`` if it cannot be found.

    The image's own path first, because that is the file the artist is looking
    at; then the texture folder by name, which is where the game will look.
    """
    if image is None:
        return None
    for candidate in (image.filepath_from_user(), image.filepath):
        if candidate:
            resolved = bpy.path.abspath(candidate)
            if os.path.isfile(resolved):
                return os.path.abspath(resolved)
    if folder:
        return in_texture_folder(
            os.path.basename(image.filepath_from_user() or image.filepath
                             or image.name), folder)
    return None


def in_texture_folder(name, folder):
    """Where the file called *name* is in *folder*, or ``None``."""
    beside = os.path.join(folder, name)
    if os.path.isfile(beside):
        return beside
    # The game's names are upper case and Windows does not care; a
    # case-sensitive filesystem does.
    lowered = name.lower()
    try:
        for entry in os.listdir(folder):
            if entry.lower() == lowered:
                return os.path.join(folder, entry)
    except OSError:
        pass
    return None


#: A name read as a level of detail, in any case: the base and the number.
_LOD_NAME_RE = re.compile(r"^(.+)" + C.LOD_SUFFIX_PATTERN, re.IGNORECASE)

#: The copies the game saves of a texture it has converted, beside it in the
#: maps folder: the name without its extension, the number of mipmap levels, an
#: L for the half-size copy, and the kind of conversion.
_PRESAVED_RE = re.compile(r"^(.+)_\d+L?\.(?:DX[123]|555|565)$", re.IGNORECASE)

#: The presaved copies in each texture folder, by the name they were made from,
#: kept until the folder changes. The game's maps folder holds some sixteen
#: thousand files, too many to read through again for every texture.
_presaved_index = {}


def _presaved_by_stem(folder):
    """``{"WOOD": ["WOOD_7.DX1", ...]}`` for *folder*, upper-cased names."""
    try:
        stamp = os.stat(folder).st_mtime_ns
        known = _presaved_index.get(folder)
        if known is not None and known[0] == stamp:
            return known[1]
        entries = os.listdir(folder)
    except OSError:
        return {}
    index = {}
    for entry in entries:
        match = _PRESAVED_RE.match(entry)
        if match is not None:
            index.setdefault(match.group(1).upper(), []).append(entry)
    _presaved_index[folder] = (stamp, index)
    return index


def presaved_copies(path, alpha_path=None):
    """The game's presaved copies of the texture at *path* made before it last
    changed, by name.

    The game loads a presaved copy in place of the texture whenever the size
    it records is the texture's size, and never looks at when either was made,
    so a copy older than the texture shows the picture as it was. A copy made
    from a texture and its alpha texture together carries both names.
    """
    folder, name = os.path.split(path)
    stem = os.path.splitext(name)[0].upper()
    index = _presaved_by_stem(folder)
    entries = list(index.get(stem, ()))
    sources = [path]
    if alpha_path is not None:
        alpha_stem = os.path.splitext(os.path.basename(alpha_path))[0].upper()
        entries += index.get(f"{stem}_{alpha_stem}", ())
        sources.append(alpha_path)
    if not entries:
        return []
    try:
        # When each was last written. Not when it arrived: a maps folder
        # copied whole gives every file a new arrival time in whatever order
        # the copy took them, and every copy would look older than its
        # texture.
        changed = max(os.stat(source).st_mtime for source in sources)
    except OSError:
        return []
    stale = []
    for entry in sorted(entries):
        try:
            made = os.stat(os.path.join(folder, entry)).st_mtime
        except OSError:
            continue
        if made < changed:
            stale.append(entry)
    return stale


def node_image(material):
    """The image Blender draws *material* with through nodes of its own.

    Followed back from the material's active output, so an image node left
    lying in the tree does not count. The add-on's own preview nodes do not
    count either: they show the material's 4DS textures, which are written.
    """
    tree = material.node_tree
    if tree is None or not getattr(material, "use_nodes", True):
        return None
    outputs = [node for node in tree.nodes
               if node.bl_idname == "ShaderNodeOutputMaterial"
               and node.is_active_output]
    seen = set()
    stack = list(outputs)
    while stack:
        node = stack.pop()
        if node.name in seen:
            continue
        seen.add(node.name)
        if (node.bl_idname == "ShaderNodeTexImage" and node.image is not None
                and not node.label.startswith(PREVIEW_LABEL_PREFIX)):
            return node.image
        for socket in node.inputs:
            for link in socket.links:
                if link.is_valid and not link.is_muted:
                    stack.append(link.from_node)
    return None


def _listed(items):
    """``'a'``, ``'a' and 'b'``, ``'a', 'b' and 'c'``."""
    items = list(items)
    if len(items) < 2:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _ordinal(number):
    """``11th``, ``21st``, ``22nd``."""
    if number % 100 in (11, 12, 13):
        return f"{number}th"
    ending = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{ending}"


def _meters(squared):
    """A level's distance, which the file keeps squared, in meters."""
    meters = math.sqrt(squared) if squared > 0.0 else 0.0
    return f"{meters:.2f}".rstrip("0").rstrip(".") + " m"


class MaterialsMixin:
    """Part of :class:`~.exporter.Exporter`."""

    # ── LODs ──────────────────────────────────────────────────────────────────
    def _collect_lods(self):
        """Group ``<base>`` with its ``<base>_lodN`` siblings.

        Matching is anchored to the end of the name, so an object legitimately
        called ``car_lodge`` is not mistaken for a LOD and dropped. It is also
        exact - lower case, numbered from 1 without a gap - and whatever is
        named like a level but does not join a chain that way is said, since it
        goes out as a mesh of its own, drawn on top of the one it was meant to
        stand in for.
        """
        by_name = {o.name: o for o in self.source_objects if o.type == "MESH"}
        self.lod_members = set()
        #: Each level's base. A level is not a frame of its own, so what hangs
        #: from it hangs from the frame it is a level of.
        self.lod_bases = {}

        for obj in self.source_objects:
            if obj.type != "MESH" or _LOD_RE.search(obj.name):
                continue
            chain = [obj]
            for level in range(1, C.MAX_LOD_LEVELS):
                # A gap ends the chain: silently renumbering later LODs would
                # change which distance each one switches at.
                candidate = by_name.get(f"{obj.name}_lod{level}")
                if candidate is None:
                    break
                chain.append(candidate)
                self.lod_members.add(candidate)
                self.lod_bases[candidate] = obj
            self.lods[obj] = chain

        self._explain_lod_names(by_name)
        for chain in self.lods.values():
            if len(chain) > 1:
                self._check_lod_distances(chain)

    def _explain_lod_names(self, by_name):
        """Say why a mesh named like a level of detail is not one."""
        exported = set(self.source_objects)
        gaps = {}
        for obj in self.source_objects:
            if obj.type != "MESH" or obj in self.lod_members:
                continue
            match = _LOD_NAME_RE.match(obj.name)
            if match is None:
                continue
            base_name, number = match.group(1), int(match.group(2))
            exact = f"{base_name}_lod{number}"
            base = by_name.get(base_name)
            chain = self.lods.get(base) if base is not None else None
            full = chain is not None and len(chain) >= C.MAX_LOD_LEVELS

            if chain is not None and (obj.name != exact or number == 0):
                # Close enough to read as a level, and still not one: a
                # capital letter, a number with a leading zero, or _lod0.
                suffix = obj.name[len(base_name):]
                if full:
                    self.report.warn(
                        f"'{obj.name}' looks like a level of detail of "
                        f"'{base_name}', but '{base_name}' already has the "
                        f"{C.MAX_LOD_LEVELS} levels a mesh can hold, so it is "
                        f"written as a mesh of its own, drawn on top of "
                        f"'{base_name}'.",
                        fix=f"Delete '{obj.name}', or rename it so that its "
                            f"name no longer ends in _lod and a number.")
                    continue
                wanted = (exact if number == len(chain)
                          else f"{base_name}_lod{len(chain)}")
                if (suffix != f"_lod{number}"
                        and suffix.lower() == f"_lod{number}"):
                    why = "LOD names are lower case"
                else:
                    why = f"a level is found only by a name like '{wanted}'"
                self.report.warn(
                    f"'{obj.name}' looks like a level of detail of "
                    f"'{base_name}', but {why}, so it is written as a mesh of "
                    f"its own, drawn on top of '{base_name}' rather than in "
                    f"its place.",
                    fix=f"Rename it to '{wanted}'.")
            elif full:
                self.fail(
                    f"'{obj.name}' would be the {_ordinal(number + 1)} level "
                    f"of '{base_name}', and a mesh holds at most "
                    f"{C.MAX_LOD_LEVELS} levels: the mesh itself and _lod1 to "
                    f"_lod{C.MAX_LOD_LEVELS - 1}.",
                    fix=f"Delete '{obj.name}', or remove one of the levels "
                        f"before it and rename the rest so they run from "
                        f"_lod1 to _lod{C.MAX_LOD_LEVELS - 1}.")
            elif chain is not None:
                gaps.setdefault(base, []).append((number, obj))
            elif base is None:
                self._explain_lod_without_base(obj, base_name, number,
                                               exported)

        # A gap is said once for its base, with the names the later levels
        # would need to run on from the last one there is.
        for base, stragglers in gaps.items():
            stragglers.sort(key=lambda item: item[0])
            chain = self.lods[base]
            first = len(chain)
            names = [f"'{obj.name}'" for _number, obj in stragglers]
            renames = [f"'{obj.name}' to '{base.name}_lod{first + index}'"
                       for index, (_number, obj) in enumerate(stragglers)]
            many = len(names) > 1
            self.report.warn(
                f"'{base.name}' has no _lod{first}, so {_listed(names)} "
                f"{'are' if many else 'is'} not taken as "
                f"{'its levels' if many else 'one of its levels'} and "
                f"{'are' if many else 'is'} written as "
                f"{'meshes of their own' if many else 'a mesh of its own'}, "
                f"drawn on top of '{base.name}'.",
                fix=f"Rename {_listed(renames)}.")

    def _explain_lod_without_base(self, obj, base_name, number, exported):
        """A mesh named as a level of something that is not being written."""
        base = bpy.data.objects.get(base_name)
        if base is None:
            self.report.warn(
                f"'{obj.name}' is named as a level of '{base_name}', and there "
                f"is no '{base_name}', so it is written as an object of its "
                f"own called '{obj.name}'.",
                fix=f"Rename it, or add its base mesh '{base_name}'.")
        elif base in exported:
            if base.type != "MESH":
                self.report.warn(
                    f"'{obj.name}' is named as a level of '{base_name}', but "
                    f"'{base_name}' is not a mesh, so it is written as an "
                    f"object of its own called '{obj.name}'.",
                    fix=f"Rename '{obj.name}', or make '{base_name}' the mesh "
                        f"it is a level of.")
        elif base.name not in bpy.context.scene.objects:
            self.fail(
                f"'{obj.name}' is named as level {number} of '{base_name}', "
                f"but '{base_name}' is not in this scene, so '{obj.name}' "
                f"would go out as an object of its own.",
                fix=f"Link '{base_name}' into this scene, or rename "
                    f"'{obj.name}' if it is meant to stand on its own.")
        else:
            self.fail(
                f"'{obj.name}' is named as level {number} of '{base_name}', "
                f"but '{base_name}' is not selected, so '{obj.name}' would go "
                f"out as an object of its own.",
                fix=f"Select '{base_name}' as well, or rename '{obj.name}' if "
                    f"it is meant to stand on its own.")

    def _check_lod_distances(self, chain):
        """Say where the distances leave a level the game never draws.

        A level is drawn up to its distance. The game takes the first level
        whose distance reaches as far as the camera is, so a level is only
        ever seen if it reaches past every level before it. On the last level
        0 means any distance; anywhere else 0 reaches nowhere. A last level
        with a distance is not drawn beyond it, and then nothing is.
        """
        values = [_float_prop(obj, "ls3d_lod_dist") for obj in chain]
        base, last = chain[0], chain[-1]
        fix = (f"Give '{base.name}' the distance it should be seen up to, each "
               f"LOD a larger one, and the last LOD 0.")
        if values[0] <= 0.0:
            self.report.warn(
                f"'{base.name}' has levels of detail but is itself drawn up to "
                f"0 m, so the game never shows it.", fix=fix)
        reach, reacher = values[0], base
        for obj, value in zip(chain[1:-1], values[1:-1]):
            if value <= 0.0:
                self.report.warn(
                    f"'{obj.name}' is drawn up to 0 m, and only on the last "
                    f"level does 0 mean any distance, so the game never shows "
                    f"'{obj.name}'.", fix=fix)
            elif value <= reach:
                self.report.warn(
                    f"'{obj.name}' is drawn up to {_meters(value)}, but "
                    f"'{reacher.name}' before it already reaches "
                    f"{_meters(reach)}, so the game never shows "
                    f"'{obj.name}'.", fix=fix)
            else:
                reach, reacher = value, obj
        value = values[-1]
        if 0.0 < value <= reach:
            self.report.warn(
                f"'{last.name}' is drawn up to {_meters(value)}, but "
                f"'{reacher.name}' before it already reaches {_meters(reach)}, "
                f"so the game never shows '{last.name}', and beyond "
                f"{_meters(reach)} '{base.name}' is not drawn at all.", fix=fix)
        elif value > 0.0:
            self.report.warn(
                f"The last level of '{base.name}', '{last.name}', is drawn up "
                f"to {_meters(value)}, so beyond {_meters(value)} "
                f"'{base.name}' is not drawn at all.",
                fix=f"Set the distance of '{last.name}' to 0 to keep "
                    f"'{base.name}' drawn at any distance, or leave it if it "
                    f"should disappear.")

    # ── materials ─────────────────────────────────────────────────────────────
    def _collect_materials(self):
        """Gather every material any exported mesh uses, LODs included.

        Scanning only the base objects meant a material used solely on a LOD
        never entered the table, and every face using it silently exported with
        material id 0.
        """
        seen = set()
        collected = []

        def take(material):
            if material is not None and material.name not in seen:
                seen.add(material.name)
                collected.append(material)

        for material in bpy.data.materials:
            if _RESERVED_RE.match(material.name):
                take(material)

        meshes = set()
        for base, chain in self.lods.items():
            meshes.update(chain)
        meshes.update(o for o in self.source_objects if o.type == "MESH")

        # Sectors, portals and occluders are hulls. Whatever is in their
        # material slots is Blender's business, not the file's.
        ignored = sorted(obj.name for obj in meshes
                         if _int_prop(obj, "ls3d_frame_type")
                         in _MATERIALLESS_FRAME_TYPES
                         and any(slot.material for slot in obj.material_slots))
        meshes = {obj for obj in meshes
                  if _int_prop(obj, "ls3d_frame_type")
                  not in _MATERIALLESS_FRAME_TYPES}

        for obj in meshes:
            for slot in obj.material_slots:
                take(slot.material)
        for obj in self.source_objects:
            for _position, material in glow_entries(obj):
                take(material)
            # A projector has no mesh and so no material slot, but it names a
            # material all the same and the file stores it as an index into the
            # same table.
            if (_int_prop(obj, "ls3d_frame_type") == C.FRAME_VISUAL
                    and _int_prop(obj, "visual_type") == C.VISUAL_PROJECTOR):
                take(obj.ls3d_projector_material)

        def sort_key(material):
            match = _RESERVED_RE.match(material.name)
            if match:
                return (0, int(match.group(1)), "")
            return (1, 0, material.name)

        collected.sort(key=sort_key)
        self.materials = collected
        self.material_index = {m.name: i + 1 for i, m in enumerate(collected)}
        self.report.info(f"Materials: {len(collected)}")
        if ignored:
            listed = ", ".join(f"'{name}'" for name in ignored[:4])
            if len(ignored) > 4:
                listed += f" and {len(ignored) - 4} more"
            self.report.warn(
                f"{len(ignored)} sector, portal or occluder mesh(es) have a "
                f"material: {listed}. Those are hulls, so their materials were "
                f"left out of the file.",
                fix="Clear the material slots on sector, portal and occluder "
                    "meshes - the 4DS Material Properties panel has a button "
                    "for it, Clear Material Slots.")

    def _warn_unchecked_textures(self):
        """The textures nothing could be checked for, with no folder to look in."""
        names = getattr(self, "unchecked_textures", [])
        if not names:
            return
        listed = ", ".join(names[:5])
        if len(names) > 5:
            listed += f" and {len(names) - 5} more"
        self.report.warn(
            f"{len(names)} texture(s) are not at the place their image points "
            f"to, and no texture folder is set in the add-on's preferences to "
            f"look for them in: {listed}. Their size and format could not be "
            f"checked. The game loads a texture only from its maps folder, by "
            f"name.",
            fix="Set the game's maps folder as the texture folder in the "
                "add-on's preferences, so the export can find and check them.")

    def _material_id(self, material):
        if material is None:
            return 0
        return self.material_index.get(material.name, 0)

    def _build_material(self, mat):
        flags = mat.ls3d_material_flags & 0xFFFFFFFF
        material = Material(
            flags=flags,
            ambient=tuple(mat.ls3d_ambient_color),
            diffuse=tuple(mat.ls3d_diffuse_color),
            emission=tuple(mat.ls3d_emission_color),
            opacity=mat.ls3d_opacity,
            env_amount=mat.ls3d_env_amount,
            env_texture=texture_filename(mat.ls3d_env_tex),
            diffuse_texture=texture_filename(mat.ls3d_diffuse_tex),
            alpha_texture=texture_filename(mat.ls3d_alpha_tex),
            anim_frames=mat.ls3d_anim_frames,
            anim_period=mat.ls3d_anim_period,
            anim_loop_start=mat.ls3d_anim_loop_start,
            env_anim_frames=mat.ls3d_env_anim_frames,
            env_anim_period=mat.ls3d_env_anim_period,
            env_anim_loop_start=mat.ls3d_env_anim_loop_start,
        )
        for kind, name in (("Diffuse", material.diffuse_texture),
                           ("Alpha", material.alpha_texture),
                           ("Environment", material.env_texture)):
            validate_text_length(
                f"{kind} texture name on material '{mat.name}'", name,
                self.fail)

        # The frame counter that names the files is only two digits wide, so a
        # count past 100 asks the game for names it cannot spell - it writes
        # three digits over the two and the dot, and the frame fails to load.
        if material.anim_frames > C.MAX_ANIM_FRAMES:
            self.report.warn(
                f"Material '{mat.name}' asks for {material.anim_frames} "
                f"animation frames, but frames are numbered in two digits, so "
                f"the game can only reach {C.MAX_ANIM_FRAMES}.",
                fix=f"Use {C.MAX_ANIM_FRAMES} frames or fewer.")

        # The format only stores a texture name when its flag is set, so an
        # assigned image with the flag cleared would vanish without a word.
        if mat.ls3d_diffuse_tex and not (flags & C.MTL_DIFFUSE_ENABLE):
            self.report.warn(
                f"Material '{mat.name}' has a diffuse texture but 'Use Diffuse "
                f"Texture' is off; the texture name will not be written.",
                fix="Enable 'Use Diffuse Texture' on the material.")
        if mat.ls3d_alpha_tex and not has_alpha_texture(flags):
            if not flags & C.MTL_ALPHATEX:
                self.report.warn(
                    f"Material '{mat.name}' has an alpha texture but 'Use Alpha "
                    f"Texture' is off; the name will not be written.",
                    fix="Enable 'Use Alpha Texture' on the material.")
            else:
                # The game reads no separate alpha name for these: their
                # transparency already rides in the diffuse texture.
                vetoed = ", ".join(
                    label for bit, label in
                    ((C.MTL_ALPHA_ADDITIVE, "Alpha Additive"),
                     (C.MTL_ALPHA_COLORKEY, "Color Key"),
                     (C.MTL_ALPHA_IN_TEX, "Alpha in Texture"))
                    if flags & bit)
                self.report.warn(
                    f"Material '{mat.name}' has an alpha texture, but "
                    f"{vetoed} takes its transparency from the diffuse "
                    f"texture instead; the name will not be written.",
                    fix=f"Turn off {vetoed}, or clear the alpha texture.")
        env_blend = (flags & C.MTL_ENV_BLEND_MASK) >> C.MTL_ENV_BLEND_SHIFT
        if flags & C.MTL_ENV_ENABLE and env_blend not in C.ENV_BLENDS_DRAWN:
            self.report.warn(
                f"Material '{mat.name}' uses its environment texture with "
                f"blend {env_blend}, which the game has no blend for. It logs "
                f"an error and draws the reflection however the surface before "
                f"it was blended, so it can change from one frame to the next.",
                fix="Pick Blend by Amount, Blend by Alpha, Multiply, Multiply "
                    "Twice or Add, or turn off 'Use Environment Texture'.")
        if mat.ls3d_env_tex and not (flags & C.MTL_ENV_ENABLE):
            self.report.warn(
                f"Material '{mat.name}' has an environment texture but 'Use "
                f"Environment Texture' is off; it will not be written.",
                fix="Enable 'Use Environment Texture' on the material.")
        self._warn_texture_only_in_nodes(mat, flags)
        # What the game's own loader would make of each texture. None of this
        # can spoil the model file, so it is all reported rather than refused -
        # but a texture the loader cannot read takes the surface with it, and
        # nothing in Blender gives any sign of it.
        folder = texture_folder()
        written = {"Diffuse": bool(flags & C.MTL_DIFFUSE_ENABLE),
                   "Alpha": has_alpha_texture(flags),
                   "Environment": bool(flags & C.MTL_ENV_ENABLE)}
        for kind, image, frames in (
                ("Diffuse", mat.ls3d_diffuse_tex, material.anim_frames),
                ("Alpha", mat.ls3d_alpha_tex, 0),
                ("Environment", mat.ls3d_env_tex, material.env_anim_frames)):
            if image is None:
                continue
            label = f"{kind} texture on material '{mat.name}'"
            name = os.path.basename(image.filepath_from_user()
                                    or image.filepath or image.name).upper()
            trouble = animated_name_problem(name, frames)
            if trouble is not None:
                self.report.warn(f"{label} {trouble[0]}.", fix=trouble[1])

            path = texture_path(image, folder)
            if path is not None and written[kind]:
                self._check_texture_in_folder(mat, kind, label, name, path,
                                              folder, flags)
                self._check_same_named_texture(mat, name, path)
            if path is None:
                # The game finds a texture by its name in its own maps
                # folder, so what matters is whether the file is there.
                if image.packed_file is not None:
                    self.report.warn(
                        f"{label}: '{name}' is packed inside the .blend file. "
                        f"The game loads a texture only from its maps folder, "
                        f"by name, so it shows nothing unless {name} is "
                        f"there.",
                        fix=f"Save the image as {name} into the game's maps "
                            f"folder (Image Editor > Image > Save As), and set "
                            f"that folder as the texture folder in the add-on's "
                            f"preferences so the export can check it.")
                elif image.filepath and folder is None:
                    # Said once for them all, after the last material: a
                    # model imported with no texture folder set has every
                    # one of its images pointing nowhere, and a warning
                    # apiece buried whatever else there was to say.
                    if name not in self.unchecked_textures:
                        self.unchecked_textures.append(name)
                elif image.filepath:
                    # Pointing the image at the file would quiet this and
                    # change nothing in game, so the fix does not offer it.
                    self.report.warn(
                        f"{label}: '{name}' is not at the place the image "
                        f"points to, nor in the texture folder set in the "
                        f"add-on's preferences. The game loads a texture only "
                        f"from its maps folder, by name, so it shows nothing "
                        f"unless {name} is there.",
                        fix=f"Copy {name} into the game's maps folder.")
                elif written[kind]:
                    # Made with Image > New and never saved: there is no file
                    # anywhere, under that name or any other.
                    also = ("" if folder is not None else
                            ", and set that folder as the texture folder in "
                            "the add-on's preferences so the export can check "
                            "it")
                    self.report.warn(
                        f"{label}: '{name}' was made in Blender and never "
                        f"saved, so there is no file for the game to load. "
                        f"The game loads a texture only from its maps folder, "
                        f"by name.",
                        fix=f"Save it as {name} into the game's maps folder "
                            f"(Image Editor > Image > Save As){also}.")
                continue
            for problem, fix in texture_problems(path):
                self.report.warn(f"{label}: '{name}' {problem}.", fix=fix)

        return material

    def _warn_texture_only_in_nodes(self, mat, flags):
        """A material that shows a texture only through Blender's own nodes.

        The export reads the material's 4DS textures and nothing else, so a
        material made with Blender's New button, or brought in from another
        format, can look textured in the viewport and reach the game without.
        """
        if mat.ls3d_diffuse_tex is not None:
            return
        shown = node_image(mat)
        if shown is None:
            return
        shown_name = (os.path.basename(shown.filepath_from_user()
                                       or shown.filepath) or shown.name)
        switch = ("" if flags & C.MTL_DIFFUSE_ENABLE else
                  " and switch on Use Diffuse Texture")
        if os.path.splitext(shown_name)[1].lower() in C.TEXTURE_EXTENSIONS:
            fix = (f"Pick {shown_name} as Diffuse Texture in the 4DS Material "
                   f"Properties panel{switch}.")
        else:
            # The slot takes only the kinds of file the game reads.
            fix = (f"Save {shown_name} as a BMP or TGA file (Image Editor > "
                   f"Image > Save As), then pick that as Diffuse Texture in "
                   f"the 4DS Material Properties panel{switch}.")
        self.report.warn(
            f"Material '{mat.name}' shows the image '{shown_name}' through "
            f"Blender's own nodes, but its 4DS Diffuse Texture is empty, so the "
            f"game draws it without a texture.", fix=fix)

    def _check_texture_in_folder(self, mat, kind, label, name, path, folder,
                                 flags):
        """A texture found somewhere the game will not look, or a stale copy.

        Only said with a texture folder to look in, and only for a texture
        whose name the file carries.
        """
        if folder is None:
            return
        found = in_texture_folder(name, folder)
        if found is None:
            self.report.warn(
                f"{label}: '{name}' is not in the texture folder set in the "
                f"add-on's preferences. The game loads a texture only from its "
                f"maps folder, by name, so it shows nothing until {name} is "
                f"copied there.",
                fix=f"Copy {name} into the game's maps folder.")
            return
        if kind == "Alpha":
            # Its copies are made together with the diffuse texture's and
            # carry both names, so they are looked for there.
            return
        if kind == "Diffuse" and flags & C.MTL_ALPHA_ENABLE:
            # The game keeps such a texture's own pixels, and so never reads
            # a converted copy of it.
            return
        alpha_path = None
        if kind == "Diffuse" and has_alpha_texture(flags) and mat.ls3d_alpha_tex:
            alpha_path = in_texture_folder(
                texture_filename(mat.ls3d_alpha_tex), folder)
        stale = presaved_copies(found, alpha_path)
        if not stale:
            return
        copies = _listed(stale)
        many = len(stale) > 1
        self.report.warn(
            f"{label}: '{name}' has changed since the game saved a converted "
            f"copy of it in the maps folder ({copies}). The game loads "
            f"{'those copies' if many else 'that copy'} instead of {name} as "
            f"long as the size is the same, so the change does not show.",
            fix=f"Delete {copies} from the maps folder; the game makes "
                f"{'new ones' if many else 'a new one'} from {name} the next "
                f"time it loads it.")

    def _check_same_named_texture(self, mat, name, path):
        """Two different files that go into the model under the same name.

        Only the name is written, and the game loads one file of that name from
        its maps folder for every material that names it.
        """
        seen = self.__dict__.setdefault("_texture_files", {})
        first = seen.setdefault(name, (path, mat.name))
        other_path, other_material = first
        if os.path.normcase(os.path.abspath(other_path)) == os.path.normcase(
                os.path.abspath(path)):
            return
        warned = self.__dict__.setdefault("_texture_clashes", set())
        if (name, path) in warned:
            return
        try:
            if filecmp.cmp(other_path, path, shallow=False):
                return
        except OSError:
            return
        warned.add((name, path))
        folders = [os.path.basename(os.path.dirname(p))
                   for p in (other_path, path)]
        where = (f" (one in '{folders[0]}', one in '{folders[1]}')"
                 if folders[0] != folders[1] else "")
        who = (f"Material '{mat.name}' uses" if other_material == mat.name
               else f"Materials '{other_material}' and '{mat.name}' use")
        self.report.warn(
            f"{who} two different images that are both called {name}{where}. "
            f"The game finds a texture by its name in its maps folder, so "
            f"both show the same picture.",
            fix="Rename one of the files, pick it again in its material, and "
                "copy it into the maps folder.")
