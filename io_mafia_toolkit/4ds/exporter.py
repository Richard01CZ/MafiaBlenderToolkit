"""Build a 4DS document from the current Blender scene and write it out.

The export is a two-phase operation on purpose:

1. **Build** the complete :class:`~io_mafia_toolkit.format.Document` in memory,
   validating as it goes.
2. **Write** it, in one atomic replace.

Nothing touches the destination path until phase 1 has finished without errors.
The previous design opened the target file with ``"wb"`` up front and validated
while writing, so any validation failure truncated a working model to a partial
file while the UI reported only that the export had failed.
"""


import re

import bpy
from mathutils import Quaternion, Vector

from ..common import constants as C
from ..common import describe
from .codec import Document, write_file
from .codec.document import current_filetime
from .codec.types import Frame
from .export_frames import FramesMixin
from .joint_space import (edit_rest, is_posed, mesh_frame_channels,
                          pose_rest,
                          skinned_meshes_of)
from .export_materials import MaterialsMixin
from .export_payloads import PayloadsMixin
from .export_util import ExportError
from .validation import (validate_armature, validate_influence_boxes,
                         validate_text_length)

#: The number Blender puts after a name to keep a copy's apart: 'lamp.001'.
_BLENDER_NUMBER = re.compile(r"\.\d{3}$")

#: The file counts its materials and its frames in two bytes each, and a
#: frame names its parent by number in two bytes as well.
MAX_MATERIALS = 0xFFFF
MAX_FRAMES = 0xFFFF


class _Silent:
    """A report that hears everything and says nothing.

    Planning runs the export's own ordering, which reports as it goes - and a
    viewport redraw is no place for any of it.
    """

    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


def plan_instances(objects=None):
    """``{copy: master}`` for every frame the export would write as an instance.

    Runs the export's own planning - the LOD chains, then the frame order,
    including the move that puts the object with the most LOD levels first in
    its group - and nothing after it, so no geometry is built and nothing is
    written. The first user of a mesh owns it; a later one with no LOD levels of
    its own becomes a copy of it, and one that has levels of its own is written
    in full.

    A model imported from a file and one built by hand get the same answer,
    because nothing recorded at import time is consulted: this is the question
    the export asks, asked early.
    """
    if objects is None:
        objects = list(bpy.context.scene.objects)
    planner = Exporter(objects, _Silent())
    planner._collect_lods()
    planner._order_frames()

    owners = {}
    copies = {}
    for obj in planner.frame_order:
        if (isinstance(obj, tuple) or obj.type != "MESH"
                or not planner._is_instanceable(obj)):
            continue
        chain = planner.lods.get(obj, [obj])
        key = chain[0].data
        master = owners.get(key)
        if master is None:
            owners[key] = obj
        elif len(chain) == 1:
            copies[obj] = master
    return copies


