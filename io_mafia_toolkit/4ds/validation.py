"""Pre-export validation of skinning weights.

The engine's skin format is far more restrictive than Blender's. Each vertex
belongs to exactly one bone, optionally blended with that bone's *direct parent*
by a single weight. There is no room for a third influence and no way to express
a blend between two unrelated bones, so a mesh that breaks those rules cannot be
represented at all — the export would silently pick one bone and drop the rest.

Violations are reported as errors by default. The two addon preferences turn the
common ones into automatic corrections instead, which is what you want when
importing a mesh weighted in another tool.
"""

import re
import math
import os
import struct

from mathutils import Quaternion, Vector

from ..common import constants as C
from . import influence
from .codec.material import has_diffuse_texture
from .joint_space import (JointSpace, find_armature, mesh_frame_channels,
                          object_channels, own_channels_at_rest, share_group,
                          shares_of)

#: Weights at or below this are treated as unassigned.
EPSILON = 1e-10
#: How far a weight total may stray from 1.0 before it counts as wrong.
WEIGHT_TOLERANCE = 1e-6
#: The format stores one bone plus an optional parent blend.
MAX_INFLUENCES = 2


#: How far a character's mesh frame may sit from Tommy's before the game's
#: animations would visibly carry the body off. The game's own characters sit
#: within 6 cm of it.
MESH_FRAME_DRIFT = 0.1
#: The joints of Tommy's skeleton the character animations turn, which make a
#: skeleton a character's.
CHARACTER_JOINTS = ("back1", "l_thigh", "r_thigh")
#: The joints the game looks up by name on a person: to test where a shot
#: hits, to turn the head, to place the feet and to hold a weapon. The shot
#: test reads each one's place without checking that it was found. Every
#: person the game ships has all of them.
PERSON_JOINTS = ("back1", "back3", "neck",
                 "l_thigh", "l_shin", "l_foot", "l_arm", "l_elbow", "l_hand",
                 "r_thigh", "r_shin", "r_foot", "r_arm", "r_elbow", "r_hand")

#: A morph keeps its target count - the basis included - and its group count
#: in one byte each.
MAX_MORPH_TARGETS = 0xFF
MAX_MORPH_GROUPS = 0xFF


#: What to do about any of the three weight rules, in one place: one button
#: puts all three right, in the one order that works. How it does that is the
#: button's own tooltip; said here once per rule, it filled the report.
FIX_WEIGHTS_FIX = "Press Fix Weights in the 4DS Model tab."


class _WeightSetting:
    """How one mesh's weights are laid out, for the rules and the repairs.

    Both read the same thing, so it is read in one place: a rule that moved
    and a repair that did not would be worse than either on its own.
    """

    __slots__ = ("armature", "share", "share_name", "share_index", "inverted",
                 "mesh_frame", "parent_of", "bone_names", "group_name",
                 "group_index")

    def __init__(self, obj, armature):
        self.armature = armature
        # The mesh frame's own share counts as an influence too. The joints at
        # the top of the skeleton hang from it, and a vertex blended between
        # one of them and the mesh frame is exactly what the format's blend
        # against its parent stores. Blender shows that share through the
        # Armature modifier's Vertex Group, so that is where it is read from.
        held = share_group(obj, armature)
        self.share = held[0] if held is not None else None
        self.share_name = held[0].name if held is not None else None
        self.share_index = held[0].index if held is not None else None
        self.inverted = held[1] if held is not None else True
        self.mesh_frame = ({self.share_name} if self.share_name is not None
                           else set())
        # Every joint at the top of the skeleton hangs from the mesh frame.
        self.parent_of = {b.name: (b.parent.name if b.parent
                                   else self.share_name)
                          for b in armature.data.bones}
        self.bone_names = set(self.parent_of)
        self.group_name = {vg.index: vg.name for vg in obj.vertex_groups}
        # A share read the other way around - Invert off - cannot be set by
        # weight directly, so the repairs leave it alone.
        self.group_index = {vg.name: vg.index for vg in obj.vertex_groups
                            if vg.index != self.share_index or self.inverted}

    def influences_of(self, vertex):
        """What is on one vertex: its joints, and the mesh frame's share."""
        found = [(self.group_name[entry.group], entry.weight)
                 for entry in vertex.groups
                 if self.group_name.get(entry.group) in self.bone_names
                 and entry.weight > EPSILON]
        if not found:
            return found        # the engine binds it to the mesh frame
        if self.share_index is not None:
            weight = next((entry.weight for entry in vertex.groups
                           if entry.group == self.share_index), 0.0)
            share = weight if self.inverted else 1.0 - weight
            if share > EPSILON:
                found.append((self.share_name, share))
        return found


def validate_skin_weights(obj, report, on_error, base=None):
    """Check the bone weights on a skinned mesh, and only check them.

    ``on_error(message, fix)`` is called once for each rule the mesh breaks,
    with how many vertices break it and one of them for an example; every
    one of them is listed in the console. Said once per vertex, a single
    slip filled the report with dozens of the same message, and whatever
    had caused them was pushed out of sight. The caller decides whether
    that blocks the export. Nothing here changes the mesh: putting the
    weights right is :func:`repair_skin_weights`' job, run from the panel,
    in the scene, where it can be seen and undone.

    A vertex short of one because part of its weight sits in a vertex group
    that names no joint - one renamed, or left behind by a deleted joint -
    is put down to that group, named once: renaming it is what makes those
    vertices whole, and Fix Weights would hand the lost part to the mesh
    frame instead.

    *base* is the skinned mesh *obj* is a detail level of, where it is one:
    every level is written against its base's armature, so that is the one
    its weights are read against.
    """
    level_of = base if base is not None and base is not obj else None
    armature = find_armature(level_of if level_of is not None else obj)
    if armature is None:
        return
    # A binding that cannot be read - no Armature modifier, a Vertex Group
    # field naming nothing, a share that is also a joint's - is said once,
    # and the vertices are not gone through: every one of them would only
    # say it again. A mesh's own binding is checked before it gets here, so
    # what is said here is a detail level's, which is written from its own
    # vertex groups and refused the way its base would be.
    problem = binding_problem(obj, armature, level_of)
    if problem is not None:
        on_error(*problem)
        return

    setting = _WeightSetting(obj, armature)
    if _share_turned_round(obj, setting, on_error):
        return

    broken, lost = _weight_faults(obj, setting)
    for name, vertices in lost.items():
        index, influences, held = vertices[0]
        cause, fix = _unwritten_group(setting, name, obj)
        their = "its" if len(vertices) == 1 else "their"
        on_error(
            f"'{obj.name}': {_vertices(len(vertices), 'has', 'have')} part of "
            f"{their} weight in the vertex group '{name}', which {cause}, so "
            f"that part is not written and {their} weights do not add up to "
            f"one (vertex {index}: "
            f"{_weights_said(setting, influences, held)}).",
            fix)
        _list_vertices(report, obj, f"the vertices with weight in '{name}'",
                       setting, vertices)

    crowded = broken["crowded"]
    if crowded:
        index, influences = crowded[0]
        on_error(
            f"'{obj.name}': {_vertices(len(crowded), 'has', 'have')} more "
            f"than {MAX_INFLUENCES} joint influences, but the format allows "
            f"{MAX_INFLUENCES} - a joint, and its parent or the mesh frame "
            f"(vertex {index}: {_weights_said(setting, influences)}).",
            FIX_WEIGHTS_FIX)
        _list_vertices(report, obj, "the vertices with more than "
                       f"{MAX_INFLUENCES} influences", setting, crowded)

    unpaired = broken["unpaired"]
    if unpaired:
        index, influences = unpaired[0]
        on_error(
            f"'{obj.name}': {_vertices(len(unpaired), 'is', 'are')} weighted "
            f"to two influences that are not a direct parent-child pair, and "
            f"the format can only blend a joint with its own parent - the "
            f"mesh frame, for a joint at the top of the skeleton (vertex "
            f"{index}: {_weights_said(setting, influences)}).",
            FIX_WEIGHTS_FIX)
        _list_vertices(report, obj, "the vertices weighted to a pair that is "
                       "not a joint and its parent", setting, unpaired)

    short = broken["total"]
    if short:
        # Blender's armature scales a vertex's weights to add up before it
        # moves the vertex; the game uses them as they are, giving whatever
        # is missing to the joint's parent. So a vertex that looks right in
        # Blender would move differently in game.
        index, influences = short[0]
        totals = [sum(weight for _name, weight in each)
                  for _index, each in short]
        low, high = f"{min(totals):.2f}", f"{max(totals):.2f}"
        spread = (f"totaling {low}" if len(short) == 1 else
                  f"each totaling {low}" if low == high
                  else f"totaling from {low} to {high}")
        on_error(
            f"'{obj.name}': {_vertices(len(short), 'has', 'have')} joint "
            f"weights whose total is not 1.0 ({spread}; vertex {index}: "
            f"{_weights_said(setting, influences)}). Blender scales them to "
            f"add up; the game uses them as they are and gives whatever is "
            f"missing to the joint's parent.",
            FIX_WEIGHTS_FIX)
        _list_vertices(report, obj, "the vertices whose weights do not add "
                       "up to one", setting, short)


def _vertices(count, one, many):
    """"1 vertex has" or "42 vertices have"."""
    return f"1 vertex {one}" if count == 1 else f"{count:,} vertices {many}"


def _rule_broken(setting, influences):
    """Which weight rule a vertex with *influences* breaks, or ``None``.

    ``"crowded"`` for more influences than the format holds, ``"unpaired"``
    for two that are not a joint and its own parent, ``"total"`` for weights
    that do not add up to one - checked in that order, the order Fix Weights
    puts them right in.
    """
    if not influences:
        return None         # unweighted: the engine binds it to the mesh frame
    if len(influences) > MAX_INFLUENCES:
        return "crowded"
    if len(influences) == MAX_INFLUENCES:
        (name_a, _weight_a), (name_b, _weight_b) = influences
        if not (setting.parent_of.get(name_a) == name_b
                or setting.parent_of.get(name_b) == name_a):
            return "unpaired"
    if len(influences) == 1 and influences[0][0] in setting.mesh_frame:
        return None         # bound to the mesh frame alone, which is whole
    if abs(sum(weight for _name, weight in influences) - 1.0) > WEIGHT_TOLERANCE:
        return "total"
    return None


def _unwritten_indices(obj, setting):
    """``{group index: name}`` for the vertex groups whose paint is not
    written: those naming no joint. The group the Armature modifier keeps for
    the mesh frame and the morph regions are not among them - they are read
    for what they are."""
    regions = {group.vertex_group
               for group in getattr(obj, "ls3d_morph_groups", ())
               if group.vertex_group}
    return {group.index: group.name for group in obj.vertex_groups
            if group.name not in setting.bone_names
            and group.index != setting.share_index
            and group.name not in regions}


def _weight_faults(obj, setting):
    """Every vertex of *obj* that breaks a weight rule, sorted by its cause.

    ``(broken, lost)``. *broken* is ``{rule: [(vertex index, influences)]}``
    for the three rules (see :func:`_rule_broken`). *lost* is ``{group name:
    [(vertex index, influences, held)]}`` for the vertices whose joint
    weights fall short of one while part of their weight sits in a group
    whose paint is not written - *held*, ``[(group name, weight)]`` - put
    down to the group holding most of it: that group is what they are short
    by, and saying so explains them better than their totals do.
    """
    unwritten = _unwritten_indices(obj, setting)
    broken = {"crowded": [], "unpaired": [], "total": []}
    lost = {}
    for vertex in obj.data.vertices:
        influences = setting.influences_of(vertex)
        rule = _rule_broken(setting, influences)
        if rule is None:
            continue
        if rule == "total":
            held = [(unwritten[entry.group], entry.weight)
                    for entry in vertex.groups
                    if entry.group in unwritten and entry.weight > EPSILON]
            if held and sum(weight for _name, weight in influences) < 1.0:
                name = max(held, key=lambda pair: pair[1])[0]
                lost.setdefault(name, []).append(
                    (vertex.index, influences, held))
                continue
        broken[rule].append((vertex.index, influences))
    return broken, lost


def _weights_said(setting, influences, held=()):
    """A vertex's weights in words: "0.79 on 'l_elbow', 0.21 on 'hand_L'".

    What it keeps with the mesh frame is said as that, not as a joint.
    """
    said = []
    kept = None
    for name, weight in influences:
        if name in setting.mesh_frame:
            kept = weight
        else:
            said.append(f"{weight:.2f} on '{name}'")
    said += [f"{weight:.2f} on '{name}'" for name, weight in held]
    text = ", ".join(said)
    if kept is not None:
        text += f", with {kept:.2f} kept with the mesh frame"
    return text


def _list_vertices(report, obj, heading, setting, vertices):
    """Every vertex a weight message is about, in the console only: the
    message itself names how many, and one."""
    report.info(f"'{obj.name}': {heading}:")
    for index, influences, *held in vertices:
        report.info(f"    vertex {index}: "
                    f"{_weights_said(setting, influences, *held)}")


