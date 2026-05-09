# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "mcp[cli]>=1.0.0",
# ]
# ///
"""
Blender extra MCP server — exposes raw Python execution in Blender
via the official Blender Lab TCP socket (port 9876).
"""
from __future__ import annotations

import json
import socket
import textwrap

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Blender Extra")

_HOST = "127.0.0.1"
_PORT = 9876
_TIMEOUT = 60


def _blender_exec(code: str) -> dict:
    msg = json.dumps({"type": "execute", "code": code, "strict_json": False})
    s = socket.socket()
    s.settimeout(_TIMEOUT)
    s.connect((_HOST, _PORT))
    s.sendall(msg.encode() + b"\x00")
    buf = bytearray()
    while True:
        chunk = s.recv(8192)
        if not chunk:
            break
        buf += chunk
        if b"\x00" in chunk:
            break
    s.close()
    return json.loads(buf.rstrip(b"\x00"))


def _run(code: str) -> str:
    """Execute code in Blender and return a single result string."""
    resp = _blender_exec(textwrap.dedent(code))
    parts = []
    if resp.get("stdout"):
        parts.append("stdout:\n" + resp["stdout"].rstrip())
    if resp.get("stderr"):
        parts.append("stderr:\n" + resp["stderr"].rstrip())
    if resp.get("status") == "error":
        parts.append("error: " + resp.get("message", "unknown error"))
    elif resp.get("result") is not None:
        parts.append("result: " + str(resp["result"]))
    else:
        parts.append("status: " + resp.get("status", "ok"))
    return "\n\n".join(parts) if parts else "ok"


@mcp.tool()
def blender_execute(code: str) -> str:
    """
    Execute arbitrary Python code inside the running Blender instance.
    Returns stdout, stderr, and the result. Raises on connection failure.

    Example: blender_execute("import bpy; bpy.ops.blendunity.export_pipeline('INVOKE_DEFAULT')")
    """
    return _run(code)


# ---------------------------------------------------------------------------
# Pose-bone diagnostics
# ---------------------------------------------------------------------------

@mcp.tool()
def blender_pose_bone_state(
    armature_name: str,
    bone_names: list[str],
    frame: int = -1,
) -> str:
    """
    Return the full diagnostic state of one or more pose bones: matrix_basis
    translation (the bone's local pose *before* constraints — should be near
    zero for purely constraint-driven bones), world position, lock flags, and
    the complete constraint list with types, targets, and influences.

    Set frame=-1 to use the current scene frame.

    Useful for diagnosing Rigify rig corruption where constraint-driven MCH/ORG
    bones accumulate stale matrix_basis values from nla.bake calls.
    """
    code = f"""
import bpy, json
from mathutils import Matrix

arm = bpy.data.objects.get({armature_name!r})
if not arm or arm.type != 'ARMATURE':
    print(json.dumps({{"error": "armature not found: " + {armature_name!r}}}))
else:
    frame = {frame}
    if frame >= 0:
        bpy.context.scene.frame_set(frame)
    bpy.context.view_layer.update()

    result = {{}}
    for name in {bone_names!r}:
        pb = arm.pose.bones.get(name)
        if not pb:
            result[name] = {{"error": "bone not found"}}
            continue
        mb = pb.matrix_basis
        identity = Matrix()
        is_identity = (mb - identity).to_translation().length < 1e-4
        world_pos = (arm.matrix_world @ pb.matrix).translation
        constraints = []
        for c in pb.constraints:
            ci = {{"type": c.type, "enabled": c.enabled, "muted": c.mute,
                   "influence": round(c.influence, 4)}}
            if hasattr(c, 'subtarget') and c.subtarget:
                ci['subtarget'] = c.subtarget
            if hasattr(c, 'target') and c.target:
                ci['target'] = c.target.name
            constraints.append(ci)
        result[name] = {{
            "matrix_basis_xyz": [round(v, 6) for v in mb.translation],
            "matrix_basis_is_identity": is_identity,
            "world_pos_xyz": [round(v, 6) for v in world_pos],
            "lock_location": list(pb.lock_location),
            "lock_rotation": list(pb.lock_rotation),
            "lock_scale": list(pb.lock_scale),
            "constraints": constraints,
        }}
    print(json.dumps(result, indent=2))
"""
    return _run(code)


