"""
houdini_listener.py - runs INSIDE Houdini: the open GUI session, or hython with no GUI (headless.py).

A tiny JSON-over-TCP command server (127.0.0.1:9876 by default, localhost only; $HOUDINI_MCP_PORT to change).
The MCP server (server.py) connects to it and asks it to do things; every `hou` call runs on Houdini's main thread.

GUI: start it from the Python Shell (or a shelf tool): see start_listener.py, or `houdini-mcp-install --autostart`.
Headless: `houdini-mcp-headless --hip scene.hipnc` (hython; viewport tools are unavailable, renders work).
Per-project settings: $HIP/houdini_mcp_config.json (see examples/).

Guardrails:
  * writes only under the configured allowed_roots
  * a backup of the scene before the first write of every call  (hou.hipFile.saveAsBackup - your file is untouched)
  * every write is ONE undo group: Cmd+Z reverts one agent action
  * dry_run on every write tool: report what would change, change nothing
  * run_python is OFF unless the config turns it on
  * every call is appended to $HIP/mcp/audit.log
"""
import json, math, os, socket, sys, tempfile, threading, time, traceback

import hou
try:
    import hdefereval                  # GUI sessions only
except ImportError:                     # hython: no event loop, requests run on the main thread (headless.serve)
    hdefereval = None

HEADLESS = not hou.isUIAvailable()
HOST, PORT = '127.0.0.1', int(os.environ.get('HOUDINI_MCP_PORT', '9876'))

# Per-project settings live in $HIP/houdini_mcp_config.json (see examples/), so the tool works on any scene.
DEFAULT_CONFIG = {
    "allowed_roots": ["/obj", "/stage", "/out"],   # writes are refused outside these
    "allow_python": False,                          # run_python tool
    "check_nodes": [],                              # cook_and_check defaults (empty = every displayed /obj node)
    "watch_parms": {},                              # scene_info: {"/obj/geo1/asset": ["seed", "style"]}
    "karma_lop": "",                                # quick_render: the Karma LOP to render through
    "look_switch": "",                              # set_look: a Switch LOP choosing the lighting look
    "looks": {},                                    # set_look: {"sunny": 4, ...}
    "look_parms": {},                               # set_look: extra parm values per look {"night": {"/obj/x/ctl/night_sky": 1}}
    "auto_save": False,                             # save the .hip after every successful write (backup first)
    "allow_reload": False,                          # reload_listener tool: pick up new listener code from disk
    "camera_insert_before": "",                     # frame_camera: new camera LOPs are wired in above this LOP (default: karma_lop)
    "occluder_sops": [],                            # frame_camera: SOP outputs to ray-test for things between camera and target
    "front_axis": [0, 0, 1],                        # frame_camera: direction the facades face (camera stands out along this)
    "output_dirs": ["$HIP"],                        # usd_export / cache_write may only write files under these folders
    "synth_label_overrides": {},                    # synth_render: parms set for the label pass, e.g. {"/stage/opaque_switch/input": 1}
    "synth_label_sop": ""                           # synth_render: SOP whose prims carry the labels (ground truth for repair)
}
# commands that change the scene (auto_save runs after these when they succeed and weren't a dry run)
WRITE_CMDS = {'set_parms', 'create_node', 'connect', 'set_look', 'run_python', 'undo', 'redo', 'frame_camera', 'revert_hda', 'hda_edit', 'hda_save', 'add_parm', 'remove_parm'}
GUI_ONLY = 'needs the Houdini GUI (this listener is headless). Use quick_render / synth_render to see results instead.'
CONFIG = dict(DEFAULT_CONFIG)
OVERRIDES = {}          # applied on top of every config load (headless.py: auto_save off, saving rules)
_config_hip = None      # the scene the config was loaded for; a different scene reloads it (handle())

def load_config():
    global _config_hip
    CONFIG.clear(); CONFIG.update(DEFAULT_CONFIG)
    path = hou.text.expandString('$HIP/houdini_mcp_config.json')
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f: CONFIG.update(json.load(f))
    CONFIG.update(OVERRIDES)
    _config_hip = hou.hipFile.path()
    return path if os.path.exists(path) else None


# ----------------------------------------------------------------------------- helpers
def _hip(*p):
    return os.path.join(hou.text.expandString('$HIP'), *p)

def _scratch(*p):
    """Throwaway images (viewport captures, preview renders) live in the OS temp folder, never the project.
    The MCP server deletes each one right after reading it; start() sweeps anything older than a day."""
    d = os.path.join(tempfile.gettempdir(), 'houdini-mcp', *p)
    os.makedirs(d, exist_ok=True)
    return d

def _sweep_scratch(max_age_h=24):
    root = os.path.join(tempfile.gettempdir(), 'houdini-mcp')
    n = 0
    for dirpath, _, files in os.walk(root):
        for f in files:
            fp = os.path.join(dirpath, f)
            try:
                if time.time() - os.path.getmtime(fp) > max_age_h * 3600: os.remove(fp); n += 1
            except OSError: pass
    return n

def _audit(cmd, args, ok, note=''):
    os.makedirs(_hip('mcp'), exist_ok=True)
    with open(_hip('mcp', 'audit.log'), 'a', encoding='utf-8') as f:
        f.write('%s\t%s\t%s\t%s\t%s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), 'OK' if ok else 'ERR', cmd,
                                          json.dumps(args)[:400], note[:300]))

def _node(path):
    n = hou.node(path)
    if n is None:
        raise ValueError('no node at %s' % path)
    return n

def _writable(path):
    roots = CONFIG['allowed_roots']
    if not any(path == r or path.startswith(r.rstrip('/') + '/') for r in roots):
        raise PermissionError('%s is outside the allowed roots %s' % (path, roots))

def _need_ui(what):
    if HEADLESS: raise RuntimeError('%s %s' % (what, GUI_ONLY))

def _output_path(path, overwrite=False):
    """Absolute output path, refused unless it is under one of the config's output_dirs ($HIP by default)."""
    p = os.path.abspath(os.path.expanduser(hou.text.expandString(path)))
    roots = [os.path.abspath(os.path.expanduser(hou.text.expandString(r))) for r in CONFIG.get('output_dirs') or ['$HIP']]
    if not any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots):
        raise PermissionError('%s is outside the allowed output folders %s (config "output_dirs")' % (p, roots))
    if os.path.exists(p) and not overwrite:
        raise FileExistsError('%s exists (pass overwrite=true to replace it)' % p)
    return p

def _backup():
    try:
        return hou.hipFile.saveAsBackup()
    except Exception as e:                      # untitled scene etc.
        return 'backup failed: %s' % e

def _karma_lop():
    """The Karma LOP to render through: the config's, else the first Karma node found under /stage."""
    if CONFIG['karma_lop']:
        return _node(CONFIG['karma_lop'])
    stage = hou.node('/stage')
    for n in (stage.allSubChildren() if stage else ()):
        if n.type().name().split('::')[0] == 'karma':
            return n
    raise ValueError('no Karma LOP found: add one in /stage, or set "karma_lop" in houdini_mcp_config.json')

def _parm_value(p):
    try:
        return {'expr': p.expression(), 'value': p.eval()}
    except hou.OperationFailed:
        v = p.eval()
        return v if isinstance(v, (int, float, str)) else str(v)

def _jsonable(v):
    if isinstance(v, (list, tuple)): return [_jsonable(x) for x in v]
    if isinstance(v, dict): return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (int, float, str, bool)) or v is None: return v
    return str(v)


# ----------------------------------------------------------------------------- commands (main thread)
def cmd_ping():
    return {'houdini': hou.applicationVersionString(), 'hip': hou.hipFile.path(), 'headless': HEADLESS,
            'license': str(hou.licenseCategory()).split('.')[-1], 'port': PORT, 'config': CONFIG}

def cmd_scene_info():
    out = {'hip': hou.hipFile.path(), 'houdini': hou.applicationVersionString(),
           'unsaved_changes': hou.hipFile.hasUnsavedChanges(), 'frame': hou.frame(),
           'obj': [n.name() for n in hou.node('/obj').children()]}
    if hou.node('/stage'):
        out['stage'] = [n.name() for n in hou.node('/stage').children()][:200]
    out['watched'] = {}
    for path, names in CONFIG['watch_parms'].items():
        n = hou.node(path)
        if n: out['watched'][path] = {nm: _parm_value(n.parm(nm)) for nm in names if n.parm(nm)}
    if CONFIG['look_switch'] and hou.node(CONFIG['look_switch']):
        idx = hou.node(CONFIG['look_switch']).parm('input').eval()
        out['look'] = next((k for k, v in CONFIG['looks'].items() if v == idx), idx)
    try:
        st = _karma_lop().stage()
        out['cameras'] = sorted(str(p.GetPath()) for p in st.Traverse() if p.GetTypeName() == 'Camera')
    except Exception:
        pass
    return out

def cmd_list_nodes(path='/obj', recursive=False, limit=300):
    root = _node(path)
    nodes = root.allSubChildren() if recursive else root.children()
    out = []
    for n in nodes[:limit]:
        e = {'path': n.path(), 'type': n.type().name(), 'errors': bool(n.errors()), 'warnings': bool(n.warnings())}
        ins = [i.path() if i else None for i in n.inputs()]
        if any(ins): e['inputs'] = ins                      # wiring, so the agent can follow the graph
        try:
            if n.isDisplayFlagSet(): e['display'] = True
        except AttributeError: pass
        try:
            if n.isBypassed(): e['bypassed'] = True
        except AttributeError: pass
        out.append(e)
    return {'count': len(nodes), 'nodes': out}

def cmd_get_parms(node, names=None, contains=None):
    n = _node(node)
    out = {}
    for p in n.parms():
        nm = p.name()
        if names and nm not in names: continue
        if contains and contains.lower() not in (nm + ' ' + p.parmTemplate().label()).lower(): continue
        out[nm] = _parm_value(p)
        if len(out) >= 400: break
    return out

def cmd_set_parms(node, values, dry_run=False, overwrite_animation=False):
    n = _node(node); _writable(n.path())
    changes = {}
    for nm, v in values.items():
        p = n.parm(nm) or (n.parmTuple(nm) if isinstance(v, (list, tuple)) else None)
        if p is None: raise ValueError('%s has no parm %s' % (node, nm))
        if isinstance(p, hou.Parm) and len(p.keyframes()) > 1 and not overwrite_animation:
            raise ValueError('%s/%s is animated (%d keyframes): setting it would delete the animation. '
                             'Pass overwrite_animation=True to do it anyway.' % (node, nm, len(p.keyframes())))
        before = _parm_value(p) if isinstance(p, hou.Parm) else list(p.eval())
        changes[nm] = {'from': before, 'to': v}
    if dry_run:
        return {'dry_run': True, 'would_change': changes}
    backup = _backup()
    with hou.undos.group('MCP: set_parms %s' % n.name()):
        for nm, v in values.items():
            p = n.parm(nm)
            if p is not None:
                p.deleteAllKeyframes()
                if isinstance(v, str) and v.startswith('='):
                    p.setExpression(v[1:])
                else:
                    p.set(v)
            else:
                n.parmTuple(nm).set(v)
    return {'changed': changes, 'backup': backup}

