"""One-line descriptions of the things an import or an export walks past.

Both directions name the same item the same way, so a line from an import and
the line from re-exporting it can be read side by side. Everything here is for
the console only - nothing reads these back.
"""

from . import constants as C


def frame_kind(frame_type, visual_type=None):
    """``"Visual/Billboard"``, ``"Dummy"``, or the raw number for an odd one."""
    name = C.FRAME_TYPE_NAMES.get(frame_type)
    if name is None:
        return f"type {frame_type}"
    if frame_type != C.FRAME_VISUAL or visual_type is None:
        return name
    sub = C.VISUAL_TYPE_NAMES.get(visual_type, f"type {visual_type}")
    return f"{name}/{sub}"


#: A material's switches by the names the 4DS Material panel gives them, in the
#: order the panel defines them. Between them they cover every bit of the flag
#: word above the environment texture's three small numbers.
MATERIAL_SWITCHES = (
    (C.MTL_TEXTURE_MANAGER, "Loaded When Seen"),
    (C.MTL_ALPHA_ENABLE, "Seen Through"),
    (C.MTL_DISABLE_U_TILING, "Disable U Tiling"),
    (C.MTL_DISABLE_V_TILING, "Disable V Tiling"),
    (C.MTL_DIFFUSE_ENABLE, "Use Diffuse Texture"),
    (C.MTL_ENV_ENABLE, "Use Environment Texture"),
    (C.MTL_DIFFUSE_MIPMAP, "Diffuse MipMap"),
    (C.MTL_FORCE_TRUECOLOR, "Force Truecolor"),
    (C.MTL_NO_COMPRESSION, "No Compression"),
    (C.MTL_NO_CACHED_TEXTURE, "Full Size"),
    (C.MTL_ALPHA_IN_TEX, "Alpha in Texture"),
    (C.MTL_ALPHA_ANIMATED, "Anim Alpha"),
    (C.MTL_DIFFUSE_ANIMATED, "Anim Diffuse"),
    (C.MTL_DIFFUSE_COLORED, "Tint by Colors"),
    (C.MTL_DIFFUSE_DOUBLESIDED, "Double Sided"),
    (C.MTL_ALPHA_COLORKEY, "Color Key"),
    (C.MTL_ALPHATEX, "Use Alpha Texture"),
    (C.MTL_ALPHA_ADDITIVE, "Alpha Additive"),
)

_ENV_BLEND_NAMES = {int(key): label for key, label, _ in C.ENV_BLEND_ITEMS}
_ENV_UV_NAMES = {int(key): label for key, label, _ in C.ENV_UV_ITEMS}


def material_switches(flags):
    """The switches *flags* has on, in words: ``"Use Diffuse Texture, ..."``.

    The environment texture's blend, mapping and repeat count are small numbers
    kept in the same word rather than switches. They are named with it, since
    they only do anything while it is on.
    """
    flags &= 0xFFFFFFFF
    words = []
    for bit, label in MATERIAL_SWITCHES:
        if not flags & bit:
            continue
        if bit == C.MTL_ENV_ENABLE:
            blend = (flags & C.MTL_ENV_BLEND_MASK) >> C.MTL_ENV_BLEND_SHIFT
            mapping = (flags & C.MTL_ENV_UV_MASK) >> C.MTL_ENV_UV_SHIFT
            tiling = flags & C.MTL_ENV_TILE_MASK
            label = (f"{label} ({_ENV_BLEND_NAMES.get(blend, f'blend {blend}')}"
                     f", {_ENV_UV_NAMES.get(mapping, f'mapping {mapping}')}"
                     f", tiling {tiling})")
        words.append(label)
    return ", ".join(words) if words else "no flags set"


def material_line(name, flags, textures=()):
    """``'glass' WOOD.BMP; Use Diffuse Texture, Alpha Additive``.

    What it paints with, and the switches it has on. *name* is left out when
    there is nothing worth saying: an imported material is called
    ``4ds_material_7`` and the textures identify it far better.

    The switches earn their place either way. They are what decides whether
    the material is transparent, keyed, animated or reflective, and reading
    them off the console is how a material that draws wrong gets identified at
    all. They are named the way the panel names them, so the line can be held
    up against the panel.
    """
    used = [text for text in textures if text]
    shown = ", ".join(used) if used else "no texture"
    lead = f"'{name}' " if name else ""
    return f"{lead}{shown}; {material_switches(flags)}"


def track_line(track):
    """``'base' 24 rotation, 24 position`` for one animation track.

    Counted per kind rather than totaled, because which kinds a track carries
    is what its flag word records and what decides how the game plays it - a
    track with rotation only and one with rotation and position are different
    animations, and a single total hides that.
    """
    parts = []
    for label, keys in (("rotation", track.rotations),
                        ("position", track.positions),
                        ("scale", track.scales),
                        ("cue", track.notes),
                        ("named cue", track.named_notes)):
        if keys:
            parts.append(f"{len(keys)} {label}")
    return f"'{track.name}' " + (", ".join(parts) if parts else "no keys")


def shadow_line(name, vertices, faces):
    """``'l_foot' 24 vertices, 12 triangle(s)`` for one shadow piece."""
    return f"'{name}' {vertices} vertices, {faces} triangle(s)"


def movement_line(track, duration=None):
    """What a movement track holds: how far it travels and for how long."""
    span = track.duration if duration is None else duration
    line = (f"{len(track.positions)} sample(s) every {track.key_period} ms"
            f" over {span} ms")
    return line + (", with facing" if track.has_direction else "")