def _unwritten_group(setting, name, obj):
    """``(what group *name* is, the fix)`` for a group of *obj* naming no
    joint.

    A Biped's bone name says which joint it was meant for, and so, often,
    does a name like 'hand_L'. One of the game's own joint names that the
    skeleton no longer has is a joint deleted with its paint left behind,
    and no rename brings that back. A group called like the one an imported
    character keeps the body's own share in, with the Armature modifier's
    Vertex Group field cleared, is that share, let go.
    """
    joints = setting.bone_names
    hands_on = ("gives the missing part to the mesh frame"
                if setting.share is not None
                else "scales each vertex's joint weights up to one")
    if name in PERSON_JOINTS and name not in joints:
        return ("names a joint this skeleton no longer has",
                f"Put the joint '{name}' back if it was removed by mistake "
                f"(Ctrl+Z undoes it). If it is gone for good, delete the "
                f"group '{name}' as well and press Fix Weights, which "
                f"{hands_on}.")
    if setting.share is None and name == C.CHARACTER_MESH_NAME:
        return ("names no joint - it is the group an imported character "
                "keeps the body's own share in, but the Vertex Group field "
                "of the Armature modifier does not name it",
                f"Set the Vertex Group field of the Armature modifier on "
                f"'{obj.name}' to '{name}' and turn Invert on, and these "
                f"vertices are whole again.")
    if _BIPED.match(name):
        cause = ("is named like the bones of a 3ds Max Biped and names no "
                 "joint of this skeleton")
        closest = _biped_joint(name, joints)
    else:
        cause = "names no joint"
        closest = _closest_joint(name, joints)
    if closest and closest in setting.group_name.values():
        rename = (f"Merge '{name}' into '{closest}', the group of the joint "
                  f"it belongs on ({_MERGE_HOW}), then delete '{name}', and "
                  f"these vertices are whole again.")
    elif closest:
        rename = (f"Rename '{name}' to '{closest}', the joint it belongs on, "
                  f"and these vertices are whole again.")
    else:
        rename = (f"Rename '{name}' after the joint it is for, and these "
                  f"vertices are whole again.")
    return cause, (f"{rename} If that weight belongs to no joint, delete "
                   f"'{name}' and press Fix Weights, which {hands_on}.")


def _closest_joint(name, joints):
    """The joint *name* most likely means - 'l_hand' for 'hand_L' - or
    ``None`` when none comes close."""
    words = _name_words(name)
    same = [joint for joint in joints if _name_words(joint) == words]
    if len(same) == 1:
        return same[0]
    import difflib
    close = difflib.get_close_matches(name.lower(), sorted(joints), n=1,
                                      cutoff=0.8)
    return close[0] if close else None


#: How a name says which side it is on.
_SIDE_WORDS = {"l": "l", "left": "l", "r": "r", "right": "r"}


def _name_words(name):
    """The words of a name, in no order, sides spelled one way: 'hand_L',
    'hand.L', 'LeftHand' and 'l_hand' all come out the same."""
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    return frozenset(_SIDE_WORDS.get(word, word)
                     for word in re.split(r"[^a-z0-9]+", spaced.lower())
                     if word)


def _quoted(names, limit=None):
    """'a', 'b' and 'c' - with "and N more" past *limit*."""
    names = [f"'{name}'" for name in names]
    if limit is not None and len(names) > limit:
        return ", ".join(names[:limit]) + f" and {len(names) - limit} more"
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _share_turned_round(obj, setting, on_error):
    """The modifier's Vertex Group read with Invert off, against the paint.

    That way around the group holds how far each vertex follows its joints,
    and a vertex outside it stays wholly with the mesh frame. A vertex
    painted on a joint and left out of the group then follows its joint and
    the mesh frame both - every one of them over-weighted, and each said on
    its own, with a fix (Fix Weights) that refuses to work this way around.
    So the setting is named once, and the vertices are not gone through.
    True when it was.
    """
    if setting.share is None or setting.inverted:
        return False
    share = setting.share_index
    outside = 0
    holds = False
    for vertex in obj.data.vertices:
        in_share = next((entry.weight for entry in vertex.groups
                         if entry.group == share), 0.0)
        holds = holds or in_share > EPSILON
        if in_share > EPSILON:
            continue
        if any(setting.group_name.get(entry.group) in setting.bone_names
               and entry.weight > EPSILON for entry in vertex.groups):
            outside += 1
    if not outside:
        return False
    name = setting.share_name
    on_error(
        f"'{obj.name}': the Vertex Group field of its Armature modifier names "
        f"'{name}' with Invert off. That way around a vertex follows its joints "
        f"only as far as it is in '{name}', and {outside:,} vertices with "
        f"weight on a joint are not in it"
        + (" - it holds no vertices at all" if not holds else "")
        + ", so each would follow its joints and the mesh frame both.",
        f"Clear the Vertex Group field of the Armature modifier on "
        f"'{obj.name}' if no vertex should stay partly with the mesh frame. If "
        f"some should, turn Invert on and put in '{name}' how much each of "
        f"those stays with the mesh frame, the way the import sets it up.")
    return True



#: Below this a total counts as one, matching the rule's own reading, so what
#: the repair leaves behind is what the check accepts.
TOTAL_TOLERANCE = 1e-6


def weights_refusal(obj, armature):
    """Why Fix Weights must leave *obj*'s weights as they are, or ``None``.

    Asked of every mesh before any is changed, so that a refusal leaves the
    whole selection as it was rather than half of it put right.
    """
    # With the binding unread, the share would be put in the wrong group or
    # in none, and every total settled against it would be wrong.
    problem = binding_problem(obj, armature)
    if problem is not None:
        message, fix = problem
        return f"{message} {fix}"
    setting = _WeightSetting(obj, armature)
    if setting.share is not None and not setting.inverted:
        return (f"'{obj.name}' holds its share of the mesh the other way "
                f"around - the Armature modifier's Invert is off - and a weight "
                f"cannot be set that way. Turn Invert on, which is how a share "
                f"is normally kept, then try again.")
    # Weight left in a group that names no joint is what those vertices are
    # short by. Settling their totals would hand it to the mesh frame for
    # good, where renaming the group gives it back to its joint.
    _broken, lost = _weight_faults(obj, setting)
    if lost:
        name, vertices = next(iter(lost.items()))
        cause, fix = _unwritten_group(setting, name, obj)
        their = "its" if len(vertices) == 1 else "their"
        return (f"'{obj.name}': {_vertices(len(vertices), 'has', 'have')} "
                f"part of {their} weight in the vertex group '{name}', which "
                f"{cause}. {fix}")
    return None


def repair_skin_weights(obj, armature):
    """Put *obj*'s weights under the three rules the game plays them by.

    In the one order that works, because each step changes what the next has
    to work with: a vertex is cut to its two strongest influences, then a pair
    that is not a joint and its own parent is resolved to the stronger of the
    two, and the totals are settled last. Settling the totals first would be
    undone by either of the others, which is why this is one job and not
    three buttons.

    The joints keep what is painted on them wherever they can: the mesh
    frame's share becomes whatever they leave. Only where the joints alone
    come to more than one are they brought down, because then there is nothing
    for the share to be.

    ``(counts, what stopped it)`` - counts being how many vertices each step
    had to change.
    """
    counts = {"influences": 0, "pairs": 0, "totals": 0}
    refusal = weights_refusal(obj, armature)
    if refusal is not None:
        return counts, refusal
    setting = _WeightSetting(obj, armature)

    groups = obj.vertex_groups
    for vertex_index, vertex in enumerate(obj.data.vertices):
        influences = setting.influences_of(vertex)
        if not influences:
            continue        # nothing on it: the game binds it to the mesh frame

        if len(influences) > MAX_INFLUENCES:
            influences = _keep_strongest(obj, vertex_index, influences,
                                         setting.group_index, MAX_INFLUENCES)
            counts["influences"] += 1

        if len(influences) == MAX_INFLUENCES:
            (name_a, weight_a), (name_b, weight_b) = influences
            related = (setting.parent_of.get(name_a) == name_b
                       or setting.parent_of.get(name_b) == name_a)
            if not related:
                keep = name_a if weight_a >= weight_b else name_b
                influences = _keep_only(obj, vertex_index, influences,
                                        setting.group_index, keep)
                counts["pairs"] += 1

        # ── and the weights have to total one ──────────────────────────
        on_joints = {name: weight for name, weight in influences
                     if name not in setting.mesh_frame}
        held_now = next((weight for name, weight in influences
                         if name in setting.mesh_frame), 0.0)
        if not on_joints:
            continue        # the mesh frame's alone, which is whole
        total = sum(on_joints.values())

        if total > 1.0 + TOTAL_TOLERANCE:
            # Nothing left for the mesh frame, so the joints come down.
            for name, weight in on_joints.items():
                index = setting.group_index.get(name)
                if index is not None:
                    groups[index].add([vertex_index], weight / total, "REPLACE")
            if setting.share is not None and held_now > EPSILON:
                setting.share.add([vertex_index], 0.0, "REPLACE")
            counts["totals"] += 1
            continue

        want = 1.0 - total
        if setting.share is None:
            if want > TOTAL_TOLERANCE:
                # No share to put the rest in, so the joints take all of it.
                for name, weight in on_joints.items():
                    index = setting.group_index.get(name)
                    if index is not None:
                        groups[index].add([vertex_index], weight / total,
                                          "REPLACE")
                counts["totals"] += 1
            continue
        if abs(held_now - want) > TOTAL_TOLERANCE:
            setting.share.add([vertex_index], want, "REPLACE")
            counts["totals"] += 1

    obj.data.update()
    return counts, ""


def _keep_strongest(obj, vertex_index, influences, group_index, keep_count):
    """Drop the weakest influences and renormalize what remains."""
    ordered = sorted(influences, key=lambda pair: pair[1], reverse=True)
    kept, dropped = ordered[:keep_count], ordered[keep_count:]

    for name, _weight in dropped:
        index = group_index.get(name)
        if index is not None:
            obj.vertex_groups[index].remove([vertex_index])

    total = sum(weight for _, weight in kept)
    if total <= EPSILON:
        return kept
    normalized = [(name, weight / total) for name, weight in kept]
    for name, weight in normalized:
        index = group_index.get(name)
        if index is not None:
            obj.vertex_groups[index].add([vertex_index], weight, "REPLACE")
    return normalized


def _keep_only(obj, vertex_index, influences, group_index, keep_name):
    """Bind the vertex fully to one joint, removing the others."""
    for name, _weight in influences:
        if name == keep_name:
            continue
        index = group_index.get(name)
        if index is not None:
            obj.vertex_groups[index].remove([vertex_index])
    index = group_index.get(keep_name)
    if index is not None:
        obj.vertex_groups[index].add([vertex_index], 1.0, "REPLACE")
    return [(keep_name, 1.0)]

# ── Volume meshes: sectors and occluders ──────────────────────────────────────
#: A vertex further than this off a face's plane counts as non-convex.
#:
#: Measured against the game's own data: all 1129 sector hulls it ships are
#: closed, but their convexity is only approximate - 45 are off by more than a
#: millimeter, five by more than a centimeter, and 'sector Mesh153' in
#: MISE20-GALERY by 114 mm. That is modeling slop, not intent; a genuinely
#: concave room is out by a meter or more. The threshold sits above the worst
#: shipping hull so re-exporting the game's own missions stays silent, while
#: anything actually concave is still caught.
CONVEX_TOLERANCE = 0.15
#: A sector needs at least this many faces before it encloses anything.
MIN_SECTOR_FACES = 4


def _volume_report(obj, tolerance):
    """Measure a mesh's closedness and convexity.

    Returns ``(open_edges, face_count, inward_ok, outward_ok)``. A convex mesh
    has every vertex on one side of every face plane; which side tells us which
    way the normals point, which is the difference between a sector and a solid.
    """
    import bmesh

    mesh = bmesh.new()
    try:
        mesh.from_mesh(obj.data)
        mesh.verts.ensure_lookup_table()
        mesh.faces.ensure_lookup_table()

        open_edges = sum(1 for edge in mesh.edges if len(edge.link_faces) != 2)
        face_count = len(mesh.faces)

        inward_ok = outward_ok = True
        for face in mesh.faces:
            center = face.calc_center_median()
            normal = face.normal
            own = set(face.verts)
            for vert in mesh.verts:
                if vert in own:
                    continue
                distance = (vert.co - center).dot(normal)
                if distance < -tolerance:
                    inward_ok = False
                if distance > tolerance:
                    outward_ok = False
                if not inward_ok and not outward_ok:
                    return open_edges, face_count, False, False
        return open_edges, face_count, inward_ok, outward_ok
    finally:
        mesh.free()


