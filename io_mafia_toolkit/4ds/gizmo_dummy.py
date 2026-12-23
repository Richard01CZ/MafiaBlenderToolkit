"""Drag handles for a dummy's box, and for a mirror's view box.

A dummy is a named box on a frame, and the game's own are nearly all the same
box: 19,042 of its 19,206 are a cube standing centered on the frame, and the
7,701 that are not cubes to look at were stretched by the frame's scale. So that
is what the handles change. Dragging a face scales the dummy and moves it so
that the face opposite stays put, which keeps the box centered on its frame as
it was.

It matters beyond looking like the original. The game multiplies the box by the
scale everywhere it reads one, but in several places takes the frame's position
for the middle of the volume. Moving one face by rewriting the box's own numbers
leaves the frame off to one side, and what asks by the middle then misses.

That is the first of three things a drag can do, and the one it does unless told
otherwise. The box alone can be changed instead, its frame staying where it is,
which is how 84 of the game's own come to stand off to one side; and the whole
dummy can be moved.

There are six handles on the faces and twelve on the edges, an edge moving the
two faces that meet in it. What they snap to, and in what steps they go, is
Blender's own snap menu to say - see :mod:`.box_snap`.

The handles are drawn and dragged here rather than by one of Blender's stock
gizmos. The stock arrow shows where a drag began as feedback, which on a handle
already sitting on the thing it moves reads as a second handle stuck behind the
first until you let go. Owning the draw means one handle is drawn, once,
wherever the face currently is.

Nothing here is stored. The handles are placed from the object's transform and
its box every time the view redraws, and a drag writes straight into the
transform and the box the export reads.
"""

import math

import bpy
import gpu
from bpy_extras.view3d_utils import (location_3d_to_region_2d,
                                   region_2d_to_origin_3d,
                                   region_2d_to_vector_3d)
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector

from ..common import constants as C
from . import box_snap

#: The six faces, as (axis, outward sign). Blender axis order.
FACES = ((0, -1), (0, 1), (1, -1), (1, 1), (2, -1), (2, 1))

#: The twelve edges, each as the two faces that meet in it.
EDGES = tuple((first, second) for first in range(len(FACES))
              for second in range(first + 1, len(FACES))
              if FACES[first][0] != FACES[second][0])

#: How the handles are drawn at rest, and how solid they are. Muted on purpose:
#: at rest they should read as somewhere to grab, not compete with the box.
HANDLE_COLOR = (0.55, 0.55, 0.55)
HANDLE_ALPHA = 0.7
#: ... and under the cursor they take the theme's own selection color, so
#: grabbing one looks like grabbing anything else in Blender. The fallback is
#: Blender's default active orange, for when the theme cannot be read.
HANDLE_COLOR_HIGHLIGHT = (1.0, 0.627451, 0.156863)
HANDLE_ALPHA_HIGHLIGHT = 1.0

#: Size of the grab box, before Blender scales it to hold a steady size on
#: screen. Small enough to sit on a face without hiding it.
HANDLE_SCALE = 0.09

#: Size of the bar on an edge, the same way.
EDGE_SCALE = 0.06

#: How far on screen an edge's bar has to stand from every face's handle to be
#: offered, and from a bar nearer the eye, in pixels. Clicked in a window, a
#: bar loses to a face's handle at 14 pixels and to another bar at 8.
EDGE_ROOM, BAR_ROOM = 18.0, 12.0

#: The dot showing what a face or an edge has landed on, in pixels.
LANDED_DOT = 11.0

#: How nearly an edge may lie across the view - the cosine of the angle between
#: them - before the plane it moves in is seen too flat to drag in, and the
#: drag follows the pointer across the screen instead.
ACROSS = 0.25

#: How nearly one of an edge's two ways has to run across the screen, by the same
#: measure, for an edge seen side on to keep to it and leave the other alone.
STRAIGHT = 0.9

#: How close two opposite faces may come. A box that has been dragged inside
#: out is not something the format can express, so the drag stops here instead.
MIN_THICKNESS = 1.0e-4

#: How much finer a drag gets while the precise modifier is held.
PRECISE_FACTOR = 0.1


def push_undo(message):
    """Make what a drag just did a step of its own, for Ctrl+Z to take back.

    A gizmo writes straight into what it drags and nothing of that reaches the
    undo stack by itself: without this, taking a drag back steps over it to
    whatever was done before it instead. Pushed once the drag is let go, so a
    drag is one step however many times the pointer moved.
    """
    try:
        bpy.ops.ed.undo_push(message=message)
    except (RuntimeError, AttributeError):
        pass