def cmd_create_node(parent, node_type, name=None, input_from=None, dry_run=False):
    par = _node(parent); _writable(par.path())
    if dry_run:
        return {'dry_run': True, 'would_create': '%s/%s (%s)' % (parent, name or node_type, node_type)}
    backup = _backup()
    with hou.undos.group('MCP: create %s' % node_type):
        n = par.createNode(node_type, name)
        if input_from: n.setInput(0, _node(input_from))
        n.moveToGoodPosition()
    return {'created': n.path(), 'backup': backup}

def cmd_connect(src, dst, input_index=0, dry_run=False):
    d = _node(dst); _writable(d.path()); s = _node(src)
    if dry_run:
        return {'dry_run': True, 'would_connect': '%s -> %s[%d]' % (src, dst, input_index)}
    backup = _backup()
    with hou.undos.group('MCP: connect'):
        d.setInput(input_index, s)
    return {'connected': '%s -> %s[%d]' % (src, dst, input_index), 'backup': backup}

def cmd_cook_and_check(paths=None):
    paths = paths or CONFIG['check_nodes'] or [n.path() for n in hou.node('/obj').children() if n.isDisplayFlagSet()]
    bad = []
    for path in paths:
        n = hou.node(path)
        if n is None: continue
        t = time.time()
        try: n.cook(force=True)
        except hou.OperationFailed: pass
        dt = time.time() - t
        scope = [n] + (list(n.allSubChildren()) if n.isSubNetwork() or n.type().definition() else [])
        for c in scope:
            if c.errors(): bad.append({'node': c.path(), 'errors': [e[:300] for e in c.errors()]})
        bad.append({'node': path, 'cook_seconds': round(dt, 2)}) if dt > 10 else None
    errs = [b for b in bad if 'errors' in b]
    return {'ok': not errs, 'problems': bad}

def cmd_geometry_stats(node):
    g = _node(node).geometry()
    if g is None: raise ValueError('%s has no geometry' % node)
    bb = g.boundingBox()
    out = {'points': len(g.points()), 'prims': len(g.prims()),
           'bbox_min': list(bb.minvec()), 'bbox_max': list(bb.maxvec()),
           'prim_groups': {gr.name(): len(gr.prims()) for gr in g.primGroups()},
           'prim_attribs': [a.name() for a in g.primAttribs()], 'point_attribs': [a.name() for a in g.pointAttribs()],
           'detail_attribs': {a.name(): _jsonable(g.attribValue(a.name())) for a in g.globalAttribs()}}
    for key in ('paint', 'material', 'name'):
        a = g.findPrimAttrib(key)
        if a and a.dataType() == hou.attribData.String:
            counts = {}
            for v in g.primStringAttribValues(key): counts[v] = counts.get(v, 0) + 1
            out['count_by_' + key] = dict(sorted(counts.items(), key=lambda kv: -kv[1])[:40])
    return out

def cmd_dump_attribute(node, attrib, cls='prim', limit=200):
    g = _node(node).geometry()
    elems = {'prim': g.prims, 'point': g.points}[cls]()[:limit]
    return [{'i': e.number(), 'value': _jsonable(e.attribValue(attrib))} for e in elems]

def _snapshot(parm):
    """Exact restorable state of a parm: expression, raw string (keeps $HIP etc.), or value."""
    try: return ('expr', parm.expression(), parm.expressionLanguage())
    except hou.OperationFailed: pass
    if parm.parmTemplate().type() == hou.parmTemplateType.String:
        return ('str', parm.unexpandedString(), None)
    return ('val', parm.eval(), None)

def _restore(parm, snap):
    kind, v, lang = snap
    parm.deleteAllKeyframes()
    if kind == 'expr': parm.setExpression(v, lang)
    else: parm.set(v)

def _look_parms(look):
    """All parms a look touches: the switch input + its extra look_parms."""
    out = [_node(CONFIG['look_switch']).parm('input')]
    for path in CONFIG['look_parms'].get(look, {}):
        p = hou.parm(path)
        if p is not None: out.append(p)
    return out

def cmd_set_look(look):
    if not CONFIG['look_switch']: raise ValueError('no look_switch configured in houdini_mcp_config.json')
    if look not in CONFIG['looks']: raise ValueError('unknown look %r, have %s' % (look, sorted(CONFIG['looks'])))
    _writable(CONFIG['look_switch'])
    with hou.undos.group('MCP: set_look %s' % look):
        _node(CONFIG['look_switch']).parm('input').set(CONFIG['looks'][look])
        for path, v in CONFIG['look_parms'].get(look, {}).items():
            p = hou.parm(path)
            if p is not None: p.set(v)
    return {'look': look}

def cmd_quick_render(camera, width=640, height=None, samples=24, look=None):
    """Karma render (blocking), so the agent can SEE the result. Returns the EXR path.
    Everything it changes (Karma settings, and the look if one is given) is put back exactly afterwards."""
    karma = _karma_lop()
    if height is None:                          # match the camera's own frame shape (aperture ratio)
        try:
            prim = karma.stage().GetPrimAtPath(camera)
            ha, va = prim.GetAttribute('horizontalAperture').Get(), prim.GetAttribute('verticalAperture').Get()
            height = int(round(width * va / ha))
        except Exception:
            height = int(round(width * 9 / 16))
    with hou.undos.disabler():                  # the preview ROP is tooling, not part of the artist's undo history
        rop = hou.node('/out/houdini_mcp_rop') or hou.node('/out').createNode('usdrender', 'houdini_mcp_rop')
        rop.parm('loppath').set(karma.path())
        if rop.parm('renderer'): rop.parm('renderer').set('BRAY_HdKarma')
        for p in rop.parms():
            lab = (p.parmTemplate().label() + ' ' + p.name()).lower()
            if p.parmTemplate().type() != hou.parmTemplateType.Toggle: continue
            if 'mplay' in lab or 'background' in lab or 'async' in lab: p.set(0)
            elif 'wait' in lab or 'block' in lab: p.set(1)
    out = os.path.join(_scratch('renders'), '%s_%s.exr' % (time.strftime('%H%M%S'), camera.split('/')[-1]))
    touched = [karma.parm(nm) for nm in ('camera', 'picture', 'resolutionx', 'resolutiony', 'pathtracedsamples') if karma.parm(nm)]
    if look:
        if not CONFIG['look_switch']: raise ValueError('no look_switch configured in houdini_mcp_config.json')
        touched += _look_parms(look)
    saved = [(p, _snapshot(p)) for p in touched]
    t = time.time()
    # temporary changes, put back below: kept OFF the undo stack so Cmd+Z never steps into render settings
    with hou.undos.disabler():
        try:
            if look: cmd_set_look(look)
            karma.parm('camera').set(camera); karma.parm('picture').set(out)
            karma.parm('resolutionx').set(width); karma.parm('resolutiony').set(height)
            if karma.parm('pathtracedsamples'): karma.parm('pathtracedsamples').set(samples)
            rop.render(frame_range=(1, 1), verbose=False)
            while not os.path.exists(out) and time.time() - t < 600: time.sleep(1)
        finally:
            for p, snap in saved: _restore(p, snap)
    if not os.path.exists(out):
        raise RuntimeError('Karma produced no image after %ds (check the ROP /out/houdini_mcp_rop)' % (time.time() - t))
    return {'exr': out, 'seconds': round(time.time() - t, 1)}

# ----------------------------------------------------------------------------- cameras
# Rules learned on the SF Victorian project, built into one tool so an agent can't skip them:
#  * derive the camera from the TARGET's bounding box, never hard-code coordinates
#  * architecture: keep the camera LEVEL and use vertical LENS SHIFT, so walls stay vertical
#  * set the camera's aspect ratio to the render resolution, or the vertical aperture silently stays 16:9
#  * ray-test the line of sight; if geometry sits between camera and target, clip it with the near plane,
#    placing the plane in open space (never slicing through a tree or lamp), and report it
#  * judge framing with quick_render, NOT the GL viewport (flipbooks ignore lens settings)
_HAP = 20.955

def _bbox_of(target):
    bb = None
    for path in (target if isinstance(target, list) else [target]):
        g = _node(path).geometry()
        b = g.boundingBox()
        if bb is None: bb = b
        else: bb.enlargeToContain(b)
    return bb

def _first_hit(geos, orig, d, max_dist):
    best = None
    for g in geos:
        pos, nrm, uvw = hou.Vector3(), hou.Vector3(), hou.Vector3()
        pr = g.intersect(orig, d, pos, nrm, uvw, None, 0.01, max_dist)
        if pr >= 0:
            dist = (pos - orig).length()
            if best is None or dist < best: best = dist
    return best