@mcp.tool()
def blender_find_dirty_pose_bones(
    armature_name: str,
    action_name: str = "",
) -> str:
    """
    Find pose bones whose matrix_basis deviates from the identity matrix —
    meaning they carry a stale local transform not backed by any keyframe.
    This is the symptom of nla.bake-induced rig corruption: after the baked
    action is deleted, constraint-driven bones (MCH-*, ORG-*) retain the last
    value the bake wrote to them, silently distorting the rig on every
    subsequent evaluation.

    Optionally filters to bones that also have NO keyframes in action_name
    (Blender 5.1 Actions 2.0 slot API supported).  Those are the truly "lost"
    bones — no animation drives them but they're not at rest either.

    Returns a list of {bone, matrix_basis_xyz, has_keyframes, constraints}.
    """
    code = f"""
import bpy, json
from mathutils import Matrix

arm = bpy.data.objects.get({armature_name!r})
if not arm or arm.type != 'ARMATURE':
    print(json.dumps({{"error": "armature not found"}}))
else:
    bpy.context.view_layer.update()

    # Build set of bones that have keyframes in the named action.
    keyed = set()
    action_name = {action_name!r}
    action = bpy.data.actions.get(action_name) if action_name else None
    if action:
        def _iter_fcurves(act):
            # Blender 5.1 Actions 2.0: layers → strips → channelbags → fcurves
            try:
                for layer in act.layers:
                    for strip in layer.strips:
                        for slot in act.slots:
                            try:
                                cb = strip.channelbag(slot)
                                if cb:
                                    yield from cb.fcurves
                            except Exception:
                                pass
            except AttributeError:
                pass
            # Legacy fallback
            try:
                yield from act.fcurves
            except AttributeError:
                pass
        import re
        _bone_re = re.compile(r'pose\\.bones\\["([^"]+)"\\]')
        for fc in _iter_fcurves(action):
            m = _bone_re.search(fc.data_path)
            if m:
                keyed.add(m.group(1))

    identity = Matrix()
    dirty = []
    for pb in arm.pose.bones:
        mb = pb.matrix_basis
        deviation = (mb - identity).to_translation().length
        if deviation < 1e-4:
            continue
        has_keys = pb.name in keyed if action else None
        constraints = [c.type for c in pb.constraints if c.enabled and not c.mute]
        dirty.append({{
            "bone": pb.name,
            "matrix_basis_xyz": [round(v, 6) for v in mb.translation],
            "deviation": round(deviation, 6),
            "has_keyframes_in_action": has_keys,
            "active_constraints": constraints,
        }})
    dirty.sort(key=lambda d: d["deviation"], reverse=True)
    print(json.dumps({{"dirty_count": len(dirty), "action_checked": action_name or None,
                       "dirty_bones": dirty}}, indent=2))
"""
    return _run(code)


@mcp.tool()
def blender_reset_pose_matrices(armature_name: str = "") -> str:
    """
    Reset every pose bone's matrix_basis to the identity matrix on the named
    armature (or all ARMATURE objects if armature_name is empty), then
    re-evaluate the current frame so keyframed bones recover their correct
    values and constraint-driven bones evaluate from zero.

    This repairs the stale matrix_basis corruption left by nla.bake when
    actions are subsequently deleted.  Safe to call at any time — it is
    equivalent to clearing all pose bone overrides and letting the action +
    constraints recompute from scratch.
    """
    code = f"""
import bpy, json
from mathutils import Matrix

arm_name = {armature_name!r}
if arm_name:
    arms = [bpy.data.objects.get(arm_name)]
    if not arms[0]:
        print(json.dumps({{"error": "armature not found: " + arm_name}}))
        arms = []
else:
    arms = [o for o in bpy.data.objects if o.type == 'ARMATURE']

identity = Matrix()
total = 0
for arm in arms:
    for pb in arm.pose.bones:
        pb.matrix_basis = identity
        total += 1

bpy.context.scene.frame_set(bpy.context.scene.frame_current)
bpy.context.view_layer.update()
print(json.dumps({{"reset_bones": total, "armatures": [a.name for a in arms]}}))
"""
    return _run(code)