def face_sector_normals_inward(obj):
    """Flip a closed convex mesh's faces inward. Returns True if it flipped.

    A sector answers "is this point inside?" by requiring the point to be on
    the inner side of every face plane, so outward normals make the room inert.
    Blender's primitives all come with normals out, which means every sector
    built from scratch starts wrong.
    """
    import bmesh

    if obj is None or obj.type != "MESH" or obj.mode != "OBJECT":
        return False
    open_edges, faces, inward_ok, outward_ok = _volume_report(
        obj, CONVEX_TOLERANCE)
    if open_edges or faces < MIN_SECTOR_FACES or inward_ok or not outward_ok:
        return False

    mesh = bmesh.new()
    try:
        mesh.from_mesh(obj.data)
        bmesh.ops.reverse_faces(mesh, faces=mesh.faces[:])
        mesh.to_mesh(obj.data)
    finally:
        mesh.free()
    obj.data.update()
    return True


def face_normals_outward(obj):
    """Turn a closed convex mesh whose faces all point in back out.

    The way back from :func:`face_sector_normals_inward`, for a mesh that was
    turned inward by picking Sector and is a sector no longer: anything else
    shows its outside, and a mesh left inward shows its inside and hides the
    rest. Only a mesh exactly as that flip leaves it - closed, convex, every
    face in - is turned. Returns True if it flipped.
    """
    import bmesh

    if obj is None or obj.type != "MESH" or obj.mode != "OBJECT":
        return False
    open_edges, faces, inward_ok, outward_ok = _volume_report(
        obj, CONVEX_TOLERANCE)
    if open_edges or faces < MIN_SECTOR_FACES or outward_ok or not inward_ok:
        return False

    mesh = bmesh.new()
    try:
        mesh.from_mesh(obj.data)
        bmesh.ops.reverse_faces(mesh, faces=mesh.faces[:])
        mesh.to_mesh(obj.data)
    finally:
        mesh.free()
    obj.data.update()
    return True


def _refuse_too_few_faces(obj, faces, fail):
    """A sector too small to hold a room - often a portal that is not one.

    A portal is told apart by its name, its parent and its frame type
    together, and with any of them off it is taken for a sector, which a
    single flat face cannot be. Said for what it most likely is.
    """
    parent = obj.parent
    try:
        parent_type = int(parent.ls3d_frame_type) if parent else None
    except (AttributeError, TypeError, ValueError):
        parent_type = None
    in_sector = (parent is not None and parent.type == "MESH"
                 and parent_type == C.FRAME_SECTOR)
    if re.search(C.PORTAL_SUFFIX_PATTERN, obj.name, re.IGNORECASE):
        where = (f"hangs from '{parent.name}', which is not a sector"
                 if parent is not None else "hangs from nothing")
        fail(f"'{obj.name}' is named as a portal but {where}, so it is taken "
             f"for a sector, and with {faces} face(s) it does not enclose a "
             f"volume.",
             fix="Parent it to the sector it opens out of and keep its frame "
                 "type Sector.")
    elif in_sector:
        used = set()
        for child in parent.children:
            match = re.search(r"_portal(\d+)$", child.name, re.IGNORECASE)
            if match:
                used.add(int(match.group(1)))
        number = 1
        while number in used:
            number += 1
        fail(f"'{obj.name}' is set to Sector under the sector '{parent.name}' "
             f"and has only {faces} face(s), so it looks like a portal, but a "
             f"portal's name has to end in _portal and a number.",
             fix=f"Rename it to '{parent.name}_portal{number}', or select "
                 f"'{parent.name}' and add portals with Add > 4DS > Portal, "
                 f"which names them for you.")
    else:
        fail(f"Sector '{obj.name}' has {faces} face(s) and does not enclose a "
             f"volume.",
             fix=f"Give it at least {MIN_SECTOR_FACES} faces that close around "
                 f"the room.")


def validate_sector(obj, fail, warn):
    """A sector must be a closed, convex volume with inward-facing normals.

    The mesh is stored as a convex hull: each face becomes a plane, and "is
    this point inside the sector?" is answered by requiring the point to sit on
    the inner side of every one of them. That is a convex test with no slack to
    spare, which is why a dented sector misreports where you are standing.
    """
    open_edges, faces, inward_ok, outward_ok = _volume_report(
        obj, CONVEX_TOLERANCE)
    # Face count first: a flat plane is both open and too small, and "has 1
    # face and does not enclose a volume" says more than "4 open edges". With
    # the order reversed the count check could never fire, since any closed
    # mesh already has at least four faces.
    if faces == 0:
        # Three of the game's own sectors are exactly this: a handful of loose
        # vertices and no hull at all. Nothing is ever inside one, so it sits
        # in the level doing nothing, and refusing it would leave three of the
        # game's missions unable to be written back out. A sector part-way
        # built, below, is a different thing - the game never ships one.
        warn(f"Sector '{obj.name}' has no faces, so nothing is ever inside it "
             f"and it does nothing in game.",
             fix="Give the sector a closed convex mesh, or delete it.")
        return
    if faces < MIN_SECTOR_FACES:
        _refuse_too_few_faces(obj, faces, fail)
        return
    if open_edges:
        fail(f"Sector '{obj.name}' is not a closed mesh ({open_edges} open "
             f"edge(s)).",
             fix="Close every hole in sector meshes - they must seal a volume.")
        return
    if not inward_ok and not outward_ok:
        # A warning, not an error. The game copes with the near-convex hulls
        # it ships itself, so blocking the export would leave the addon unable
        # to round-trip Mafia's own missions.
        # Containment is decided by requiring a point to be on the inside of
        # every face plane. For a concave mesh that region is smaller than the
        # room, so the dented-in part reads as outside and the game picks the
        # wrong sector for fog, reverb and visibility while you stand there.
        warn(f"Sector '{obj.name}' is not convex; the game may treat part of "
             f"the room as being outside it.",
             fix="Make sector meshes convex - Mesh > Convex Hull, or split the "
                 "room into several sectors.")
        return
    if outward_ok and not inward_ok:
        # Containment is a plane test that assumes the normals point in. With
        # them out, every point in the room reads as outside it, so fog, reverb
        # and visibility all pick the wrong sector - the room is inert.
        fail(f"Sector '{obj.name}' has outward-facing normals; a sector's must "
             f"face inward or nothing is ever inside it.",
             fix="Flip them with Mesh > Normals > Flip, or re-pick Sector in "
                 "the frame type menu, which flips them for you.")


def validate_occluder(obj, fail, warn):
    """An occluder must be a closed, convex volume with outward-facing normals.

    An occluder is a convex occlusion volume. Every frame the game works out
    which faces point towards the camera and extrudes the outline between them
    into the shape that hides whatever is behind - which only describes the real
    shadow when that outline is a single loop, i.e. when the mesh is convex.
    """
    open_edges, _faces, inward_ok, outward_ok = _volume_report(
        obj, CONVEX_TOLERANCE)
    if open_edges:
        fail(f"Occluder '{obj.name}' is not a closed mesh ({open_edges} open "
             f"edge(s)).",
             fix="Close every hole in occluder meshes.")
        return
    if not inward_ok and not outward_ok:
        # The outline between front- and back-facing parts is extruded into
        # the hiding shape. A convex mesh has one such outline and gives a
        # correct result; a concave one has several, and the shape built from
        # them covers more than the real shadow - so geometry that should be
        # visible gets culled.
        warn(f"Occluder '{obj.name}' is not convex; it may hide geometry that "
             f"should still be visible.",
             fix="Make occluder meshes convex - Mesh > Convex Hull, or simplify "
                 "the shape.")
        return
    if inward_ok and not outward_ok:
        warn(f"Occluder '{obj.name}' has inward-facing normals; occluders are "
             f"expected to face outward.",
             fix="Flip the occluder's normals (Mesh > Normals > Flip).")


# ── Portals ───────────────────────────────────────────────────────────────────
#: How far a portal corner may sit off the outline's plane, as a fraction of
#: the portal's longest span.
#:
#: Measured against the game's own data: of 2755 shipping portals only one is
#: folded by more than 1% of its own size, and that one is in a file called
#: testtttt.4ds. The next worst real portal is 0.66%. So this catches a portal
#: that was genuinely bent without complaining about the modeling slop the
#: game itself ships.
PORTAL_FLATNESS_TOLERANCE = 0.01


def validate_portal_outline(name, vertices, normal, warn):
    """A portal is a flat polygon; the game builds one plane from it.

    The whole outline is projected onto a single plane at run time, so a folded
    portal opens onto a different shape than the one drawn in Blender.
    """
    if len(vertices) < 3:
        return
    if normal.length <= 1e-12:
        # The game ships one of these and copes: with no cross product to take,
        # it settles the plane on a unit axis and carries on. Nothing can be
        # seen through an opening with no area, so the portal is inert rather
        # than harmful, and refusing it would cost a whole mission scene.
        warn(f"Portal '{name}' has no area - its corners are in a straight "
             f"line, so there is nothing to see through.",
             fix="Reshape the portal so its corners enclose an area.")
        return

    plane = normal.normalized()
    count = len(vertices)
    centroid = [sum(v[axis] for v in vertices) / count for axis in range(3)]
    deviation = max(
        abs(sum((v[axis] - centroid[axis]) * plane[axis] for axis in range(3)))
        for v in vertices)
    span = max((a - b).length for a in vertices for b in vertices)
    if span > 0.0 and deviation / span > PORTAL_FLATNESS_TOLERANCE:
        warn(f"Portal '{name}' is not flat - a corner sits {deviation:.3f} m "
             f"off the plane of the others.",
             fix="Flatten the portal: select it in Edit Mode and scale to zero "
                 "along its thinnest axis, or rebuild it as one flat face.")


# ── Lens flares ───────────────────────────────────────────────────────────────
def validate_lens_flare(obj, entries, fail, warn):
    """A flare needs at least one element, and every element needs a material.

    The material is written as an index into the model's material table, and
    the game subtracts one from it before use - so an element with no material
    writes a zero the game reads off the front of that table. An empty flare
    draws nothing at all.
    """
    if not entries:
        # Said by its shape, since that is what made it a flare: a light
        # whose Display As was changed to Sphere lands here with nothing in
        # it, and a message about elements alone never says why.
        light_shape = C.LIGHT_EMPTY_DISPLAY.replace("_", " ").title()
        fail(f"'{obj.name}' is drawn as a Sphere, which makes it a lens "
             f"flare, and a lens flare with no elements draws nothing.",
             fix=f"If '{obj.name}' is meant to be a light, set its Display As "
                 f"back to {light_shape}. Otherwise add elements under Lens "
                 f"Flare in the 4DS Object Properties panel and give each a "
                 f"material.")
        return

    missing = [number for number, (_position, material)
               in enumerate(entries, 1) if material is None]
    if missing:
        listed = ", ".join(str(n) for n in missing)
        fail(f"Lens flare '{obj.name}' element(s) {listed} have no material.",
             fix="Pick a material for every element under Lens Flare in the "
                 "4DS Object Properties panel.")
        return

    if len(entries) > 1 and all(position == entries[0][0]
                                for position, _material in entries):
        warn(f"Every element of lens flare '{obj.name}' sits at the same axis "
             f"offset, so they will be drawn on top of each other.",
             fix="Spread the elements out with Axis Offset - the head at the "
                 "light, the rest trailing back through the middle of the "
                 "screen.")


def validate_light(obj, light, warn):
    """Settings that make a light do nothing, which the file itself allows.

    None of these corrupt anything - the file is valid and the game loads it
    happily - so they are said out loud rather than refused.
    """
    # Each part of the game that lights things asks for its own mode bit -
    # ordinary objects for one, lit objects for another - so a lighting kind
    # with neither lights nothing at all. The fogs do not ask.
    lighting = (light.light_type in C.LIGHT_SHADING_TYPES
                or light.light_type == C.LIGHT_AMBIENT)
    if lighting and not light.mode & (C.LM_REALTIME | C.LM_LIT_OBJECTS):
        warn(f"Light '{obj.name}' has neither Lights Objects nor Lights Lit "
             f"Objects on, so it lights nothing while the game is running.",
             fix="Switch on Lights Objects, Lights Lit Objects or both under "
                 "Mode, in the Light box of the 4DS Object Properties panel.")

    if lighting and light.power == 0.0:
        warn(f"Light '{obj.name}' has no power, so it contributes nothing "
             f"whatever its color is.",
             fix="Give it a power above 0.")

    if light.light_type in C.LIGHT_RANGED_TYPES and light.range_far <= 0.0:
        warn(f"Light '{obj.name}' fades to nothing at {light.range_far:g}, so "
             f"it reaches nowhere.",
             fix="Set a far range above 0.")

    if light.light_type == C.LIGHT_SPOT and light.cone_outer <= 0.0:
        warn(f"Light '{obj.name}' is a spot with an outer cone of "
             f"{light.cone_outer:g}, so its beam has no width.",
             fix="Give the outer cone an angle above 0.")

    if light.light_type == C.LIGHT_SPOT and light.cone_inner > light.cone_outer:
        # The engine works the falloff out as the difference between the two
        # cosines and gives up when it is not positive, so the beam loses its
        # soft edge entirely rather than doing something surprising.
        warn(f"Light '{obj.name}' has an inner cone wider than its outer one, "
             f"so the beam has no falloff across its edge.",
             fix="Keep the inner cone inside the outer one.")