class Exporter(MaterialsMixin, FramesMixin, PayloadsMixin):
    def __init__(self, objects, report):
        self.report = report
        self.source_objects = list(objects)
        self.materials = []                 # ordered Blender materials
        self.material_index = {}            # Blender material -> 1-based id
        self.lods = {}                      # base Object -> [Object per LOD]
        self.frame_ids = {}                 # Object or (armature, bone) -> id
        self.ordered = []                   # exported objects, in scene order
        self.frame_order = []               # objects and (armature, bone) in write order
        self._candidate_set = set()
        self.joint_maps = {}                # armature -> {bone name: 1-based}
        self.instance_sources = {}          # mesh chain -> frame id that owns it
        self.errors = []
        self._joint_spaces = {}             # armature -> JointSpace
        self._influence_lists = {}          # armature -> {bone: box in joint space}
        self.rest = {}                      # armature -> {bone: (head, tail, roll)}
        self.posed = set()                  # the armatures written as posed
        self._posed_matrices = {}           # armature -> {bone: where posed}
        self.animated_now = None            # tracks counted before the
        #                                     animation was taken off
        self.animated_in_scene = None       # the same, over the whole scene
        self.animated_armatures = set()     # armatures whose animation the
        #                                     export took off
        self.drawn_bones = {}               # armature -> {bone: where Blender
        #                                     draws it, constraints and all}

    # ── entry point ───────────────────────────────────────────────────────────
    def build(self):
        """Assemble the document. Raises :class:`ExportError` on any problem."""
        self._read_bones()
        self._collect_lods()
        self._collect_materials()
        self._order_frames()
        self._assign_frame_ids()
        self._check_counts()
        self._raise_if_errors()

        doc = Document(version=C.VERSION_MAFIA, timestamp=current_filetime())

        self.report.stage("Materials")
        self.report.span(5, 20)
        total = len(self.materials)
        self.unchecked_textures = []
        for index, source in enumerate(self.materials, start=1):
            built = self._build_material(source)
            self.report.item("Mat", index, total, describe.material_line(
                source.name, built.flags,
                (built.diffuse_texture, built.alpha_texture,
                 built.env_texture)))
            doc.materials.append(built)
        self._warn_unchecked_textures()
        scene = bpy.context.scene
        doc.animated_object_count = scene.ls3d_animated_object_count
        self._check_animated_count(scene)

        self._validate_armatures()

        self.report.stage("Frames")
        self.report.span(20, 85)
        total = len(self.frame_order)
        for index, entry in enumerate(self.frame_order, start=1):
            frame = self._build_frame(entry)
            self.report.item("Frame", index, total,
                             f"'{frame.name}' " + describe.frame_kind(
                                 frame.frame_type, frame.visual_type))
            doc.frames.append(frame)

        self._validate_names(doc)
        self._raise_if_errors()
        return doc

    def _read_bones(self):
        """Every exported armature's bones exactly, before anything reads them.

        A posed skeleton is written as it is posed: the model is what is on
        screen, so posing a joint moves it in the file, and the skinned mesh
        goes out bent the same way. Its influence boxes ride along - a box is
        kept in its joint's own space, so it is wherever its joint is.

        A skeleton nobody has posed is read in Edit Mode instead. A bone's roll
        is only kept exactly there, and a joint's values are only the ones that
        give back the same bone if they are read from it exactly. Done first,
        because switching an armature in and out of Edit Mode rebuilds its
        bones.
        """
        for armature in (o for o in self.source_objects if o.type == "ARMATURE"):
            if is_posed(armature):
                rest = pose_rest(armature)
                if rest is not None:
                    self.rest[armature] = rest
                    self.posed.add(armature)
                    self.report.info(
                        f"Armature '{armature.name}' is posed, so the model is "
                        f"written as it is posed.")
                    self._warn_about_animation(armature)
                    self._warn_about_posed_scale(armature)
                    continue
            rest = edit_rest(armature)
            if rest is None:
                self.report.warn(
                    f"Armature '{armature.name}' could not be read in Edit Mode, "
                    f"so its joints are written as near as its bones give them "
                    f"and may shift a rounding step on the next import.",
                    fix="Make the armature visible and export from Object Mode.")
                continue
            self.rest[armature] = rest

    def _warn_about_animation(self, armature):
        """Say what a pose does to the animations that go with the model.

        An animation's keys are measured against where the bones rest, not
        against the pose the model was written from. Write a model from a pose
        and the two no longer agree: in game the animation would carry the
        model from its own rest, not from the pose that was exported.
        """
        # The export has already taken the animation off by now, to see the
        # model at rest, so what it took counts as well as what is still on.
        animation = armature.animation_data
        keyed = (armature in self.animated_armatures
                 or animation is not None
                 and (animation.action is not None
                      or len(animation.nla_tracks) > 0))
        if not keyed:
            return
        self.report.warn(
            f"Armature '{armature.name}' is posed and carries animation. The "
            f"model is written from the pose, while an animation's keys are "
            f"measured from where the bones rest, so the two will not line up "
            f"in game.",
            fix="Clear the pose before exporting the model, or apply it as the "
                "rest pose so the bones and the keys agree.")

    def _check_counts(self):
        """Refuse a model with more materials or frames than the file counts.

        Both counts are two bytes, and so is the number a frame names its
        parent by: past them a count would wrap round, and the game would read
        a different model from the one written.
        """
        if len(self.materials) > MAX_MATERIALS:
            self.fail(f"The model has {len(self.materials):,} materials, and a "
                      f"model holds at most {MAX_MATERIALS:,}.",
                      fix="Join materials that look the same, and delete "
                          "unused materials named 4ds_material_N, which are "
                          "always written.")
        if len(self.frame_order) > MAX_FRAMES:
            self.fail(f"The model has {len(self.frame_order):,} frames, "
                      f"counting objects and joints, and a model holds at "
                      f"most {MAX_FRAMES:,}.",
                      fix="Split it into several models.")

    def _warn_about_posed_scale(self, armature):
        """Say where a pose scales a joint, which the written pose leaves out.

        A pose is written as each joint's place and turn; a joint's size is
        its Joint Scale, so a scale posed on a bone goes nowhere - while the
        skinned mesh, read in the pose, comes out scaled by it.
        """
        scaled = [(bone.name, tuple(bone.scale))
                  for bone in armature.pose.bones
                  if any(abs(value - 1.0) > 1e-6 for value in bone.scale)]
        if not scaled:
            return
        listed = [f"'{name}' ({', '.join(f'{v:.3g}' for v in scale)})"
                  for name, scale in scaled]
        shown = (", ".join(listed[:5]) + f" and {len(listed) - 5} more"
                 if len(listed) > 5 else
                 " and ".join([", ".join(listed[:-1]), listed[-1]])
                 if len(listed) > 1 else listed[0])
        self.report.warn(
            f"Armature '{armature.name}' is posed with a scale on {shown}. A "
            f"pose is written as each joint's place and turn, not its scale, "
            f"so {'that joint goes' if len(scaled) == 1 else 'those joints go'}"
            f" out at the scale in {'its' if len(scaled) == 1 else 'their'} "
            f"Joint Scale field.",
            fix="Clear the scale in Pose Mode (Alt+S), and set the scale you "
                "want in the Joint Scale box of the 4DS Object Properties "
                "panel, with the joint selected.")

    def _validate_names(self, doc):
        """Frame names and user props against the format's length byte.

        Run over the finished document so it covers every frame however it was
        built, and during the build rather than the write so Check 4DS Scene
        catches it too.
        """
        for frame in doc.frames:
            shown = frame.name[:40]
            validate_text_length(f"Frame name '{shown}'", frame.name, self.fail)
            validate_text_length(f"User props on frame '{shown}'",
                                 frame.user_props, self.fail)
        self._warn_about_shared_names(doc)
        self._warn_about_numbered_names(doc)

    def _warn_about_shared_names(self, doc):
        """Say where two frames would go out under one name.

        Blender keeps object names apart, but lets a joint share its name
        with an object, or with a joint of another armature. The game finds
        frames by name - for animations, weapons, shots, links and scripts -
        so only one of them can be found. None of the game's own models has
        two frames of one name.
        """
        holders = {}
        for entry, frame in zip(self.frame_order, doc.frames):
            holders.setdefault(frame.name, []).append(entry)
        clashes = {name: entries for name, entries in holders.items()
                   if len(entries) > 1}
        if not clashes:
            return
        crossed = []            # (name, joint entry, object)
        rigs = {}               # name -> armatures with a joint of that name
        for name, entries in clashes.items():
            joints = [entry for entry in entries if isinstance(entry, tuple)]
            objects = [entry for entry in entries
                       if not isinstance(entry, tuple)]
            if joints and objects:
                crossed.append((name, joints[0], objects[0]))
            if len(joints) > 1:
                rigs[name] = [armature for armature, _bone in joints]
            if len(objects) > 1 or not joints:
                self.report.warn(
                    f"{len(entries)} frames would be called '{name}'. The "
                    f"game finds frames by name, so only one of them can be "
                    f"found.",
                    fix="Rename all of them but one.")
        if crossed:
            name, (armature, _bone), obj = crossed[0]
            more = (f" The same goes for {len(crossed) - 1} other name(s): "
                    + ", ".join(f"'{other}'" for other, _j, _o in crossed[1:5])
                    + (" and more" if len(crossed) > 5 else "") + "."
                    if len(crossed) > 1 else "")
            self.report.warn(
                f"Two frames would be called '{name}': the joint '{name}' of "
                f"'{armature.name}' and the object '{obj.name}'. The game "
                f"finds frames by name - for animations, weapons and shots - "
                f"so only one of them can be found.{more}",
                fix="Rename the object; the joint's name is the one the game "
                    "looks for.")
        if rigs:
            armatures = []
            for owners in rigs.values():
                for armature in owners:
                    if armature not in armatures:
                        armatures.append(armature)
            names = list(rigs)
            listed = ", ".join(f"'{name}'" for name in names[:4])
            if len(names) > 4:
                listed += f" and {len(names) - 4} more"
            owners = ", ".join(f"'{a.name}'" for a in armatures[:-1])
            owners += f" and '{armatures[-1].name}'"
            self.report.warn(
                f"{owners} have joints of the same names ({listed}). The game "
                f"finds frames by name - for animations, weapons and shots - "
                f"so only one of each can be found.",
                fix="A model holds one character: write each character to a "
                    "file of its own (Selected Objects Only), or rename the "
                    "joints of the one that is not a person.")

    def _warn_about_numbered_names(self, doc):
        """Say where a frame keeps the number Blender adds to a copy's name.

        A copied object is called 'lamp.001', and goes out under that name -
        while an animation, a mission or a script that means the lamp asks
        for 'lamp'. None of the game's own frames ends that way.
        """
        numbered = [frame.name for frame in doc.frames
                    if _BLENDER_NUMBER.search(frame.name)]
        if not numbered:
            return
        first = numbered[0]
        plain = _BLENDER_NUMBER.sub("", first)
        number = first[len(plain):]
        if len(numbered) == 1:
            self.report.warn(
                f"'{first}' ends in '{number}', the number Blender adds to "
                f"keep two names apart, and it is written with it. The game "
                f"finds frames by name, so an animation or mission entry for "
                f"'{plain}' will not reach it.",
                fix="Rename it to the name the game should know it by.")
            return
        listed = ", ".join(f"'{name}'" for name in numbered[:4])
        if len(numbered) > 4:
            listed += f" and {len(numbered) - 4} more"
        self.report.warn(
            f"{len(numbered)} frames end in a number Blender adds to keep two "
            f"names apart ({listed}), and are written with it. The game finds "
            f"frames by name, so an animation or mission entry for '{plain}' "
            f"will not reach '{first}'.",
            fix="Rename each to the name the game should know it by.")

    def _check_animated_count(self, scene):
        """The count the model carries against the animation the scene holds.

        The game reads this number to know there is a .5ds beside the model,
        and in every animated model it ships the number is exactly the track
        count of that animation. Nothing is said about a scene with no
        animation in it - a count left over from somewhere is the model's
        business, not this export's.
        """
        from ..packages import module
        anim_io = module("5ds.io")

        # Counted over what is being exported rather than the whole scene, so
        # a model written with Selected Objects Only is measured against the
        # animation it would actually go out with - and counted before the
        # export took that animation off, or there would be nothing left to
        # count and a model full of movement would go out saying it has none.
        animated = (self.animated_now if self.animated_now is not None
                    else anim_io.count_animated_objects(scene,
                                                        self.source_objects))
        if not animated or animated == scene.ls3d_animated_object_count:
            return
        typed = scene.ls3d_animated_object_count
        are = "is" if animated == 1 else "are"
        set_it = f"Set Animated Objects to {animated} in the 4DS Model tab"
        if scene.ls3d_animated_count_pinned:
            # A count typed by hand stays as typed: leaving it does not bring
            # it back in step with the scene. The pin hands it back to the
            # scene, whose count only ever goes up and takes in everything
            # keyed there, so it is offered only where that comes out at
            # what is being exported. Counted, like the rest, before the
            # export took the animation off.
            in_scene = (self.animated_in_scene
                        if self.animated_in_scene is not None
                        else anim_io.count_animated_objects(scene))
            follows = max(typed, in_scene)
            self.report.warn(
                f"The model says it has {typed} animated object(s), a number "
                f"typed by hand, but {animated} of the things being exported "
                f"{are} animated."
                + (" With 0 the game does not open a .5ds beside the model, "
                   "so this animation never plays with it." if not typed
                   else ""),
                fix=set_it
                    + (", or press the pin beside it (Follow The Scene) to "
                       "let the scene count it again." if follows == animated
                       else ".")
                    + (" Keep 0 only if the game is not meant to play a .5ds "
                       "of this model's name." if not typed else ""))
            return
        # Not typed by hand, the count still only goes up with the scene, so
        # one above what is exported stays there until it is set.
        self.report.warn(
            f"The model says it has {typed} animated object(s), but "
            f"{animated} of the things being exported {are} animated.",
            fix=f"{set_it}.")

    def _validate_armatures(self):
        """Mesh frame and skinned-mesh rules, once per armature."""
        for armature in (o for o in self.ordered if o.type == "ARMATURE"):
            # Binding is by parent *or* Armature modifier, matching what the
            # rest of the exporter accepts - requiring a parent here would
            # reject a mesh bound the modifier way, which exports fine. Only
            # a mesh being written counts: one left out of a selection, or
            # kept outside the scene, is not this armature's frame.
            skinned = skinned_meshes_of(armature, self.ordered)
            if self._hangs_from_own_body(armature, skinned):
                continue
            if skinned:
                if (self._parent_entry(armature) is not None
                        and not self._sits_on_parent(armature)):
                    continue
                validate_armature(armature, skinned, self.fail,
                                  self.report.warn)
            else:
                validate_armature(
                    armature, skinned, self.fail, self.report.warn,
                    standing=self._local_transform(armature),
                    hangs_from=self._joints_hang_from(armature),
                    bodies=self._bodies_left_out(armature),
                    rigid=[obj for obj in self.ordered
                           if obj.type == "MESH" and not self._is_skin_mesh(obj)
                           and any(modifier.type == "ARMATURE"
                                   and modifier.object is armature
                                   for modifier in obj.modifiers)])
            validate_influence_boxes(armature, skinned, self.fail,
                                     self.report.warn)

    def _hangs_from_own_body(self, armature, skinned):
        """Refuse an armature parented to the very mesh it bends.

        The body's frame is where the armature stands, so the armature
        cannot also hang from that body: each would be placed by the other.
        True when it was refused.
        """
        parent = armature.parent
        if parent is None or parent not in skinned:
            return False
        self.fail(f"Armature '{armature.name}' is parented to '{parent.name}', "
                  f"the mesh it bends. The body's frame is where the armature "
                  f"stands, so the armature cannot hang from its own mesh.",
                  fix=f"Select '{armature.name}' and press Alt+P > Clear and "
                      f"Keep Transformation. '{parent.name}' may then be "
                      f"parented to the armature (Ctrl+P > Object (Keep "
                      f"Transform)) or stay unparented: its Armature modifier "
                      f"is what binds it.")
        return True

    def _joints_hang_from(self, armature):
        """The name of the frame a skeleton with no skinned mesh hangs its
        joints from, or ``None`` for the model's origin."""
        entry = self._parent_entry(armature)
        if entry is None:
            return None
        if isinstance(entry, tuple):
            return entry[1]
        return entry.name

    def _bodies_left_out(self, armature):
        """``(mesh, in this scene, its collections)`` for every skinned mesh
        bound to *armature* that this export does not write."""
        scene = bpy.context.scene.objects
        return [(obj, obj.name in scene,
                 [collection.name for collection in obj.users_collection])
                for obj in skinned_meshes_of(armature, bpy.data.objects)
                if obj not in self._candidate_set]

    def _sits_on_parent(self, armature):
        """An armature hung on a frame has to stand on it as its mesh frame
        says, or say so.

        Where it stands against that frame is its mesh frame, kept in its
        Delta Transform; the parent compensation Blender adds on top has to
        leave it there, as the import hangs one on the joint a mesh hangs
        from.
        """
        location, rotation, scale = self._local_transform(armature)
        want_location, want_rotation, want_scale = mesh_frame_channels(armature)
        turned = (Quaternion(want_rotation).normalized().rotation_difference(
            rotation.normalized()).angle if rotation.magnitude else 3.2)
        turned = min(turned, 2.0 * 3.141592653589793 - turned)
        if ((location - Vector(want_location)).length <= PARENT_TOLERANCE
                and turned <= PARENT_TOLERANCE
                and (scale - Vector(want_scale)).length <= PARENT_TOLERANCE):
            return True
        on_joint = armature.parent_type == "BONE" and armature.parent_bone
        holder = armature.parent_bone if on_joint else armature.parent.name
        self.fail(f"Armature '{armature.name}' hangs from '{holder}' but does "
                  f"not stand on it where its mesh frame says: something has "
                  f"moved it off.",
                  fix=f"Clear the armature's transform (Object > Clear > "
                      f"Location, Rotation and Scale), and hang it on "
                      + (f"the joint '{holder}'" if on_joint else f"'{holder}'")
                      + " again with the parent's own transform kept.")
        return False

    def fail(self, message, fix=None):
        self.errors.append(message)
        self.report.error(message, fix=fix)

    def _raise_if_errors(self):
        if self.errors:
            raise ExportError(f"{len(self.errors)} problem(s) blocked the export")