#: How nearly the handle's axis may point at the camera - the square of the
#: sine of the angle between it and the view - before a place on screen says
#: nothing about a place along it, and the drag holds still rather than leaping.
EDGE_ON = 1.0e-6


def _rotation_onto(axis, sign):
    """A rotation taking the gizmo's own +Z onto *axis* in the given direction."""
    direction = Vector((0.0, 0.0, 0.0))
    direction[axis] = float(sign)
    return direction.to_track_quat("Z", "Y").to_matrix().to_4x4()


#: Built once: the six rotations never change, only the transform they hang off.
FACE_ROTATIONS = tuple(_rotation_onto(axis, sign) for axis, sign in FACES)


def _cube_tris(half=1.0):
    """A cube as triangles, which is what a custom gizmo shape wants."""
    corners = [Vector((x * half, y * half, z * half))
               for z in (-1.0, 1.0) for y in (-1.0, 1.0) for x in (-1.0, 1.0)]
    quads = ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1),
             (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3))
    tris = []
    for a, b, c, d in quads:
        tris += [corners[a], corners[b], corners[c],
                 corners[a], corners[c], corners[d]]
    return tris


def _cone_tris(radius=0.8, back=0.8, tip=1.6, segments=12):
    """A cone pointing along the gizmo's own +Z, as triangles.

    The handles that slide a box carry this instead of the grab box the ones
    that resize it carry: two kinds of handle sitting side by side on the same
    box should not be the same shape, or the only thing telling them apart is
    their color.
    """
    apex = Vector((0.0, 0.0, tip))
    middle = Vector((0.0, 0.0, -back))
    rim = []
    for step in range(segments):
        angle = math.tau * step / segments
        rim.append(Vector((math.cos(angle) * radius, math.sin(angle) * radius,
                           -back)))
    tris = []
    for step in range(segments):
        first, second = rim[step], rim[(step + 1) % segments]
        tris += [first, second, apex]           # the side
        tris += [second, first, middle]         # and the base, facing back
    return tris


HANDLE_TRIS = _cube_tris()
ARROW_TRIS = _cone_tris()
#: A bar lying along the gizmo's own +Z, so an edge's handle lies along it.
BAR_TRIS = [Vector((v.x * 0.45, v.y * 0.45, v.z * 2.2)) for v in HANDLE_TRIS]


def is_dummy(obj):
    """True for a cube empty that stands for a dummy, and nothing else.

    A dummy is a box, so the cube is the only shape it can be. An empty of any
    other shape is somebody's own helper and gets no handles.
    """
    if obj is None or obj.type != "EMPTY":
        return False
    if obj.empty_display_type != "CUBE":
        return False
    try:
        return int(obj.ls3d_frame_type) == C.FRAME_DUMMY
    except (AttributeError, TypeError, ValueError):
        return False


def _box(obj):
    """The box the handles work on, from the one place that decides it.

    Read through the viewport's own accessor rather than off the properties, so
    an empty that has never been given a box - one you added yourself and set
    to Dummy - falls back to the size it is drawn at instead of collapsing every
    handle onto the origin.
    """
    from .viewport import dummy_box
    return dummy_box(obj)


def _stretch(obj, axis):
    """World units in one of the box's own along *axis*, every parent counted.

    4,713 of the game's dummies hang from something scaled.
    """
    return obj.matrix_world.to_3x3().col[axis].length


def box_size(obj):
    """How big the dummy's box stands in the scene, along its own axes."""
    low, high = _box(obj)
    return tuple(abs(high[axis] - low[axis]) * _stretch(obj, axis)
                 for axis in range(3))


def part_center(obj, faces):
    """The middle of a face, or of the edge two faces meet in, in the world."""
    low, high = _box(obj)
    center = Vector([(low[axis] + high[axis]) * 0.5 for axis in range(3)])
    for index in faces:
        axis, sign = FACES[index]
        center[axis] = (high if sign > 0 else low)[axis]
    return obj.matrix_world @ center


def _outward(matrix, index):
    """The way a face looks, in the world of the dummy standing at *matrix*."""
    axis, sign = FACES[index]
    return (matrix.to_3x3().col[axis] * sign).normalized()


def handle_matrix(obj, index):
    """Where a face's handle sits and which way it points, in world space.

    Centered on the face it moves: a handle belongs to a face, so it sits in the
    middle of that face rather than wherever the object's origin happens to put
    it. Nothing of the object's scale is left in it, since a gizmo matrix
    carrying an uneven one skews the handle and makes it awkward to hit.
    """
    return (Matrix.Translation(part_center(obj, (index,)))
            @ _outward(obj.matrix_world, index).to_track_quat("Z", "Y").to_matrix().to_4x4())