def validate_projector(obj, fail, warn):
    """A projector needs a material, and that material needs a diffuse texture.

    The material is written as an index into the model's material table, and
    the game subtracts one from it and follows it without checking the result
    against zero - so a projector with no material does not draw nothing, it
    reads a pointer off the word in front of the table and writes through it.

    The texture is a softer matter: the game checks for it and skips the
    projector, so a material without one costs nothing but draws nothing.
    """
    material = getattr(obj, "ls3d_projector_material", None)
    if material is None:
        fail(f"Projector '{obj.name}' has no material, so there is nothing for "
             f"it to paint with.",
             fix="Pick a material under Projector in the 4DS Object "
                 "Properties panel.")
        return

    if (getattr(material, "ls3d_diffuse_tex", None) is None
            or not has_diffuse_texture(
                getattr(material, "ls3d_material_flags", 0) & 0xFFFFFFFF)):
        warn(f"Projector '{obj.name}' uses material '{material.name}', which "
             f"writes no diffuse texture. A projector paints with that texture "
             f"and nothing else, so it will draw nothing.",
             fix="Give the material a diffuse texture and switch Diffuse "
                 "Texture on.")


#: How far a portal corner may sit from the sector hull's surface.
#:
#: Measured against the game's own data: of 2770 shipping portals the median
#: corner is exactly on the hull, the 90th percentile is 79 um and the 99th is
#: 17 mm. Only five sit further than this, and every one of them looks like an
#: authoring slip - two at 0.65 m in MISE13-ZRADCE, one in a file called
#: testtttt.4ds, and one 1.7 km out.
PORTAL_ON_HULL_TOLERANCE = 0.1


def validate_portal_on_hull(name, vertices, hull_triangles, warn):
    """A portal is a hole in a wall, so it belongs on the wall.

    Measured as the distance from each corner to the nearest point of the hull
    surface, which catches a portal floating away from the sector and one lying
    in the right plane but hanging off the end of the face.
    """
    if not vertices or not hull_triangles:
        return
    worst = 0.0
    for vertex in vertices:
        near = min(_point_triangle_distance(vertex, *triangle)
                   for triangle in hull_triangles)
        worst = max(worst, near)
    if worst > PORTAL_ON_HULL_TOLERANCE:
        warn(f"Portal '{name}' sits {worst:.2f} m off the sector's wall.",
             fix="Move the portal onto the sector's surface - it is the "
                 "opening in that wall, not a panel floating near it.")


def _point_triangle_distance(p, a, b, c):
    """Shortest distance from a point to a triangle, edges and corners included."""
    def sub3(u, v): return (u[0] - v[0], u[1] - v[1], u[2] - v[2])
    def dot3(u, v): return u[0] * v[0] + u[1] * v[1] + u[2] * v[2]
    def add3(u, v): return (u[0] + v[0], u[1] + v[1], u[2] + v[2])
    def mul3(u, t): return (u[0] * t, u[1] * t, u[2] * t)
    def length(u): return math.sqrt(dot3(u, u))

    ab, ac, ap = sub3(b, a), sub3(c, a), sub3(p, a)
    d1, d2 = dot3(ab, ap), dot3(ac, ap)
    if d1 <= 0.0 and d2 <= 0.0:
        return length(ap)
    bp = sub3(p, b)
    d3, d4 = dot3(ab, bp), dot3(ac, bp)
    if d3 >= 0.0 and d4 <= d3:
        return length(bp)
    vc = d1 * d4 - d3 * d2
    if vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
        t = d1 / (d1 - d3) if d1 != d3 else 0.0
        return length(sub3(p, add3(a, mul3(ab, t))))
    cp = sub3(p, c)
    d5, d6 = dot3(ab, cp), dot3(ac, cp)
    if d6 >= 0.0 and d5 <= d6:
        return length(cp)
    vb = d5 * d2 - d1 * d6
    if vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
        t = d2 / (d2 - d6) if d2 != d6 else 0.0
        return length(sub3(p, add3(a, mul3(ac, t))))
    va = d3 * d6 - d5 * d4
    if va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
        denominator = (d4 - d3) + (d5 - d6)
        t = (d4 - d3) / denominator if denominator else 0.0
        return length(sub3(p, add3(b, mul3(sub3(c, b), t))))
    normal = (ab[1] * ac[2] - ab[2] * ac[1],
              ab[2] * ac[0] - ab[0] * ac[2],
              ab[0] * ac[1] - ab[1] * ac[0])
    scale = length(normal)
    return abs(dot3(normal, ap)) / scale if scale > 1e-20 else length(ap)


# ── Sector and portal flag hazards ────────────────────────────────────────────


def validate_sector_flags(obj, flags, fail):
    """The two engine bits that break a sector when a file arrives with them set.

    The rest of the engine-owned sector bits are either wiped before use
    (SECTOR_PER_FRAME_BITS) or only make the game's own root sectors behave
    differently, so they are left alone.
    """
    if flags & C.SF_PARSING:
        fail(f"Sector '{obj.name}' has the engine's Parsing bit set. That bit "
             f"is the traversal's own recursion guard: a sector that already "
             f"has it is skipped and never entered, so the room would never "
             f"be drawn.",
             fix="Clear Parsing under Engine Internals, in the Sector box of "
                 "the 4DS Object Properties panel.")
    if flags & C.SF_PREPARED:
        fail(f"Sector '{obj.name}' has the engine's Prepared bit set. The game "
             f"takes that to mean the sector's one-time setup already ran and "
             f"skips it, so no occluder is built from the hull.",
             fix="Clear Prepared under Engine Internals, in the Sector box of "
                 "the 4DS Object Properties panel.")


def validate_portal_flags(name, flags, warn):
    """One engine portal bit survives loading and can stick."""
    if flags & C.PF_OCCLUDED:
        warn(f"Portal '{name}' has the engine's Occluded bit set. It is only "
             f"cleared while an occluder pass runs over the sector, so in a "
             f"sector with no occluders the portal stays blocked and nothing "
             f"is drawn through it.",
             fix="Clear Occluded under Engine Internals, in the Portal box of "
                 "the 4DS Object Properties panel.")


# ── Mirrors ───────────────────────────────────────────────────────────────────
#: How far a mirror's surface may lean off its local Y axis before it is
#: reported, in degrees. The game's own mirrors are exact to well under a
#: degree, so anything past this was not meant to be there.
MIRROR_FACING_TOLERANCE_DEG = 5.0


def mirror_surface_normal(vertices, faces):
    """The mirror surface's average normal in object space, or ``None``.

    Area-weighted, so a stray sliver triangle cannot swing the answer, and a
    mirror that curves still reports the way it faces overall.
    """
    normal = Vector((0.0, 0.0, 0.0))
    for a, b, c in faces:
        va, vb, vc = vertices[a], vertices[b], vertices[c]
        normal += (vb - va).cross(vc - va)
    if normal.length <= 1e-12:
        return None
    return normal.normalized()


#: Above this many faces the panel stops measuring which way a mirror points -
#: the export still checks it, and no real mirror is anywhere near this big.
MIRROR_PANEL_FACE_LIMIT = 4096


def mirror_facing(obj):
    """Which way a mirror's surface points, for the panel to say so live.

    Returns ``"FACING"``, ``"BACK"``, ``"TILTED"``, or ``None`` when there is
    nothing to measure. Built from Blender's own cached face normals and areas
    so it is cheap enough to call from a draw handler.
    """
    mesh = obj.data if obj.type == "MESH" else None
    if mesh is None or not mesh.polygons:
        return None
    if len(mesh.polygons) > MIRROR_PANEL_FACE_LIMIT:
        return None
    normal = Vector((0.0, 0.0, 0.0))
    for polygon in mesh.polygons:
        normal += polygon.normal * polygon.area
    if normal.length <= 1e-12:
        return None
    facing = normal.normalized().y
    limit = math.cos(math.radians(MIRROR_FACING_TOLERANCE_DEG))
    if facing >= limit:
        return "FACING"
    return "BACK" if facing <= -limit else "TILTED"


def validate_mirror_facing(obj, vertices, faces, warn):
    """A mirror reflects along its own local +Y, whatever its mesh does.

    The game never looks at the faces to work out which way a mirror points. It
    takes the object's local Y axis, reflects the world across the plane square
    to it, and uses the mesh only to say where that reflection is painted. So a
    mirror whose surface is turned any other way is drawn in one place and
    reflects from another, and one turned right round reflects what is behind
    it.
    """
    if len(vertices) < 3 or not faces:
        return
    normal = mirror_surface_normal(vertices, faces)
    if normal is None:
        return

    limit = math.cos(math.radians(MIRROR_FACING_TOLERANCE_DEG))
    facing = normal.y
    if facing <= -limit:
        warn(f"Mirror '{obj.name}' faces along its local -Y, so the game "
             f"reflects it from behind.",
             fix="Flip the mirror's faces (Mesh > Normals > Flip) so they "
                 "point along +Y.")
    elif facing < limit:
        angle = math.degrees(math.acos(max(-1.0, min(1.0, facing))))
        warn(f"Mirror '{obj.name}' sits {angle:.1f} degrees off its local Y "
             f"axis, but the game reflects along local +Y regardless.",
             fix="Rotate the mesh in Edit Mode until it lies in the local XZ "
                 "plane facing +Y, then turn the object itself to aim the "
                 "mirror.")


def validate_mirror_view_box(obj, center, axes, fail, warn):
    """The view box has to be a box, and belongs in front of the mirror.

    The game works out where the camera is inside the box by undoing its
    matrix, which a box with an axis of no length does not allow. And every
    mirror the game ships puts the box's near face on the mirror plane and the
    rest out along local +Y: a box left behind the surface encloses the wall
    instead of the room, and the mirror comes up empty.
    """
    flat = [name for name, axis in zip("XYZ", axes)
            if not any(axis)]
    if flat:
        fail(f"Mirror '{obj.name}' has a view box with no {', '.join(flat)} "
             f"axis, so it is not a box the game can look into.",
             fix="Set the view box under View Box in the 4DS Object "
                 "Properties panel, or press Fit View Box there.")
        return
    reach = sum(abs(axis[1]) for axis in axes)
    if center[1] + reach <= 0.0:
        warn(f"Mirror '{obj.name}' has its view box entirely behind it, but "
             f"it reflects along local +Y.",
             fix="Move the view box out in front of the mirror, with its near "
                 "face on the mirror surface.")


# ── Names and other text ─────────────────────────────────────
def text_length(text):
    """How many bytes *text* occupies in the file's own encoding.

    Not the same as its length on screen: the file stores text in a single-byte
    encoding, so a character it cannot represent still costs exactly one byte.
    """
    return len(text.encode(C.STRING_ENCODING, errors="replace"))


def validate_text_length(label, text, fail):
    """Refuse text too long for the single length byte in front of it.

    Every string in a 4DS - a frame's name, its user properties, a texture name
    - is written as one length byte followed by that many bytes, so 255 is the
    format's ceiling. Past it the string would be cut, and a cut frame name
    silently breaks everything that refers to the frame by name.
    """
    _validate_text_letters(label, text, fail)
    length = text_length(text)
    if length <= C.MAX_STRING_BYTES:
        return
    # Every letter the file can store takes one byte, so the byte count is
    # the letter count - and letters are what the person can count.
    most = C.MAX_STRING_BYTES
    if "texture name" in label:
        fix = (f"Rename the image file to {most} letters or fewer, then pick "
               f"it again in the material.")
    elif label.startswith("User props"):
        fix = f"Shorten the user props to {most} letters or fewer."
    else:
        fix = f"Rename it to {most} letters or fewer."
    verb = "are" if label.startswith("User props") else "is"
    fail(f"{label} {verb} {length} letters long, and the format holds {most}.",
         fix=fix)


#: How many of the letters a model cannot store are named in the message.
_LETTERS_SHOWN = 8


