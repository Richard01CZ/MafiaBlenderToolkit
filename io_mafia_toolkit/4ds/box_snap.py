"""What a face or an edge of a dummy's box can be snapped to while it is dragged.

Blender's own Move takes an empty for a point: it brings the empty's origin to
things, and offers other things nothing of an empty but that point. Neither
helps with a box, whose faces are what has to meet a wall. So the looking is
done here, and it is done by Blender's rules: every setting in the header's snap
menu means for a dummy's handle what it means for Move. They were measured
against Move itself - the same scene, the same pointer, the same settings - and
the reach, the shares of an edge and the order things are tried in below are
what came out.

One thing is offered that Move does not have: the corners, edges and faces of
the other dummies' boxes.

Nothing here changes the scene. A :class:`Finder` is made when a drag begins,
answers where the pointer lands for as long as it lasts, and is thrown away.
"""

import math

import numpy
from bpy_extras.view3d_utils import (location_3d_to_region_2d,
                                     region_2d_to_origin_3d,
                                     region_2d_to_vector_3d)
from mathutils import Vector

#: How near the pointer has to come to a corner or an edge, in pixels.
REACH = 30.0

#: How many surfaces a ray is followed through - wires, things being dragged,
#: faces looked at from behind - before it is given up on.
RAY_LIMIT = 64

#: How far behind the surface under the pointer a place may lie and still be
#: offered, in world units: the corners of the very face being pointed at must
#: not be lost to rounding.
BEHIND = 0.01

#: The kinds found by how near the pointer comes to them, the rest being found
#: by looking along it.
ON_EDGES = {"EDGE", "EDGE_MIDPOINT", "EDGE_PERPENDICULAR"}
NEARBY = ON_EDGES | {"VERTEX", "FACE_MIDPOINT"}

KIND_NAMES = {
    "VERTEX": "a corner", "EDGE": "an edge", "FACE": "a face",
    "VOLUME": "the inside", "EDGE_MIDPOINT": "an edge's middle",
    "EDGE_PERPENDICULAR": "an edge, square to it",
    "FACE_MIDPOINT": "a face's middle", "FACE_PROJECT": "a face",
    "FACE_NEAREST": "the nearest face", "GRID": "the grid",
}

#: A box's corners are numbered by which end they stand at: 1 for X, 2 for Y,
#: 4 for Z. These are its edges, then the four corners of each face and the
#: four edges.
BOX_EDGES = tuple((corner, corner | bit) for bit in (1, 2, 4)
                  for corner in range(8) if not corner & bit)
BOX_FACES = tuple(tuple(corner for corner in range(8)
                        if bool(corner & bit) == bool(side))
                  for bit in (1, 2, 4) for side in (0, 1))
BOX_FACE_EDGES = tuple(tuple(number for number, edge in enumerate(BOX_EDGES)
                             if set(edge) <= set(face)) for face in BOX_FACES)


class Snap:
    """A place to land on: where it is, what kind it is and what it is on."""

    __slots__ = ("point", "kind", "name")

    def __init__(self, point, kind, name=""):
        self.point = Vector(point)
        self.kind = kind
        self.name = name

    def __str__(self):
        kind = KIND_NAMES[self.kind]
        return f"{kind} of '{self.name}'" if self.name else kind


def wanted_kinds(tool_settings, ctrl):
    """The snap menu's choices in force right now, empty while not snapping.

    Ctrl turns the magnet round. With Move left out under *Affect* the magnet
    does nothing, and Ctrl is then asked for steps alone.
    """
    if not tool_settings.use_snap_translate:
        return {"INCREMENT"} if ctrl else set()
    if bool(tool_settings.use_snap) == bool(ctrl):
        return set()
    return set(tool_settings.snap_elements)


def step_size(context):
    """The distance between two steps, the one Move takes in this view.

    The overlay's grid size, and in a front, top or side view whichever tenth of
    it, or ten of it, is the smallest to stand clear of its neighbors on screen.
    """
    overlay = getattr(getattr(context, "space_data", None), "overlay", None)
    step = getattr(overlay, "grid_scale_unit", 0.0) or 1.0
    rv3d = getattr(context, "region_data", None)
    if not getattr(rv3d, "is_orthographic_side_view", False):
        return step
    apart = 12.0 / (context.region.width * abs(rv3d.window_matrix[0][0]))
    share = (10 if context.scene.unit_settings.system != "NONE"
             else max(overlay.grid_subdivisions, 2))
    while step / share >= apart:
        step /= share
    while step < apart:
        step *= share
    return step