def edge_matrix(obj, faces):
    """Where an edge's bar sits, its own +Z lying along the edge."""
    axis = ({0, 1, 2} - {FACES[index][0] for index in faces}).pop()
    along = obj.matrix_world.to_3x3().col[axis].normalized()
    return (Matrix.Translation(part_center(obj, faces))
            @ along.to_track_quat("Z", "Y").to_matrix().to_4x4())


class BoxDrag:
    """A dummy as a drag found it, and what the drag makes of it.

    Everything is worked out from how the dummy stood when the drag began, never
    from the step before, so no rounding gathers over a long drag and letting go
    where it started leaves the very numbers it had.
    """

    def __init__(self, obj, mode=C.DRAG_SCALE):
        self.obj = obj
        self.mode = mode
        self.stored = tuple(obj.bbox_min), tuple(obj.bbox_max)
        self.location = obj.location.copy()
        self.scale = obj.scale.copy()
        self.basis = obj.matrix_basis.to_3x3()
        self.world = obj.matrix_world.copy()
        self.inverse = self.world.inverted_safe()
        self.low, self.high = _box(obj)
        self.stretch = tuple(_stretch(obj, axis) for axis in range(3))

    def _face(self, index):
        axis, sign = FACES[index]
        return (self.high if sign > 0 else self.low)[axis]

    def size(self, axis):
        return abs(self.high[axis] - self.low[axis]) * self.stretch[axis]

    def travel_to(self, index, point):
        """How far out a face has to go for *point* to lie in it."""
        axis, sign = FACES[index]
        place = (self.inverse @ point)[axis]
        return (place - self._face(index)) * sign * self.stretch[axis]

    def drag(self, travels):
        """Take faces out by ``{face: world units}``, the way the mode has it."""
        {C.DRAG_SCALE: self.resize, C.DRAG_BOX: self.reshape,
         C.DRAG_MOVE: self.slide}[self.mode](travels)

    def resize(self, travels):
        """Move faces out by ``{face: world units}``, their opposites staying.

        The frame is scaled to the new size and moved to where that leaves the
        opposite face standing, so the box's own numbers are not touched and its
        middle stays where it was on the frame.
        """
        scale, shift = self.scale.copy(), Vector((0.0, 0.0, 0.0))
        for index, travel in travels.items():
            axis, sign = FACES[index]
            size = self.size(axis)
            if size <= 0.0 or travel == 0.0:
                continue                # no thickness is nothing to scale
            factor = max(size + travel, MIN_THICKNESS) / size
            scale[axis] = self.scale[axis] * factor
            opposite = (self.low if sign > 0 else self.high)[axis]
            shift[axis] = (1.0 - factor) * opposite
        self.obj.scale = scale
        self.obj.location = self.location + self.basis @ shift

    def reshape(self, travels):
        """Move faces out on the box alone, the frame staying where it is.

        Written in full: the box may have been standing in for an empty that
        never had one, and the moment it is dragged it becomes a real box.
        """
        low, high = list(self.low), list(self.high)
        for index, travel in travels.items():
            axis, sign = FACES[index]
            if self.stretch[axis] <= 0.0:
                continue
            face = self._face(index) + travel * sign / self.stretch[axis]
            least = MIN_THICKNESS / self.stretch[axis]
            if sign > 0:
                high[axis] = max(face, low[axis] + least)
            else:
                low[axis] = min(face, high[axis] - least)
        self.obj.bbox_min, self.obj.bbox_max = low, high

    def slide(self, travels):
        """Move the whole box by the same measure, its size staying."""
        shift = Vector((0.0, 0.0, 0.0))
        for index, travel in travels.items():
            axis, sign = FACES[index]
            if self.stretch[axis] > 0.0:
                shift[axis] = travel * sign / self.stretch[axis]
        self.obj.scale = self.scale
        self.obj.location = self.location + self.basis @ shift

    def size_now(self):
        """The box's size as the drag has it, ahead of the scene catching up."""
        low, high = _box(self.obj)
        return tuple(abs(high[axis] - low[axis]) * self.stretch[axis]
                     * (self.obj.scale[axis] / self.scale[axis]
                        if self.scale[axis] else 1.0) for axis in range(3))

    def moved(self):
        """How far the dummy has gone, in the world."""
        step = self.basis.inverted_safe() @ (self.obj.location - self.location)
        return self.world.to_3x3() @ step

    def restore(self):
        self.obj.scale = self.scale
        self.obj.location = self.location
        self.obj.bbox_min, self.obj.bbox_max = self.stored

    def changed(self):
        return (self.obj.scale != self.scale
                or self.obj.location != self.location
                or (tuple(self.obj.bbox_min),
                    tuple(self.obj.bbox_max)) != self.stored)