def _validate_text_letters(label, text, fail):
    """Refuse text with letters the model's single-byte text cannot store.

    The file keeps its text in the Central European Windows code page, which
    has the Latin alphabet with Czech, Polish, German and other Central
    European accents, and no Cyrillic, Greek or Asian letters, nor some
    Western accents such as the grave. Such a letter would be written as a
    question mark: a frame the game then cannot find by its name, or a
    texture it looks for under a name no file has. What the text is - a
    frame's name, its user props or a texture's file name - is read from
    *label*, which says so.
    """
    missing = []
    for letter in text:
        if letter in missing:
            continue
        try:
            letter.encode(C.STRING_ENCODING)
        except UnicodeEncodeError:
            missing.append(letter)
    if not missing:
        return
    letters = ", ".join(missing[:_LETTERS_SHOWN])
    if len(missing) > _LETTERS_SHOWN:
        letters += f" and {len(missing) - _LETTERS_SHOWN} more"
    allowed = "Latin letters, digits and common punctuation"
    fine = "Central European letters such as č or ř are fine"
    stored = "stored in the Central European Windows character set"
    if "texture name" in label:
        written = text.encode(C.STRING_ENCODING, errors="replace").decode(
            C.STRING_ENCODING)
        fail(f"{label} has letters a model file cannot store ({letters}): "
             f"names are {stored}, so it would be written as '{written}', and "
             f"the game finds a texture by its file name.",
             fix=f"Rename the image file using {allowed}, then pick it again "
                 f"in the material; {fine}.")
    elif label.startswith("User props"):
        fail(f"{label} use letters a model file cannot store ({letters}): "
             f"text is {stored}, so they would be written as question marks.",
             fix=f"Rewrite them using {allowed}; {fine}.")
    else:
        fail(f"{label} has letters a model file cannot store ({letters}): "
             f"names are {stored}, so they would be written as question "
             f"marks, and the game finds frames by name.",
             fix=f"Rename it using {allowed}; {fine}.")


# ── Armatures and skinned meshes ──────────────────────────────────────────────
def _at_rest(matrix, tolerance=1e-6):
    """True for a matrix that moves, turns and scales nothing."""
    return all(abs(matrix[r][c] - (1.0 if r == c else 0.0)) <= tolerance
               for r in range(4) for c in range(4))


def moved_as_object(armature):
    """How *armature* has been moved as an object, in words - "moved 5.39 m
    and turned 30.0 degrees" - or ``""`` for one at rest."""
    location, rotation, scale = object_channels(armature)
    turned = Quaternion(rotation).normalized().angle
    turned = min(turned, 2.0 * math.pi - turned)
    said = []
    if Vector(location).length > 1e-6:
        said.append(f"moved {_distance(Vector(location).length)}")
    if turned > 1e-6:
        said.append(f"turned {math.degrees(turned):.1f} degrees")
    if any(abs(value - 1.0) > 1e-6 for value in scale):
        said.append("scaled to " + ", ".join(f"{value:.3g}" for value in scale))
    return " and ".join(said)


def _distance(length):
    """A distance in words: "5.39 m", or millimeters for a small one."""
    if length >= 0.005:
        return f"{length:.2f} m"
    return f"{length * 1000.0:.2g} mm"


#: How far a skeleton with no skinned mesh may stand off what its joints hang
#: from: its place there is worked out through a 32-bit parent compensation,
#: which lands a rounding step off.
STANDING_TOLERANCE = 1e-5


def validate_armature(armature, skinned, fail, warn, standing=None,
                      hangs_from=None, bodies=(), rigid=()):
    """An armature the export can place, standing on the mesh it bends.

    An armature with no skinned mesh is a skeleton of joints alone, which the
    game ships too; it stands for no frame, and its joints hang straight from
    what it hangs from, so it has to stand exactly there. With one, the
    armature stands where the mesh's frame is and holds that in its Delta
    Transform.

    Either way the armature's own location, rotation and scale are for the
    body's movement - what the game's character animations key on the mesh
    frame - and at rest they move nothing. A move left on them would be
    written nowhere, so rather than write a skeleton standing somewhere it is
    not, the export says so.

    For an armature with no skinned mesh being written, *standing* is where
    it stands against what its joints would hang from, as ``(location,
    rotation, scale)``, and *hangs_from* names that frame (``None`` for the
    model's origin). *bodies* holds ``(mesh, in this scene, its collections)``
    for each skinned mesh bound to it that is not being written; *rigid* the
    meshes being written with an Armature modifier on it whose visual type
    does not bend. More than one skinned mesh is refused, and named, where
    the frames are put in order.
    """
    character = bool(skinned or bodies)
    done = moved_as_object(armature)
    if done:
        if character:
            fail(f"Armature '{armature.name}' has been {done} as an object, "
                 f"and that is written nowhere: a character's place in its "
                 f"model is the armature's Delta Transform, and the "
                 f"armature's own location, rotation and scale are left for "
                 f"the game's animations.",
                 fix="If it was moved by mistake, clear it (Object > Clear > "
                     "Location, Rotation and Scale) and it goes back where "
                     "the model has it. To keep it where it is, press Set "
                     "Default Mesh Origin in the 4DS Model tab: the move goes "
                     "into the Delta Transform and nothing moves on screen.")
        else:
            fail(f"Armature '{armature.name}' has been {done} as an object, "
                 f"and that is written nowhere: it has no skinned mesh, so it "
                 f"stands for no frame and its joints are written from where "
                 f"the armature stands at rest.",
                 fix=_standing_fix(armature, hangs_from))
        return

    if not skinned:
        _validate_bodiless(armature, fail, warn, standing, hangs_from, bodies,
                           rigid)
        return
    if len(skinned) > 1:
        return

    skin = skinned[0]
    space = JointSpace(armature, skin)
    below = sum(1 for joint in space.joints() if space.below_mesh(joint))
    if below > C.MAX_SKIN_JOINTS:
        fail(f"Mesh '{skin.name}' has {below} joints hanging from it, but the "
             f"game takes only the first {C.MAX_SKIN_JOINTS} it finds below a "
             f"skinned mesh. The vertices on the others would never move, and "
             f"a joint numbered among the first {C.MAX_SKIN_JOINTS} but found "
             f"later leaves a gap the game still reads.",
             fix=f"Keep {C.MAX_SKIN_JOINTS} joints or fewer below the mesh.")
        return
    validate_character_frame(armature, skin, space, warn)
    validate_character_joints(armature, skin, warn)


def _validate_bodiless(armature, fail, warn, standing, hangs_from, bodies,
                       rigid):
    """An armature with no skinned mesh being written.

    Its joints are measured from the armature and hang straight from what
    it hangs from, so wherever it stands off that is lost. Where its body is
    only left out - not selected, or kept in a collection outside the scene
    - the skeleton goes out alone, and that is said rather than refused: it
    may be what was meant. A mesh it bends but set as a rigid visual type is
    the body it was meant to have, and is named as such.
    """
    off = _standing_off(armature, standing)
    onto = f"'{hangs_from}'" if hangs_from else "the model's origin"
    if bodies:
        mesh, in_scene, collections = bodies[0]
        if in_scene:
            why = "is not selected"
            fix = (f"Select '{mesh.name}' as well, or turn off Selected "
                   f"Objects Only.")
        else:
            if collections:
                why = (f"is only in the collection '{collections[0]}', which "
                       f"is not in this scene")
                fix = (f"Link '{collections[0]}' into the scene so the "
                       f"character goes out whole (Outliner, Blender File "
                       f"view: right-click the collection > Link to Scene). ")
            else:
                why = "is in no collection of this scene"
                fix = (f"Link '{mesh.name}' into the scene so the character "
                       f"goes out whole. ")
            fix += (f"If the character is not part of this model, delete "
                    f"'{armature.name}' and what hangs on it from the scene.")
        warn(f"Armature '{armature.name}' bends the mesh '{mesh.name}', but "
             f"'{mesh.name}' {why}, so it is not written. Without its mesh "
             f"the armature stands for no frame, and its joints are written "
             f"hanging straight from {onto}"
             + (f", {_distance(off)} from where they stand here." if off
                else "."),
             fix=fix)
        return
    if not off:
        return
    if rigid:
        mesh = rigid[0]
        kind = C.VISUAL_TYPE_NAMES.get(_visual_type(mesh), "a rigid visual")
        fail(f"'{mesh.name}' has an Armature modifier pointing at "
             f"'{armature.name}', but its visual type is {kind}, so it would "
             f"be written as a rigid piece and '{armature.name}' would have "
             f"no skinned mesh to stand on. Its joints would be written "
             f"{_distance(off)} from where they stand here.",
             fix=f"Set the visual type of '{mesh.name}' to Single Mesh in the "
                 f"4DS Object Properties panel (Single Morph if it has shape "
                 f"keys). For a "
                 f"skeleton meant to stand on its own, clear the Delta "
                 f"Transform of '{armature.name}' instead.")
        return
    fail(f"Armature '{armature.name}' has no skinned mesh, so it stands for "
         f"no frame and its joints hang straight from {onto} - but it stands "
         f"off it, and that would be written nowhere: its joints would go "
         f"out {_distance(off)} from where they stand here.",
         fix=_standing_fix(armature, hangs_from)
             + " If it is a character's skeleton, give it the mesh it is for "
               "instead - named 'base', set to Single Mesh or Single Morph, "
               "with an Armature modifier pointing at this armature - and "
               "where it stands becomes that mesh's frame.")


def _visual_type(obj):
    try:
        return int(obj.visual_type)
    except (AttributeError, TypeError, ValueError):
        return None


def _standing_off(armature, standing):
    """How far the joints of *armature* would be written from where they
    stand, with the armature's place against what they hang from lost - or
    0.0 when it stands right on it."""
    if standing is None:
        return 0.0
    location, rotation, scale = standing
    rotation = Quaternion(rotation)
    turned = rotation.normalized().angle if rotation.magnitude else math.pi
    if (Vector(location).length <= STANDING_TOLERANCE
            and min(turned, 2.0 * math.pi - turned) <= STANDING_TOLERANCE
            and all(abs(value - 1.0) <= STANDING_TOLERANCE
                    for value in scale)):
        return 0.0
    from mathutils import Matrix
    place = Matrix.LocRotScale(Vector(location), rotation, Vector(scale))
    heads = [bone.head_local for bone in armature.data.bones]
    return max(((place @ head) - head).length
               for head in heads) if heads else Vector(location).length


def _standing_fix(armature, hangs_from):
    """How to stand a skeleton with no skinned mesh right on what its joints
    hang from, without moving them."""
    if armature.parent is None:
        return (f"Select '{armature.name}' and use Object > Apply > All "
                f"Transforms: the joints stay where they are, and the "
                f"armature stands at the model's origin, where a skeleton "
                f"with no skinned mesh has to stand.")
    if hangs_from:
        return (f"Select '{armature.name}' and use Object > Apply > Parent "
                f"Inverse, then Object > Apply > All Transforms: the joints "
                f"stay where they are, and the armature stands right on "
                f"'{hangs_from}', where a skeleton with no skinned mesh has to "
                f"stand.")
    return (f"'{armature.parent.name}' is not written, so the joints hang "
            f"from the model's origin. Select '{armature.name}', clear its "
            f"parent keeping its place (Alt+P > Clear and Keep "
            f"Transformation), and use Object > Apply > All Transforms: the "
            f"joints stay where they are, and the armature stands at the "
            f"model's origin.")


def binding_problem(obj, armature, level_of=None):
    """``(message, fix)`` when what binds *obj* to *armature* cannot be read,
    or ``None``.

    The Armature modifier is what binds a mesh to its joints, and its
    Vertex Group field says which group holds what each vertex keeps with
    the mesh frame. Parented to the armature with no modifier, Blender does
    not bend the mesh at all; a field naming a group the mesh does not have
    is read by Blender as no group; and a group that is a joint's as well
    holds two things at once. In each the weights cannot be read the way
    they were painted, and going through them vertex by vertex would only
    say that again for every vertex.

    *level_of* is the skinned mesh *obj* is a detail level of, where it is
    one. A level hangs from its base rather than from the armature, and is
    written against its base's armature whatever its own modifier says.
    """
    modifiers = [modifier for modifier in obj.modifiers
                 if modifier.type == "ARMATURE"]
    binding = next((modifier for modifier in modifiers
                    if modifier.object is armature), None)
    kind = C.VISUAL_TYPE_NAMES.get(_visual_type(obj), "a skinned mesh")
    opening = (f"'{obj.name}' is a detail level of the skinned mesh "
               f"'{level_of.name}', but" if level_of is not None else
               f"'{obj.name}' is set to {kind} and parented to "
               f"'{armature.name}', but")
    if binding is None:
        elsewhere = next((modifier.object for modifier in modifiers
                          if modifier.object is not None), None)
        if level_of is not None and elsewhere is not None:
            return (f"{opening} its Armature modifier points at "
                    f"'{elsewhere.name}', and every level is written against "
                    f"'{armature.name}', the armature that bends "
                    f"'{level_of.name}'.",
                    f"Set the Object of the Armature modifier on "
                    f"'{obj.name}' to '{armature.name}'.")
        if any(modifier.object is None for modifier in modifiers):
            return (f"{opening} its Armature modifier has no "
                    f"Object set. The modifier is what binds a mesh to its "
                    f"joints: without one Blender does not bend "
                    f"'{obj.name}'.",
                    f"Set the Object of the Armature modifier on "
                    f"'{obj.name}' to '{armature.name}'.")
        return (f"{opening} has no Armature modifier. The "
                f"modifier is what binds a mesh to its joints: without it "
                f"Blender does not bend '{obj.name}', and nothing says which "
                f"vertex group holds what each vertex keeps with the body "
                f"itself.",
                f"Add an Armature modifier to '{obj.name}' (Properties > "
                f"Modifiers > Add Modifier > Deform > Armature) and set its "
                f"Object to '{armature.name}'. If a vertex group holds the "
                f"body's own share ('{C.CHARACTER_MESH_NAME}' on an imported "
                f"character), set the modifier's Vertex Group to it and turn "
                f"Invert on.")
    name = binding.vertex_group
    if not name:
        return None
    if obj.vertex_groups.get(name) is None:
        return (f"The Vertex Group field of the Armature modifier on "
                f"'{obj.name}' names '{name}', and '{obj.name}' has no vertex "
                f"group of that name. Blender then bends every vertex fully "
                f"with its joints, and the share kept for the body itself is "
                f"not used.",
                f"Set the field to the group that holds the body's own share "
                f"('{C.CHARACTER_MESH_NAME}' on an imported character), or "
                f"clear it if no vertex stays partly with the body.")
    if name in armature.data.bones:
        return (f"The Armature modifier of '{obj.name}' holds the mesh's own "
                f"share in the vertex group '{name}', which is also the group "
                f"of the joint of that name. One group cannot be both.",
                f"Set the modifier's Vertex Group to the group that holds the "
                f"body's own share ('{C.CHARACTER_MESH_NAME}' on an imported "
                f"character), or clear it if no vertex stays partly with the "
                f"body.")
    return None