# ── evaluation helpers ────────────────────────────────────────────────────────
#: How far an armature hung on a frame may sit off it and still sit on it:
#: the parent compensation is a 32-bit matrix, so it lands a rounding step off.
PARENT_TOLERANCE = 1.0e-5


class neutralised_animation:
    """Take animation off so the export sees the model at rest.

    4DS stores rest transforms. A loaded 5DS animation keys pose bones and
    objects' own channels, and those hold whatever frame is showing, so every
    animation in the scene is taken off for the length of the export and
    what it keyed goes back to rest - a pose bone to its bone, an object to
    where its Delta Transform stands it. It all goes back on afterwards.

    A skeleton somebody has posed by hand, on bones the animation does not
    key, is left alone: that pose is the model, and its mesh has to come out
    bent the way the pose bends it.

    An object that keeps no place in its Delta Transform has none to go back
    to, and is written standing where the viewport shows it at the moment of
    the export. That is said rather than done quietly: it is the one case
    where what is written depends on where the timeline is sitting. Said only
    of what is being exported, though it is done to the whole scene - a frame
    left out of a selection still has to stand where it stands, since the ones
    being written may hang from it.
    """

    def __init__(self, objects, report=None):
        self.objects = objects
        self.report = report
        self._written = {obj.name for obj in objects or ()}
        self._poses = {}
        self._taken = {}
        #: Every bone of a skeleton with a constraint on it and something hung
        #: from its bones, where Blender draws it with the animation off but
        #: the constraints still on - read before the skeleton is put to rest.
        self.drawn_bones = {}

    def __enter__(self):
        from ..packages import module
        anim_io = module("5ds.io")
        scene = bpy.context.scene
        #: How many tracks the scene would write, read while the animation is
        #: still on - once it is off there is nothing left to count.
        self.animated = anim_io.count_animated_objects(scene, self.objects)
        self.in_scene = anim_io.count_animated_objects(scene)
        for obj in scene.objects:
            kept = anim_io.take_off_animation(obj)
            if kept is None:
                continue
            self._taken[obj] = kept
            if (kept.get("stands_where_it_is") and self.report is not None
                    and obj.name in self._written):
                self.report.info(
                    f"'{obj.name}' is animated on its own place, turn or size "
                    f"and keeps none of it in its Delta Transform, so the "
                    f"model takes it where it stands at frame "
                    f"{scene.frame_current}.")
        self._read_drawn_bones(scene)
        for obj in scene.objects:
            if obj.type == "ARMATURE" and not is_posed(obj):
                self._poses[obj] = obj.data.pose_position
                obj.data.pose_position = "REST"
        if self._poses or self._taken:
            bpy.context.view_layer.update()
        return self

    def _read_drawn_bones(self, scene):
        """Keep where Blender draws the bones that a constraint turns.

        A constraint on a bone - the Track To a target link is shown by, most
        often - turns it in Blender, but the joint is written as it rests, so
        the skeleton is put to rest for the export and the turn is gone by the
        time anything is measured. What hangs from such a bone was put in
        place against the bone as it was drawn, turn and all, so that is kept
        here first, with the animation already off.
        """
        hung_on = {obj.parent for obj in scene.objects
                   if obj.parent is not None and obj.parent_type == "BONE"}
        aimed = [obj for obj in hung_on
                 if obj.type == "ARMATURE" and obj.pose is not None
                 and any(bone.constraints for bone in obj.pose.bones)]
        if not aimed:
            return
        bpy.context.view_layer.update()
        for armature in aimed:
            self.drawn_bones[armature] = {
                bone.name: bone.matrix.copy() for bone in armature.pose.bones}

    def armatures_taken(self):
        """The armatures whose animation was taken off for the export."""
        return {obj for obj in self._taken if obj.type == "ARMATURE"}

    def __exit__(self, exc_type, exc, tb):
        from ..packages import module
        anim_io = module("5ds.io")
        for obj, pose in self._poses.items():
            obj.data.pose_position = pose
        for obj, kept in self._taken.items():
            anim_io.put_back_animation(obj, kept)
        if self._poses or self._taken:
            scene = bpy.context.scene
            scene.frame_set(scene.frame_current)
        return False