def is_centered(obj):
    """True for a box standing centered on its frame, as nearly all do."""
    low, high = _box(obj)
    size = max(max(abs(v) for v in low), max(abs(v) for v in high))
    return all(abs(low[axis] + high[axis]) <= 1.0e-5 * size for axis in range(3))


def center_on_box(obj):
    """Stand the frame in the middle of its box, with nothing seen to move.

    What hangs from the dummy stays where it is as well: each child is brought
    back by as much as the dummy went.
    """
    low, high = _box(obj)
    middle = Vector([(low[axis] + high[axis]) * 0.5 for axis in range(3)])
    half = [(high[axis] - low[axis]) * 0.5 for axis in range(3)]
    obj.location = obj.location + obj.matrix_basis.to_3x3() @ middle
    obj.bbox_min = [-value for value in half]
    obj.bbox_max = half
    for child in obj.children:
        if child.matrix_parent_inverse != Matrix.Identity(4) or is_keyed(child):
            child.matrix_parent_inverse = (Matrix.Translation(-middle)
                                           @ child.matrix_parent_inverse)
        elif child.type == "ARMATURE":
            # Its own location is kept for the body's movement; the place it
            # stands at is its Delta Transform.
            child.delta_location = child.delta_location - middle
        else:
            child.location = child.location - middle


def is_keyed(obj):
    """True when an animation says where *obj* stands."""
    data = obj.animation_data
    return data is not None and (data.action is not None
                                 or len(data.nla_tracks) > 0
                                 or len(data.drivers) > 0)


def highlight_color(context):
    """The color a handle takes under the cursor, from the user's own theme."""
    try:
        return tuple(context.preferences.themes[0].view_3d.object_active)
    except (AttributeError, IndexError, TypeError):
        return HANDLE_COLOR_HIGHLIGHT


def _along(region, rv3d, origin, axis, mouse):
    """How far along the line through *origin* the pointer at *mouse* is.

    The point on the line nearest the view's ray through the pointer, so the
    handle sits under the pointer wherever it is on screen and however the
    view is turned. ``None`` when the line points at the camera, where the
    pointer says nothing about a place along it.
    """
    start = region_2d_to_origin_3d(region, rv3d, mouse)
    ray = region_2d_to_vector_3d(region, rv3d, mouse)
    if start is None or ray is None:
        return None
    across = origin - start
    a, b, c = axis.dot(axis), axis.dot(ray), ray.dot(ray)
    d, e = axis.dot(across), ray.dot(across)
    square = a * c - b * b
    if square <= EDGE_ON * a * c:
        return None
    return (b * e - c * d) / square


def drag_distance(context, matrix, start_mouse, mouse):
    """How far along the handle's axis the pointer has been dragged.

    *matrix* is where the handle stood when the drag began: its own +Z is the
    axis, one world unit long. The pointer is followed to the nearest point on
    that axis, at the start and now, so the face under it stays under it. It
    used to be measured as pixels along the axis drawn a whole unit out, and in
    perspective a unit out is not the same size as near the handle: a face
    turned toward the view lagged the pointer and the face opposite ran ahead
    of it. Returns ``None`` when there is no view to measure in, or the axis
    points at the camera.
    """
    region = getattr(context, "region", None)
    rv3d = getattr(context, "region_data", None)
    if region is None or rv3d is None:
        return None
    origin = matrix.translation
    axis = matrix.to_3x3() @ Vector((0.0, 0.0, 1.0))
    at_start = _along(region, rv3d, origin, axis, start_mouse)
    now = _along(region, rv3d, origin, axis, mouse)
    if at_start is None or now is None:
        return None
    return now - at_start


def _redraw_everything(context):
    """Ask every editor showing this box to paint again.

    Tagging the 3D view alone is not enough: the box's numbers are in the panel
    too, and a property written from a drag does not move the scene, so nothing
    tells the properties editor anything changed. It would sit on the old figures
    until something else happened to redraw it - deselecting the dummy, say.
    """
    area = getattr(context, "area", None)
    if area is not None:
        area.tag_redraw()
    manager = getattr(context, "window_manager", None)
    for window in getattr(manager, "windows", ()) or ():
        screen = getattr(window, "screen", None)
        for other in getattr(screen, "areas", ()) or ():
            if other.type in ("PROPERTIES", "VIEW_3D"):
                other.tag_redraw()