def validate_character_joints(armature, skin, warn):
    """A person's skeleton with every joint the game looks up by name.

    The game finds these on a person by name: to test where a shot hits, to
    turn the head, to place the feet and to put a weapon in the hand. The
    shot test takes each one's place without checking it was found, so a
    person missing one can bring the game down when it is shot at. Every
    person the game ships has all of them; a skeleton with none of them -
    an animal's - is not a person's, and is left alone.
    """
    if skin.name != C.CHARACTER_MESH_NAME:
        return
    joints = armature.data.bones
    missing = [name for name in PERSON_JOINTS if name not in joints]
    if not missing or len(missing) == len(PERSON_JOINTS):
        return
    warn(f"'{skin.name}' has a skeleton without {_quoted(missing, 6)}, "
         f"{'one of the joints' if len(missing) == 1 else 'joints'} the game "
         f"looks up by name on a person: to test where a shot hits it, to "
         f"turn its head, to place its feet and to put a weapon in its hand. "
         f"A person missing one can crash the game when it is shot at.",
         fix="Name the joints as the game does: back1, back3, neck, and l_ "
             "and r_ thigh, shin, foot, arm, elbow and hand (Add > 4DS > "
             "Character Skeleton (preset) has them all). Renaming a joint in "
             "Blender renames its vertex group with it.")


def validate_character_frame(armature, skin, space, warn):
    """A character's mesh frame where the game's animations put it.

    The character animations set the frame's place outright - hip height when
    standing, lower in a crouch - rather than move it from wherever it rests.
    A character whose frame rests anywhere else is carried there by every
    animation, and the whole body with it: one resting at its feet floats a
    meter up. So for a skeleton with Tommy's joints, the frame is measured
    against Tommy's.
    """
    if skin.name != C.CHARACTER_MESH_NAME or armature.parent_type == "BONE":
        return
    joints = armature.data.bones
    if not all(name in joints and space.below_mesh(joints[name])
               for name in CHARACTER_JOINTS):
        return
    from ..common import convert
    from .character_preset import BASE_POSITION
    from .joint_space import default_mesh_origin
    tommy = Vector(convert.to_blender_vector(BASE_POSITION))
    location = Vector(mesh_frame_channels(armature)[0])
    drift = (location - tommy).length
    if drift <= MESH_FRAME_DRIFT:
        return
    # Set Default Mesh Origin stands the frame between the character's own
    # thighs: where they are Tommy's, that puts it right; where they are not,
    # the character itself is what sits off.
    own = default_mesh_origin(armature)
    if own is not None and (own - tommy).length > MESH_FRAME_DRIFT:
        # Said along the axes, which is how the character is moved back.
        off = own - tommy
        along = [f"{abs(value):.2f} m along {'+' if value > 0 else '-'}{axis}"
                 for axis, value in zip("XYZ", off) if abs(value) >= 0.005]
        along = (", ".join(along[:-1]) + " and " + along[-1]
                 if len(along) > 1 else "".join(along))
        fix = (f"Its hips sit {along} from where Tommy's do. Move or scale "
               f"the character so they match, then press Set Default Mesh "
               f"Origin in the 4DS Model tab; or keep it, and the game's own "
               f"animations carry it off by that much.")
    else:
        fix = ("Select the character and press Set Default Mesh Origin in "
               "the 4DS Model sidebar tab.")
    warn(f"The mesh frame of '{skin.name}' sits {drift:.2f} m from where "
         f"Tommy's does, at hip height. The game's character animations put "
         f"the frame there outright, so they would carry the whole body "
         f"{drift:.2f} m off.", fix=fix)


def painted_on(armature, skinned):
    """Every joint of *armature* carrying weight on any of *skinned*."""
    joints = {bone.name for bone in armature.data.bones}
    painted = set()
    for obj in skinned:
        if obj.data is None:
            continue
        found, _taken = influence.painted_joints(obj, obj.data, joints)
        painted |= found
    return painted


def validate_influence_boxes(armature, skinned, fail, warn):
    """What each joint needs to be weighted and written.

    A joint's weights come from its own painted ones or from its influence
    box, so a joint with neither cannot be weighted at all and stops the
    export. A joint painted by hand may have no box: nothing in the game reads
    one, so it is written the box a new joint is made with, and said so. A
    joint holds one box, which is all there is room for on it.
    """
    painted = painted_on(armature, skinned)
    boxless = []
    for bone in armature.data.bones:
        box = influence.box_of(armature, bone.name)
        if box is None:
            if bone.name in painted:
                warn(f"Joint '{bone.name}' has no influence box, so it is "
                     f"written the box a new joint is made with. Its weights "
                     f"are the painted ones either way.",
                     fix="Select the joint in Pose Mode and press Add "
                         "Influence Box in the 4DS Object Properties panel "
                         "to give it one of its own.")
            elif not skinned:
                # A skeleton bending no mesh has nothing to paint, and its
                # box moves nothing - but the file still holds one. Said
                # once for the armature, whose one button gives every joint
                # its box.
                boxless.append(bone.name)
            else:
                fail(f"Joint '{bone.name}' has no influence box and no weights "
                     f"painted, so there is nothing to weight it from.",
                     fix="Paint its weights, or select the joint in Pose Mode, "
                         "press Add Influence Box in the 4DS Object "
                         "Properties panel and fit the box around what it "
                         "moves.")
            continue
        if influence.is_flat(box) and bone.name not in painted:
            fail(f"Joint '{bone.name}' has no weights painted, and its "
                 f"influence box has an axis of no length, so no weights can "
                 f"be made from it.",
                 fix="Give the box a size along that axis under Influence Box "
                     "in the 4DS Object Properties panel, with the joint "
                     "selected in Pose Mode, or paint the joint's weights.")
    if boxless:
        fail((f"Joint '{boxless[0]}' of '{armature.name}' has"
              if len(boxless) == 1 else
              f"{len(boxless)} joints of '{armature.name}' have")
             + " no influence box"
             + (f" ({_quoted(boxless, 6)})" if len(boxless) > 1 else "")
             + ", and the file stores one for every joint.",
             fix=f"Select '{armature.name}' in Object Mode and press Add "
                 f"Missing Influence Boxes in the 4DS Object Properties "
                 f"panel. This skeleton bends no mesh, so "
                 + ("the box moves nothing and its size does"
                    if len(boxless) == 1 else
                    "the boxes move nothing and their size does")
                 + " not matter.")



#: How many renames a fix shows in the popup; the console lists them all.
_RENAMES_SHOWN = 6

#: How a group merges into another in Blender, for a fix to say.
_MERGE_HOW = ("Vertex Weight Mix modifier, the joint's group as A and the "
              "other as B, Mix Mode Add and Vertex Set All, applied")


def validate_vertex_groups(obj, armature, warn, info=None):
    """Every vertex group carrying weight has to name a joint, or what
    becomes of its paint is said.

    A joint takes the weights of the vertex group of its own name and of no
    other. Renaming a joint renames its group with it, but a group renamed by
    hand, one left behind by a deleted joint or a removed morph group, or
    paint brought over from a 3ds Max Biped under the Biped's bone names is
    not written - and what that does depends on what else its vertices hold:

    - weight on a joint as well, adding up to one: nothing, they follow
      their joints as before;
    - weight on a joint as well, falling short of one: that is refused by
      the weight rules, which name the group as the cause;
    - no joint weight at all: they stay with the mesh frame and do not bend
      - unless some joint has no paint of its own and an influence box, and
      then the boxes weight every vertex the paint and the mesh frame's share
      leave free, so they bend after all, just not as painted.

    *info*, where given, takes the console lines: every rename, where the
    message has room for a few.
    """
    if armature is None or obj.data is None:
        return
    # Only the joints hanging from the mesh take part in its skin; a joint
    # the mesh itself hangs from, or one beside it, does not.
    space = JointSpace(armature, obj)
    below = [bone.name for bone in space.joints() if space.below_mesh(bone)]
    joints = set(below)
    # The mesh's own share is how a vertex says "follow the mesh, not a
    # joint" - not a mistake. A morph region's vertex group says which
    # vertices a morph moves, not which joint they follow.
    held = share_group(obj, armature)
    share_index = held[0].index if held is not None else None
    regions = {group.vertex_group for group in obj.ls3d_morph_groups
               if group.vertex_group}
    names = {group.index: group.name for group in obj.vertex_groups}
    unwritten = {index: name for index, name in names.items()
                 if name not in joints and index != share_index
                 and name not in regions}
    if not unwritten:
        return

    shares = shares_of(obj, obj.data, armature)
    alone = set()           # groups on vertices that hold no joint
    alongside = set()       # groups on vertices that hold a joint too
    kept, free = set(), set()   # those vertices, held by the share or not
    for vertex in obj.data.vertices:
        on_joint = any(names.get(entry.group) in joints
                       and entry.weight > EPSILON for entry in vertex.groups)
        for entry in vertex.groups:
            name = unwritten.get(entry.group)
            if name is None or entry.weight <= EPSILON:
                continue
            if on_joint:
                alongside.add(name)
                continue
            alone.add(name)
            (kept if shares.get(vertex.index, 0.0) > EPSILON
             else free).add(vertex.index)
    # A group the weight rules already blame for vertices short of one is
    # said there; here only if it also holds vertices of its own.
    setting = _WeightSetting(obj, armature)
    lost = (set(_weight_faults(obj, setting)[1])
            if setting.share is None or setting.inverted else set())
    leftover = sorted(alongside - set(alone) - lost)
    if not alone and not leftover:
        return

    painted, _taken = influence.painted_joints(obj, obj.data, joints, shares)
    boxed = [name for name in below if name not in painted
             and influence.box_of(armature, name) is not None]
    gone = set(armature.data.bones.keys())
    biped = sorted(name for name in alone if _BIPED.match(name))
    if biped and not painted and boxed and set(biped) == set(alone):
        _warn_biped_painted(obj, armature, biped, joints, shares, warn, info,
                            held, leftover)
        return

    stray = sorted(alone) + leftover
    message = (f"'{obj.name}' has weight in {len(stray)} vertex group(s) that "
               f"match no joint hanging from it"
               + (" and that no morph group uses" if not alone else "")
               + f": {_quoted(stray, 4)}.")
    fixes = []
    if alone:
        count = len(kept) + len(free)
        one = count == 1
        those = (("the 1 vertex" if one else f"the {count:,} vertices")
                 + " with weight only there")
        if free and boxed:
            boxes = (f"weighted from the influence boxes of the joints with "
                     f"no paint of their own ({_quoted(boxed, 3)}) instead")
            if not kept:
                fate = f"{those} {'is' if one else 'are'} {boxes}"
            else:
                # Split in two, each said with its own count: the ones the
                # mesh frame keeps a share of stay with it, and only the rest
                # are left to the boxes.
                stay = ("1 stays with the mesh frame, which keeps a share "
                        "of it" if len(kept) == 1 else
                        f"{len(kept):,} stay with the mesh frame, which keeps "
                        f"a share of them")
                rest = ("the other one is" if len(free) == 1
                        else f"the other {len(free):,} are")
                fate = f"of {those}, {stay}, and {rest} {boxes}"
        else:
            fate = those + (" stays with the mesh frame and does not bend"
                            if one else
                            " stay with the mesh frame and do not bend")
        message += (f" A joint takes only the group of its own name, so that "
                    f"paint is not written: {fate}.")
        deleted = [name for name in sorted(alone)
                   if name in PERSON_JOINTS and name not in gone]
        if deleted:
            message += (f" {_quoted(deleted)} "
                        + ("names a joint" if len(deleted) == 1
                           else "name joints")
                        + " this skeleton no longer has.")
            fixes.append("Put back a joint removed by mistake (Ctrl+Z undoes "
                         "it), or delete its group if it is gone for good.")
        renames, merges = [], []
        groups_now = set(names.values())
        for name in sorted(alone):
            if name in deleted:
                continue
            joint = (_biped_joint(name, joints) if _BIPED.match(name)
                     else _closest_joint(name, joints))
            if joint and joint in groups_now:
                merges.append(f"'{name}' into '{joint}'")
            elif joint:
                renames.append(f"'{name}' to '{joint}'")
        if renames:
            fixes.append(_renames_said(renames, info, obj))
        if merges:
            fixes.append(f"Merge {_quoted_list(merges, _RENAMES_SHOWN)}, the "
                         f"group of the joint each belongs on ({_MERGE_HOW}), "
                         f"then delete the group merged in.")
        if not renames and not merges and len(deleted) < len(alone):
            fixes.append("Rename each group to the joint it is for, and its "
                         "paint is written again.")
    if leftover:
        message += (f" {_quoted(leftover, 4)} "
                    + ("is" if len(leftover) == 1 else "are")
                    + " not written either, and "
                    + ("its" if len(leftover) == 1 else "their")
                    + " vertices follow their joints as before."
                    if alone else
                    (" It is" if len(leftover) == 1 else " They are")
                    + " not written, and "
                    + ("its" if len(leftover) == 1 else "their")
                    + " vertices follow their joints as before.")
        morph_like = all(name.lower().startswith("morph region")
                         for name in leftover)
        fixes.append("Delete " + ("it" if len(leftover) == 1 else "them")
                     + (" if left over from a morph group you removed."
                        if morph_like else " if left over."))
    warn(message, fix=" ".join(fixes))