def sees_through(space):
    """True for a view drawing what stands behind a surface as well."""
    shading = getattr(space, "shading", None)
    return shading is not None and (
        shading.type == "WIREFRAME"
        or (shading.type == "SOLID" and shading.show_xray))


class _Shape:
    """One thing in the scene, as places: its corners, edges and faces.

    Only its name and the box around it are kept until the pointer comes near,
    since a mission holds hundreds of meshes and a drag passes a few of them.
    """

    __slots__ = ("name", "around", "source", "matrix", "points", "edges",
                 "centers", "normals", "in_face", "of_point", "of_edge")

    def __init__(self, name, around, source=None, matrix=None):
        self.name = name
        self.around = around            # eight corners of the box around it
        self.source = source            # the mesh object, read when needed
        self.matrix = matrix
        self.points = None

    def fill(self, points, edges=(), centers=(), normals=(), faces=()):
        """*faces* is ``(face, corner, edge)`` for every corner of every face."""
        self.points = numpy.asarray(points, dtype=float).reshape(-1, 3)
        self.edges = numpy.asarray(edges, dtype=int).reshape(-1, 2)
        self.centers = numpy.asarray(centers, dtype=float).reshape(-1, 3)
        self.normals = numpy.asarray(normals, dtype=float).reshape(-1, 3)
        corners = numpy.asarray(faces, dtype=int).reshape(-1, 3)
        self.in_face, self.of_point, self.of_edge = corners.T
        return self

    def load(self, depsgraph):
        """Read the mesh behind it, the first time it is looked at closely."""
        if self.points is not None:
            return
        mesh = self.source.evaluated_get(depsgraph).data

        def read(items, name, width, kind=numpy.float32):
            found = numpy.empty(len(items) * width, dtype=kind)
            items.foreach_get(name, found)
            return found.reshape(-1, width) if width > 1 else found

        matrix = numpy.array(self.matrix, dtype=float)
        turn, at = matrix[:3, :3], matrix[:3, 3]
        sides = read(mesh.polygons, "loop_total", 1, numpy.int32)
        normals = read(mesh.polygons, "normal", 3) @ numpy.linalg.pinv(turn)
        if numpy.linalg.det(turn) < 0.0:
            normals = -normals
        self.fill(
            read(mesh.vertices, "co", 3) @ turn.T + at,
            read(mesh.edges, "vertices", 2, numpy.int32),
            read(mesh.polygons, "center", 3) @ turn.T + at, normals,
            numpy.stack((numpy.repeat(numpy.arange(len(sides)), sides),
                         read(mesh.loops, "vertex_index", 1, numpy.int32),
                         read(mesh.loops, "edge_index", 1, numpy.int32)),
                        axis=1))


def _box(name, corners):
    """A dummy's box as a shape, its faces looking out."""
    corners = numpy.array([tuple(corner) for corner in corners], dtype=float)
    middle = corners.mean(axis=0)
    centers = [corners[list(face)].mean(axis=0) for face in BOX_FACES]
    normals = []
    for face, center in zip(BOX_FACES, centers):
        normal = numpy.cross(corners[face[1]] - corners[face[0]],
                             corners[face[2]] - corners[face[0]])
        normals.append(normal if normal @ (center - middle) >= 0.0 else -normal)
    return _Shape(name, corners).fill(
        corners, BOX_EDGES, centers, normals,
        [(face, corner, edge) for face in range(6)
         for corner, edge in zip(BOX_FACES[face], BOX_FACE_EDGES[face])])


def _loose(name, points, edges=()):
    """A shape of points, and perhaps lines between them, with no faces."""
    points = numpy.array([tuple(point) for point in points], dtype=float)
    low, high = points.min(axis=0), points.max(axis=0)
    around = [[(high if corner & bit else low)[axis]
               for axis, bit in enumerate((1, 2, 4))] for corner in range(8)]
    return _Shape(name, around).fill(points, edges)