class LS3D_GT_DummyHandle(bpy.types.Gizmo):
    """One face of a box held as numbers: dragged along its own axis.

    A mirror's view box and a joint's influence box are numbers and nothing
    else, so dragging a face of one does move that face alone. A dummy's is
    :class:`LS3D_GT_DummyPart`.
    """

    bl_idname = "LS3D_GT_dummy_handle"
    bl_target_properties = ({"id": "offset", "type": "FLOAT", "array_length": 1},)

    __slots__ = ("shape", "pointer", "start_value", "start_mouse",
                 "start_matrix")

    def _grab_box(self):
        if getattr(self, "shape", None) is None:
            self.shape = self.new_custom_shape(
                "TRIS",
                ARROW_TRIS if getattr(self, "pointer", False) else HANDLE_TRIS)
        return self.shape

    def draw(self, context):
        self.draw_custom_shape(self._grab_box())

    def draw_select(self, context, select_id):
        self.draw_custom_shape(self._grab_box(), select_id=select_id)

    def invoke(self, context, event):
        self.start_value = self.target_get_value("offset")
        self.start_mouse = (event.mouse_region_x, event.mouse_region_y)
        # The axis the drag runs along, fixed where the handle stood: the
        # handle moves with its face, but along this same line.
        self.start_matrix = self.matrix_basis.copy()
        return {"RUNNING_MODAL"}

    def modal(self, context, event, _tweak):
        # The keys are read off the event rather than from what Blender passes
        # in: that only hears of a key pressed once the drag has begun, and one
        # held down before grabbing the handle would do nothing.
        distance = drag_distance(context, self.start_matrix, self.start_mouse,
                                 (event.mouse_region_x, event.mouse_region_y))
        if distance is None:
            return {"RUNNING_MODAL"}
        finer = PRECISE_FACTOR if event.shift else 1.0
        distance *= finer
        if event.ctrl:
            step = box_snap.step_size(context) * finer
            distance = round(distance / step) * step
        self.target_set_value("offset", self.start_value + distance)
        _redraw_everything(context)
        return {"RUNNING_MODAL"}

    def exit(self, context, cancel):
        if cancel:
            self.target_set_value("offset", self.start_value)
            return
        if self.target_get_value("offset") != self.start_value:
            push_undo("Drag handle")


def _edge_travels(context, drag, faces, start_mouse, mouse):
    """``{face: world units}`` for an edge dragged from one place to another.

    An edge has two ways to go, and the pointer gives two: it is followed in the
    plane the edge is square to. Seen from the side that plane is a line and
    says nothing about depth, so there the edge keeps to the direction the
    pointer can give, across the screen.
    """
    region = getattr(context, "region", None)
    rv3d = getattr(context, "region_data", None)
    if region is None or rv3d is None:
        return None
    middle = Vector([(drag.low[axis] + drag.high[axis]) * 0.5
                     for axis in range(3)])
    for index in faces:
        middle[FACES[index][0]] = drag._face(index)
    origin = drag.world @ middle
    turn = drag.world.to_3x3()
    axis = ({0, 1, 2} - {FACES[index][0] for index in faces}).pop()
    others = [a for a in range(3) if a != axis]
    square = turn.col[others[0]].cross(turn.col[others[1]]).normalized()

    places = []
    view = region_2d_to_vector_3d(region, rv3d, start_mouse)
    if view is None:
        return None
    if abs(view.normalized().dot(square)) > ACROSS:
        for at in (start_mouse, mouse):
            start = region_2d_to_origin_3d(region, rv3d, at)
            ray = region_2d_to_vector_3d(region, rv3d, at)
            slope = ray.dot(square)
            # Turned away from the plane, the pointer points at none of it.
            if abs(slope) <= 1.0e-6 or slope * view.dot(square) <= 0.0:
                return None
            places.append(start + ray * ((origin - start).dot(square) / slope))
    else:
        across = square.cross(view).normalized()
        # Looked at square on, up is the height alone: perspective leans it a
        # little, and the face pointing away would creep along unseen.
        for other in others:
            straight = turn.col[other].normalized()
            if abs(straight.dot(across)) > STRAIGHT:
                across = straight
        for at in (start_mouse, mouse):
            along = _along(region, rv3d, origin, across, at)
            if along is None:
                return None
            places.append(origin + across * along)
    moved = drag.inverse.to_3x3() @ (places[1] - places[0])
    return {index: moved[FACES[index][0]] * FACES[index][1]
            * drag.stretch[FACES[index][0]] for index in faces}