@mcp.tool()
def blender_constraint_chain(
    armature_name: str,
    bone_name: str,
    max_depth: int = 8,
) -> str:
    """
    Walk the constraint dependency chain starting from bone_name and report
    each bone's world Y position, matrix_basis deviation from identity, and
    which constraints drive it.

    This reveals multi-layer Rigify chains like:
      DEF-nose.L → MCH-nose_end_handle.L → nose.L.001 → MCH-nose_glue_reparent
      → lip.T.L.001 → (jaw chain)
    in a single call, showing exactly where the chain breaks or where stale
    matrix_basis values corrupt the evaluation.
    """
    code = f"""
import bpy, json
from mathutils import Matrix

arm = bpy.data.objects.get({armature_name!r})
if not arm or arm.type != 'ARMATURE':
    print(json.dumps({{"error": "armature not found"}}))
else:
    bpy.context.view_layer.update()
    identity = Matrix()
    visited = set()
    chain = []

    def _visit(bone_name, depth):
        if depth > {max_depth} or bone_name in visited:
            return
        visited.add(bone_name)
        pb = arm.pose.bones.get(bone_name)
        if not pb:
            return
        mb = pb.matrix_basis
        world_pos = (arm.matrix_world @ pb.matrix).translation
        mb_dev = (mb - identity).to_translation().length
        entry = {{
            "depth": depth,
            "bone": bone_name,
            "world_y": round(world_pos.y, 5),
            "matrix_basis_deviation": round(mb_dev, 6),
            "constraints": [],
        }}
        for c in pb.constraints:
            if not c.enabled or c.mute:
                continue
            ci = {{"type": c.type, "influence": round(c.influence, 4)}}
            target_bone = None
            if hasattr(c, 'subtarget') and c.subtarget:
                ci['subtarget'] = c.subtarget
                target_bone = c.subtarget
            if hasattr(c, 'target') and c.target:
                ci['target_obj'] = c.target.name
            entry["constraints"].append(ci)
            if target_bone:
                _visit(target_bone, depth + 1)
        chain.append(entry)
        # Also follow parent
        if pb.parent and depth == 0:
            _visit(pb.parent.name, depth + 1)

    _visit({bone_name!r}, 0)
    print(json.dumps({{"start_bone": {bone_name!r}, "chain": chain}}, indent=2))
"""
    return _run(code)


@mcp.tool()
def blender_action_bone_coverage(
    armature_name: str,
    action_name: str,
) -> str:
    """
    List which bones on the armature have keyframes in the named action and
    which do not.  Works with both Blender 5.1 Actions 2.0 (layers/strips/
    channelbags) and legacy actions (direct fcurves).

    Useful for confirming that an nla.bake captured the expected set of bones,
    or for identifying constraint-driven bones that have no keyframes and are
    therefore vulnerable to matrix_basis corruption.
    """
    code = f"""
import bpy, json, re

arm = bpy.data.objects.get({armature_name!r})
action = bpy.data.actions.get({action_name!r})
if not arm or arm.type != 'ARMATURE':
    print(json.dumps({{"error": "armature not found"}}))
elif not action:
    print(json.dumps({{"error": "action not found"}}))
else:
    bone_re = re.compile(r'pose\\.bones\\["([^"]+)"\\]')

    def iter_fcurves(act):
        try:
            for layer in act.layers:
                for strip in layer.strips:
                    for slot in act.slots:
                        try:
                            cb = strip.channelbag(slot)
                            if cb:
                                yield from cb.fcurves
                        except Exception:
                            pass
        except AttributeError:
            pass
        try:
            yield from act.fcurves
        except AttributeError:
            pass

    keyed = {{}}
    for fc in iter_fcurves(action):
        m = bone_re.search(fc.data_path)
        if m:
            bn = m.group(1)
            keyed.setdefault(bn, set()).add(fc.data_path.split('.')[-1])

    all_bones = [pb.name for pb in arm.pose.bones]
    with_keys = {{k: sorted(v) for k, v in sorted(keyed.items())}}
    without_keys = sorted(b for b in all_bones if b not in keyed)
    print(json.dumps({{
        "action": {action_name!r},
        "armature": {armature_name!r},
        "total_bones": len(all_bones),
        "keyed_bones_count": len(with_keys),
        "unkeyed_bones_count": len(without_keys),
        "keyed_bones": with_keys,
        "unkeyed_bones": without_keys,
    }}, indent=2))
"""
    return _run(code)


if __name__ == "__main__":
    mcp.run()