class _View:
    """The view a drag is seen in, for measuring many places at once."""

    def __init__(self, region, rv3d, space):
        self.region, self.rv3d, self.space = region, rv3d, space
        self.matrix = numpy.array(rv3d.perspective_matrix, dtype=float)
        self.half = numpy.array((region.width * 0.5, region.height * 0.5))
        back = rv3d.view_matrix.inverted()
        self.eye = numpy.array(back.translation)
        self.toward = -numpy.array(back.col[2][:3])

    def place(self, points):
        """Where *points* are on screen, not-a-number for those behind the eye."""
        seen = points @ self.matrix[:, :3].T + self.matrix[:, 3]
        depth = seen[..., 3:4]
        with numpy.errstate(divide="ignore", invalid="ignore"):
            return numpy.where(depth > 1.0e-5,
                               (seen[..., :2] / depth + 1.0) * self.half,
                               numpy.nan)

    def ray(self, at):
        """``(origin, direction)`` through a place on screen, or ``None``."""
        origin = region_2d_to_origin_3d(self.region, self.rv3d, at)
        direction = region_2d_to_vector_3d(self.region, self.rv3d, at)
        if origin is None or direction is None:
            return None
        direction = direction.normalized()
        # Nothing nearer than the view starts drawing is there to be aimed at.
        if self.rv3d.is_perspective:
            origin = origin + direction * getattr(self.space, "clip_start", 0.0)
        return origin, direction

    def facing(self, centers, normals):
        """Which faces turn their front to the eye."""
        looking = (centers - self.eye if self.rv3d.is_perspective
                   else self.toward)
        return (normals * looking).sum(axis=1) < 0.0