class LS3D_GT_DummyPart(bpy.types.Gizmo):
    """A face or an edge of a dummy's box, to shape or move the dummy by."""

    bl_idname = "LS3D_GT_dummy_part"

    __slots__ = ("shapes", "faces", "drag", "finder", "landed", "start",
                 "start_mouse", "start_matrix")

    def _handle(self, context):
        """A bar on an edge, a box on a face - or an arrow, where it moves."""
        tris = (BAR_TRIS if len(self.faces) > 1
                else ARROW_TRIS if drag_mode(context) == C.DRAG_MOVE
                else HANDLE_TRIS)
        shapes = getattr(self, "shapes", None)
        if shapes is None:
            shapes = self.shapes = {}
        if id(tris) not in shapes:
            shapes[id(tris)] = self.new_custom_shape("TRIS", tris)
        return shapes[id(tris)]

    def draw(self, context):
        self.draw_custom_shape(self._handle(context))
        landed = getattr(self, "landed", None)
        if landed is not None:
            draw_landed(landed.point, highlight_color(context))

    def draw_select(self, context, select_id):
        self.draw_custom_shape(self._handle(context), select_id=select_id)

    def invoke(self, context, event):
        self.drag = BoxDrag(context.object, drag_mode(context))
        self.finder = None
        self.landed = None
        self.start = part_center(context.object, self.faces)
        self.start_mouse = (event.mouse_region_x, event.mouse_region_y)
        self.start_matrix = self.matrix_basis.copy()
        _say_keys(context)
        return {"RUNNING_MODAL"}

    def modal(self, context, event, _tweak):
        mouse = (event.mouse_region_x, event.mouse_region_y)
        pointed = self._pointed(context, mouse)
        finer = PRECISE_FACTOR if event.shift else 1.0
        travels = {index: travel * finer
                   for index, travel in (pointed or {}).items()}
        snapped = self._snap(context, mouse, travels, event.ctrl, finer)
        if snapped is None and pointed is None:
            return {"RUNNING_MODAL"}        # nothing to say where to
        self.drag.drag(travels if snapped is None else snapped)
        self._say(context)
        _redraw_everything(context)
        return {"RUNNING_MODAL"}

    def _snap(self, context, mouse, travels, ctrl, finer):
        """The travels snapping makes of *travels*, or ``None`` without any.

        Which way it goes is Blender's snap menu to say, as it is for Move:
        first whatever there is to land on, then steps.
        """
        self.landed = None
        settings = context.scene.tool_settings
        kinds = box_snap.wanted_kinds(settings, ctrl)
        if not kinds:
            return None
        drag, step = self.drag, box_snap.step_size(context) * finer
        place = self.start + sum(
            (_outward(drag.world, index) * travel for index, travel in
             travels.items()), Vector((0.0, 0.0, 0.0)))
        if kinds - {"INCREMENT"}:
            if self.finder is None:
                self.finder = box_snap.Finder(
                    context, drag.obj, other_boxes(context, drag.obj),
                    self.start)
            self.landed = self.finder.find(context, mouse, place, kinds, step)
            if self.landed is not None:
                return {index: drag.travel_to(index, self.landed.point)
                        for index in self.faces}
        if "INCREMENT" not in kinds:
            return None
        if settings.use_snap_grid_absolute:
            place = Vector([round(value / step) * step for value in place])
            return {index: drag.travel_to(index, place) for index in self.faces}
        return {index: round(travel / step) * step
                for index, travel in travels.items()}

    def _pointed(self, context, mouse):
        if len(self.faces) == 1:
            travel = drag_distance(context, self.start_matrix, self.start_mouse,
                                   mouse)
            return None if travel is None else {self.faces[0]: travel}
        return _edge_travels(context, self.drag, self.faces, self.start_mouse,
                             mouse)

    def _say(self, context):
        area = getattr(context, "area", None)
        if area is None:
            return
        what = ("Move  X %.3f   Y %.3f   Z %.3f" % tuple(self.drag.moved())
                if self.drag.mode == C.DRAG_MOVE else
                "Size  X %.3f   Y %.3f   Z %.3f" % self.drag.size_now())
        area.header_text_set(f"{what}     on {self.landed}"
                             if self.landed is not None else what)

    def exit(self, context, cancel):
        area = getattr(context, "area", None)
        if area is not None:
            area.header_text_set(None)
        _say_keys(context, False)
        self.finder = None
        self.landed = None
        if cancel:
            self.drag.restore()
        elif self.drag.changed():
            push_undo("Drag dummy")


def drag_mode(context):
    """What dragging a dummy's handle does: scale it, shape its box, move it."""
    return getattr(context.scene, C.DUMMY_DRAG_PROP, C.DRAG_SCALE)


def other_boxes(context, dragged):
    """``(object, its eight corners)`` for every other dummy in the view."""
    from .viewport import _dummy_box_corners
    return [(obj, _dummy_box_corners(obj)) for obj in context.visible_objects
            if obj != dragged and is_dummy(obj)]


def _say_keys(context, dragging=True):
    """The keys a drag listens to, in the bar along the bottom."""
    workspace = getattr(context, "workspace", None)
    if workspace is not None:
        workspace.status_text_set(
            "Ctrl: Turn snapping on or off, as set in the header     "
            "Shift: Fine     Esc: Cancel" if dragging else None)


