# blender-extra MCP server

A FastMCP server that exposes Blender's Python environment to Claude Code via
the official Blender Lab TCP socket (port 9876).  It provides both a raw
`blender_execute` tool for arbitrary code and a set of higher-level diagnostic
tools built specifically for debugging Rigify rig corruption.

## Requirements

- **Blender 5.1+** with the **Blender Lab MCP extension** installed and
  enabled.  The extension opens a TCP socket on `127.0.0.1:9876` that this
  server connects to.  Install it from Blender's Extensions panel
  (search "MCP").
- **Python 3.10+** (to run the server itself, outside Blender)
- `mcp[cli]>=1.0.0` — install with `pip install "mcp[cli]"`

## Registration

Run from this directory:

```
claude mcp add blender-extra -- python server.py
```

The server is registered as `blender-extra` in Claude Code; tools appear as
`mcp__blender-extra__<tool_name>`.

## Tools

### `blender_execute(code)`

Execute arbitrary Python inside the running Blender instance and return
stdout, stderr, and the result value.  This is the escape hatch for anything
the higher-level tools don't cover.

```python
blender_execute("import bpy; print(bpy.app.version_string)")
blender_execute("bpy.ops.blendunity.export_pipeline('INVOKE_DEFAULT')")
```

---

### `blender_pose_bone_state(armature_name, bone_names, frame=-1)`

Return the full diagnostic state of one or more pose bones:

- `matrix_basis_xyz` — the bone's local translation *before* constraints are
  applied.  For purely constraint-driven bones (MCH-*, ORG-*) this should be
  `[0, 0, 0]`.  A non-zero value means the bone is carrying stale data from a
  previous `nla.bake` call.
- `matrix_basis_is_identity` — quick boolean flag
- `world_pos_xyz` — world-space head position
- `lock_location / lock_rotation / lock_scale` — channel lock flags (relevant
  because `nla.bake` respects these and skips writing keyframes for locked
  channels, which was the root cause of the Rigify face-rig distortion bug)
- `constraints` — full constraint list with type, enabled, muted, influence,
  target object, and subtarget bone

Set `frame=-1` to use the current scene frame.

**When to use:** immediately after an export or bake that leaves the rig
looking wrong — this will show you whether the damage is in `matrix_basis`
(stale bake residue) or in the constraint chain itself.

---

### `blender_find_dirty_pose_bones(armature_name, action_name="")`

Scan all pose bones and return those whose `matrix_basis` deviates from the
identity matrix (sorted by deviation magnitude).

If `action_name` is provided, each result also reports `has_keyframes_in_action`
— bones that are dirty *and* have no keyframes are the most dangerous ones:
nothing will ever correct them, so they silently distort the rig on every
subsequent frame evaluation.

**Background:** `nla.bake` sets `matrix_basis` on every evaluated bone,
including constraint-driven MCH/ORG bones that have no keyframes in the
original action.  After the baked action is deleted and the original is
restored, `frame_set` only updates bones that *have* keyframes — so the
constraint-driven bones retain the last value the bake wrote.  The distortion
compounds with each export.

**When to use:** right after any export/bake completes to audit whether the
scene state was fully restored.

---

### `blender_reset_pose_matrices(armature_name="")`

Reset every pose bone's `matrix_basis` to the identity matrix on the named
armature (or all armatures if `armature_name` is empty), then re-evaluate the
current frame.

After the reset:
- Bones with keyframes in the active action recover their correct values from
  those keyframes.
- Constraint-driven bones start from zero, so their constraints evaluate
  correctly from scratch.

**When to use:** as a repair step when `blender_find_dirty_pose_bones` reports
corruption, or to manually verify that a particular pose looks correct before
running another export.

---

### `blender_constraint_chain(armature_name, bone_name, max_depth=8)`

Walk the constraint dependency chain starting from `bone_name` and return
each bone in the chain with its world Y position, `matrix_basis` deviation,
and the constraint list that drives it.

Example output for `MCH-nose_end_handle.L`:

```
lip.T.L.001              (depth 3)  world_y=-0.22  deviation=0.0
MCH-nose_glue_reparent   (depth 2)  world_y=-0.22  deviation=0.0   ← COPY_TRANSFORMS from lip.T.L.001
nose.L.001               (depth 1)  world_y=-0.22  deviation=0.0   ← COPY_LOCATION 0.2 from MCH-nose_glue_reparent
MCH-nose_end_handle.L    (depth 0)  world_y=-0.67  deviation=0.52  ← COPY_TRANSFORMS 1.0 from nose.L.001
```

**When to use:** when a bone's world position is wrong and you need to trace
where in the constraint chain the breakdown occurs.

---

### `blender_action_bone_coverage(armature_name, action_name)`

List which bones in the armature have keyframes in the named action and which
do not.  Handles both Blender 5.1 Actions 2.0 (layers → strips → channelbags)
and legacy actions (direct `fcurves`).

Returns:
- `keyed_bones` — dict of `bone_name → [channel_types]` for bones with keys
- `unkeyed_bones` — list of bones with no keys (these are constraint-driven
  and vulnerable to `matrix_basis` corruption)

**When to use:** after `nla.bake` to confirm all expected DEF bones were
captured, or to identify which MCH/ORG bones have no keyframe protection.

---

## Background: the matrix_basis corruption bug

This server's diagnostic tools were written while debugging a recurring
face-rig distortion in a Rigify dog rig exported via BlendUnity.

**The bug:** `nla.bake` evaluates the depsgraph at each frame and writes
keyframes into a new action.  As a side effect it sets `pb.matrix_basis` on
*every* bone it evaluates — including constraint-driven MCH/ORG bones that
have no keyframes in the original action.  When the baked action is later
deleted and the original restored, `bpy.context.scene.frame_set()` only
refreshes bones that *have* keyframes in the active action.  The
constraint-driven bones keep the stale `matrix_basis` the bake left behind.

For the Rigify face rig, this broke the chain:

```
DEF-nose.L (B-bone) → MCH-nose_end_handle.L
  ← COPY_TRANSFORMS (1.0) from nose.L.001
    ← COPY_LOCATION (0.2) from MCH-nose_glue_reparent.L.001
      ← COPY_TRANSFORMS (1.0) from lip.T.L.001
        ← (jaw chain, driven by jaw_master keyframes)
```

The COPY_LOCATION at 0.2 influence adds *on top of* `matrix_basis`, so a
stale non-zero `matrix_basis` on any bone in the chain compounds into visible
distortion.  Each export made it worse because the next bake evaluated with
the already-corrupted state.

**The fix** (in BlendUnity `export/fbx.py`): call `_reset_pose_matrices()`
before each `nla.bake` call and again after restoring the original action.