class Finder:
    """Looks for places to land on, for as long as one drag lasts."""

    def __init__(self, context, dragged, boxes, start):
        """*boxes* is ``(object, eight world corners)`` for the other dummies.

        *start* is where the part being dragged stood when the drag began, which
        is what an edge is met square from.
        """
        self.start = numpy.array(start, dtype=float)
        self.skipped = {dragged.name_full}
        self.skipped.update(o.name_full for o in dragged.children_recursive)
        settings = context.scene.tool_settings
        self.selectable = settings.use_snap_selectable
        self.culling = settings.use_snap_backface_culling
        self.peel = settings.use_snap_peel_object
        self.boxes = [_box(obj.name, corners) for obj, corners in boxes
                      if self._offered(obj)]
        self.shapes = self.boxes + self._look_around(context)
        self.around = numpy.array([shape.around for shape in self.shapes],
                                  dtype=float).reshape(-1, 8, 3)
        # From the world into each box, where its sides run from 0 to 1. A box
        # with no thickness has no inside, and is left out by the numbers.
        self.sides = numpy.array([[box.points[corner] - box.points[0]
                                   for corner in (1, 2, 4)]
                                  for box in self.boxes],
                                 dtype=float).reshape(-1, 3, 3)
        self.inverses = numpy.full(self.sides.shape, numpy.nan)
        solid = numpy.abs(numpy.linalg.det(self.sides)) > 1.0e-18
        if solid.any():
            self.inverses[solid] = numpy.linalg.inv(
                self.sides[solid].transpose(0, 2, 1))
        self.only = None
        if settings.use_snap_to_same_target:
            found = self._nearest_face(context, start)
            self.only = found and found.name

    def _offered(self, obj):
        return (obj.name_full not in self.skipped
                and not (self.selectable and obj.hide_select))

    def _look_around(self, context):
        """Everything in the view that has a place to land on."""
        found = []
        space = getattr(context, "space_data", None)
        for instance in context.evaluated_depsgraph_get().object_instances:
            obj = instance.object
            owner = (instance.parent if instance.is_instance else obj).original
            if not self._offered(owner) or not _shown(owner, space):
                continue
            matrix = instance.matrix_world.copy()
            if obj.type == "MESH":
                if len(obj.data.vertices):
                    found.append(_Shape(obj.name, [
                        tuple(matrix @ Vector(corner))
                        for corner in obj.bound_box], obj.original, matrix))
            elif obj.type == "ARMATURE":
                ends = [matrix @ end for bone in obj.pose.bones
                        for end in (bone.head, bone.tail)]
                if ends:
                    found.append(_loose(obj.name, ends, [
                        (i, i + 1) for i in range(0, len(ends), 2)]))
            elif obj.type == "CURVE":
                ends = [matrix @ Vector(point.co[:3])
                        for spline in obj.data.splines
                        for point in (*spline.points, *spline.bezier_points)]
                if ends:
                    found.append(_loose(obj.name, ends))
            else:                       # an empty, a light: the point it is at
                found.append(_loose(obj.name, [matrix.translation]))
        return found

    # ── along the pointer ─────────────────────────────────────────────────────
    def _surfaces(self, context, ray, wires=False):
        """``(point, normal, name, polygon)`` of what a ray meets, in order.

        Things drawn as wires or bounds are looked through, as Move does, unless
        *wires* asks for them too.
        """
        origin, direction = ray
        depsgraph = context.evaluated_depsgraph_get()
        space = getattr(context, "space_data", None)
        start = origin.copy()
        for _step in range(RAY_LIMIT):
            found, point, normal, index, obj, matrix = context.scene.ray_cast(
                depsgraph, start, direction)
            if not found:
                return
            owner = obj.original
            if (self._offered(owner) and _shown(owner, space)
                    and (wires or owner.display_type not in {"WIRE", "BOUNDS"})
                    and not (self.culling and normal.dot(direction) > 0.0)):
                yield point.copy(), normal.copy(), obj.name, (obj, index, matrix)
            # Past this surface by a share of the way there, so that a ray
            # starting hundreds of meters out does clear it.
            away = (point - origin).length
            start = origin + direction * (away + max(1.0e-4, away * 1.0e-5))

    def _through_boxes(self, ray):
        """``(enters, leaves, name)`` of the first box the ray goes into.

        A box the eye stands inside is not gone into: there the pointer is on
        whatever lies beyond it.
        """
        if not self.boxes:
            return None
        start = numpy.einsum(
            "nij,nj->ni", self.inverses, numpy.array(ray[0])
            - numpy.array([box.points[0] for box in self.boxes]))
        step = self.inverses @ numpy.array(ray[1])
        with numpy.errstate(divide="ignore", invalid="ignore"):
            first, second = -start / step, (1.0 - start) / step
            enters = numpy.fmin(first, second).max(axis=1)
            leaves = numpy.fmax(first, second).min(axis=1)
            hit = (enters > 0.0) & (enters <= leaves)
        if not hit.any():
            return None
        box = int(numpy.argmin(numpy.where(hit, enters, numpy.inf)))
        return float(enters[box]), float(leaves[box]), self.boxes[box].name

    def _face(self, context, ray, kind, wires=False):
        for point, _normal, name, _side in self._surfaces(context, ray, wires):
            return Snap(point, kind, name)
        box = self._through_boxes(ray)
        return box and Snap(ray[0] + ray[1] * box[0], kind, box[2])

    def _volume(self, context, ray):
        """Halfway through the first thing the pointer goes into."""
        entered = None
        for point, _normal, name, _side in self._surfaces(context, ray,
                                                          wires=True):
            if entered is None:
                entered = left = point
                inside = name
            elif name == inside:
                left = point
                if not self.peel:
                    break
        if entered is not None:
            return Snap((entered + left) * 0.5, "VOLUME", inside)
        box = self._through_boxes(ray)
        return box and Snap(ray[0] + ray[1] * ((box[0] + box[1]) * 0.5),
                            "VOLUME", box[2])

    # ── near the pointer ──────────────────────────────────────────────────────
    def _near_pointer(self, view, at, surface):
        """The shapes whose surroundings come within reach of the pointer.

        One reaching past the eye has no outline on screen to go by, and is
        taken in. One wholly behind the eye, or behind the surface that hides
        what is there, has nothing to offer.
        """
        if not self.shapes:
            return []
        corners = view.place(self.around)
        behind = numpy.isnan(corners[:, :, 0])
        with numpy.errstate(invalid="ignore"):
            near = ((corners.min(axis=1) - REACH <= at)
                    & (corners.max(axis=1) + REACH >= at)).all(axis=1)
        near |= behind.any(axis=1) & ~behind.all(axis=1)
        if surface is not None:
            near &= ((self.around - surface[0]) @ surface[1]
                     >= -BEHIND).any(axis=1)
        return [self.shapes[index] for index in numpy.flatnonzero(near)]

    def _close_by(self, context, view, mouse, kinds, surface):
        """The nearest corner, edge or face middle, within reach."""
        at = numpy.array(mouse, dtype=float)
        ray = [numpy.array(v) for v in view.ray(mouse)]
        best, limit = None, REACH * REACH

        def nearest(points, allowed):
            """``(index, distance squared)`` of the place nearest the pointer."""
            away = ((view.place(points) - at) ** 2).sum(axis=1)
            away[numpy.isnan(away)] = numpy.inf
            if surface is not None:
                behind = (points - surface[0]) @ surface[1]
                away[behind < -BEHIND] = numpy.inf
            if allowed is not None:
                away[~allowed] = numpy.inf
            index = int(numpy.argmin(away))
            return index, away[index]

        for shape in self._near_pointer(view, at, surface):
            shape.load(context.evaluated_depsgraph_get())
            points, edges = shape.points, shape.edges
            faces = corners = sides = None
            if self.culling and len(shape.centers):
                # A corner or an edge is seen from behind when every face it
                # belongs to is. One that belongs to none has no behind.
                faces = view.facing(shape.centers, shape.normals)
                front = faces[shape.in_face]
                corners = _front_facing(len(points), shape.of_point, front)
                sides = _front_facing(len(edges), shape.of_edge, front)
            if "VERTEX" in kinds:
                index, away = nearest(points, corners)
                if away < limit:
                    best, limit = Snap(points[index], "VERTEX", shape.name), away
            if "FACE_MIDPOINT" in kinds and len(shape.centers):
                index, away = nearest(shape.centers, faces)
                # Over a face, its middle gives way to a corner nearer by.
                if away < limit and (surface is None or away < nearest(
                        surface[2], None)[1]):
                    best, limit = Snap(shape.centers[index], "FACE_MIDPOINT",
                                       shape.name), away
            if kinds & ON_EDGES and len(edges):
                first, last = points[edges[:, 0]], points[edges[:, 1]]
                shares = _nearest_shares(first, last, *ray)
                index, away = nearest(
                    first + (last - first) * shares[:, None], sides)
                if away < limit:
                    found = self._on_edge(view, at, first[index], last[index],
                                          shares[index], kinds)
                    if found is not None:
                        best, limit = Snap(*found, shape.name), away
        return best

    def _on_edge(self, view, at, first, last, share, kinds):
        """Which place on the nearest edge is meant: ``(point, kind)``.

        The middle and the ends each have their share of the edge, the shares
        depending on how many of them are asked for, and only while they are
        themselves within reach of the pointer.
        """
        asked = len(kinds & {"EDGE", "VERTEX", "EDGE_MIDPOINT"})
        reach = 1.0 / max(2 * asked - 1, 1)
        limit, found = REACH * REACH, None

        def offer(point, kind):
            nonlocal limit, found
            away = ((view.place(point) - at) ** 2).sum()
            if away < limit:
                limit, found = away, (point, kind)

        if "EDGE_MIDPOINT" in kinds:
            reach *= asked - 1
            if reach <= share <= 1.0 - reach:
                offer((first + last) * 0.5, "EDGE_MIDPOINT")
        if "EDGE_PERPENDICULAR" in kinds:
            along = last - first
            length = along @ along
            square = (self.start - first) @ along / length if length else -1.0
            if 0.0 <= square <= 1.0:
                offer(first + along * square, "EDGE_PERPENDICULAR")
        if "VERTEX" in kinds:
            if share < reach:
                offer(first, "VERTEX")
            elif share > 1.0 - reach:
                offer(last, "VERTEX")
        if found is None and "EDGE" in kinds:
            return first + (last - first) * share, "EDGE"
        return found

    # ── from where the part has got to ────────────────────────────────────────
    def _nearest_face(self, context, place):
        """The place nearest *place* on the surface of anything."""
        if not self.shapes:
            return None
        place = Vector(place)
        at = numpy.array(place)
        gaps = numpy.maximum(self.around.min(axis=1) - at,
                             at - self.around.max(axis=1))
        gaps = numpy.sqrt((numpy.maximum(gaps, 0.0) ** 2).sum(axis=1))
        best, limit = None, math.inf
        for index in numpy.argsort(gaps):
            if gaps[index] >= limit:
                break
            shape = self.shapes[index]
            if self.only is not None and shape.name != self.only:
                continue
            point = (self._onto_mesh(context, shape, place) if shape.source
                     else self._onto_box(index, place)
                     if index < len(self.boxes) else None)
            if point is not None and (point - place).length < limit:
                best = Snap(point, "FACE_NEAREST", shape.name)
                limit = (point - place).length
        return best

    @staticmethod
    def _onto_mesh(context, shape, place):
        solid = shape.source.evaluated_get(context.evaluated_depsgraph_get())
        if not len(solid.data.polygons):
            return None
        found, point, _normal, _index = solid.closest_point_on_mesh(
            shape.matrix.inverted_safe() @ place)
        return shape.matrix @ point if found else None

    def _onto_box(self, index, place):
        if numpy.isnan(self.inverses[index]).any():
            return None
        first, sides = self.boxes[index].points[0], self.sides[index]
        shares = numpy.clip(self.inverses[index]
                            @ (numpy.array(place) - first), 0.0, 1.0)
        if ((shares > 0.0) & (shares < 1.0)).all():
            # From within, the surface is the nearest of the six faces.
            depth = (numpy.minimum(shares, 1.0 - shares)
                     * numpy.linalg.norm(sides, axis=1))
            axis = int(numpy.argmin(depth))
            shares[axis] = round(shares[axis])
        return Vector(first + shares @ sides)

    @staticmethod
    def _grid(view, ray, step):
        """The grid's crossing nearest the pointer, on the floor.

        Looked at square on from the front or a side, the grid is the one that
        faces the view.
        """
        origin, direction = ray
        axis = 2
        if not view.rv3d.is_perspective:
            axis = next((a for a in range(3) if abs(direction[a]) > 0.99999), 2)
        if abs(direction[axis]) < 1.0e-6:
            return None
        far = -origin[axis] / direction[axis]
        if far <= 0.0 and view.rv3d.is_perspective:
            return None
        point = origin + direction * far
        return Snap([round(value / step) * step for value in point], "GRID")

    # ── the answer ────────────────────────────────────────────────────────────
    def find(self, context, mouse, place, kinds, step):
        """The :class:`Snap` the pointer means, or ``None`` with none there.

        *place* is where the part would stand without snapping, which is what
        the two settings for individual elements work from. Steps are not a
        place, and are left to whoever is dragging.
        """
        region = getattr(context, "region", None)
        rv3d = getattr(context, "region_data", None)
        if region is None or rv3d is None:
            return None
        view = _View(region, rv3d, getattr(context, "space_data", None))
        ray = view.ray(mouse)
        if ray is None:
            return None

        found = None
        if kinds & NEARBY:
            found = self._close_by(context, view, mouse, kinds,
                                   self._hiding(context, view, ray))
        if found is None and "FACE" in kinds:
            found = self._face(context, ray, "FACE")
        if found is None and "VOLUME" in kinds:
            found = self._volume(context, ray)
        if found is None and "FACE_PROJECT" in kinds:
            shown = location_3d_to_region_2d(region, rv3d, Vector(place))
            through = shown and view.ray(shown)
            if through:
                found = self._face(context, through, "FACE_PROJECT", wires=True)
        if found is None and "FACE_NEAREST" in kinds:
            found = self._nearest_face(context, place)
        if found is None and "GRID" in kinds:
            found = self._grid(view, ray, step)
        return found

    def _hiding(self, context, view, ray):
        """``(point, normal, corners)`` of the face hiding what is behind it."""
        if sees_through(view.space):
            return None
        for point, normal, _name, (obj, index, matrix) in self._surfaces(
                context, ray):
            if normal.dot(ray[1]) > 0.0:
                normal = -normal
            corners = [tuple(matrix @ obj.data.vertices[v].co)
                       for v in obj.data.polygons[index].vertices]
            return (numpy.array(point), numpy.array(normal),
                    numpy.array(corners))
        return None


def _shown(obj, space):
    """True for an object drawn in this view, local view counted."""
    try:
        if space is not None and space.type == "VIEW_3D":
            return obj.visible_get(viewport=space)
        return obj.visible_get()
    except (RuntimeError, ReferenceError):
        return True


def _front_facing(count, members, front):
    """Which of *count* corners or edges have a face turned to the eye."""
    in_a_face = numpy.zeros(count, dtype=bool)
    in_a_face[members] = True
    seen = numpy.zeros(count, dtype=bool)
    seen[members[front]] = True
    return seen | ~in_a_face


def _nearest_shares(first, last, origin, direction):
    """How far along each edge the pointer's ray passes nearest, 0 to 1."""
    along, across = last - first, first - origin
    a = (along * along).sum(axis=1)
    b = along @ direction
    d = (along * across).sum(axis=1)
    e = across @ direction
    square = a - b * b                      # the direction is one unit long
    with numpy.errstate(divide="ignore", invalid="ignore"):
        share = numpy.where(square > 1.0e-12 * a, (b * e - d) / square, 0.0)
    return numpy.clip(share, 0.0, 1.0)