def draw_landed(point, color):
    """A dot on the place a face or an edge has landed on, over everything."""
    from .viewport import DOT_SHADER
    shader = gpu.shader.from_builtin(DOT_SHADER)
    batch = batch_for_shader(shader, "POINTS", {"pos": [tuple(point)]})
    gpu.state.depth_test_set("NONE")
    gpu.state.point_size_set(LANDED_DOT)
    shader.uniform_float("color", (*color[:3], 1.0))
    batch.draw(shader)
    gpu.state.point_size_set(1.0)


def edges_with_room(context, obj):
    """The edges whose bars can be told apart from everything else to grab.

    On a small box the handles would be one clump, and the faces are the ones
    worth keeping. Where a near edge and a far one line up, the near one is
    what looks like being clicked.
    """
    region = getattr(context, "region", None)
    rv3d = getattr(context, "region_data", None)
    if region is None or rv3d is None:
        return set(EDGES)

    def seen(faces):
        center = part_center(obj, faces)
        return (location_3d_to_region_2d(region, rv3d, center),
                -(rv3d.view_matrix @ center).z)

    taken = [(at, EDGE_ROOM) for at, _depth in
             (seen((index,)) for index in range(len(FACES))) if at is not None]
    offered = set()
    bars = [(*seen(faces), faces) for faces in EDGES]
    for at, _depth, faces in sorted(bars, key=lambda bar: bar[1]):
        if at is not None and all((at - other).length >= room
                                  for other, room in taken):
            offered.add(faces)
            taken.append((at, BAR_ROOM))
    return offered


class LS3D_GGT_DummyBox(bpy.types.GizmoGroup):
    """Face and edge handles for the selected dummy's box."""

    bl_idname = "LS3D_GGT_dummy_box"
    bl_label = "4DS Dummy Box"
    bl_space_type = "VIEW_3D"
    bl_region_type = "WINDOW"
    bl_options = {"3D", "PERSISTENT"}

    @classmethod
    def poll(cls, context):
        # Active *and* selected: an object stays active after you click away
        # from it, and handles hanging off something you have deselected are
        # just clutter over whatever you moved on to.
        obj = getattr(context, "object", None)
        return is_dummy(obj) and obj.select_get()

    def setup(self, context):
        self.handles = []
        # The edges first: where a bar and a face's handle do overlap, the
        # face's is the one on top.
        for faces in (*EDGES, *((index,) for index in range(len(FACES)))):
            gizmo = self.gizmos.new(LS3D_GT_DummyPart.bl_idname)
            gizmo.faces = faces
            gizmo.color = HANDLE_COLOR
            gizmo.alpha = HANDLE_ALPHA
            gizmo.alpha_highlight = HANDLE_ALPHA_HIGHLIGHT
            gizmo.scale_basis = HANDLE_SCALE if len(faces) == 1 else EDGE_SCALE
            gizmo.use_draw_modal = True     # ours is the only drawing there is
            self.handles.append(gizmo)
        self.draw_prepare(context)

    def draw_prepare(self, context):
        """Put each handle back on its face or edge before drawing.

        A face's middle moves whenever any face moves, and nothing tells
        refresh() about it - this has to run on the way to every draw. The
        handle being dragged is included rather than skipped, because its whole
        position lives in this matrix and following the box is exactly what it
        should be doing.
        """
        obj = context.object
        if obj is None:
            return
        highlight = highlight_color(context)
        offered = edges_with_room(context, obj)
        for gizmo in self.handles:
            if len(gizmo.faces) == 1:
                gizmo.matrix_basis = handle_matrix(obj, gizmo.faces[0])
            else:
                gizmo.matrix_basis = edge_matrix(obj, gizmo.faces)
                # Never the one being dragged: hidden, it would let go.
                gizmo.hide = not (gizmo.is_modal or gizmo.faces in offered)
            gizmo.color_highlight = highlight


class LS3D_OT_CenterDummyBox(bpy.types.Operator):
    """Move each selected dummy to the middle of its own box. The box, and \
whatever hangs from the dummy, stay where they are"""

    bl_idname = "ls3d.center_dummy_box"
    bl_label = "Center on Box"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return any(is_dummy(obj) and not is_centered(obj)
                   for obj in context.selected_objects)

    def execute(self, context):
        moved, keyed = 0, []
        for obj in context.selected_objects:
            if not is_dummy(obj) or is_centered(obj):
                continue
            if is_keyed(obj):
                keyed.append(obj.name)
                continue
            center_on_box(obj)
            moved += 1
        if keyed:
            self.report({"WARNING"}, f"{', '.join(keyed)}: left as it is, since "
                                     f"its animation would put it back. Unload "
                                     f"the animation first.")
        if not moved:
            return {"CANCELLED"}
        if not keyed:
            self.report({"INFO"}, f"{moved} dummy(s) centered on their box.")
        return {"FINISHED"}