def _quoted_list(items, limit):
    """"a, b and c" from items already quoted, with "and N more" past
    *limit*."""
    if len(items) > limit:
        return ", ".join(items[:limit]) + f" and {len(items) - limit} more"
    if len(items) < 2:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _renames_said(renames, info, obj):
    """"Rename 'a' to 'b', ..." - the first few, with every one of them in
    the console when there are more."""
    shown = ", ".join(renames[:_RENAMES_SHOWN])
    said = f"Rename each group to its joint: {shown}"
    if len(renames) > _RENAMES_SHOWN:
        more = len(renames) - _RENAMES_SHOWN
        said += (f" and {more} more, listed in the console" if info
                 else f" and {more} more")
    if info is not None and len(renames) > 1:
        info(f"'{obj.name}': the vertex groups to rename after their joints:")
        for rename in renames:
            info(f"    {rename}")
    return said + "."


def _warn_biped_painted(obj, armature, biped, joints, shares, warn, info,
                        held, leftover):
    """Paint on a 3ds Max Biped's bone names, and none on the joints'.

    With no joint painted, every joint with a box is weighted from it, so the
    vertices bend after all - just not as they were painted.
    """
    free = len(obj.data.vertices) - len(shares)
    pairs = [(name, _biped_joint(name, joints)) for name in biped]
    renames = [f"'{name}' to '{joint}'" for name, joint in pairs if joint]
    fixes = [_renames_said(renames, info, obj)] if renames else []
    targets = [joint for _name, joint in pairs if joint]
    if len(set(targets)) < len(targets):
        fixes.append(f"Where two groups go to one joint, rename one and merge "
                     f"the other into it ({_MERGE_HOW}), then delete the one "
                     f"merged in.")
    homeless = [name for name, joint in pairs if not joint]
    if homeless:
        into = (f"merged into '{held[0].name}', the group the Armature "
                f"modifier keeps for the body, or deleted"
                if held is not None and held[1] else "deleted")
        fixes.append(f"A group with no joint of its own, such as "
                     f"'{homeless[0]}', is {into}.")
    if leftover:
        fixes.append(f"Delete {_quoted(leftover, 3)} if left over.")
    fixes.append("Then press Fix Weights.")
    warn(f"'{obj.name}' has its weights painted on {len(biped)} vertex "
         f"group(s) named like the bones of a 3ds Max Biped "
         f"({_quoted(biped, 4)}) and on none named after its joints. A joint "
         f"takes only the group of its own name, so that paint is not "
         f"written: the {free:,} vertices not kept with the mesh frame are "
         f"weighted from the joints' influence boxes instead (Make Weights "
         f"From Boxes shows them in Blender).",
         fix=" ".join(fixes))


#: A bone of a 3ds Max Biped: "Bip01 L Forearm", "Bip01 Spine1".
_BIPED = re.compile(r"^Bip\d+[ _]", re.IGNORECASE)

#: Which of the game's joints each part of a Biped comes closest to. The
#: pelvis and the tail have no joint of their own and stay with the mesh.
_BIPED_PARTS = (
    ("clavicle", "shoulder"), ("upperarm", "arm"), ("forearm", "elbow"),
    ("finger", "hand"), ("hand", "hand"), ("thigh", "thigh"),
    ("calf", "shin"), ("toe", "foot"), ("foot", "foot"),
    ("spine2", "back3"), ("spine1", "back2"), ("spine", "back1"),
    ("neck", "back3"), ("head", "neck"),
)


#: A Biped spine link above the second, which the game's skeleton has no
#: joint for: the top of the back takes it.
_BIPED_UPPER_SPINE = re.compile(r"^spine([2-9]|\d\d)")


def _biped_joint(name, joints):
    """The joint a Biped bone's weights belong on, or ``None``."""
    words = name.lower().replace("_", " ").split()
    side = next((w for w in words[1:] if w in ("l", "r")), None)
    part = "".join(w for w in words[1:] if w not in ("l", "r"))
    # A side written against the part, 'LUpperArm': no part's name starts
    # with either letter, so one in front of a part is a side.
    if side is None and part[:1] in ("l", "r") and any(
            part[1:].startswith(key) for key, _joint in _BIPED_PARTS):
        side, part = part[0], part[1:]
    if _BIPED_UPPER_SPINE.match(part):
        part = "spine2"
    for key, joint in _BIPED_PARTS:
        if part.startswith(key):
            wanted = f"{side}_{joint}" if side and joint not in (
                "back1", "back2", "back3", "neck") else joint
            return wanted if wanted in joints else None
    return None


def validate_skinned_mesh(obj, wants_shape_keys, type_name, fail):
    """Structural requirements a Single Mesh / Single Morph has to meet.

    True when its weights can be read and checked: it has geometry, an
    armature, and a binding that says how its vertices are shared (see
    :func:`binding_problem`). A mesh with no armature at all is refused
    where the frames are put in order, so it is not said again here.
    """
    mesh = obj.data
    if mesh is None or not mesh.vertices:
        fail(f"{type_name} '{obj.name}' has no geometry.",
             fix="Give it vertices, or change its visual type.")
        return False

    shape_keys = mesh.shape_keys
    has_keys = bool(shape_keys and len(shape_keys.key_blocks) > 1)
    # A Single Morph with nothing to morph is written with an empty morph
    # block, which the game ships thirteen of - so that is said by the morph
    # group check rather than refused here.
    if not wants_shape_keys and has_keys:
        fail(f"{type_name} '{obj.name}' has shape keys; a Single Mesh cannot "
             f"carry both weights and morph targets.",
             fix="Remove the shape keys, or change the visual type to Single "
                 "Morph.")

    armature = find_armature(obj)
    if armature is None:
        return False
    problem = binding_problem(obj, armature)
    if problem is not None:
        message, fix = problem
        fail(message, fix=fix)
        return False
    # No painted weights is not a fault: a joint with none has its weights made
    # from its influence box.
    return True


def validate_character_name(obj, type_name, warn, name_taken=None):
    """A skinned mesh the game's character animations can move.

    Those animations move the body - a crouch, a side roll - through the
    frame called ``base``, matched by its exact name, and only turn the joints.
    A skinned mesh called anything else keeps still through them while its
    limbs bend. The game's own animals are the exception, with animations of
    their own keyed to their own names, so this warns rather than refuses.

    *name_taken* is ``(its collections, whether it is in this scene)`` for
    another object of the file that already has the name. Blender gives a
    name to one object only, so renaming this one would quietly give it
    another, and the fix has to say which object to rename first.
    """
    if obj.name == C.CHARACTER_MESH_NAME:
        return
    name = C.CHARACTER_MESH_NAME
    fix = f"Rename the mesh to '{name}'."
    if name_taken is not None:
        collections, in_scene = name_taken
        where = (f"in the collection '{collections[0]}'" if collections
                 else "in no collection")
        where += ", in this scene" if in_scene else ", not in this scene"
        fix += (f" Another object in this file already has that name "
                f"('{name}', {where}), and Blender gives a name to one object "
                f"only, so rename that one first, or export this character "
                f"from a file of its own.")
    warn(f"{type_name} '{obj.name}' is not called "
         f"'{name}'. The game's character animations move "
         f"the body through the frame of that name and only turn the joints, "
         f"so they will not move this mesh: the limbs bend, but the body stays "
         f"where it stood through a crouch or a roll.",
         fix=fix + " A model played only by animations made for it, keyed to "
                   "its own name - as the game's birds and dogs are - can "
                   "keep its name.")


# ── Morph groups ──────────────────────────────────────────────────────────────
def validate_morph_groups(obj, lods, type_name, fail, warn):
    """Every target a shape key the mesh has, on every level that morphs.

    A target naming a shape key a level does not have - one renamed in the
    Shape Keys list drops out of its group that way - would be written as
    something it is not, so it is refused. So is a level with none of the
    groups' shape keys ahead of one that has them: the game gives each
    level's shapes to the mesh level of the same number, and a level left
    out would hand every later level's shapes to the wrong mesh. Shape keys
    no group holds are left out of the file, and said so.
    """
    groups = obj.ls3d_morph_groups
    keys = obj.data.shape_keys if obj.data is not None else None
    # The first shape key is the mesh's own shape, which no group needs.
    spare = [block.name for block in keys.key_blocks][1:] if keys else []
    if not groups:
        warn(f"'{obj.name}' is set to {type_name} but has no morph groups, so "
             f"it is written with no morph targets"
             + (f" and its {len(spare)} shape key(s) besides the first are "
                f"left out of the file." if spare else "."),
             fix="Add a morph group in the 4DS Morph tab if it should morph.")
        return

    if len(groups) > MAX_MORPH_GROUPS:
        fail(f"'{obj.name}' has {len(groups)} morph groups, and a morph holds "
             f"at most {MAX_MORPH_GROUPS}.",
             fix="Join groups, or remove those not needed.")
        return
    crowded = [group for group in groups
               if len(group.targets) > MAX_MORPH_TARGETS]
    for group in crowded:
        fail(f"Morph group '{group.name}' of '{obj.name}' has "
             f"{len(group.targets)} targets, and a morph holds at most "
             f"{MAX_MORPH_TARGETS}, the basis included.",
             fix="Remove targets from the group.")
    if crowded:
        return

    if max((len(g.targets) for g in groups), default=0) == 0:
        warn(f"'{obj.name}' is set to {type_name} but no morph group has any "
             f"targets; no morph data will be written.",
             fix="Add targets to a morph group, or change the visual type.")
        return

    named = []
    for group in groups:
        for target in group.targets:
            if target.shape_key_name not in named:
                named.append(target.shape_key_name)
    held = set(named)
    left_out = [name for name in spare if name not in held]
    if left_out:
        warn(f"'{obj.name}' has {len(left_out)} shape key(s) that no morph "
             f"group holds, {_quoted(left_out, 6)}, so they are left out of "
             f"the file.",
             fix="Add each one to a morph group in the 4DS Morph tab, or "
                 "delete it.")

    def morphs(lod_obj):
        blocks = lod_obj.data.shape_keys
        return blocks is not None and any(blocks.key_blocks.get(name)
                                          for name in named if name)

    keyed = [morphs(lod_obj) for lod_obj in lods]
    if not any(lod_obj.data.shape_keys for lod_obj in lods):
        warn(f"'{obj.name}': none of the shape keys named in its morph groups "
             f"exist on the mesh; no morph data will be written.",
             fix="Point the morph targets at shape keys the mesh actually has.")
        return
    if not _morph_levels_in_order(obj, lods, keyed, named, fail):
        return

    for group in groups:
        missing = {}
        for lod_obj, morphing in zip(lods, keyed):
            if not morphing:
                continue
            blocks = lod_obj.data.shape_keys.key_blocks
            for index, target in enumerate(group.targets):
                if blocks.get(target.shape_key_name) is None:
                    missing.setdefault(index, []).append(lod_obj.name)
        if missing:
            _refuse_missing_keys(obj, group, missing, fail)
    _validate_speaking_face(obj, groups, warn)