def _near_clip(eye, targets, d, bb=None, fwd=None):
    """Find what stands between camera and target and place the near clip MID-ROAD: in the middle of the widest open
    gap along the view axis, so it never slices an occluder and never shaves the subject (bays and stoops that stick
    out further on other seeds stay whole). Depths are measured along the camera axis, like the clip plane itself.
    Returns (near_clip or None, notes)."""
    geos = [hou.node(p).geometry() for p in CONFIG['occluder_sops'] if hou.node(p) and hou.node(p).geometry()]
    if not geos: return None, ['no occluder_sops configured: line of sight not checked']
    fwd = (fwd or (targets[0] - eye)).normalized()
    def in_target(pt):
        if bb is None: return False
        mn, mx = bb.minvec(), bb.maxvec(); e = 0.05
        return all(mn[i] - e <= pt[i] <= mx[i] + e for i in range(3))
    occ, tgt = [], None
    for t in targets:
        dirv = (t - eye); dist = dirv.length(); dirv = dirv.normalized()
        cosf = max(1e-3, dirv.dot(fwd)); travelled = 0.0
        for _ in range(200):
            h = _first_hit(geos, eye + dirv * travelled, dirv, dist + 1.0 - travelled)
            if h is None: break
            travelled += h
            depth = travelled * cosf
            if in_target(eye + dirv * travelled):
                tgt = depth if tgt is None else min(tgt, depth); break
            occ.append(depth); travelled += 0.02
    if not occ: return None, ['line of sight clear']
    end = tgt if tgt is not None else d
    pts = sorted(x for x in occ if x < end) + [end]
    gaps = [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    # the road: the open gap NEAREST the subject that is at least road-width (4 m); a wide gap further back
    # (between backdrop rows) would leave the buildings across the street in view
    widest = max((g[1] - g[0] for g in gaps), default=0.0)
    need = min(4.0, widest * 0.5) if widest else 0.0
    wide = [g for g in gaps if g[1] - g[0] >= need]
    a, b = max(wide, key=lambda g: g[1]) if wide else (pts[0], end)
    if b - a < 0.4:
        return a + 0.1, ['no clear gap in front of the target (occluders up to %.1f m): clip right behind them; consider another angle' % a]
    near = (a + b) * 0.5
    return near, ['geometry between camera and target: near clip %.1f m, mid-way through the open gap nearest the subject '
                  '(%.1f-%.1f m; the subject starts at %.1f m)' % (near, a, b, end)]

def cmd_frame_camera(name, target, view='front', width=1280, height=720, margin=0.08, eye_height=1.6,
                     distance=None, lens_mm=None, yaw_deg=35.0, elevation_deg=12.0, ground_y=None, dry_run=False):
    """Create/update a camera LOP framing `target` (a SOP path, or list of them).
    view='front': level, centred, lens-shifted (architecture).  view='angle': three-quarter look-at, yaw/elevation."""
    bb = _bbox_of(target)
    mn, mx = bb.minvec(), bb.maxvec(); c = bb.center()
    ax = hou.Vector3(CONFIG['front_axis']).normalized()
    side = ax.cross(hou.Vector3(0, 1, 0)).normalized()
    W = abs((mx - mn).dot(side)); H = mx[1] - mn[1]
    Wm, Hm = W * (1 + 2 * margin), H * (1 + 2 * margin)
    vap = _HAP * height / float(width)
    gy = mn[1] if ground_y is None else ground_y
    notes = []
    if view == 'front':
        face = max((mx - c).dot(ax), (mn - c).dot(ax))                  # front face along the axis
        if distance is None:
            f = lens_mm or 35.0
            distance = max(f * Wm / _HAP, f * Hm / vap)
        f = lens_mm or min(_HAP * distance / Wm, vap * distance / Hm)
        eye = c + ax * (face + distance); eye = hou.Vector3(eye[0], gy + eye_height, eye[2])
        yaw = math.degrees(math.atan2(ax[0], ax[2])); pitch = 0.0
        shift = (c[1] - eye[1]) * f / distance                          # vertical lens shift, mm
        aim = [c]
    else:
        r = math.radians(yaw_deg); e = math.radians(elevation_deg)
        dirv = (ax * math.cos(r) + side * math.sin(r)); dirv = hou.Vector3(dirv[0] * math.cos(e), math.sin(e), dirv[2] * math.cos(e))
        f = lens_mm or 35.0
        if distance is None:
            # fit the 8 bbox corners on each axis separately (a bounding sphere wastes most of a wide frame)
            fw = -dirv.normalized()
            rt = fw.cross(hou.Vector3(0, 1, 0)).normalized(); up = rt.cross(fw).normalized()
            k = 1.0 + 2 * margin; distance = 0.0
            for cx in (mn[0], mx[0]):
                for cy in (mn[1], mx[1]):
                    for cz in (mn[2], mx[2]):
                        q = hou.Vector3(cx, cy, cz) - c
                        distance = max(distance, q.dot(dirv) + abs(q.dot(rt)) * k * 2 * f / _HAP,
                                       q.dot(dirv) + abs(q.dot(up)) * k * 2 * f / vap)
        eye = c + dirv * distance
        if eye[1] < gy + eye_height: eye = hou.Vector3(eye[0], gy + eye_height, eye[2])
        dv = c - eye
        yaw = math.degrees(math.atan2(-dv[0], -dv[2])); pitch = math.degrees(math.atan2(dv[1], math.hypot(dv[0], dv[2])))
        shift = 0.0; aim = [c]
        notes.append('angle view: verticals will converge (tilted camera); use view="front" for straight walls')
    corners = [hou.Vector3(x, y, z) for x in (mn[0], mx[0]) for y in (mn[1], mx[1]) for z in (mn[2], mx[2])]
    fwd = (-ax if view == 'front' else (c - eye))
    face_pts = [hou.Vector3(x, y, z) for x in (mn[0], c[0], mx[0]) for y in (mn[1], c[1], mx[1]) for z in (mn[2], mx[2])]
    near, n2 = _near_clip(eye, aim + face_pts, (c - eye).length(), bb, fwd); notes += n2
    plan = {'camera': '/cameras/' + name, 'position': list(eye), 'rotate': [pitch, yaw, 0], 'focal_mm': round(f, 2),
            'aperture_mm': [_HAP, round(vap, 3)], 'aspect': [width, height], 'vertical_shift_mm': round(shift, 3),
            'near_clip': near, 'distance_m': round(distance, 2), 'target_size_m': [round(W, 2), round(H, 2)], 'notes': notes,
            'preview': 'quick_render(camera="/cameras/%s", width=%d, height=%d)' % (name, min(width, 640), int(min(width, 640) * height / width))}
    if dry_run:
        plan['dry_run'] = True; return plan
    node_name = 'mcp_cam_' + name
    stage_net = hou.node('/stage')
    before = hou.node(CONFIG['camera_insert_before'] or CONFIG['karma_lop'] or '')
    if before is None: raise ValueError('set camera_insert_before or karma_lop in houdini_mcp_config.json')
    _writable(stage_net.path() + '/' + node_name)
    backup = _backup()
    with hou.undos.group('MCP: frame_camera %s' % name):
        cam = stage_net.node(node_name)
        if cam is None:
            cam = stage_net.createNode('camera', node_name)
            cam.setInput(0, before.inputs()[0] if before.inputs() else None); before.setInput(0, cam)
            cam.setPosition(before.position() + hou.Vector2(2, 0.6))
        def sp(nm, v):
            p = cam.parm(nm)
            if p is None: return
            ctl = cam.parm(nm + '_control')
            if ctl is not None:
                try: ctl.set('set')
                except Exception: pass
            p.set(v)
        cam.parm('primpath').set('/cameras/' + name)
        cam.parmTuple('t').set(tuple(eye)); cam.parmTuple('r').set((pitch, yaw, 0))
        sp('focalLength', f); sp('horizontalAperture', _HAP); sp('verticalAperture', vap)
        sp('aspectratiox', float(width)); sp('aspectratioy', float(height))
        sp('verticalApertureOffset', shift); sp('horizontalApertureOffset', 0.0)
        if cam.parmTuple('clippingRange'): cam.parmTuple('clippingRange').set((near or 0.1, 100000.0))
        sp('focusDistance', (c - eye).length())
    plan['node'] = cam.path(); plan['backup'] = backup
    return plan

def cmd_look_through(camera):
    """Point the Scene Viewer at a camera prim (e.g. /cameras/cam_front) so the artist sees it."""
    _need_ui('look_through')
    sv = hou.ui.paneTabOfType(hou.paneTabType.SceneViewer)
    if sv is None: raise ValueError('no Scene Viewer open')
    sv.curViewport().setCamera(camera)
    return {'viewing': camera, 'note': 'the GL viewport ignores lens shift/aperture; trust quick_render for framing'}

def cmd_save_backup():
    return {'backup': _backup()}

# ----------------------------------------------------------------------------- viewport
def _shading_modes():
    return {'smooth': hou.glShadingType.Smooth, 'flat': hou.glShadingType.Flat, 'wire': hou.glShadingType.Wire,
            'wire_shaded': hou.glShadingType.SmoothWire, 'hidden_line': hou.glShadingType.HiddenLineInvisible}

def _display_sets():
    return [v for v in hou.displaySetType.__dict__.values() if isinstance(v, hou.EnumValue)]

def _viewport_state(vp):
    """Everything a capture may change on one viewport. Read it ALL before changing anything: some display
    sets are linked, so changing one changes another."""
    cam = None
    try: cam = vp.camera()
    except Exception: pass
    if cam is None:
        try: cam = vp.cameraPath() or None
        except Exception: pass
    shade = []
    for ds in _display_sets():
        try: shade.append((ds, vp.settings().displaySet(ds).shadedMode()))
        except Exception: pass
    scheme = None
    try: scheme = vp.settings().colorScheme()
    except Exception: pass
    vtype = None
    try: vtype = vp.type()
    except Exception: pass
    grid = {}
    for g in ('displayOrthoGrid', 'displayReferencePlane'):
        try: grid[g] = getattr(vp.settings(), g)()
        except Exception: pass
    return {'grid': grid, 'cam': cam, 'view': vp.defaultCamera().stash(), 'shade': shade, 'scheme': scheme, 'vtype': vtype}

def _put_viewport_state(vp, st):
    for g, v in st.get('grid', {}).items():
        try: getattr(vp.settings(), 'set' + g[0].upper() + g[1:])(v)
        except Exception: pass
    if st.get('vtype') is not None:
        try:
            if vp.type() != st['vtype']: vp.changeType(st['vtype'])
        except Exception: pass
    if st.get('scheme') is not None:
        try: vp.settings().setColorScheme(st['scheme'])
        except Exception: pass
    for ds, mode in st['shade']:
        try: vp.settings().displaySet(ds).setShadedMode(mode)
        except Exception: pass
    if st['cam'] is not None:
        try: vp.setCamera(st['cam']); return
        except Exception: pass
    vp.useDefaultCamera(); vp.setDefaultCamera(st['view'])

def _set_background(vp, background):
    """light | grey | dark viewport background (Houdini's colour schemes)."""
    if not background: return
    schemes = {'light': hou.viewportColorScheme.Light, 'grey': hou.viewportColorScheme.Grey,
               'dark': hou.viewportColorScheme.Dark}
    if background not in schemes: raise ValueError('background must be light, grey or dark')
    vp.settings().setColorScheme(schemes[background])

def _label_visualizer(attrib, cls='point', vp=None):
    """Temporary viewport visualizer that writes an attribute's value as text next to each element.
    Returns a function that removes it."""
    vv = hou.viewportVisualizers
    vis = vv.createVisualizer(vv.type('vis_marker'), hou.viewportVisualizerCategory.Scene)
    try: vis.setName('mcp_labels')
    except Exception: pass
    names = {pt.name() for pt in vis.parmTemplateGroup().parmTemplates()} if hasattr(vis, 'parmTemplateGroup') else set()
    def put(nm, v):
        try: vis.setParm(nm, v)
        except Exception: pass
    put('attrib', attrib)
    put('class', {'point': 0, 'vertex': 1, 'prim': 2, 'primitive': 2, 'detail': 3}.get(cls, 0))
    put('style', 'text'); put('style', 0)
    vis.setIsActive(True, vp)
    def gone():
        try: vis.destroy()
        except Exception: pass
    return gone

_VIEWS = None
def _set_view(vp, view):
    """front | back | left | right | top | bottom | persp (orthographic views read best for diagrams)."""
    if not view: return
    t = hou.geometryViewportType
    m = {'front': t.Front, 'back': t.Back, 'left': t.Left, 'right': t.Right, 'top': t.Top, 'bottom': t.Bottom,
         'persp': t.Perspective, 'perspective': t.Perspective}
    if view not in m: raise ValueError('view must be one of %s' % sorted(m))
    vp.changeType(m[view])

def _hide_grids(vp, sv):
    for g in ('setDisplayOrthoGrid', 'setDisplayReferencePlane'):
        try: getattr(vp.settings(), g)(False)
        except Exception: pass
    try: sv.referencePlane().setIsVisible(False)
    except Exception: pass

def _also_set(values):
    """Temporarily set other parameters {parm_path: value}. Returns a restore function."""
    done = []
    with hou.undos.disabler():
        for path, v in (values or {}).items():
            q = hou.parm(path)
            if q is None: raise ValueError('no parm %s' % path)
            _writable(q.node().path()); done.append((q, _snapshot(q)))
            q.deleteAllKeyframes(); q.set(v)
    def back():
        with hou.undos.disabler():
            for q, sn in reversed(done):
                try: _restore(q, sn)
                except Exception: pass
    return back

def _tint(colours):
    """Temporarily colour nodes' output {node_path: [r, g, b]} with a Color SOP placed after each (deleted afterwards).
    Returns (mapping node_path -> temp colour node path, restore function)."""
    made, mapping = [], {}
    with hou.undos.disabler():
        for path, rgb in (colours or {}).items():
            n = _node(path); par = n.parent(); _writable(par.path())
            c = par.createNode('color', 'mcp_temp_tint')
            c.setInput(0, n)
            try: c.parmTuple('color').set(tuple(float(x) for x in rgb))
            except Exception: pass
            made.append(c); mapping[path] = c.path()
    def back():
        with hou.undos.disabler():
            for c in made:
                try: c.destroy()
                except Exception: pass
    return mapping, back

def _template(paths):
    """Temporarily set template flags (shown as a grey ghost behind the display). Returns a restore function."""
    done = []
    with hou.undos.disabler():
        for p in paths:
            n = _node(p)
            if not n.isTemplateFlagSet(): n.setTemplateFlag(True); done.append(p)
    def back():
        with hou.undos.disabler():
            for p in done:
                n = hou.node(p)
                if n is not None:
                    try: n.setTemplateFlag(False)
                    except Exception: pass
    return back

def _frame(vp, display=None):
    """Frame the shown node's bounding box if one was given (frameAll would also fit ground planes, skies...)."""
    if display:
        try:
            if isinstance(display, (list, tuple)):
                bb = None
                for d in display:
                    b = _node(d).geometry().boundingBox()
                    if bb is None: bb = b
                    else: bb.enlargeToContain(b)
                vp.frameBoundingBox(bb); return
            g = _node(display).geometry()
            if g is not None: vp.frameBoundingBox(g.boundingBox()); return
        except Exception: pass
    vp.frameAll()

def _peek_list(unbypass, display, tint):
    """Nodes whose containing locked HDA must be opened for this capture: bypassed nodes to switch on, plus anything a
    temporary merge (display list) or tint has to be built next to."""
    out = list(unbypass or [])
    if isinstance(display, (list, tuple)): out += list(display)
    out += list((tint or {}).keys())
    return out

def _peek(unbypass, flip=None):
    """Temporarily switch bypassed nodes back on, e.g. a retired debug/blockout chain, even inside a locked HDA:
    the instance is unlocked, edited, and afterwards re-matched to its HDA definition (exactly as before). Refuses
    if that instance already has local edits, so nothing of the artist's can be lost. Returns a restore function."""
    assets, flipped = [], []
    with hou.undos.disabler():
        for path in unbypass:
            n = _node(path); _writable(n.path())
            a = n.parent()
            while a is not None and a.type().definition() is None: a = a.parent()
            if a is not None and a not in assets:
                if not a.isLockedHDA():
                    raise PermissionError('%s is an unlocked HDA instance (local edits); not touching it' % a.path())
                a.allowEditingOfContents(); assets.append(a)
            n = _node(path)
            if (flip is None or path in flip) and n.isBypassed(): n.bypass(False); flipped.append(path)
    def back():
        with hou.undos.disabler():
            for a in assets:
                try: a.matchCurrentDefinition()              # relock: contents exactly as the definition
                except Exception: pass
            for path in flipped:                              # nodes outside any HDA: flip back by hand
                n = hou.node(path)
                if n is not None and n.parent().type().definition() is None and not n.isInsideLockedHDA():
                    try: n.bypass(True)
                    except Exception: pass
    return back

def _show(path):
    """Temporarily move the display flag to `path` (outside the undo history). Returns a function that puts it back.
    A list of nodes is merged by a temporary Merge SOP (deleted afterwards) and that is displayed."""
    temp = None
    if isinstance(path, (list, tuple)):
        nodes = [_node(p) for p in path]
        par = nodes[0].parent(); _writable(par.path())
        with hou.undos.disabler():
            temp = par.createNode('merge', 'mcp_temp_show')
            for i, n in enumerate(nodes): temp.setInput(i, n)
        path = temp.path()
    n = _node(path)
    sibs = [c for c in n.parent().children() if hasattr(c, 'isDisplayFlagSet')]
    was = [c for c in sibs if c.isDisplayFlagSet()]
    with hou.undos.disabler(): n.setDisplayFlag(True)
    def back():
        with hou.undos.disabler():
            for c in was: c.setDisplayFlag(True)
            if temp is not None:
                try: temp.destroy()
                except Exception: pass
    return back

def cmd_viewport_snapshot(width=800, height=450, network=None, camera=None, frame_all=False, shading=None,
                          frames=None, step=1, renderer='Houdini GL', limit=48, display=None, background=None,
                          label_attrib=None, label_class='point', unbypass=None, view=None, template=None,
                          template_shading='wire', grid=False, also_set=None, tint=None):
    """Capture the Scene Viewer with a flipbook (OpenGL, fast). Works in /obj and /stage.
    frames=[start, end] captures a range (playback). Everything changed for the capture (network, camera, view,
    shading, renderer, frame) is put back afterwards; the artist's viewport is left as it was."""
    _need_ui('viewport_snapshot')
    sv = hou.ui.paneTabOfType(hou.paneTabType.SceneViewer)
    if sv is None: raise ValueError('no Scene Viewer pane is open')
    if shading and shading not in _shading_modes():
        raise ValueError('shading must be one of %s' % sorted(_shading_modes()))
    f0, f1 = (frames if frames else (hou.frame(), hou.frame()))
    step = max(1, int(step))
    count = int((f1 - f0) // step) + 1
    limit = min(int(limit), 240)
    if count > limit: raise ValueError('%d frames: keep it to %d or fewer (raise step)' % (count, limit))
    out_dir = _scratch('snapshots')
    stamp = '%d' % (time.time() * 1000)            # unique per capture (ms), so back-to-back captures never collide

    # the artist's state, captured before touching anything
    frame_before = hou.frame()
    pwd_before = sv.pwd()
    home = _viewport_state(sv.curViewport())
    renderer_before = None
    unpeek = unshow = untemplate = unlabel = unset = untint = None
    try:
        pl = _peek_list(unbypass, display, tint)
        unpeek = _peek(pl, flip=set(unbypass or [])) if pl else None
        unset = _also_set(also_set) if also_set else None
        tmap, untint = _tint(tint) if tint else ({}, None)
        if display and tmap:
            display = [tmap.get(d, d) for d in display] if isinstance(display, (list, tuple)) else tmap.get(display, display)
        unshow = _show(display) if display else None
        untemplate = _template(template) if template else None
        switched = bool(network) and _node(network) != pwd_before
        if switched: sv.setPwd(_node(network))
        vp = sv.curViewport()
        target = _viewport_state(vp) if switched else home
        is_lop = False
        try: is_lop = sv.pwd().childTypeCategory() == hou.lopNodeTypeCategory()
        except Exception: pass
        unlabel = _label_visualizer(label_attrib, label_class, vp) if label_attrib else None
        if renderer and is_lop and hasattr(sv, 'currentHydraRenderer'):   # Hydra renderers only exist in Solaris
            try:
                cur = sv.currentHydraRenderer()
                if cur and cur != renderer: sv.setHydraRenderer(renderer); renderer_before = cur
            except Exception: pass
        if camera:
            vp.setCamera(hou.node(camera) if camera.startswith('/obj/') else camera)
        _set_view(vp, view)
        if frame_all:
            if camera: vp.useDefaultCamera()
            _frame(vp, display)
        if not grid: _hide_grids(vp, sv)
        _set_background(vp, background)
        if shading:
            for ds, _ in target['shade']:
                try: vp.settings().displaySet(ds).setShadedMode(_shading_modes()[shading])
                except Exception: pass
        if template and template_shading:
            try: vp.settings().displaySet(hou.displaySetType.TemplateModel).setShadedMode(_shading_modes()[template_shading])
            except Exception: pass
        fb = sv.flipbookSettings().stash()              # a copy: the artist's flipbook settings are untouched
        fb.outputToMPlay(False)
        fb.frameRange((f0, f1)); fb.frameIncrement(step)
        fb.output(os.path.join(out_dir, stamp + '.$F4.png'))
        fb.useResolution(True); fb.resolution((int(width), int(height)))
        t = time.time(); sv.flipbook(vp, fb)
    finally:
        # put back in reverse: target network's viewport, renderer, network, then the artist's own viewport
        try:
            if network and sv.pwd() != pwd_before: _put_viewport_state(sv.curViewport(), target)
        except Exception: pass
        if renderer_before:
            try: sv.setHydraRenderer(renderer_before)
            except Exception: pass
        try:
            if sv.pwd() != pwd_before: sv.setPwd(pwd_before)
        except Exception: pass
        try: _put_viewport_state(sv.curViewport(), home)
        except Exception: pass
        for fn in (unlabel, untemplate, unshow, untint, unset, unpeek):
            if fn:
                try: fn()
                except Exception: pass
        hou.setFrame(frame_before)
    shots = []
    f = f0
    while f <= f1 + 1e-6:
        p = os.path.join(out_dir, '%s.%04d.png' % (stamp, int(round(f))))
        if os.path.exists(p): shots.append({'frame': f, 'png': p})
        f += step
    if not shots: raise RuntimeError('flipbook produced no image (is the viewer showing anything?)')
    return {'images': shots, 'seconds': round(time.time() - t, 2), 'network': (network or sv.pwd().path())}

def cmd_parm_sweep(node, parm, values, width=800, height=450, network=None, camera=None, frame_all=True,
                   shading=None, renderer='Houdini GL', display=None, also_set=None, samples=24, background=None,
                   unbypass=None, view=None, template=None, tint=None):
    """Step one parameter through `values`, capturing the viewport at each (for sweep videos / GIFs).
    Framing is held fixed: with frame_all, the view is framed once on the LAST value (usually the biggest).
    also_set={parm_path: value} sets other parameters for the duration (e.g. a mode toggle).
    renderer='karma' renders each value with quick_render through `camera` (slow, final look) instead of the viewport.
    Every parameter is restored exactly afterwards and the changes never enter the undo history."""
    _need_ui('parm_sweep')
    n = _node(node); _writable(n.path())
    p = n.parm(parm)
    if p is None: raise ValueError('%s has no parm %s' % (node, parm))
    if not values or len(values) > 120: raise ValueError('give 1-120 values')
    sv = hou.ui.paneTabOfType(hou.paneTabType.SceneViewer)
    if sv is None: raise ValueError('no Scene Viewer pane is open')
    snap = _snapshot(p)
    pwd_before = sv.pwd(); home = _viewport_state(sv.curViewport()); target = None
    shots = []
    unpeek = unshow = untemplate = unset = untint = None
    try:
        pl = _peek_list(unbypass, display, tint)
        unpeek = _peek(pl, flip=set(unbypass or [])) if pl else None
        unset = _also_set(also_set) if also_set else None
        tmap, untint = _tint(tint) if tint else ({}, None)
        if display and tmap:
            display = [tmap.get(d, d) for d in display] if isinstance(display, (list, tuple)) else tmap.get(display, display)
        unshow = _show(display) if display else None
        untemplate = _template(template) if template else None
        with hou.undos.disabler():
            if network and _node(network) != pwd_before:
                sv.setPwd(_node(network)); target = _viewport_state(sv.curViewport())
            vp = sv.curViewport()
            if (renderer or '').lower() == 'karma':
                pass
            elif camera:
                vp.setCamera(hou.node(camera) if camera.startswith('/obj/') else camera)
            elif frame_all:
                p.deleteAllKeyframes(); p.set(values[-1])
                vp.useDefaultCamera(); _set_view(vp, view); _frame(vp, display)
            karma = (renderer or '').lower() == 'karma'
            if karma and not camera: raise ValueError("renderer='karma' needs a camera")
            for v in values:
                p.deleteAllKeyframes(); p.set(v)
                shown = v
                try:                                     # menus: show the item's label ("Queen Anne", not 2)
                    items, labels = p.menuItems(), p.menuLabels()
                    if items:
                        cur = p.evalAsString()
                        if cur in items: shown = labels[items.index(cur)]
                        elif isinstance(v, int) and 0 <= v < len(labels): shown = labels[v]
                except Exception: pass
                lab = '%s = %s' % (p.parmTemplate().label(), shown)
                if karma:
                    r = cmd_quick_render(camera, width=width, height=height, samples=samples)
                    shots.append({'exr': r['exr'], 'frame': len(shots) + 1, 'label': lab})
                else:
                    r = cmd_viewport_snapshot(width=width, height=height, shading=shading, renderer=renderer, background=background)
                    shots.append(dict(r['images'][0], label=lab))
    finally:
        with hou.undos.disabler():
            _restore(p, snap)
            try:
                if target is not None: _put_viewport_state(sv.curViewport(), target)
                if sv.pwd() != pwd_before: sv.setPwd(pwd_before)
                _put_viewport_state(sv.curViewport(), home)
            except Exception: pass
        for fn in (untemplate, unshow, untint, unset, unpeek):
            if fn:
                try: fn()
                except Exception: pass
    return {'images': shots}

def _hda_of(node):
    n = _node(node)
    d = n.type().definition()
    if d is None: raise ValueError('%s is not an HDA instance' % node)
    return n, d

def cmd_hda_edit(node, dry_run=False):
    """Unlock an HDA instance so its contents can be edited with the normal tools (create_node, connect, set_parms).
    Copies the .hdanc/.hda library to <library folder>/backup/ first. Finish with hda_save (or revert_hda to discard)."""
    n, d = _hda_of(node); _writable(n.path())
    lib = d.libraryFilePath()
    if dry_run: return {'dry_run': True, 'would_unlock': n.path(), 'library': lib, 'locked': n.isLockedHDA()}
    import shutil
    bdir = os.path.join(os.path.dirname(lib), 'backup'); os.makedirs(bdir, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(lib))
    lib_backup = os.path.join(bdir, '%s_%s%s' % (stem, time.strftime('%Y%m%d_%H%M%S'), ext))
    shutil.copy2(lib, lib_backup)
    backup = _backup()
    with hou.undos.group('MCP: hda_edit %s' % n.name()):
        n.allowEditingOfContents()
    return {'unlocked': n.path(), 'library_backup': lib_backup, 'backup': backup}

def cmd_hda_save(node, dry_run=False):
    """Save an unlocked HDA instance's contents into its definition (every instance of the asset updates), then
    re-lock it. The library was backed up by hda_edit."""
    n, d = _hda_of(node); _writable(n.path())
    if n.isLockedHDA(): raise ValueError('%s is locked: nothing to save (use hda_edit first)' % n.path())
    if dry_run: return {'dry_run': True, 'would_save': d.nodeTypeName(), 'library': d.libraryFilePath()}
    backup = _backup()
    d.updateFromNode(n)
    n.matchCurrentDefinition()
    return {'saved': d.nodeTypeName(), 'library': d.libraryFilePath(), 'locked': n.isLockedHDA(), 'backup': backup}

def cmd_revert_hda(node, dry_run=False):
    """Re-match an HDA instance to its saved definition (discards that instance's local edits: unlocked contents,
    flipped flags, temporary nodes). Backed up first."""
    n = _node(node); _writable(n.path())
    if n.type().definition() is None: raise ValueError('%s is not an HDA instance' % node)
    if dry_run: return {'dry_run': True, 'would_revert': n.path(), 'currently_locked': n.isLockedHDA()}
    backup = _backup()
    with hou.undos.group('MCP: revert_hda %s' % n.name()):
        n.matchCurrentDefinition()
    return {'reverted': n.path(), 'locked': n.isLockedHDA(), 'backup': backup}

# ----------------------------------------------------------------------------- export / caches
def _frames(frame_range):
    if not frame_range: return [hou.frame()]
    a, b = frame_range[0], frame_range[1]; step = frame_range[2] if len(frame_range) > 2 else 1
    out, f = [], float(a)
    while f <= b + 1e-6 and len(out) < 100000: out.append(f); f += step
    return out

def _frame_path(path, f):
    """$F / $F4 / #### in the path become the frame number."""
    p = path.replace('$F4', '%04d' % int(f)).replace('${F4}', '%04d' % int(f)).replace('$F', str(int(f)))
    if '####' in p: p = p.replace('####', '%04d' % int(f))
    return p

def _sop_geo(node):
    n = _node(node)
    if not isinstance(n, hou.SopNode):
        if isinstance(n, hou.ObjNode) and n.displayNode(): n = n.displayNode()
        else: raise ValueError('%s is not a SOP (or a geometry object with a display node)' % node)
    return n

def cmd_cache_write(node, path, frame_range=None, overwrite=False, dry_run=False):
    """Write a SOP's cooked geometry to disk (the format comes from the extension: .bgeo.sc, .bgeo, .obj, .ply,
    .usd/.usda/.usdc, .abc ...). frame_range [start, end(, step)] writes one file per frame: put $F4 or #### in
    the path. Files may only go under the config's output_dirs. Changes nothing in the scene (the frame is put back)."""
    n = _sop_geo(node)
    frames = _frames(frame_range)
    if len(frames) > 1 and _frame_path(path, 1) == _frame_path(path, 2):
        raise ValueError('a frame range needs $F4 or #### in the path, or every frame overwrites the same file')
    paths = [_output_path(_frame_path(path, f), overwrite) for f in frames]
    if dry_run: return {'dry_run': True, 'node': n.path(), 'would_write': paths[:20], 'files': len(paths)}
    cur, out, t = hou.frame(), [], time.time()
    try:
        for f, p in zip(frames, paths):
            hou.setFrame(f)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            g = n.geometry()
            if g is None: raise RuntimeError('%s produced no geometry (errors: %s)' % (n.path(), n.errors()))
            g.saveToFile(p)
            out.append({'frame': f, 'path': p, 'bytes': os.path.getsize(p), 'points': len(g.iterPoints()) if len(paths) < 50 else None,
                        'prims': g.intrinsicValue('primitivecount')})
    finally:
        hou.setFrame(cur)
    return {'node': n.path(), 'files': out[:50], 'count': len(out), 'seconds': round(time.time() - t, 1)}

def cmd_cache_read(path):
    """Read-only: load a geometry file from disk (not into the scene) and report what is in it: counts, bounds,
    attributes, groups. Useful to check a cache before anyone loads it."""
    p = os.path.abspath(os.path.expanduser(hou.text.expandString(path)))
    if not os.path.exists(p): raise FileNotFoundError(p)
    g = hou.Geometry(); g.loadFromFile(p)
    bb = g.boundingBox()
    return {'path': p, 'bytes': os.path.getsize(p), 'points': g.intrinsicValue('pointcount'), 'prims': g.intrinsicValue('primitivecount'),
            'bbox_min': list(bb.minvec()), 'bbox_max': list(bb.maxvec()),
            'point_attribs': [a.name() for a in g.pointAttribs()], 'prim_attribs': [a.name() for a in g.primAttribs()],
            'detail_attribs': [a.name() for a in g.globalAttribs()], 'prim_groups': [x.name() for x in g.primGroups()][:100]}

def cmd_usd_export(node, path, frame_range=None, flatten=True, overwrite=False, dry_run=False):
    """Export USD. A LOP: its composed stage (flattened into one self-contained layer by default, so it opens
    anywhere: usdview, Omniverse, Isaac, Blender). A SOP: its geometry (Houdini's SOP-to-USD conversion, one frame).
    frame_range on a LOP writes time samples for every frame into the one file. Plain .usd/.usda/.usdc, written
    with the USD API (not the USD ROP), so a non-commercial licence still produces standard files."""
    n = _node(node)
    p = _output_path(path, overwrite)
    if not p.endswith(('.usd', '.usda', '.usdc')): raise ValueError('path must end in .usd, .usda or .usdc')
    if isinstance(n, hou.SopNode) or isinstance(n, hou.ObjNode):
        if frame_range: raise ValueError('frame_range is for LOPs; for animated SOPs use cache_write with $F4, or a LOP')
        if dry_run: return {'dry_run': True, 'would_export': _sop_geo(node).path(), 'to': p, 'kind': 'sop'}
        os.makedirs(os.path.dirname(p), exist_ok=True)
        g = _sop_geo(node).geometry(); g.saveToFile(p)
        return {'exported': n.path(), 'kind': 'sop', 'path': p, 'bytes': os.path.getsize(p), 'prims': g.intrinsicValue('primitivecount')}
    if not isinstance(n, hou.LopNode): raise ValueError('%s is neither a LOP nor a SOP' % node)
    if dry_run: return {'dry_run': True, 'would_export': n.path(), 'to': p, 'kind': 'lop', 'flatten': flatten, 'frames': frame_range}
    from pxr import Usd, Sdf
    os.makedirs(os.path.dirname(p), exist_ok=True)
    t = time.time(); cur = hou.frame()
    try:
        frames = _frames(frame_range)
        hou.setFrame(frames[0]); stage = n.stage()
        if stage is None: raise RuntimeError('%s has no stage (errors: %s)' % (n.path(), n.errors()))
        layer = stage.Flatten() if flatten else stage.GetRootLayer()
        if len(frames) > 1:                                   # time samples, only for values that change
            out = Sdf.Layer.CreateNew(p); out.TransferContent(layer)
            paths = _animated_attr_paths(out)
            def value(stg, sp, f):                            # composed value at frame f (default or time sample)
                a = stg.GetAttributeAtPath(sp)
                return a.Get(Usd.TimeCode(f)) if a else None
            prev = {sp: value(stage, sp, frames[0]) for sp in paths}
            prev_f, sampled = frames[0], set()
            for f in frames[1:]:
                hou.setFrame(f); stg = n.stage()
                for sp in paths:
                    v = value(stg, sp, f)
                    if v is None or v == prev[sp]: continue
                    if sp not in sampled and prev[sp] is not None:
                        out.SetTimeSample(sp, frames[0], prev[sp])                 # value held until now
                    if prev_f != frames[0] and prev[sp] is not None:
                        out.SetTimeSample(sp, prev_f, prev[sp])                    # end of a hold: no blending
                    out.SetTimeSample(sp, f, v); sampled.add(sp); prev[sp] = v
                prev_f = f
            out.startTimeCode, out.endTimeCode = frames[0], frames[-1]
            out.Save()
            animated = len(sampled)
        else:
            layer.Export(p); animated = 0
    finally:
        hou.setFrame(cur)
    check = Usd.Stage.Open(p)
    return {'exported': n.path(), 'kind': 'lop', 'path': p, 'bytes': os.path.getsize(p), 'flattened': flatten,
            'prims': sum(1 for _ in check.Traverse()), 'frames': len(_frames(frame_range)), 'animated_attributes': animated,
            'seconds': round(time.time() - t, 1)}

def _animated_attr_paths(layer):
    """Attribute paths whose value can change per frame (points, transforms, visibility): the ones re-sampled."""
    keep = ('points', 'xformOp:transform', 'xformOp:translate', 'xformOp:rotateXYZ', 'xformOp:scale', 'visibility',
            'normals', 'primvars:displayColor', 'velocities')
    paths = []
    def visit(path):
        if path.IsPropertyPath() and path.name in keep: paths.append(path)
    layer.Traverse(layer.pseudoRoot.path, visit)
    return paths

def _folder_labels(ptg):
    out = []
    def walk(entries):
        for e in entries:
            if isinstance(e, hou.FolderParmTemplate):
                out.append(e.label()); walk(e.parmTemplates())
    walk(ptg.entries())
    return out

def cmd_add_parm(node, name, label=None, kind='int', default=None, menu_labels=None, min=None, max=None,
                 folder=None, expression=None, on_definition=False, dry_run=False):
    """Add a parameter. Re-runnable: a parm that already exists is left exactly as it is (value, expression, template).
    kind: int | float | menu (int menu, items 0..n-1 from menu_labels) | toggle | string.
    on_definition=True adds it to the node's HDA interface (every instance), inside the folder labelled `folder`;
    otherwise it is a spare parm on the node (e.g. a wrangle inside an unlocked HDA). `expression` is only set on a
    parm this call created. Backs up the scene (and the HDA library for on_definition) first."""
    n = _node(node); _writable(n.path())
    label = label or name
    def template():
        rng = {}
        if min is not None: rng['min'] = min
        if max is not None: rng['max'] = max
        if kind == 'menu':
            if not menu_labels: raise ValueError('kind "menu" needs menu_labels')
            return hou.IntParmTemplate(name, label, 1, default_value=(int(default or 0),),
                                       menu_items=[str(i) for i in range(len(menu_labels))], menu_labels=list(menu_labels))
        if kind == 'int': return hou.IntParmTemplate(name, label, 1, default_value=(int(default or 0),), **rng)
        if kind == 'float': return hou.FloatParmTemplate(name, label, 1, default_value=(float(default or 0),), **rng)
        if kind == 'toggle': return hou.ToggleParmTemplate(name, label, default_value=bool(default))
        if kind == 'string': return hou.StringParmTemplate(name, label, 1, default_value=(str(default or ''),))
        raise ValueError('unknown kind %r' % kind)
    t = template()
    if on_definition:
        d = n.type().definition()
        if d is None: raise ValueError('%s is not an HDA instance' % node)
        ptg = d.parmTemplateGroup()
        if ptg.find(name) is not None: return {'exists': name, 'on': d.nodeTypeName(), 'changed': False}
        f = None
        if folder:
            f = ptg.findFolder(folder)
            if f is None: raise ValueError('no folder %r; folders: %s' % (folder, _folder_labels(ptg)))
        if dry_run: return {'dry_run': True, 'would_add': name, 'kind': kind, 'to': d.nodeTypeName(), 'folder': folder}
        import shutil
        lib = d.libraryFilePath()
        bdir = os.path.join(os.path.dirname(lib), 'backup'); os.makedirs(bdir, exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(lib))
        lib_backup = os.path.join(bdir, '%s_%s%s' % (stem, time.strftime('%Y%m%d_%H%M%S'), ext))
        shutil.copy2(lib, lib_backup)
        backup = _backup()
        if f is not None: ptg.appendToFolder(f, t)
        else: ptg.append(t)
        d.setParmTemplateGroup(ptg)
        return {'added': name, 'to': d.nodeTypeName(), 'folder': folder, 'library_backup': lib_backup, 'backup': backup}
    if n.parm(name) is not None or n.parmTuple(name) is not None:
        return {'exists': n.path() + '/' + name, 'changed': False}
    if dry_run: return {'dry_run': True, 'would_add_spare': n.path() + '/' + name, 'kind': kind, 'expression': expression}
    backup = _backup()
    with hou.undos.group('MCP: add_parm %s/%s' % (n.name(), name)):
        n.addSpareParmTuple(t)
        if expression: n.parm(name).setExpression(expression)
    return {'added_spare': n.path() + '/' + name, 'expression': expression, 'backup': backup}

def cmd_remove_parm(node, name, on_definition=False, dry_run=False):
    """Remove a parameter this workflow added (the counterpart of add_parm). on_definition=True removes it from the
    node's HDA interface (every instance), else a spare parm on the node. Refuses if any parm on the node or inside it
    still references it in an expression. Backs up the scene (and the HDA library for on_definition) first."""
    n = _node(node); _writable(n.path())
    refs = []
    for m in [n] + list(n.allSubChildren()):
        for p in m.parms():
            try: e = p.expression()
            except hou.OperationFailed: continue
            if m != n and ('../%s"' % name in e or "../%s'" % name in e): refs.append(p.path())
    if on_definition:
        d = n.type().definition()
        if d is None: raise ValueError('%s is not an HDA instance' % node)
        ptg = d.parmTemplateGroup()
        if ptg.find(name) is None: return {'missing': name, 'on': d.nodeTypeName(), 'changed': False}
        if refs: raise ValueError('still referenced by: %s (remove or relink those first)' % ', '.join(refs))
        if dry_run: return {'dry_run': True, 'would_remove': name, 'from': d.nodeTypeName()}
        import shutil
        lib = d.libraryFilePath()
        bdir = os.path.join(os.path.dirname(lib), 'backup'); os.makedirs(bdir, exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(lib))
        lib_backup = os.path.join(bdir, '%s_%s%s' % (stem, time.strftime('%Y%m%d_%H%M%S'), ext))
        shutil.copy2(lib, lib_backup)
        backup = _backup()
        ptg.remove(name); d.setParmTemplateGroup(ptg)
        return {'removed': name, 'from': d.nodeTypeName(), 'library_backup': lib_backup, 'backup': backup}
    p = n.parm(name) or n.parmTuple(name)
    if p is None: return {'missing': n.path() + '/' + name, 'changed': False}
    if not p.isSpare(): raise ValueError('%s/%s is not a spare parm (use on_definition=True for HDA parms)' % (n.path(), name))
    if dry_run: return {'dry_run': True, 'would_remove_spare': n.path() + '/' + name}
    backup = _backup()
    with hou.undos.group('MCP: remove_parm %s/%s' % (n.name(), name)):
        n.removeSpareParmTuple(p.parmTemplate() if isinstance(p, hou.ParmTuple) else p.tuple().parmTemplate())
    return {'removed_spare': n.path() + '/' + name, 'backup': backup}

def _valid_ids(label_sop):
    """Unique (instance_id, semantic_id, parent_id) combinations on the label geometry: the ground truth the
    rendered ID layers are checked and repaired against (edge pixels can come out blended)."""
    if not label_sop: return None
    g = _node(label_sop).geometry()
    if g is None or g.findPrimAttrib('instance_id') is None: return None
    ins, sem = g.primIntAttribValues('instance_id'), g.primIntAttribValues('semantic_id')
    par = g.primIntAttribValues('parent_id') if g.findPrimAttrib('parent_id') else [0] * len(ins)
    return sorted({(a, b, c) for a, b, c in zip(ins, sem, par)})

def _camera_info(karma, camera, width, height):
    """Intrinsics (pinhole fx, fy, cx, cy in pixels) and camera-to-world pose of a USD camera."""
    try:
        from pxr import Usd, UsdGeom
        prim = karma.stage().GetPrimAtPath(camera)
        cam = UsdGeom.Camera(prim).GetCamera(Usd.TimeCode(hou.frame()))
        hap, vap = cam.horizontalAperture, cam.verticalAperture
        f = cam.focalLength
        fx = width * f / hap; fy = height * f / vap
        cx = width * 0.5 + cam.horizontalApertureOffset / hap * width
        cy = height * 0.5 - cam.verticalApertureOffset / vap * height
        m = cam.transform
        return {'fx': fx, 'fy': fy, 'cx': cx, 'cy': cy, 'width': width, 'height': height, 'focal_mm': f,
                'aperture_mm': [hap, vap], 'clipping': list(cam.clippingRange.min and [cam.clippingRange.min, cam.clippingRange.max] or [0, 0]),
                'cam_to_world': [[m[r][c] for c in range(4)] for r in range(4)], 'convention': 'USD (camera looks down -Z, Y up), row-vector matrix'}
    except Exception as e:
        return {'error': str(e)}

def _boxes_3d(label_sop):
    """Axis-aligned 3D box per instance_id from the label geometry (world space)."""
    if not label_sop: return {}
    g = _node(label_sop).geometry()
    if g is None or g.findPrimAttrib('instance_id') is None: return {}
    ids = g.primIntAttribValues('instance_id')
    P = g.pointFloatAttribValues('P')
    bb = {}
    for prim, iid in zip(g.prims(), ids):
        if iid <= 0: continue
        b = bb.get(iid)
        for v in prim.vertices():
            i = v.point().number() * 3; x, y, z = P[i], P[i + 1], P[i + 2]
            if b is None: b = bb[iid] = [x, y, z, x, y, z]
            else:
                if x < b[0]: b[0] = x
                if y < b[1]: b[1] = y
                if z < b[2]: b[2] = z
                if x > b[3]: b[3] = x
                if y > b[4]: b[4] = y
                if z > b[5]: b[5] = z
    return {str(k): v for k, v in bb.items()}

def _scene_metrics(label_sop, slope_parm=None):
    """Per-house numbers for robotics/simulation from the labelled geometry (world space, metres, Y up):
    stairs, landing/porch box, door box, doorbell (centre, facing normal, size, press point), facade + ground height.
    Stair numbers come from prim attributes the asset
    stamps on its stair faces (stair_risers, stair_riser_h, stair_tread, stair_climb, stair_landing_d, stair_width):
    exact, from the node that built the stairs. Without them it falls back to measuring up-facing tread faces."""
    if not label_sop: return None
    g = _node(label_sop).geometry()
    if g is None or g.findPrimAttrib('semantic_id') is None: return None
    sem = g.primIntAttribValues('semantic_id'); ins = g.primIntAttribValues('instance_id')
    P = g.pointFloatAttribValues('P')
    houses = {}
    SA = ('stair_risers', 'stair_steps', 'stair_riser_h', 'stair_tread', 'stair_climb', 'stair_landing_d', 'stair_width')
    has_sa = all(g.findPrimAttrib(a) is not None for a in SA)
    BA = ('bell_n', 'bell_w', 'bell_h', 'bell_d', 'bell_press_off', 'bell_mount', 'bell_finish')
    has_bell = all(g.findPrimAttrib(a) is not None for a in BA)
    def grow(b, x, y, z):
        if b is None: return [x, y, z, x, y, z]
        return [min(b[0], x), min(b[1], y), min(b[2], z), max(b[3], x), max(b[4], y), max(b[5], z)]
    for prim, s_, i_ in zip(g.prims(), sem, ins):
        if i_ < 1000 or s_ not in (1, 3, 6, 7, 16): continue
        h = houses.setdefault(i_ // 1000 - 1, {'walls': None, 'door': None, 'stairs': None, 'porch': None, 'bell': None, 'treads': []})
        pts = [v.point().number() * 3 for v in prim.vertices()]
        xs = [P[k] for k in pts]; ys = [P[k + 1] for k in pts]; zs = [P[k + 2] for k in pts]
        key = {1: 'walls', 3: 'door', 6: 'stairs', 7: 'porch', 16: 'bell'}[s_]
        b = h[key]
        for x, y, z in zip(xs, ys, zs): b = grow(b, x, y, z)
        h[key] = b
        if s_ == 16 and has_bell and 'bell_x' not in h:
            h['bell_x'] = {a: prim.attribValue(a) for a in BA}
        if s_ == 6 and has_sa and 'exact' not in h and prim.attribValue('stair_risers') > 0:
            h['exact'] = {a: prim.attribValue(a) for a in SA}
            if g.findPrimAttrib('stair_entry') is not None: h['exact']['stair_entry'] = prim.attribValue('stair_entry')
        if s_ == 6 and len(pts) >= 3:
            try: n = prim.normal()
            except Exception: n = None
            if n is not None and n[1] > 0.95 and (max(xs) - min(xs)) > 0.6 and (max(ys) - min(ys)) < 0.02:
                h['treads'].append((round(sum(ys) / len(ys), 3), max(xs) - min(xs), max(zs) - min(zs)))
    out = {}
    for hid, h in sorted(houses.items()):
        levels = sorted({t[0] for t in h['treads']})
        rnd = lambda b: [round(v, 3) for v in b] if b else None
        e = {'walls_box': rnd(h['walls']), 'door_box': rnd(h['door']), 'stairs_box': rnd(h['stairs']), 'porch_box': rnd(h['porch'])}
        if h['walls']:
            e['ground_y'] = round(h['walls'][1], 3); e['facade_z'] = round(h['walls'][5], 3)
        if h.get('exact') and h['stairs']:
            x = h['exact']; base = h['stairs'][1]; n, rh = int(x['stair_risers']), x['stair_riser_h']
            e['stairs'] = {'source': 'asset', 'risers': n, 'treads': int(x['stair_steps']),     # treads exclude the landing
                           'riser_m': round(rh, 4), 'tread_m': round(x['stair_tread'], 4), 'width_m': round(x['stair_width'], 3),
                           'climb_m': round(x['stair_climb'], 4),
                           'tread_heights_y': [round(base + rh * k, 4) for k in range(1, n)],   # bottom step first
                           'landing_y': round(base + x['stair_climb'], 4),                      # = door sill
                           'landing_top_y': round(base + x['stair_climb'] + 0.01, 4),           # modelled 1 cm proud
                           'landing_depth_m': round(x['stair_landing_d'], 3)}
            if 'stair_entry' in x:     # entry type from the asset (Entry Type menu): added field, nothing renamed
                e['stairs']['entry_type'] = ('street_step', 'raised_entry', 'tall_stoop')[min(max(int(x['stair_entry']), 0), 2)]
        elif len(levels) >= 2:
            risers = [b - a for a, b in zip(levels, levels[1:])]
            top = max(h['treads'], key=lambda t: t[0])
            treads = sorted(t[2] for t in h['treads'] if t[0] != top[0])
            e['stairs'] = {'source': 'measured', 'risers': len(levels), 'treads': len(levels) - 1,   # levels include the landing top
                           'riser_m': round(sorted(risers)[len(risers) // 2], 3), 'top_riser_m': round(risers[-1], 3) if risers else None,
                           'tread_m': round(treads[len(treads) // 2], 3) if treads else None,
                           'width_m': round(sorted(t[1] for t in h['treads'])[len(h['treads']) // 2], 3),
                           'tread_heights_y': levels, 'landing_y': top[0], 'landing_depth_m': round(top[2], 3)}
        else:
            e['stairs'] = None                                  # no stoop (door at street level)
        e['doorbell'] = None
        if h['bell']:
            b = h['bell']; c = [(b[k] + b[k + 3]) * 0.5 for k in range(3)]
            d = {'center': [round(v, 4) for v in c], 'box': rnd(b)}
            x = h.get('bell_x')
            if x:                                              # exact numbers the asset stamped on the bell
                d.update({'normal': [round(v, 3) for v in x['bell_n']],
                          'size': [round(x['bell_w'], 4), round(x['bell_h'], 4), round(x['bell_d'], 4)],   # w, h, depth
                          'press_point': [round(c[k] + x['bell_press_off'][k], 4) for k in range(3)],
                          'mount': ('wall', 'porch_back_wall', 'porch_side_wall')[int(x['bell_mount'])],
                          'finish': ('brass', 'white', 'black')[int(x['bell_finish'])]})
            e['doorbell'] = d
        out[str(hid)] = e
    slope = None
    if slope_parm and hou.parm(slope_parm): slope = hou.parm(slope_parm).eval()
    return {'units': 'metres', 'up_axis': 'Y', 'note': 'house_id 0 = hero; boxes are [xmin, ymin, zmin, xmax, ymax, zmax]',
            'street_slope': slope, 'houses': out}

def cmd_scene_metrics(label_sop=None, slope_parm=None):
    """Read-only: per-house stairs/door/porch/ground numbers from the label geometry (see _scene_metrics)."""
    return _scene_metrics(label_sop or CONFIG.get('synth_label_sop'), slope_parm or CONFIG.get('synth_slope_parm'))

def cmd_synth_render(camera, seeds=None, seed_parm=None, width=640, height=None, samples=24, look=None,
                     id_primvars=('semantic_id', 'instance_id', 'parent_id'), label_overrides=None, label_samples=8,
                     label_sop=None):
    """Synthetic data frames. Per seed, two Karma renders through `camera`:
      beauty : the scene as it is
      labels : `label_overrides` applied (parm path -> value, e.g. a switch to opaque materials: transparent glass
               would otherwise blend IDs) and the ID primvars rendered as AOVs at one sample per pixel with a
               1-pixel box filter, so every pixel holds exactly one surface's IDs (aliased edges, no blends).
    Defaults for label_overrides come from the config key synth_label_overrides. Everything is restored."""
    karma = _karma_lop()
    cnt = karma.parm('extrarendervars')
    if cnt is None: raise ValueError('%s has no extra render vars list' % karma.path())
    sp = hou.parm(seed_parm) if seed_parm else None
    if seeds and sp is None: raise ValueError('seeds given but no valid seed_parm')
    overrides = CONFIG.get('synth_label_overrides', {}) if label_overrides is None else label_overrides
    label_sop = label_sop or CONFIG.get('synth_label_sop') or None
    n0 = cnt.eval(); seed_snap = _snapshot(sp) if sp else None
    out = []
    def set_vars(on):
        with hou.undos.disabler():
            cnt.set(n0 + (len(id_primvars) if on else 0))
            if not on: return
            for k, pv in enumerate(id_primvars):
                i = n0 + 1 + k
                for nm, v in (('enable', 1), ('name', pv), ('sourceName', pv), ('sourceType', 'primvar'),
                              ('dataType', 'float'), ('format', 'float'), ('filter', '["minmax",{"mode":"idcover"}]')):
                    q = karma.parm('%s%d' % (nm, i))
                    if q is not None: q.set(v)
    try:
        for sd in (seeds or [None]):
            if sd is not None:
                with hou.undos.disabler(): sp.deleteAllKeyframes(); sp.set(sd)
            rb = cmd_quick_render(camera, width=width, height=height, samples=samples, look=look)
            extra = dict(overrides or {})
            # Exact IDs: one sample per pixel and a 1-pixel box filter, so no pixel ever averages two surfaces.
            # (The per-AOV minmax/idcover filter alone did not stop blending in Karma CPU 20.5: 14% of label pixels
            # came out as non-integer averages. With this setup, 0% outside the Apprentice watermark.)
            for nm, v in (('hitPz', 1), ('hitN', 1), ('enabledof', 0),          # depth + normals, no defocus blur
                          ('pixelfilter', 'box'), ('pixelfiltersize', 1.0), ('samplesperpixel', 1),
                          ('varianceaa_minsamples', 1), ('varianceaa_maxsamples', 1), ('convergence_mode', 'Automatic')):
                if karma.parm(nm) is not None: extra[karma.parm(nm).path()] = v
            set_vars(True); unset = _also_set(extra)
            try:
                rl = cmd_quick_render(camera, width=width, height=height, samples=label_samples, look=look)
            finally:
                if unset: unset()
                set_vars(False)
            w_, h_ = width, height or int(round(width * 9 / 16))
            out.append({'seed': sd, 'beauty': rb['exr'], 'labels': rl['exr'], 'seconds': rb['seconds'] + rl['seconds'],
                        'ids': _valid_ids(label_sop), 'boxes_3d': _boxes_3d(label_sop),
                        'scene': _scene_metrics(label_sop, CONFIG.get('synth_slope_parm')),
                        'camera': _camera_info(karma, camera, w_, h_)})
    finally:
        set_vars(False)
        if sp is not None:
            with hou.undos.disabler(): _restore(sp, seed_snap)
    apprentice = False
    try: apprentice = hou.licenseCategory() == hou.licenseCategoryType.Apprentice
    except Exception: pass
    return {'frames': out, 'layers': list(id_primvars), 'apprentice': apprentice}

def cmd_stage_info(lop, root='/', depth=3, attrs=True, limit=300, attr_filter=None):
    """Read-only look at a LOP's USD stage: prims under `root` (to `depth` levels) with type, and authored attributes."""
    st = _node(lop).stage()
    if st is None: raise ValueError('%s has no stage' % lop)
    rp = st.GetPrimAtPath(root)
    if not rp or not rp.IsValid(): raise ValueError('no prim at %s' % root)
    out = []
    base = len(str(rp.GetPath()).rstrip('/').split('/'))
    for p in st.Traverse():
        ps = str(p.GetPath())
        if not (ps == root or ps.startswith(root.rstrip('/') + '/')): continue
        if len(ps.split('/')) - base > depth: continue
        e = {'path': ps, 'type': str(p.GetTypeName())}
        if attrs:
            vals = {}
            al = [a for a in p.GetAuthoredAttributes() if not attr_filter or attr_filter in a.GetName()]
            for a in al[:40]:
                try: v = a.Get()
                except Exception: v = None
                vals[a.GetName()] = _jsonable(v if not hasattr(v, '__len__') or isinstance(v, str) or len(v) < 12 else '<%d values>' % len(v))
                try:
                    from pxr import UsdGeom
                    pv = UsdGeom.Primvar(a)
                    if pv and pv.IsPrimvar(): vals[a.GetName() + ' (interp)'] = str(pv.GetInterpolation())
                except Exception: pass
            for r in p.GetAuthoredRelationships()[:10]:
                vals[r.GetName()] = [str(t) for t in r.GetTargets()]
            e['attrs'] = vals
        out.append(e)
        if len(out) >= limit: break
    return {'prims': out, 'count': len(out)}

def cmd_reload_listener():
    """Reload this module from disk and restart the listener, so code changes apply without the artist
    re-pasting start_listener.py. Off unless the project config sets "allow_reload": true."""
    if not CONFIG.get('allow_reload'):
        raise PermissionError('reload_listener is disabled (set "allow_reload": true in houdini_mcp_config.json)')
    if HEADLESS: raise RuntimeError('reload_listener: restart houdini-mcp-headless instead (no event loop in hython)')
    mod = sys.modules[__name__]
    def later():                                   # runs after this reply has gone out
        import importlib
        mod.stop(); importlib.reload(mod)
        hou.session.mcp_listener = mod
        mod.start()
    hdefereval.executeDeferred(later)
    return {'reloading': os.path.abspath(__file__)}

# ----------------------------------------------------------------------------- save / undo / recover
MCP_TAG = 'MCP:'        # every agent write is an undo group labelled 'MCP: ...'

def _save():
    backup = _backup()
    hou.hipFile.save()
    return {'saved': hou.hipFile.path(), 'backup': backup}

def cmd_save_scene(path=None):
    """Save the working .hip (a backup of the previous state is made first). With `path`: save a copy there
    (save-as; the session keeps that name). A headless session only saves over the file it loaded when started
    with --allow-save, so a batch job can never overwrite the artist's scene by accident."""
    if path:
        p = os.path.abspath(os.path.expanduser(hou.text.expandString(path)))
        if p == os.path.abspath(hou.hipFile.path()) and HEADLESS and not CONFIG.get('headless_allow_save'):
            raise PermissionError('headless session: start with --allow-save to overwrite the loaded scene')
        backup = _backup(); hou.hipFile.save(p)
        return {'saved': hou.hipFile.path(), 'backup': backup}
    if HEADLESS and not CONFIG.get('headless_allow_save'):
        raise PermissionError('headless session: pass path= to save a copy, or start with --allow-save')
    return _save()

def _step(kind, steps):
    labels_fn = hou.undos.undoLabels if kind == 'undo' else hou.undos.redoLabels
    perform = hou.undos.performUndo if kind == 'undo' else hou.undos.performRedo
    done = []
    for _ in range(max(1, min(int(steps), 50))):
        labels = labels_fn()
        if not labels: break
        if not labels[0].startswith(MCP_TAG):
            if not done:
                raise PermissionError('next %s step is not an MCP action (%r): refusing so the artist\'s own edits '
                                      'are never touched. Use Cmd+Z / Cmd+Shift+Z in Houdini for those.' % (kind, labels[0]))
            break
        perform(); done.append(labels[0])
    return {('undone' if kind == 'undo' else 'redone'): done}

def cmd_undo(steps=1):
    """Undo the last MCP action(s). Stops at (and never undoes) an edit the artist made by hand."""
    return _step('undo', steps)

def cmd_redo(steps=1):
    """Redo MCP action(s) that were undone."""
    return _step('redo', steps)

def _backup_dir():
    return os.environ.get('HOUDINI_BACKUP_DIR') or _hip('backup')

def _backups(limit=20):
    stem = os.path.splitext(hou.hipFile.basename())[0]
    d = _backup_dir()
    files = [f for f in os.listdir(d) if f.startswith(stem + '_bak')] if os.path.isdir(d) else []
    files.sort(key=lambda f: os.path.getmtime(os.path.join(d, f)), reverse=True)
    return [{'name': f, 'saved': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(os.path.getmtime(os.path.join(d, f))))}
            for f in files[:limit]]

def cmd_history(limit=20):
    """Undo / redo stack (MCP actions marked) and the most recent backups."""
    return {'undo': list(hou.undos.undoLabels())[:limit], 'redo': list(hou.undos.redoLabels())[:limit],
            'backups': _backups(limit), 'unsaved_changes': hou.hipFile.hasUnsavedChanges(),
            'auto_save': bool(CONFIG['auto_save'])}

def cmd_restore_backup(name, dry_run=False):
    """Re-open a backup from the backup folder in place of the working scene. The current state is backed up
    first, so a restore can itself be reverted. The working file on disk only changes on the next save
    (immediately, if auto_save is on)."""
    if os.path.basename(name) != name: raise ValueError('pass a backup file name from history(), not a path')
    src = os.path.join(_backup_dir(), name)
    if not os.path.exists(src): raise ValueError('no backup %s in %s' % (name, _backup_dir()))
    working = hou.hipFile.path()
    if dry_run:
        return {'dry_run': True, 'would_restore': src, 'as': working}
    before = _backup()
    hou.hipFile.load(src, suppress_save_prompt=True, ignore_load_warnings=True)
    hou.hipFile.setName(working)                       # keep saving to the working file, not over the backup
    load_config()
    try: hou.session.mcp_listener = sys.modules[__name__]   # hou.session is replaced on load; keep the stop() handle
    except Exception: pass
    out = {'restored': name, 'working_file': working, 'backup_of_previous_state': before}
    if CONFIG['auto_save']: out.update(_save())
    return out

def cmd_run_python(code):
    if not CONFIG['allow_python']:
        raise PermissionError('run_python is disabled (set "allow_python": true in houdini_mcp_config.json)')
    backup = _backup()
    env = {'hou': hou, 'result': None}
    with hou.undos.group('MCP: run_python'):
        exec(code, env)
    return {'result': _jsonable(env.get('result')), 'backup': backup}

# ----------------------------------------------------------------------------- request handling
def handle(line, on_main=lambda fn: fn()):
    """One JSON request line -> response dict. `on_main` runs the command on Houdini's main thread
    (hdefereval in the GUI; a direct call in hython, where the serve loop already is the main thread)."""
    req = {}
    try:
        req = json.loads(line)
        cmd, args = req['cmd'], req.get('args') or {}
        if cmd not in COMMANDS: raise ValueError('unknown command %r' % cmd)
        fn = COMMANDS[cmd]
        autosave = cmd in WRITE_CMDS and not args.get('dry_run')
        def run():
            if hou.hipFile.path() != _config_hip: load_config()   # another scene was opened: use its config
            r = fn(**args)
            if autosave and CONFIG['auto_save'] and isinstance(r, dict) and r.get('undone', r.get('redone', True)) != []:
                r = dict(r, auto_saved=_save()['saved'])
            return _jsonable(r)
        res = on_main(run)
        _audit(cmd, args, True, 'auto-saved' if isinstance(res, dict) and 'auto_saved' in res else '')
        return {'id': req.get('id'), 'ok': True, 'result': res}
    except Exception as e:
        _audit(req.get('cmd', '?'), req.get('args') or {}, False, str(e))
        return {'id': req.get('id'), 'ok': False, 'error': '%s: %s' % (type(e).__name__, e), 'trace': traceback.format_exc()[-1500:]}

def serve_forever():
    """Headless (hython): serve requests on THIS (main) thread, one connection at a time, until stop_serving()."""
    global _serving
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((HOST, PORT)); sock.listen(4); sock.settimeout(1.0); _serving = True
    print('houdini MCP headless listener on %s:%d  scene: %s' % (HOST, PORT, hou.hipFile.path()), flush=True)
    try:
        while _serving:
            try: conn, _ = sock.accept()
            except socket.timeout: continue
            conn.settimeout(None)
            with conn, conn.makefile('rwb') as f:
                for line in f:
                    f.write((json.dumps(handle(line)) + '\n').encode()); f.flush()
                    if not _serving: break
    finally:
        sock.close()

_serving = False

def cmd_shutdown():
    """Headless only: stop the hython listener process after this reply (the scene is NOT saved)."""
    global _serving
    if not HEADLESS: raise RuntimeError('shutdown only stops a headless listener; close the GUI yourself')
    _serving = False
    return {'stopping': True, 'scene_saved': False}

COMMANDS = {k[4:]: v for k, v in globals().items() if k.startswith('cmd_')}

# ----------------------------------------------------------------------------- socket server (background thread)
class _Server(threading.Thread):
    daemon = True
    def __init__(self):
        super().__init__(name='houdini-mcp-listener')
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((HOST, PORT)); self.sock.listen(4); self.running = True
    def run(self):
        while self.running:
            try: conn, _ = self.sock.accept()
            except OSError: break
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()
    def _client(self, conn):
        f = conn.makefile('rwb')
        for line in f:
            f.write((json.dumps(handle(line, hdefereval.executeInMainThreadWithResult)) + '\n').encode()); f.flush()
        conn.close()
    def stop(self):
        self.running = False
        try: self.sock.close()
        except OSError: pass

_server = None

def start():
    global _server
    if HEADLESS: raise RuntimeError('in hython use houdini_mcp.headless (serve_forever), not start()')
    if _server and _server.running:
        print('houdini MCP listener already running on %s:%d' % (HOST, PORT)); return
    cfg = load_config()
    swept = _sweep_scratch()
    _server = _Server(); _server.start()
    print('houdini MCP listener on %s:%d  config: %s' % (HOST, PORT, cfg or 'defaults (no $HIP/houdini_mcp_config.json)'))
    print('   writes limited to %s, run_python %s, auto_save %s' % (CONFIG['allowed_roots'],
          'ON' if CONFIG['allow_python'] else 'off', 'ON' if CONFIG['auto_save'] else 'off'))
    if swept: print('   cleared %d old capture(s) from %s' % (swept, _scratch()))

def stop():
    global _server
    if _server: _server.stop(); _server = None
    print('houdini MCP listener stopped')