def check_4ds(objects, report):
    """Run every export check without writing anything.

    The same build the exporter does, stopped just before the file is written,
    so a problem can be found while you are still working on the model rather
    than at the moment you try to ship it.
    """
    exporter = Exporter(objects, report)
    report.span(0, 100)
    with neutralised_animation(objects, report) as suspended:
        exporter.animated_now = suspended.animated
        exporter.animated_in_scene = suspended.in_scene
        exporter.animated_armatures = suspended.armatures_taken()
        exporter.drawn_bones = suspended.drawn_bones
        return exporter.build()


def export_4ds(filepath, objects, report):
    """Build and write a 4DS file. Nothing is written unless the build succeeds."""
    exporter = Exporter(objects, report)
    report.span(0, 85)
    with neutralised_animation(objects, report) as suspended:
        exporter.animated_now = suspended.animated
        exporter.animated_in_scene = suspended.in_scene
        exporter.animated_armatures = suspended.armatures_taken()
        exporter.drawn_bones = suspended.drawn_bones
        document = exporter.build()

    def on_truncate(context, original, kept):
        report.warn(f"{context} is longer than {kept} bytes and was truncated.")

    report.span(85, 100)
    report.stage("Writing")
    size = write_file(document, filepath, on_truncate=on_truncate)
    report.info(f"Wrote {size} bytes")
    return document