# ── a mirror's view box ───────────────────────────────────────────────────────
#: The property each of a view box's handles drags, one per face.
MIRROR_FACE_PROPERTIES = tuple(f"ls3d_mirror_face_{index}"
                               for index in range(len(FACES)))

#: The mirror property holding each of the view box's axes.
MIRROR_AXIS_PROPERTIES = ("ls3d_mirror_box_x", "ls3d_mirror_box_y",
                          "ls3d_mirror_box_z")


def _mirror_axis(obj, axis):
    """``(center, axis vector, unit direction, world length of that direction)``."""
    center = Vector(tuple(obj.ls3d_mirror_box_center))
    vector = Vector(tuple(getattr(obj, MIRROR_AXIS_PROPERTIES[axis])))
    if vector.length == 0.0:
        return center, vector, None, 1.0
    unit = vector.normalized()
    stretch = (obj.matrix_world.to_3x3() @ unit).length or 1.0
    return center, vector, unit, stretch


def mirror_face_offset(obj, index):
    """How far one face of a mirror's view box is from the mirror's origin.

    In world units, along the face's own outward direction, the way a dummy's
    face is measured.
    """
    axis, sign = FACES[index]
    center, vector, unit, stretch = _mirror_axis(obj, axis)
    if unit is None:
        return 0.0
    face = center.dot(unit) + sign * vector.length
    return face * sign * stretch


def set_mirror_face_offset(obj, index, value):
    """Move one face of the view box, keeping the opposite face where it is."""
    axis, sign = FACES[index]
    center, vector, unit, stretch = _mirror_axis(obj, axis)
    if unit is None:
        return
    middle = center.dot(unit)
    opposite = middle - sign * vector.length
    face = (value / stretch) * sign
    half = max((face - opposite) * sign * 0.5, MIN_THICKNESS * 0.5)
    new_middle = opposite + sign * half
    obj.ls3d_mirror_box_center = center + unit * (new_middle - middle)
    setattr(obj, MIRROR_AXIS_PROPERTIES[axis], unit * half)


def mirror_handle_matrix(obj, index):
    """Where a view box handle sits - the middle of its face - and where it points."""
    axis, sign = FACES[index]
    center, vector, unit, _stretch = _mirror_axis(obj, axis)
    world = obj.matrix_world
    position = world @ (center + vector * sign)
    direction = (world.to_3x3() @ (vector * sign))
    if direction.length == 0.0:
        direction = Vector((0.0, 0.0, 1.0))
    turn = direction.normalized().to_track_quat("Z", "Y").to_matrix().to_4x4()
    return Matrix.Translation(position) @ turn


class LS3D_GGT_MirrorViewBox(bpy.types.GizmoGroup):
    """Face handles for the selected mirror's view box."""

    bl_idname = "LS3D_GGT_mirror_view_box"
    bl_label = "4DS Mirror View Box"
    bl_space_type = "VIEW_3D"
    bl_region_type = "WINDOW"
    bl_options = {"3D", "PERSISTENT"}

    @classmethod
    def poll(cls, context):
        from .viewport import is_mirror
        obj = getattr(context, "object", None)
        return is_mirror(obj) and obj.select_get() and obj.mode == "OBJECT"

    def setup(self, context):
        self.handles = []
        for _index in range(len(FACES)):
            gizmo = self.gizmos.new(LS3D_GT_DummyHandle.bl_idname)
            gizmo.color = HANDLE_COLOR
            gizmo.alpha = HANDLE_ALPHA
            gizmo.alpha_highlight = HANDLE_ALPHA_HIGHLIGHT
            gizmo.scale_basis = HANDLE_SCALE
            gizmo.use_draw_modal = True
            self.handles.append(gizmo)
        self.draw_prepare(context)

    def draw_prepare(self, context):
        """Put each handle back on the middle of its face before drawing."""
        obj = context.object
        if obj is None:
            return
        highlight = highlight_color(context)
        for index, gizmo in enumerate(self.handles):
            gizmo.target_set_prop("offset", obj, MIRROR_FACE_PROPERTIES[index])
            gizmo.matrix_basis = mirror_handle_matrix(obj, index)
            gizmo.color_highlight = highlight


CLASSES = (LS3D_GT_DummyHandle, LS3D_GT_DummyPart, LS3D_GGT_DummyBox,
           LS3D_GGT_MirrorViewBox, LS3D_OT_CenterDummyBox)