def _morph_levels_in_order(obj, lods, keyed, named, fail):
    """Refuse a level with none of the groups' shape keys ahead of one with
    them; True when the levels that morph come first, as they must."""
    if True not in keyed:
        return True
    last = len(keyed) - 1 - keyed[::-1].index(True)
    gap = next((level for level in range(last) if not keyed[level]), None)
    if gap is None:
        return True
    later = next(level for level in range(gap + 1, len(keyed)) if keyed[level])
    hole, after = lods[gap], lods[later]
    keys = _quoted([name for name in named if name], 4)
    where = (f"is detail level {gap} of the morph '{obj.name}' but has"
             if gap else "has")
    after_keys = ("the levels after it" if later + 1 < len(lods)
                  else "it")
    fail(f"'{hole.name}' {where} none of the shape keys its morph groups use "
         f"({keys}), while '{after.name}' after it has them. The game gives "
         f"each level's shapes to the mesh level of the same number, so the "
         f"shapes made for '{after.name}' would be written onto the vertices "
         f"of '{hole.name}', which they do not fit.",
         fix=f"Give '{hole.name}' the shape keys {keys} under the same names, "
             f"or remove the shape keys from '{after.name}' and {after_keys}"
             f", so that only the first levels change shape."
             if after_keys != "it" else
             f"Give '{hole.name}' the shape keys {keys} under the same names, "
             f"or remove the shape keys from '{after.name}', so that only the "
             f"first levels change shape.")
    return False


#: Ordinal words for the first few targets of a group.
_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth",
             "seventh", "eighth", "ninth", "tenth")


def _ordinal(index):
    if index < len(_ORDINALS):
        return _ORDINALS[index]
    number = index + 1
    tail = {1: "st", 2: "nd", 3: "rd"}.get(
        number % 10 if number % 100 not in (11, 12, 13) else 0, "th")
    return f"{number}{tail}"


def _refuse_missing_keys(obj, group, missing, fail):
    """One refusal for a morph group's targets naming shape keys a level it
    morphs on does not have."""
    target_names = [group.targets[index].shape_key_name for index in missing]
    levels = sorted({name for names in missing.values() for name in names},
                    key=lambda name: (name != obj.name, name))
    where = _quoted(levels)
    renamed = ("A shape key renamed in the Shape Keys list drops out of its "
               "morph group this way.")
    if len(missing) == 1:
        index = next(iter(missing))
        name = target_names[0]
        which = ("its basis, the first of its targets," if index == 0 else
                 f"its {_ordinal(index)} target (the basis is the first)")
        named = (f"names the shape key '{name}', which {where} "
                 f"{'does' if len(levels) == 1 else 'do'} not have"
                 if name else "names no shape key")
        result = ("so none of its targets could be written as it moves"
                  if index == 0 else
                  "so that target would never change the shape")
        fail(f"Morph group '{group.name}' of '{obj.name}': {which} {named}, "
             f"{result}." + (f" {renamed}" if name else ""),
             fix=f"In the 4DS Morph tab, point that target at one of the "
                 f"shape keys of {where} again, or remove the target from the "
                 f"group.")
        return
    fail(f"Morph group '{group.name}' of '{obj.name}': {len(missing)} of its "
         f"targets name shape keys {where} "
         f"{'does' if len(levels) == 1 else 'do'} not have "
         f"({_quoted([name or '(none)' for name in target_names], 4)}), so "
         f"they would never change the shape. {renamed}",
         fix=f"In the 4DS Morph tab, point those targets at shape keys of "
             f"{where} again, or remove them from the group.")


#: What a talking character's face moves through: three morph groups, each
#: a basis and four mouth shapes.
SPEECH_GROUPS = 3
SPEECH_TARGETS = 5


def _validate_speaking_face(obj, groups, warn):
    """A body the game can make talk.

    When a person talks, the game moves the face of the Single Morph called
    'base' through three morph groups, setting each one's basis and four
    targets. A part it does not find simply never moves - nothing breaks,
    but the face is silent where the game's own characters speak, and all
    135 of them have exactly that layout.
    """
    if (obj.name != C.CHARACTER_MESH_NAME
            or _visual_type(obj) != C.VISUAL_SINGLEMORPH or not groups):
        return
    said = []
    if len(groups) < SPEECH_GROUPS:
        said.append(f"'{obj.name}' has {len(groups)} morph group(s), and when "
                    f"a character talks the game moves its face through "
                    f"{SPEECH_GROUPS}, so the part of the face the missing "
                    f"ones would move stays still in speech.")
    elif len(groups) > SPEECH_GROUPS:
        said.append(f"'{obj.name}' has {len(groups)} morph groups, and when a "
                    f"character talks the game moves its face through the "
                    f"first {SPEECH_GROUPS} only, so the others stay still in "
                    f"speech.")
    for group in list(groups)[:SPEECH_GROUPS]:
        count = len(group.targets)
        if count < SPEECH_TARGETS:
            shapes = max(count - 1, 0)
            said.append(f"'{group.name}' holds "
                        + (f"its basis and {shapes} target(s)" if count
                           else "no targets")
                        + f" where speech uses {SPEECH_TARGETS - 1}, so "
                        + f"{SPEECH_TARGETS - 1 - shapes} of the mouth shapes "
                        + "do nothing when the character talks.")
        elif count > SPEECH_TARGETS:
            said.append(f"'{group.name}' holds {count - 1} targets besides "
                        f"its basis, and speech uses the first "
                        f"{SPEECH_TARGETS - 1} only.")
    if said:
        warn(" ".join(said),
             fix=f"Give '{obj.name}' {SPEECH_GROUPS} morph groups, each a "
                 f"basis and {SPEECH_TARGETS - 1} targets, as every character "
                 f"the game ships has them, or none for a face that does not "
                 f"talk.")



# ── Textures ──────────────────────────────────────────────────────────────────
# The game's image loader is narrow in ways nothing in Blender hints at, and a
# texture it cannot read is not an export failure: the model file is perfectly
# valid, the surface just comes out wrong in game. So everything here is said
# out loud rather than refused.
#
# Every rule below was measured against the 4651 textures the game ships, which
# are plain 40-byte-header BMPs, uncompressed, at 8 or 24 bits.

#: The only two extensions the loader recognizes; see the constant itself.
TEXTURE_EXTENSIONS = C.TEXTURE_EXTENSIONS

#: What the fix line says for anything the material panel's button repairs.
FIX_WITH_BUTTON = ("Press Fix Texture File under the texture in the material "
                   "panel - or, for an animated one, Fix Frame Files in its "
                   "Texture Animation box.")

#: The loader's BMP and TGA limits, shared with the repair that fixes them.
BMP_INFO_HEADER_BYTES = C.BMP_INFO_HEADER_BYTES
BMP_BIT_DEPTHS = C.BMP_BIT_DEPTHS
TGA_COMPRESSED_TYPES = C.TGA_COMPRESSED_TYPES
TGA_ORIGIN_RIGHT = C.TGA_ORIGIN_RIGHT

#: Where the animated-texture frame counter writes its two digits: this far
#: back from the end of the name, followed by a dot and the extension.
ANIMATED_NAME_TAIL = 6


def _power_of_two(value):
    return value > 0 and (value & (value - 1)) == 0


def next_power_of_two(value):
    """The side the game loads a texture at: *value* rounded up to a power of two."""
    side = 1
    while side < value:
        side *= 2
    return side


def _size_problems(width, height):
    """Sides that are not a power of two, each checked on its own.

    The game rounds each side up to the next power of two independently and
    enlarges the image to fit with no smoothing, so the message names which side
    is off and the size it will actually be drawn at.
    """
    wide_ok = _power_of_two(width)
    high_ok = _power_of_two(height)
    if wide_ok and high_ok:
        return []
    wide_up = next_power_of_two(width)
    high_up = next_power_of_two(height)
    if not wide_ok and not high_ok:
        which = (f"width {width} and height {height} are not a power of two, "
                 f"the game rounds them up to {wide_up} and {high_up}")
    elif not wide_ok:
        which = (f"width {width} is not a power of two, the game rounds it up "
                 f"to {wide_up}")
    else:
        which = (f"height {height} is not a power of two, the game rounds it "
                 f"up to {high_up}")
    return [(f"is {width}x{height}: {which}",
             f"Resize it to {wide_up}x{high_up} in an image editor.")]


def texture_problems(path):
    """What the game's loader would make of the image at *path*.

    Returns ``[(problem, fix)]``. Only the header is read, so this is cheap
    enough to run over every material on every export.
    """
    problems = []
    extension = os.path.splitext(path)[1].lower()
    if extension not in TEXTURE_EXTENSIONS:
        return [(f"is {extension or 'a file with no extension'}, and the game "
                 f"reads only .bmp and .tga",
                 "Convert it to a 24-bit .bmp.")]

    try:
        with open(path, "rb") as handle:
            head = handle.read(64)
    except OSError as exc:
        return [(f"could not be read ({exc.strerror or exc})",
                 "Check the file is where the material says it is.")]

    if extension == ".tga":
        if len(head) < 18:
            return [("is too short to be a Targa", "Re-save it.")]
        image_type = head[2]
        descriptor = head[17]
        width, height = struct.unpack("<HH", head[12:16])
        if image_type in TGA_COMPRESSED_TYPES:
            problems.append((
                "is a run-length encoded Targa, and the loader reads Targa "
                "pixels straight through without unpacking them",
                FIX_WITH_BUTTON))
        if descriptor & TGA_ORIGIN_RIGHT:
            problems.append((
                "is a right-to-left Targa; the loader notices and then reads "
                "it left-to-right anyway, so it comes out mirrored",
                FIX_WITH_BUTTON))
        return problems + _size_problems(width, height)

    if head[:2] != b"BM":
        return [("does not start with a BMP signature",
                 "Re-save it as a Windows .bmp.")]
    if len(head) < 34:
        return [("is too short to hold a BMP header", "Re-save it.")]

    pixel_offset = struct.unpack("<I", head[10:14])[0]
    header_size = struct.unpack("<I", head[14:18])[0]
    width, height, _planes, depth, compression = struct.unpack("<iihhI",
                                                               head[18:34])

    if header_size != BMP_INFO_HEADER_BYTES:
        slide = pixel_offset - (14 + BMP_INFO_HEADER_BYTES)
        named = {108: "BITMAPV4HEADER", 124: "BITMAPV5HEADER"}.get(header_size)
        pixels_out = abs(slide) * 8 // max(depth, 1)
        problems.append((
            f"has a {header_size}-byte info header"
            + (f" ({named})" if named else "")
            + f" and the loader reads exactly {BMP_INFO_HEADER_BYTES}, so it "
              f"starts taking pixels {abs(slide)} byte(s) "
            + ("early" if slide > 0 else "late")
            + f". The image arrives about {pixels_out} pixel(s) out of place "
              f"and every UV on it lands somewhere else",
            FIX_WITH_BUTTON))
    elif not compression:
        entries = struct.unpack("<I", head[46:50])[0] if len(head) >= 50 else 0
        palette = 4 * (entries or ((1 << depth) if 0 < depth <= 8 else 0))
        expected = 14 + BMP_INFO_HEADER_BYTES + palette
        if pixel_offset != expected:
            problems.append((
                f"keeps its pixels at byte {pixel_offset}, but the loader reads "
                f"them straight after the header and palette, at byte "
                f"{expected}, so the image arrives out of place",
                FIX_WITH_BUTTON))

    if height < 0:
        problems.append((
            "stores its rows top to bottom, which the loader cannot read, so "
            "nothing is drawn with it",
            FIX_WITH_BUTTON))

    if compression:
        problems.append((
            f"uses BMP compression {compression}, which the loader refuses "
            f"outright, so nothing is drawn with it",
            FIX_WITH_BUTTON))

    if depth not in BMP_BIT_DEPTHS:
        problems.append((
            f"is {depth} bits per pixel, and the loader can expand only "
            f"{', '.join(str(d) for d in BMP_BIT_DEPTHS)}",
            FIX_WITH_BUTTON))

    return problems + _size_problems(width, abs(height))


def animated_name_problem(name, frames):
    """Whether the frame counter can spell *name*'s frames, as ``(problem, fix)``.

    The game builds each frame's file name by writing two digits a fixed
    distance back from the end of the one it was given, then a dot. A name not
    shaped ``<base><two digits>.<extension>`` gets those digits written over
    whatever happens to sit there.
    """
    if frames < 2:
        return None
    if len(name) < ANIMATED_NAME_TAIL:
        return (f"is animated, and '{name}' is too short for the frame "
                f"counter, which writes two digits {ANIMATED_NAME_TAIL} "
                f"characters back from the end of the name",
                "Name the frames like 'WATER00.BMP', numbered from 00.")
    tail = name[-ANIMATED_NAME_TAIL:]
    if not (tail[:2].isdigit() and tail[2] == "."):
        return (f"is animated, but '{name}' does not end in two digits, a dot "
                f"and a three-letter extension, so the frame counter writes "
                f"its digits over the middle of the name",
                "Name the frames like 'WATER00.BMP', numbered from 00.")
    return None
