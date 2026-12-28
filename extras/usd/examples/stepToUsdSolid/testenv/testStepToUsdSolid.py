#!/pxrpythonsubst
#
# Copyright 2026 Pixar
#
# Licensed under the terms set forth in the LICENSE.txt file available at
# https://openusd.org/license.
#
# Round-trips a STEP file through stepToUsdSolid and validates the result with
# usdSolidValidators. No CAD kernel is involved on either side: the converter is
# pure Python, and the validators read the authored arrays rather than
# evaluating surfaces. The STEP input is generated here so the test carries no
# binary fixture.

import contextlib, io, math, os, re, shutil, sys, tempfile, unittest
from pxr import Gf, Sdf, Usd, UsdGeom, UsdSolid, UsdValidation

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import stepToUsdSolid

# A box of side S with a corner at the origin: 8 vertices, 12 line edges and 6
# planar faces in one closed shell. Each face loop is listed counter-clockwise
# seen from outside, which is the winding STEP's FACE_OUTER_BOUND implies and
# the winding BrepArray requires of an outer loop.
_S = 10.0
_V = [(0,0,0), (_S,0,0), (_S,_S,0), (0,_S,0),
      (0,0,_S), (_S,0,_S), (_S,_S,_S), (0,_S,_S)]
_TOP = 1   # index into _FACES of the z = S face
_FACES = [([0,3,2,1], (0,0,-1), (1,0,0)),    # z = 0
          ([4,5,6,7], (0,0, 1), (1,0,0)),    # z = S
          ([0,1,5,4], (0,-1,0), (1,0,0)),    # y = 0
          ([1,2,6,5], (1,0, 0), (0,1,0)),    # x = S
          ([2,3,7,6], (0,1, 0), (-1,0,0)),   # y = S
          ([3,0,4,7], (-1,0,0), (0,-1,0))]   # x = 0

# An assembly of the box: rig holds arm and one box, arm holds two boxes. Each
# row is (parent, child, parent item, child item), the two placements an
# ITEM_DEFINED_TRANSFORMATION maps, each (origin, axis, ref_direction) in its
# own product's coordinates. Arm is turned a quarter turn about z and moved;
# the direct box's own item is turned and moved too, so it has to be inverted.
_IDENTITY_ITEM = ((0, 0, 0), (0, 0, 1), (1, 0, 0))
_ASSEMBLY = [("rig", "arm", ((100, 0, 0), (0, 0, 1), (0, 1, 0)), _IDENTITY_ITEM),
             ("arm", "box", ((0, 20, 0), (0, 0, 1), (1, 0, 0)), _IDENTITY_ITEM),
             ("arm", "box", ((0, 0, 30), (0, -1, 0), (1, 0, 0)), _IDENTITY_ITEM),
             ("rig", "box", ((-50, 0, 0), (0, 0, 1), (1, 0, 0)),
              ((5, 5, 0), (0, 0, 1), (0, 1, 0)))]


def _MakeBoxStep(reversedFaces=(), products=None, rep1IsParent=None, unit="mm",
                 densityMetre=False, surfaceModel=False, solidWorks=False, rootBox=None,
                 curvesAgainst=False, cavity=None, colour=None, faceColour=None,
                 facesColour=None):
    """Return an AP214 STEP file describing the box above, as a string. Each
    face index in reversedFaces is written as a reversed face: its plane's
    normal points into the box and its ADVANCED_FACE same_sense is .F., which
    describes the same box. With products, a list of names, the file holds one
    box per name instead, side by side along x: each the only solid of a part
    whose PRODUCT has that name, and with no name of its own, as an AP214
    assembly's parts are written. With rep1IsParent, True or False, the file
    is the _ASSEMBLY above instead, its REPRESENTATION_RELATIONSHIPs naming the
    parent's representation first (as SolidWorks writes them) or the child's
    (as Open CASCADE does); with solidWorks too, each part's
    SHAPE_DEFINITION_REPRESENTATION names a plain SHAPE_REPRESENTATION that a
    SHAPE_REPRESENTATION_RELATIONSHIP joins to the
    ADVANCED_BREP_SHAPE_REPRESENTATION holding its solid, every representation
    in a context of its own (ISO 10303-43 WR1), as SolidWorks writes a part.
    unit "inch" writes the length unit as an inch CONVERSION_BASED_UNIT of
    25.4 millimetres. densityMetre adds a metre LENGTH_UNIT in a context no
    shape uses, as a file declaring a density in kg/m3 does. surfaceModel
    writes the single box as a SHELL_BASED_SURFACE_MODEL of its CLOSED_SHELL
    under a MANIFOLD_SURFACE_SHAPE_REPRESENTATION. rootBox gives the
    assembly's root a box of its own, reached through two
    SHAPE_DEFINITION_REPRESENTATIONs: "joined", one to the root's
    SHAPE_REPRESENTATION and one to an ADVANCED_BREP_SHAPE_REPRESENTATION a
    SHAPE_REPRESENTATION_RELATIONSHIP joins to it; "unjoined", the same solid
    listed in both, with no relationship. curvesAgainst writes the edges
    between vertices whose indices sum to an odd number (eight of the
    twelve) the other way round, end vertex first with same_sense .F., so
    that each one's LINE runs against it; their ORIENTED_EDGEs flip to
    match, which leaves every loop running as before. cavity, a tuple
    (normals, flag, mixed), hollows the single box out: a BREP_WITH_VOIDS
    whose cavity, the cube from 3 to 7 on each axis, is an
    ORIENTED_CLOSED_SHELL with that flag round a CLOSED_SHELL whose face
    normals point into the "material" (as ISO 10303-42 writes it) or into
    the "cavity" (as Onshape does). mixed writes every other cavity face
    through a plane facing the other way, with same_sense .F. colour, an
    (r, g, b) as a STEP file writes it, styles the single box, faceColour,
    (face index, (r, g, b)), one of its faces, and facesColour every face,
    each through AP214's STYLED_ITEM chain."""
    rows, state = [], {"n": 0}

    def emit(text):
        state["n"] += 1
        rows.append("#%d=%s;" % (state["n"], text))
        return state["n"]

    def num(x):
        return ("%.10f" % x).rstrip("0").rstrip(".") or "0."

    def point(t):
        return "CARTESIAN_POINT('',(%s,%s,%s))" % tuple(num(c) for c in t)

    def direction(t):
        return "DIRECTION('',(%s,%s,%s))" % tuple(num(c) for c in t)

    def unitVector(a, b):
        d = [b[k] - a[k] for k in range(3)]
        m = sum(c * c for c in d) ** 0.5
        return tuple(c / m for c in d)

    def box(dx, solidName):
        return _EmitBox(emit, point, direction, unitVector, reversedFaces, dx, solidName,
                        surfaceModel=surfaceModel, curvesAgainst=curvesAgainst,
                        cavity=cavity)

    wcs = emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)"
               % (emit(point((0, 0, 0))), emit(direction((0, 0, 1))),
                  emit(direction((1, 0, 0)))))
    lengthUnit = emit("(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.))")
    if unit == "inch":
        lengthUnit = emit("(CONVERSION_BASED_UNIT('INCH',#%d)LENGTH_UNIT()NAMED_UNIT(#%d))" % (
            emit("LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#%d)" % lengthUnit),
            emit("DIMENSIONAL_EXPONENTS(1.,0.,0.,0.,0.,0.,0.)")))
    if densityMetre:
        metre = emit("(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT($,.METRE.))")
        emit("DERIVED_UNIT((#%d))" % emit("DERIVED_UNIT_ELEMENT(#%d,-3.)" % metre))
        emit("(GLOBAL_UNIT_ASSIGNED_CONTEXT((#%d))REPRESENTATION_CONTEXT('material',''))"
             % metre)
    angleUnit = emit("(NAMED_UNIT(*)PLANE_ANGLE_UNIT()SI_UNIT($,.RADIAN.))")
    solidUnit = emit("(NAMED_UNIT(*)SI_UNIT($,.STERADIAN.)SOLID_ANGLE_UNIT())")
    # The converter derives brep:intersectTol3d from this value.
    tol = emit("UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.E-7),#%d,"
               "'distance_accuracy_value','')" % lengthUnit)
    def newContext():
        return emit("(GEOMETRIC_REPRESENTATION_CONTEXT(3)"
                    "GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#%d))"
                    "GLOBAL_UNIT_ASSIGNED_CONTEXT((#%d,#%d,#%d))"
                    "REPRESENTATION_CONTEXT('',''))"
                    % (tol, lengthUnit, angleUnit, solidUnit))
    context = newContext()
    if rep1IsParent is not None:
        _EmitAssembly(emit, point, direction, box, wcs, context, rep1IsParent,
                      newContext=newContext if solidWorks else None, rootBox=rootBox)
    elif products is None:
        solid = box(0.0, "Box")
        emit("%s('Box',(#%d,#%d),#%d)"
             % ("MANIFOLD_SURFACE_SHAPE_REPRESENTATION" if surfaceModel
                else "ADVANCED_BREP_SHAPE_REPRESENTATION", wcs, solid, context))
        if colour is not None:
            _EmitStyle(emit, solid, colour)
        faces = [int(r[1:r.index("=")]) for r in rows if "=ADVANCED_FACE(" in r]
        if faceColour is not None:
            _EmitStyle(emit, faces[faceColour[0]], faceColour[1])
        for face in faces if facesColour is not None else ():
            _EmitStyle(emit, face, facesColour)
    else:
        app = emit("APPLICATION_CONTEXT('core data for automotive mechanical "
                   "design processes')")
        for k, name in enumerate(products):
            shape = emit("ADVANCED_BREP_SHAPE_REPRESENTATION('',(#%d,#%d),#%d)"
                         % (wcs, box(2 * _S * k, ""), context))
            product = emit("PRODUCT('%s','%s','',(#%d))" % (
                name, name, emit("PRODUCT_CONTEXT('',#%d,'mechanical')" % app)))
            formation = emit("PRODUCT_DEFINITION_FORMATION('','',#%d)" % product)
            definition = emit("PRODUCT_DEFINITION('design','',#%d,#%d)" % (
                formation,
                emit("PRODUCT_DEFINITION_CONTEXT('part definition',#%d,'design')" % app)))
            emit("SHAPE_DEFINITION_REPRESENTATION(#%d,#%d)" % (
                emit("PRODUCT_DEFINITION_SHAPE('','',#%d)" % definition), shape))

    return ("ISO-10303-21;\n"
            "HEADER;\n"
            "FILE_DESCRIPTION(('UsdSolid stepToUsdSolid test box'),'2;1');\n"
            "FILE_NAME('box.step','2026-01-01T00:00:00',(''),(''),'','','');\n"
            "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 3 1 1 }'));\n"
            "ENDSEC;\nDATA;\n%s\nENDSEC;\nEND-ISO-10303-21;\n"
            % "\n".join(rows))


def _EmitStyle(emit, target, rgb):
    """Colour the item #target rgb, as an AP214 writer does: a STYLED_ITEM
    whose presentation style reaches a COLOUR_RGB through a surface style."""
    colour = emit("COLOUR_RGB('',%r,%r,%r)" % tuple(float(c) for c in rgb))
    fill = emit("FILL_AREA_STYLE('',(#%d))" % emit("FILL_AREA_STYLE_COLOUR('',#%d)" % colour))
    side = emit("SURFACE_SIDE_STYLE('',(#%d))" % emit("SURFACE_STYLE_FILL_AREA(#%d)" % fill))
    usage = emit("SURFACE_STYLE_USAGE(.BOTH.,#%d)" % side)
    emit("STYLED_ITEM('color',(#%d),#%d)" % (emit("PRESENTATION_STYLE_ASSIGNMENT((#%d))" % usage),
                                             target))


def _EmitBox(emit, point, direction, unit, reversedFaces, dx, solidName, surfaceModel=False,
             curvesAgainst=False, cavity=None, size=1.0):
    """Emit the box above, moved dx along x, as a MANIFOLD_SOLID_BREP named
    solidName (surfaceModel: a SHELL_BASED_SURFACE_MODEL of its CLOSED_SHELL);
    return its id. curvesAgainst and cavity: see _MakeBoxStep. size scales
    the box, so a box written in metres can be the one above in millimetres."""
    V = [(size * x + dx, size * y, size * z) for x, y, z in _V]
    pt = {i: emit(point(v)) for i, v in enumerate(V)}
    vtx = {i: emit("VERTEX_POINT('',#%d)" % pt[i]) for i in range(len(V))}

    # One EDGE_CURVE per unordered vertex pair, then an ORIENTED_EDGE per
    # (edge, sense). Sharing the curve is what makes the two faces either side
    # of an edge refer to one BrepArray edge rather than two coincident ones.
    curve, oriented = {}, {}
    against = lambda key: curvesAgainst and sum(key) % 2 == 1
    along = lambda i, key: i == (key[1] if against(key) else key[0])
    for loop, _, _ in _FACES:
        for k in range(len(loop)):
            i, j = loop[k], loop[(k + 1) % len(loop)]
            key = (min(i, j), max(i, j))
            if key not in curve:
                a, b = key
                vec = emit("VECTOR('',#%d,1.)" % emit(direction(unit(V[a], V[b]))))
                line = emit("LINE('',#%d,#%d)" % (pt[a], vec))
                if against(key):
                    curve[key] = emit("EDGE_CURVE('',#%d,#%d,#%d,.F.)"
                                      % (vtx[b], vtx[a], line))
                else:
                    curve[key] = emit("EDGE_CURVE('',#%d,#%d,#%d,.T.)"
                                      % (vtx[a], vtx[b], line))
            sense = along(i, key)
            if (key, sense) not in oriented:
                oriented[(key, sense)] = emit(
                    "ORIENTED_EDGE('',*,*,#%d,.%s.)"
                    % (curve[key], "T" if sense else "F"))

    faces = []
    for index, (loop, normal, udir) in enumerate(_FACES):
        reverse = index in reversedFaces
        if reverse:
            normal = tuple(-c for c in normal)
        oes = []
        for k in range(len(loop)):
            i, j = loop[k], loop[(k + 1) % len(loop)]
            key = (min(i, j), max(i, j))
            oes.append(oriented[(key, along(i, key))])
        edgeLoop = emit("EDGE_LOOP('',(%s))" % ",".join("#%d" % o for o in oes))
        bound = emit("FACE_OUTER_BOUND('',#%d,.T.)" % edgeLoop)
        placement = emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)"
                         % (pt[loop[0]], emit(direction(normal)),
                            emit(direction(udir))))
        plane = emit("PLANE('',#%d)" % placement)
        faces.append(emit("ADVANCED_FACE('',(#%d),#%d,.%s.)"
                          % (bound, plane, "F" if reverse else "T")))

    shell = emit("CLOSED_SHELL('',(%s))" % ",".join("#%d" % f for f in faces))
    if surfaceModel:
        return emit("SHELL_BASED_SURFACE_MODEL('%s',(#%d))" % (solidName, shell))
    if cavity:
        normals, flag, mixed = cavity
        inner = _EmitCube(emit, point, direction, unit, 3.0, 7.0,
                          inward=normals == "cavity", mixed=mixed)
        return emit("BREP_WITH_VOIDS('%s',#%d,(#%d))" % (
            solidName, shell, emit("ORIENTED_CLOSED_SHELL('',*,#%d,.%s.)" % (inner, flag))))
    return emit("MANIFOLD_SOLID_BREP('%s',#%d)" % (solidName, shell))


def _EmitCube(emit, point, direction, unit, lo, hi, inward=False, mixed=False):
    """Emit the cube from lo to hi on each axis as a CLOSED_SHELL, its face
    normals pointing out of it (inward: into it); return its id. mixed
    writes every other face through a plane facing the other way, with
    same_sense .F."""
    V = [tuple(lo + (hi - lo) * c / _S for c in v) for v in _V]
    pt = {i: emit(point(v)) for i, v in enumerate(V)}
    vtx = {i: emit("VERTEX_POINT('',#%d)" % pt[i]) for i in range(len(V))}
    curve = {}

    def oriented(i, j):
        key = (min(i, j), max(i, j))
        if key not in curve:
            a, b = key
            vec = emit("VECTOR('',#%d,1.)" % emit(direction(unit(V[a], V[b]))))
            curve[key] = emit("EDGE_CURVE('',#%d,#%d,#%d,.T.)" % (
                vtx[a], vtx[b], emit("LINE('',#%d,#%d)" % (pt[a], vec))))
        return emit("ORIENTED_EDGE('',*,*,#%d,.%s.)"
                    % (curve[key], "T" if (i, j) == key else "F"))

    faces = []
    for index, (loop, normal, udir) in enumerate(_FACES):
        if inward:
            loop, normal = loop[::-1], tuple(-c for c in normal)
        reverse = mixed and index % 2 == 1
        if reverse:
            normal = tuple(-c for c in normal)
        edgeLoop = emit("EDGE_LOOP('',(%s))" % ",".join(
            "#%d" % oriented(loop[k], loop[(k + 1) % len(loop)]) for k in range(len(loop))))
        placement = emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)"
                         % (pt[loop[0]], emit(direction(normal)), emit(direction(udir))))
        faces.append(emit("ADVANCED_FACE('',(#%d),#%d,.%s.)" % (
            emit("FACE_OUTER_BOUND('',#%d,.T.)" % edgeLoop),
            emit("PLANE('',#%d)" % placement), "F" if reverse else "T")))
    return emit("CLOSED_SHELL('',(%s))" % ",".join("#%d" % f for f in faces))


def _EmitAssembly(emit, point, direction, box, wcs, context, rep1IsParent, newContext=None,
                  rootBox=None):
    """Emit _ASSEMBLY: a product, definition and shape representation per
    product, then one NEXT_ASSEMBLY_USAGE_OCCURRENCE with its
    CONTEXT_DEPENDENT_SHAPE_REPRESENTATION per row. With newContext, each
    representation gets a context of its own, and the box part's
    SHAPE_REPRESENTATION holds only its placements, joined by a
    SHAPE_REPRESENTATION_RELATIONSHIP to the ADVANCED_BREP_SHAPE_REPRESENTATION
    that holds the solid (SolidWorks' layout)."""
    app = emit("APPLICATION_CONTEXT('core data for automotive mechanical "
               "design processes')")

    def place(item):
        o, z, x = item
        return emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)"
                    % (emit(point(o)), emit(direction(z)), emit(direction(x))))

    items = [(place(p), place(c)) for _, _, p, c in _ASSEMBLY]
    own = {"rig": [wcs], "arm": [wcs], "box": [wcs]}
    for (parent, child, _, _), (pi, ci) in zip(_ASSEMBLY, items):
        own[parent].append(pi)
        own[child].append(ci)
    listed = lambda ids: ",".join("#%d" % i for i in ids)
    ctx = newContext or (lambda: context)
    rigBox = box(-4 * _S, "") if rootBox else None
    if rootBox == "unjoined":
        own["rig"].append(rigBox)
    rep = {n: emit("SHAPE_REPRESENTATION('%s',(%s),#%d)" % (n, listed(own[n]), ctx()))
           for n in ("rig", "arm")}
    rigBrep = None
    if rootBox:
        rigBrep = emit("ADVANCED_BREP_SHAPE_REPRESENTATION('rig',(#%d,#%d),#%d)"
                       % (wcs, rigBox, ctx()))
        if rootBox == "joined":
            emit("SHAPE_REPRESENTATION_RELATIONSHIP('','',#%d,#%d)" % (rep["rig"], rigBrep))
    if newContext is None:
        rep["box"] = emit("ADVANCED_BREP_SHAPE_REPRESENTATION('box',(%s),#%d)"
                          % (listed(own["box"] + [box(0.0, "")]), context))
    else:
        rep["box"] = emit("SHAPE_REPRESENTATION('box',(%s),#%d)"
                          % (listed(own["box"]), ctx()))
        brep = emit("ADVANCED_BREP_SHAPE_REPRESENTATION('box',(#%d,#%d),#%d)"
                    % (wcs, box(0.0, ""), ctx()))
        emit("SHAPE_REPRESENTATION_RELATIONSHIP('','',#%d,#%d)" % (rep["box"], brep))
    pd = {}
    for n in ("rig", "arm", "box"):
        product = emit("PRODUCT('%s','%s','',(#%d))" % (
            n, n, emit("PRODUCT_CONTEXT('',#%d,'mechanical')" % app)))
        pd[n] = emit("PRODUCT_DEFINITION('design','',#%d,#%d)" % (
            emit("PRODUCT_DEFINITION_FORMATION('','',#%d)" % product),
            emit("PRODUCT_DEFINITION_CONTEXT('part definition',#%d,'design')" % app)))
        emit("SHAPE_DEFINITION_REPRESENTATION(#%d,#%d)" % (
            emit("PRODUCT_DEFINITION_SHAPE('','',#%d)" % pd[n]), rep[n]))
    if rigBrep is not None:
        emit("SHAPE_DEFINITION_REPRESENTATION(#%d,#%d)" % (
            emit("PRODUCT_DEFINITION_SHAPE('','',#%d)" % pd["rig"]), rigBrep))
    for k, ((parent, child, _, _), (pi, ci)) in enumerate(zip(_ASSEMBLY, items)):
        nauo = emit("NEXT_ASSEMBLY_USAGE_OCCURRENCE('%d','','',#%d,#%d,$)"
                    % (k + 1, pd[parent], pd[child]))
        # transform_item_1 lies in rep_1, transform_item_2 in rep_2.
        reps, its = (rep[parent], rep[child]), (pi, ci)
        if not rep1IsParent:
            reps, its = reps[::-1], its[::-1]
        idt = emit("ITEM_DEFINED_TRANSFORMATION('','',#%d,#%d)" % its)
        rr = emit("(REPRESENTATION_RELATIONSHIP('','',#%d,#%d)"
                  "REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION(#%d)"
                  "SHAPE_REPRESENTATION_RELATIONSHIP())" % (reps + (idt,)))
        emit("CONTEXT_DEPENDENT_SHAPE_REPRESENTATION(#%d,#%d)"
             % (rr, emit("PRODUCT_DEFINITION_SHAPE('','',#%d)" % nauo)))


def _StepRows():
    """The row list and the emit, point, direction and unit-vector helpers
    the generators below write a STEP file's DATA section with."""
    rows, state = [], {"n": 0}

    def emit(text):
        state["n"] += 1
        rows.append("#%d=%s;" % (state["n"], text))
        return state["n"]

    def num(x):
        return ("%.10f" % x).rstrip("0").rstrip(".") or "0."

    def point(t):
        return "CARTESIAN_POINT('',(%s,%s,%s))" % tuple(num(c) for c in t)

    def direction(t):
        return "DIRECTION('',(%s,%s,%s))" % tuple(num(c) for c in t)

    def unitVector(a, b):
        d = [b[k] - a[k] for k in range(3)]
        m = sum(c * c for c in d) ** 0.5
        return tuple(c / m for c in d)

    return rows, emit, point, direction, unitVector


def _StepText(rows, name):
    return ("ISO-10303-21;\n"
            "HEADER;\n"
            "FILE_DESCRIPTION(('UsdSolid stepToUsdSolid test'),'2;1');\n"
            "FILE_NAME('%s','2026-01-01T00:00:00',(''),(''),'','','');\n"
            "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 3 1 1 }'));\n"
            "ENDSEC;\nDATA;\n%s\nENDSEC;\nEND-ISO-10303-21;\n"
            % (name, "\n".join(rows)))


#: A STEP length unit by name.
_LENGTH_UNITS = {"mm": "(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.))",
                 "m": "(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT($,.METRE.))"}


def _EmitContext(emit, unit, uncertainty):
    """Emit a geometric representation context whose length unit is unit
    ("mm" or "m") and whose length uncertainty is uncertainty, in that unit;
    return its id."""
    length = emit(_LENGTH_UNITS[unit])
    angle = emit("(NAMED_UNIT(*)PLANE_ANGLE_UNIT()SI_UNIT($,.RADIAN.))")
    solid = emit("(NAMED_UNIT(*)SI_UNIT($,.STERADIAN.)SOLID_ANGLE_UNIT())")
    unc = emit("UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(%r),#%d,"
               "'distance_accuracy_value','')" % (float(uncertainty), length))
    return emit("(GEOMETRIC_REPRESENTATION_CONTEXT(3)"
                "GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#%d))"
                "GLOBAL_UNIT_ASSIGNED_CONTEXT((#%d,#%d,#%d))"
                "REPRESENTATION_CONTEXT('',''))" % (unc, length, angle, solid))


def _MakeAssemblyStep(parts, placements):
    """Return an AP214 STEP file of an assembly, as a string: the product
    'root', in millimetres, placing parts. parts is a list of (PRODUCT name,
    length unit "mm" or "m", length uncertainty in that unit, colour or
    None): each the box above, written in its unit (a box in metres is 0.01
    wide), in a representation whose context has that unit and uncertainty,
    its solid styled with the colour, an (r, g, b) as a STEP file writes it.
    placements is a list of (part index, (x, y, z) in millimetres), each a
    NEXT_ASSEMBLY_USAGE_OCCURRENCE that places the part there, with ids
    NAUO1, NAUO2, ... and no name, its relationship naming the child's
    representation first as the CAx-IF recommends."""
    rows, emit, point, direction, unitVector = _StepRows()
    app = emit("APPLICATION_CONTEXT('core data for automotive mechanical "
               "design processes')")

    def product(name, rep):
        prod = emit("PRODUCT('%s','%s','',(#%d))" % (
            name, name, emit("PRODUCT_CONTEXT('',#%d,'mechanical')" % app)))
        pd = emit("PRODUCT_DEFINITION('design','',#%d,#%d)" % (
            emit("PRODUCT_DEFINITION_FORMATION('','',#%d)" % prod),
            emit("PRODUCT_DEFINITION_CONTEXT('part definition',#%d,'design')" % app)))
        emit("SHAPE_DEFINITION_REPRESENTATION(#%d,#%d)" % (
            emit("PRODUCT_DEFINITION_SHAPE('','',#%d)" % pd), rep))
        return pd

    def frame(o):
        return emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)"
                    % (emit(point(o)), emit(direction((0, 0, 1))), emit(direction((1, 0, 0)))))

    items = [frame((0, 0, 0))] + [frame(o) for _, o in placements]
    rootRep = emit("SHAPE_REPRESENTATION('root',(%s),#%d)" % (
        ",".join("#%d" % i for i in items), _EmitContext(emit, "mm", 1e-3)))
    rootPd = product("root", rootRep)
    partRep, partOrigin, partPd = [], [], []
    for name, unit, uncertainty, colour in parts:
        origin = frame((0, 0, 0))
        solid = _EmitBox(emit, point, direction, unitVector, (), 0.0, "",
                         size=0.001 if unit == "m" else 1.0)
        rep = emit("ADVANCED_BREP_SHAPE_REPRESENTATION('%s',(#%d,#%d),#%d)"
                   % (name, origin, solid, _EmitContext(emit, unit, uncertainty)))
        if colour is not None:
            _EmitStyle(emit, solid, colour)
        partRep.append(rep)
        partOrigin.append(origin)
        partPd.append(product(name, rep))
    for k, (index, _) in enumerate(placements):
        nauo = emit("NEXT_ASSEMBLY_USAGE_OCCURRENCE('NAUO%d','','',#%d,#%d,$)"
                    % (k + 1, rootPd, partPd[index]))
        idt = emit("ITEM_DEFINED_TRANSFORMATION('','',#%d,#%d)" % (partOrigin[index], items[k + 1]))
        rr = emit("(REPRESENTATION_RELATIONSHIP('','',#%d,#%d)"
                  "REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION(#%d)"
                  "SHAPE_REPRESENTATION_RELATIONSHIP())" % (partRep[index], rootRep, idt))
        emit("CONTEXT_DEPENDENT_SHAPE_REPRESENTATION(#%d,#%d)"
             % (rr, emit("PRODUCT_DEFINITION_SHAPE('','',#%d)" % nauo)))
    return _StepText(rows, "assembly.step")


#: The cone _MakeConeStep writes: its base's radius and its apex's height.
_CONE_R, _CONE_H = 5.0, 10.0


def _MakePolygonSheetStep(V, name):
    """Return a STEP file of one sheet in millimetres, accuracy 0.1 mm: a
    face of the plane z = 0 bounded by lines through the vertices V, in
    order. A vertex off the plane leaves a gap between it, and the lines
    that end at it, and the face's surface."""
    rows, emit, point, direction, unitVector = _StepRows()
    pts = [emit(point(v)) for v in V]
    vtx = [emit("VERTEX_POINT('',#%d)" % p) for p in pts]
    oriented = []
    for e in range(len(V)):
        a, b = V[e], V[(e + 1) % len(V)]
        m = sum((b[i] - a[i]) ** 2 for i in range(3)) ** 0.5
        vec = emit("VECTOR('',#%d,%r)" % (emit(direction(unitVector(a, b))), float(m)))
        line = emit("LINE('',#%d,#%d)" % (pts[e], vec))
        curve = emit("EDGE_CURVE('',#%d,#%d,#%d,.T.)" % (vtx[e], vtx[(e + 1) % len(V)], line))
        oriented.append(emit("ORIENTED_EDGE('',*,*,#%d,.T.)" % curve))
    loop = emit("EDGE_LOOP('',(%s))" % ",".join("#%d" % e for e in oriented))
    plane = emit("PLANE('',#%d)" % emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)" % (
        emit(point((0, 0, 0))), emit(direction((0, 0, 1))), emit(direction((1, 0, 0))))))
    face = emit("ADVANCED_FACE('',(#%d),#%d,.T.)" % (emit("FACE_OUTER_BOUND('',#%d,.T.)" % loop), plane))
    model = emit("SHELL_BASED_SURFACE_MODEL('',(#%d))" % emit("OPEN_SHELL('',(#%d))" % face))
    emit("MANIFOLD_SURFACE_SHAPE_REPRESENTATION('',(#%d),#%d)" % (model, _EmitContext(emit, "mm", 0.1)))
    return _StepText(rows, name)


def _MakeShortEdgeSheetStep():
    """Return a STEP file of one planar sheet in millimetres, accuracy 0.1 mm:
    a 3 x 2 rectangle whose left side has a vertex 0.002 mm below its top
    corner, so that its boundary has an edge shorter than the 0.005 mm the
    converter reads it at, that accuracy over 20."""
    return _MakePolygonSheetStep([(0, 0, 0), (3, 0, 0), (3, 2, 0), (0, 2, 0), (0, 1.998, 0)],
                                 "short_edge.step")


def _MakeConeStep():
    """Return a STEP file of a solid cone, as a string: radius _CONE_R at
    z = 0 and its apex _CONE_H above. The base is a plane face bounded by the
    rim circle; the side a conical face bounded by the rim and, at the apex,
    by a VERTEX_LOOP, as a CAD system closes a cone to a point. The base comes
    first, so a reader that numbers vertices as it meets them numbers the
    apex last."""
    rows, emit, point, direction, _ = _StepRows()

    def frame(o, z):
        return emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)"
                    % (emit(point(o)), emit(direction(z)), emit(direction((1, 0, 0)))))

    rim = emit("VERTEX_POINT('',#%d)" % emit(point((_CONE_R, 0, 0))))
    apex = emit("VERTEX_POINT('',#%d)" % emit(point((0, 0, _CONE_H))))
    circle = emit("CIRCLE('',#%d,%r)" % (frame((0, 0, 0), (0, 0, 1)), _CONE_R))
    edge = emit("EDGE_CURVE('',#%d,#%d,#%d,.T.)" % (rim, rim, circle))

    def loop(sense):
        return emit("EDGE_LOOP('',(#%d))" % emit("ORIENTED_EDGE('',*,*,#%d,.%s.)" % (edge, sense)))

    base = emit("ADVANCED_FACE('',(#%d),#%d,.T.)" % (
        emit("FACE_OUTER_BOUND('',#%d,.T.)" % loop("F")),
        emit("PLANE('',#%d)" % frame((0, 0, 0), (0, 0, -1)))))
    # The cone's axis points down, so its radius shrinks upwards to the apex.
    cone = emit("CONICAL_SURFACE('',#%d,%r,%r)" % (
        frame((0, 0, 0), (0, 0, -1)), _CONE_R, math.atan(_CONE_R / _CONE_H)))
    side = emit("ADVANCED_FACE('',(#%d,#%d),#%d,.T.)" % (
        emit("FACE_OUTER_BOUND('',#%d,.T.)" % loop("T")),
        emit("FACE_BOUND('',#%d,.T.)" % emit("VERTEX_LOOP('',#%d)" % apex)), cone))
    solid = emit("MANIFOLD_SOLID_BREP('cone',#%d)"
                 % emit("CLOSED_SHELL('',(#%d,#%d))" % (base, side)))
    emit("ADVANCED_BREP_SHAPE_REPRESENTATION('cone',(#%d,#%d),#%d)"
         % (frame((0, 0, 0), (0, 0, 1)), solid, _EmitContext(emit, "mm", 1e-3)))
    return _StepText(rows, "cone.step")


def _MakeSheetStep(sheets=1, product=None, oriented=False, uncertainty=1.e-3, withBox=False,
                   torusPatch=None):
    """Return an AP242 STEP file holding sheet bodies, as NAPA Designer exports
    a plate: each a SHELL_BASED_SURFACE_MODEL whose OPEN_SHELL holds one planar
    face, a 3 x 2 rectangle (the k-th moved 4k along x), under one
    MANIFOLD_SURFACE_SHAPE_REPRESENTATION whose length unit is the metre and
    whose accuracy is uncertainty (metres). With product, the representation
    is a part's shape, named product (as a stiffener profile's web and flange
    are one part). oriented wraps each OPEN_SHELL in a reversed
    ORIENTED_OPEN_SHELL. withBox adds the test box as a solid, under an
    ADVANCED_BREP_SHAPE_REPRESENTATION of its own. torusPatch ("outer" or
    "inner") makes the one sheet's face a patch of a degenerate torus instead
    (_EmitTorusPatch)."""
    rows = []

    def emit(text):
        rows.append("#%d=%s;" % (len(rows) + 1, text))
        return len(rows)

    def point(v):
        return "CARTESIAN_POINT('',(%r,%r,%r))" % tuple(float(c) for c in v)

    def direction(v):
        return "DIRECTION('',(%r,%r,%r))" % tuple(float(c) for c in v)

    def unitVector(a, b):
        d = [b[k] - a[k] for k in range(3)]
        m = sum(c * c for c in d) ** 0.5
        return tuple(c / m for c in d)

    models = []
    for k in range(sheets):
        if torusPatch:
            shell = emit("OPEN_SHELL('',(#%d))" % _EmitTorusPatch(
                emit, point, direction, torusPatch == "outer"))
            models.append(emit("SHELL_BASED_SURFACE_MODEL('',(#%d))" % shell))
            continue
        V = [(4 * k, 0, 0), (4 * k + 3, 0, 0), (4 * k + 3, 2, 0), (4 * k, 2, 0)]
        pts = [emit(point(v)) for v in V]
        vtx = [emit("VERTEX_POINT('',#%d)" % p) for p in pts]
        edges = []
        for e in range(4):
            a, b = V[e], V[(e + 1) % 4]
            m = sum((b[i] - a[i]) ** 2 for i in range(3)) ** 0.5
            vec = emit("VECTOR('',#%d,%r)" % (emit(direction(unitVector(a, b))), float(m)))
            line = emit("LINE('',#%d,#%d)" % (pts[e], vec))
            curve = emit("EDGE_CURVE('',#%d,#%d,#%d,.T.)" % (vtx[e], vtx[(e + 1) % 4], line))
            edges.append(emit("ORIENTED_EDGE('',*,*,#%d,.T.)" % curve))
        loop = emit("EDGE_LOOP('',(%s))" % ",".join("#%d" % e for e in edges))
        bound = emit("FACE_OUTER_BOUND('',#%d,.T.)" % loop)
        plane = emit("PLANE('',#%d)" % emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)" % (
            emit(point(V[0])), emit(direction((0, 0, 1))), emit(direction((1, 0, 0))))))
        face = emit("ADVANCED_FACE('',(#%d),#%d,.T.)" % (bound, plane))
        shell = emit("OPEN_SHELL('',(#%d))" % face)
        if oriented:
            shell = emit("ORIENTED_OPEN_SHELL('',*,#%d,.F.)" % shell)
        models.append(emit("SHELL_BASED_SURFACE_MODEL('',(#%d))" % shell))
    length = emit("(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT($,.METRE.))")
    angle = emit("(NAMED_UNIT(*)PLANE_ANGLE_UNIT()SI_UNIT($,.RADIAN.))")
    solid = emit("(NAMED_UNIT(*)SI_UNIT($,.STERADIAN.)SOLID_ANGLE_UNIT())")
    tol = emit("UNCERTAINTY_MEASURE_WITH_UNIT(LENGTH_MEASURE(%r),#%d,"
               "'distance_accuracy_value','')" % (float(uncertainty), length))

    def newContext():
        return emit("(GEOMETRIC_REPRESENTATION_CONTEXT(3)"
                    "GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT((#%d))"
                    "GLOBAL_UNIT_ASSIGNED_CONTEXT((#%d,#%d,#%d))"
                    "REPRESENTATION_CONTEXT('',''))" % (tol, length, angle, solid))

    shape = emit("MANIFOLD_SURFACE_SHAPE_REPRESENTATION('',(%s),#%d)"
                 % (",".join("#%d" % m for m in models), newContext()))
    if product is not None:
        app = emit("APPLICATION_CONTEXT('core data for automotive mechanical "
                   "design processes')")
        prod = emit("PRODUCT('%s','%s','',(#%d))" % (
            product, product, emit("PRODUCT_CONTEXT('',#%d,'mechanical')" % app)))
        definition = emit("PRODUCT_DEFINITION('design','',#%d,#%d)" % (
            emit("PRODUCT_DEFINITION_FORMATION('','',#%d)" % prod),
            emit("PRODUCT_DEFINITION_CONTEXT('part definition',#%d,'design')" % app)))
        emit("SHAPE_DEFINITION_REPRESENTATION(#%d,#%d)" % (
            emit("PRODUCT_DEFINITION_SHAPE('','',#%d)" % definition), shape))
    if withBox:
        wcs = emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)" % (
            emit(point((0, 0, 0))), emit(direction((0, 0, 1))), emit(direction((1, 0, 0)))))
        emit("ADVANCED_BREP_SHAPE_REPRESENTATION('Box',(#%d,#%d),#%d)" % (
            wcs, _EmitBox(emit, point, direction, unitVector, (), 10.0, "Box"), newContext()))
    return ("ISO-10303-21;\n"
            "HEADER;\n"
            "FILE_DESCRIPTION(('UsdSolid stepToUsdSolid test sheet'),'2;1');\n"
            "FILE_NAME('sheet.step','2026-01-01T00:00:00',(''),(''),'','','');\n"
            "FILE_SCHEMA(('AP242_MANAGED_MODEL_BASED_3D_ENGINEERING_MIM_LF'));\n"
            "ENDSEC;\nDATA;\n%s\nENDSEC;\nEND-ISO-10303-21;\n" % "\n".join(rows))


# The degenerate torus of _EmitTorusPatch: about z through the origin, its
# major radius below its minor.
_TORUS_R, _TORUS_r = 3.0, 4.0


def _TorusPoint(u, v):
    rho = _TORUS_R + _TORUS_r * math.cos(v)
    return (rho * math.cos(u), rho * math.sin(u), _TORUS_r * math.sin(v))


def _EmitTorusPatch(emit, point, direction, selectOuter):
    """Emit one face on a DEGENERATE_TOROIDAL_SURFACE (_TORUS_R, _TORUS_r),
    bounded by four circular arcs; return its id. selectOuter: the outer,
    apple-shaped portion, u from 0 to pi/2 and v from 0.3 to 1.2; otherwise
    the inner, lemon-shaped portion, u from 0 to pi/2 and v within 0.5 of pi,
    whose points lie across the axis from their tube circle's centre. The
    loop runs counter-clockwise about ISO 10303-42's normal, which points out
    of the enclosed volume."""
    R, r = _TORUS_R, _TORUS_r
    u0, u1 = 0.0, math.pi / 2
    v0, v1 = (0.3, 1.2) if selectOuter else (math.pi + 0.5, math.pi - 0.5)
    corners = [(u0, v0), (u1, v0), (u1, v1), (u0, v1)]
    vtx = [emit("VERTEX_POINT('',#%d)" % emit(point(_TorusPoint(u, v)))) for u, v in corners]

    def placement(o, z, x):
        return emit("AXIS2_PLACEMENT_3D('',#%d,#%d,#%d)"
                    % (emit(point(o)), emit(direction(z)), emit(direction(x))))

    edges = []
    for k in range(4):
        (ua, va), (ub, vb) = corners[k], corners[(k + 1) % 4]
        if va == vb:
            # A parallel: a circle about the axis, its parameter the angle at
            # which the point lies, which is u + pi across the axis.
            rho = R + r * math.cos(va)
            flip = math.pi if rho < 0 else 0.0
            ta, tb = ua + flip, ub + flip
            circle = emit("CIRCLE('',#%d,%r)" % (placement(
                (0.0, 0.0, r * math.sin(va)), (0, 0, 1), (1, 0, 0)), abs(rho)))
        else:
            # A meridian: the tube circle at angle u, its parameter v.
            e = (math.cos(ua), math.sin(ua), 0.0)
            ta, tb = va, vb
            circle = emit("CIRCLE('',#%d,%r)" % (placement(
                (R * e[0], R * e[1], 0.0), (e[1], -e[0], 0.0), e), r))
        a, b = (k, (k + 1) % 4) if ta < tb else ((k + 1) % 4, k)
        curve = emit("EDGE_CURVE('',#%d,#%d,#%d,.T.)" % (vtx[a], vtx[b], circle))
        edges.append(emit("ORIENTED_EDGE('',*,*,#%d,.%s.)" % (curve, "T" if ta < tb else "F")))
    loop = emit("EDGE_LOOP('',(%s))" % ",".join("#%d" % e for e in edges))
    surface = emit("DEGENERATE_TOROIDAL_SURFACE('',#%d,%r,%r,.%s.)" % (
        placement((0, 0, 0), (0, 0, 1), (1, 0, 0)), R, r, "T" if selectOuter else "F"))
    return emit("ADVANCED_FACE('',(#%d),#%d,.T.)"
                % (emit("FACE_OUTER_BOUND('',#%d,.T.)" % loop), surface))


def _Frame(axis):
    z = tuple(c / math.sqrt(sum(a * a for a in axis)) for c in axis)
    t = (1.0, 0.0, 0.0) if abs(z[0]) < 0.9 else (0.0, 1.0, 0.0)
    d = sum(a * b for a, b in zip(t, z))
    x = tuple(t[k] - d * z[k] for k in range(3))
    x = tuple(c / math.sqrt(sum(a * a for a in x)) for c in x)
    y = (z[1] * x[2] - z[2] * x[1], z[2] * x[0] - z[0] * x[2], z[0] * x[1] - z[1] * x[0])
    return x, y, z


def _Circle(centre, axis, radius, reverse=False, n=360):
    """n points round a circle, counter-clockwise about axis (reverse:
    clockwise)."""
    x, y, _ = _Frame(axis)
    ts = [2.0 * math.pi * k / n for k in range(n)]
    if reverse:
        ts = ts[::-1]
    return [tuple(centre[k] + radius * (math.cos(t) * x[k] + math.sin(t) * y[k])
                  for k in range(3)) for t in ts]


def _TorusMeridian(R, r, u, ascending, n=360):
    """The tube's cross-section at angle u of a torus about z through the
    origin, run with v rising (ascending) or falling."""
    vs = [2.0 * math.pi * k / n for k in range(n)]
    if not ascending:
        vs = vs[::-1]
    return [((R + r * math.cos(v)) * math.cos(u), (R + r * math.cos(v)) * math.sin(u),
             r * math.sin(v)) for v in vs]


def _SolidValidators():
    registry = UsdValidation.ValidationRegistry()
    names = [m.name for m in registry.GetAllValidatorMetadata()
             if m.name.startswith("usdSolidValidators:")]
    return registry.GetOrLoadValidatorsByName(names)


class TestStepToUsdSolid(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.mkdtemp()
        stepPath = os.path.join(cls._dir, "box.step")
        with open(stepPath, "w") as f:
            f.write(_MakeBoxStep())
        cls._usdPath = os.path.join(cls._dir, "box.usda")
        stepToUsdSolid.convert(stepPath, cls._usdPath, verbose=False)
        cls._stage = Usd.Stage.Open(cls._usdPath)
        cls.assertTrue(cls._stage, "converter produced no stage")
        # The same box with its top face (index 1) written reversed.
        reversedStep = os.path.join(cls._dir, "box_reversed.step")
        with open(reversedStep, "w") as f:
            f.write(_MakeBoxStep(reversedFaces=(_TOP,)))
        cls._reversedPath = os.path.join(cls._dir, "box_reversed.usda")
        stepToUsdSolid.convert(reversedStep, cls._reversedPath, verbose=False)
        cls._reversedStage = Usd.Stage.Open(cls._reversedPath)

    def _Brep(self, stage=None):
        stage = stage or self._stage
        breps = [p for p in stage.Traverse() if p.IsA(UsdSolid.BrepArray)]
        self.assertEqual(len(breps), 1, "expected exactly one BrepArray")
        return UsdSolid.BrepArray(breps[0])

    def _Topology(self, stage):
        """Per face: its outward faceuse side and its loops, each a list of
        (edge index, edgeuse orientation); and every edgeuse's orientation
        with its radial entry."""
        prim = self._Brep(stage).GetPrim()
        get = lambda name: list(prim.GetAttribute(name).Get())
        loopCount, euCount = get("face:loopCount"), get("loop:edgeuseCount")
        euEdge, euOrient = get("edgeuse:edgeIndex"), get("edgeuse:orientationType")
        fuFace, fuOrient = get("faceuse:faceIndex"), get("faceuse:orientationType")
        outward = {}
        for k in range(get("shell:faceuseCount")[0]):   # the exterior shell
            outward[fuFace[k]] = fuOrient[k]
        faces, li, eo = [], 0, 0
        for fi, count in enumerate(loopCount):
            loops = []
            for _ in range(count):
                n = euCount[li]
                loops.append([(euEdge[eo + j], euOrient[eo + j]) for j in range(n)])
                li, eo = li + 1, eo + n
            faces.append((outward[fi], loops))
        return faces, list(zip(euOrient, get("edgeuse:thisRadialEntryType")))

    def test_TopologyCounts(self):
        """The six ADVANCED_FACEs and eight VERTEX_POINTs survive the
        conversion, and the twelve EDGE_CURVEs are shared rather than
        duplicated per face."""
        brep = self._Brep()
        self.assertEqual(len(brep.GetFaceSurfaceTypeAttr().Get()), 6)
        self.assertEqual(len(brep.GetVertexPointTypeAttr().Get()), 8)
        self.assertEqual(len(brep.GetEdgeVertexIndicesAttr().Get()), 12)

    def test_ToleranceHoldsTheGaps(self):
        """brep:intersectTol3d is the smallest that holds the body's gaps
        within the shares of it SMLib's geometry validator allows. A corner
        of a planar sheet 0.01 mm off its plane is a vertex gap, which may
        take a quarter, so the sheet gets 1.1 x 4 x 0.01 mm. A body whose
        geometry meets exactly gets the 5e-4 mm floor."""
        S = stepToUsdSolid
        lifted = self._Convert(_MakePolygonSheetStep(
            [(0, 0, 0), (3, 0, 0), (3, 2, 0.01), (0, 2, 0)], "lifted.step"), "lifted")
        tol = UsdSolid.BrepArray(self._Breps(lifted)[0]).GetBrepIntersectTol3dAttr().Get()
        self.assertEqual(len(tol), 1, "one tolerance per Brep")
        self.assertAlmostEqual(tol[0], S.GAP_MARGIN * 0.01 / S.VERTEX_GAP_SHARE, delta=1e-9)
        self._AssertValid(lifted)
        self.assertAlmostEqual(self._Brep().GetBrepIntersectTol3dAttr().Get()[0], 5e-4, delta=1e-12)

    def test_NurbsSurfaceFoot(self):
        """The point of a NURBS surface nearest a point off it: a rational
        quarter cylinder of radius 1, and a point at radius 1.01 and 30
        degrees, 0.3 up its axis, whose foot is at radius 1 straight in."""
        S = stepToUsdSolid
        w = math.sqrt(0.5)
        arc = [(1, 0), (1, 1), (0, 1)]
        sg = dict(nurb=True, uOrder=3, vOrder=2, uVertexCount=3, vVertexCount=2,
                  uKnots=[0, 0, 0, 1, 1, 1], vKnots=[0, 0, 1, 1],
                  controlVertices=[(x, y, z) for x, y in arc for z in (0.0, 1.0)],
                  weights=[1.0, 1.0, w, w, 1.0, 1.0])
        foot = S._surface_foot_fn("BrepSurfaceNurbAPI", sg)
        a = math.radians(30)
        p = (1.01 * math.cos(a), 1.01 * math.sin(a), 0.3)
        q, _ = foot(p)
        self.assertAlmostEqual(math.dist(p, q), 0.01, delta=1e-7)
        self.assertLess(math.dist(q, (math.cos(a), math.sin(a), 0.3)), 1e-6)

    def test_ValidatorsFindNothing(self):
        """The authored BrepArray satisfies every usdSolid validator."""
        validators = _SolidValidators()
        self.assertTrue(validators, "usdSolidValidators are not registered")
        errors = UsdValidation.ValidationContext(validators).Validate(self._stage)
        self.assertEqual(
            [], list(errors),
            "\n".join("%s: %s" % (e.GetName(), e.GetMessage()) for e in errors))

    def test_ReversedFace(self):
        """A face whose same_sense is .F. has its surface normal pointing into
        the solid. Its outward faceuse is `opposite` and its loop is the plain
        box's loop reversed, which is how SMLib's own exporter writes a
        reversed face; the other faces are unchanged."""
        plain, _ = self._Topology(self._stage)
        rev, _ = self._Topology(self._reversedStage)
        self.assertEqual(plain[_TOP][0], "same")
        self.assertEqual(rev[_TOP][0], "opposite")
        flip = {"same": "opposite", "opposite": "same"}
        self.assertEqual(rev[_TOP][1],
                         [[(e, flip[o]) for e, o in reversed(loop)]
                          for loop in plain[_TOP][1]])
        for fi in range(len(plain)):
            if fi != _TOP:
                self.assertEqual(rev[fi], plain[fi], "face %d changed" % fi)

    def test_RadialEntryFollowsOrientation(self):
        """Each edgeuse enters the radial order from the top when it runs
        along its edge curve and from the bottom otherwise, in both boxes. On
        the reversed face's edges both uses run the same way, so alternating
        the entry by position would be wrong there."""
        for stage in (self._stage, self._reversedStage):
            _, uses = self._Topology(stage)
            self.assertEqual(
                [], [(o, e) for o, e in uses
                     if e != ("topEntry" if o == "same" else "bottomEntry")])

    def test_ReversedFaceValidators(self):
        """The reversed box satisfies every usdSolid validator too."""
        errors = UsdValidation.ValidationContext(
            _SolidValidators()).Validate(self._reversedStage)
        self.assertEqual(
            [], list(errors),
            "\n".join("%s: %s" % (e.GetName(), e.GetMessage()) for e in errors))

    def test_BodiesNamedAfterProducts(self):
        """A solid that is the only solid of a part is named after the part's
        PRODUCT, made a valid prim name and unique: a name already taken gets
        __2, which no product's name holds. The box above, which no part
        holds, keeps its own name."""
        stepPath = os.path.join(self._dir, "parts.step")
        with open(stepPath, "w") as f:
            f.write(_MakeBoxStep(products=[
                "adapter plate", "adapter plate", "2nd jaw", "jaw (left)"]))
        usdPath = os.path.join(self._dir, "parts.usda")
        stepToUsdSolid.convert(stepPath, usdPath, verbose=False)
        stage = Usd.Stage.Open(usdPath)
        names = [p.GetParent().GetName() for p in stage.Traverse()
                 if p.IsA(UsdSolid.BrepArray)]
        self.assertEqual(
            names, ["adapter_plate", "adapter_plate__2", "_2nd_jaw", "jaw_left"])
        self.assertTrue(all(Sdf.Path.IsValidIdentifier(n) for n in names))
        self.assertEqual(self._Brep().GetPrim().GetParent().GetName(), "Box")

    def test_AssemblyTree(self):
        """An assembly comes through as its product tree: rig holds arm and a
        box, arm two boxes, each placement an Xform under its parent's with
        its own placement, named after its product with its count among that
        product's placements. Each box lands where its chain of
        NEXT_ASSEMBLY_USAGE_OCCURRENCEs puts it, whichever representation the
        writer names first: the child's item is mapped onto the parent's, and
        the arm's placement carries down to its boxes. The same holds for
        SolidWorks' layout, where a part's shape joins the representation
        holding its solid through a SHAPE_REPRESENTATION_RELATIONSHIP. The box
        is written once, under the class /World/Parts, and each placement
        references it."""
        def axes(item):
            o, z, x = (Gf.Vec3d(*v) for v in item)
            z = z.GetNormalized()
            x = (x - z * Gf.Dot(x, z)).GetNormalized()
            return o, x, Gf.Cross(z, x), z

        def place(row, p):
            # into the child item's frame, then out of the parent item's
            _, _, parentItem, childItem = row
            o, x, y, z = axes(childItem)
            q = Gf.Vec3d(*p) - o
            local = Gf.Vec3d(Gf.Dot(x, q), Gf.Dot(y, q), Gf.Dot(z, q))
            o, x, y, z = axes(parentItem)
            return o + x * local[0] + y * local[1] + z * local[2]

        arm, inArm1, inArm2, direct = _ASSEMBLY
        expected = {"/World/rig/arm__1/box__1": [place(arm, place(inArm1, v)) for v in _V],
                    "/World/rig/arm__1/box__2": [place(arm, place(inArm2, v)) for v in _V],
                    "/World/rig/box__3": [place(direct, v) for v in _V]}
        for rep1IsParent, solidWorks in ((True, False), (False, False), (True, True)):
            label = "rep1IsParent=%s solidWorks=%s" % (rep1IsParent, solidWorks)
            stage = self._Convert(_MakeBoxStep(rep1IsParent=rep1IsParent, solidWorks=solidWorks),
                                  "assembly_%d%d" % (rep1IsParent, solidWorks))
            cache = UsdGeom.XformCache()
            got = {}
            for prim in self._Breps(stage):
                M = cache.GetLocalToWorldTransform(prim)
                got[prim.GetParent().GetPath().pathString] = [
                    M.Transform(p) for p in
                    prim.GetAttribute("brep:vertexPoint:point:position").Get()]
            self.assertEqual(sorted(got), sorted(expected), label)
            for path, points in expected.items():
                self.assertEqual(len(got[path]), len(points))
                worst = max(min((g - p).GetLength() for g in got[path]) for p in points)
                self.assertLess(worst, 1e-9, "%s, %s" % (path, label))
            # The arm's placement is on the arm, not composed into its boxes'.
            local = UsdGeom.Xformable(stage.GetPrimAtPath("/World/rig/arm__1"))
            self.assertLess((local.GetLocalTransformation().Transform(Gf.Vec3d(0, 0, 0))
                             - place(arm, (0, 0, 0))).GetLength(), 1e-9, label)
            # Written once: one BrepArray in the layer, which every placement references.
            layer = stage.GetRootLayer()
            specs = []
            layer.Traverse("/", lambda p: specs.append(p.pathString) if p.IsPrimPath()
                           and layer.GetPrimAtPath(p).typeName == "BrepArray" else None)
            self.assertEqual(specs, ["/World/Parts/box/brep"], label)
            self.assertTrue(stage.GetPrimAtPath("/World/Parts").IsAbstract())
            for path in expected:
                refs = stage.GetPrimAtPath(path).GetMetadata("references").GetAddedOrExplicitItems()
                self.assertEqual([r.primPath for r in refs], [Sdf.Path("/World/Parts/box")])
            self._AssertValid(stage)

    def test_PlacementNamesNeverSpellAProduct(self):
        """A placement is named after its product with its count among that
        product's placements: PB13-23-M_5's second placement is
        PB13_23_M_5__2, a name no product can have, so the product
        PB13-23-M_5_1 placed once is PB13_23_M_5_1__1 beside it rather than
        another PB13_23_M_5_1. customData keeps each placement's PRODUCT name
        as written and its NEXT_ASSEMBLY_USAGE_OCCURRENCE, and each part its
        colour as the file writes it."""
        st = self._Convert(_MakeAssemblyStep(
            [("PB13-23-M_5", "mm", 1e-3, (0.4, 0.2, 0.0)), ("PB13-23-M_5_1", "mm", 1e-3, None)],
            [(0, (0, 0, 0)), (0, (20, 0, 0)), (1, (40, 0, 0))]), "product_names")
        holders = [p.GetParent() for p in self._Breps(st)]
        self.assertEqual([h.GetName() for h in holders],
                         ["PB13_23_M_5__1", "PB13_23_M_5__2", "PB13_23_M_5_1__1"])
        self.assertEqual([h.GetCustomDataByKey("stepToUsdSolid:product") for h in holders],
                         ["PB13-23-M_5", "PB13-23-M_5", "PB13-23-M_5_1"])
        self.assertEqual([h.GetCustomDataByKey("stepToUsdSolid:instance") for h in holders],
                         ["NAUO1", "NAUO2", "NAUO3"])
        self.assertEqual(sorted(p.GetName() for p in st.GetPrimAtPath("/World/Parts").GetAllChildren()),
                         ["PB13_23_M_5", "PB13_23_M_5_1"])
        self.assertEqual(holders[0].GetCustomDataByKey("stepToUsdSolid:colour"),
                         Gf.Vec3d(0.4, 0.2, 0.0))
        self.assertIsNone(holders[2].GetCustomDataByKey("stepToUsdSolid:colour"))
        self._AssertValid(st)

    def test_UnitsScaleEveryLength(self):
        """meters_per_unit writes every length in that unit and labels the
        stage with it: the inch box written in millimetres has each vertex,
        its tolerance, its extent, its line edges' ranges and its planes'
        windows 25.4 times as long, and the same topology."""
        inchStage = self._Convert(_MakeBoxStep(unit="inch"), "units_inch")
        inch = self._Brep(inchStage).GetPrim()
        stage = self._Convert(_MakeBoxStep(unit="inch"), "units_mm", meters_per_unit=0.001)
        self.assertEqual(UsdGeom.GetStageMetersPerUnit(stage), 0.001)
        mm = self._Brep(stage).GetPrim()
        get = lambda prim, name: list(prim.GetAttribute(name).Get())
        for name in ("brep:vertexPoint:point:position", "brep:extent"):
            for p, q in zip(get(inch, name), get(mm, name)):
                self.assertLess((q - p * 25.4).GetLength(), 1e-9, name)
        for name in ("brep:intersectTol3d", "edge:range"):
            for p, q in zip(get(inch, name), get(mm, name)):
                self.assertAlmostEqual(q, p * 25.4, delta=1e-9, msg=name)
        for p, q in zip(get(inch, "face:range"), get(mm, "face:range")):
            self.assertLess((q - p * 25.4).GetLength(), 1e-9)
        for name in ("face:loopCount", "loop:edgeuseCount", "edgeuse:edgeIndex",
                     "edge:vertexIndices", "brep:surface:plane:axis"):
            self.assertEqual(get(inch, name), get(mm, name), name)
        self._AssertValid(stage)

    def test_EachPartInItsOwnContext(self):
        """Each part is read in the context of the representation that holds
        it: at that context's uncertainty over 20, floored at 5e-4 mm, and in
        that context's unit. A part in metres placed in an assembly in
        millimetres keeps its size and lands where the assembly's
        millimetres put it. The boxes meet exactly, so each is written with
        the 5e-4 mm floor whatever it was read at."""
        stepPath = os.path.join(self._dir, "contexts.step")
        usdPath = os.path.join(self._dir, "contexts.usda")
        with open(stepPath, "w") as f:
            f.write(_MakeAssemblyStep(
                [("fine", "mm", 1e-3, None), ("coarse", "mm", 0.1, None), ("metric", "m", 2e-5, None)],
                [(0, (0, 0, 0)), (1, (20, 0, 0)), (2, (40, 0, 0))]))
        report = io.StringIO()
        with contextlib.redirect_stdout(report):
            stepToUsdSolid.convert(stepPath, usdPath, verbose=True)
        read = sorted(float(x) for x in re.findall(r"read at (\S+) \(", report.getvalue()))
        self.assertEqual(len(read), 3, report.getvalue())
        for got, want in zip(read, (5e-4, 1e-3, 5e-3)):
            self.assertAlmostEqual(got, want, delta=1e-12)
        st = Usd.Stage.Open(usdPath)
        self.assertEqual(UsdGeom.GetStageMetersPerUnit(st), 0.001)
        tol = {p.GetParent().GetName(): p.GetAttribute("brep:intersectTol3d").Get()[0]
               for p in self._Breps(st)}
        for name in ("fine__1", "coarse__1", "metric__1"):
            self.assertAlmostEqual(tol[name], 5e-4, delta=1e-12, msg=name)
        prim = st.GetPrimAtPath("/World/root/metric__1/brep")
        M = UsdGeom.XformCache().GetLocalToWorldTransform(prim)
        xs = [M.Transform(p)[0] for p in prim.GetAttribute("brep:vertexPoint:point:position").Get()]
        self.assertAlmostEqual(min(xs), 40.0, delta=1e-9)
        self.assertAlmostEqual(max(xs), 40.0 + _S, delta=1e-9)
        self._AssertValid(st)

    def test_VertexOffEdgesNumberedFirst(self):
        """A vertex no edge ends at, the vertex of a vertex loop, is numbered
        first. usd-brep's validator infers the vertex count from
        edge:vertexIndices, as the largest index plus one (BA.295), and such
        a vertex numbered last read as one vertex too many."""
        S = stepToUsdSolid
        verts = [(1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 5.0)]
        edges = [dict(v=(0, 1)), dict(v=(1, 0))]
        loops, loop_vidx = [2, 0], [0, 2]
        self.assertEqual(S._vertices_off_edges_first(verts, edges, loops, loop_vidx), 1)
        self.assertEqual(verts[0], (0.0, 0.0, 5.0))
        self.assertEqual([e["v"] for e in edges], [(1, 2), (2, 1)])
        self.assertEqual(loop_vidx, [0, 0])

    def test_ConeCapSeamedAtItsApex(self):
        """A cone face that STEP closes with a vertex loop at its apex gets a
        seam, a ruling from the apex to the rim's vertex that the face's one
        loop uses twice: the end of a full turn's window, where BGT lets the
        loop reach it. The apex becomes the seam's vertex, no vertex loop is
        left, and every usdSolid validator passes."""
        stage = self._Convert(_MakeConeStep(), "cone")
        prim = self._Brep(stage).GetPrim()
        get = lambda name: list(prim.GetAttribute(name).Get())
        self.assertNotIn(0, get("loop:edgeuseCount"))
        self.assertEqual(max(max(e) for e in get("edge:vertexIndices")) + 1,
                         len(get("vertex:pointType")))
        types, counts = get("face:surfaceType"), get("loop:edgeuseCount")
        cone = types.index("BrepSurfaceConeAPI")
        self.assertEqual(get("face:loopCount")[cone], 1)
        first = sum(counts[:sum(get("face:loopCount")[:cone])])
        uses = get("edgeuse:edgeIndex")[first:first + counts[sum(get("face:loopCount")[:cone])]]
        seam = [e for e in set(uses) if uses.count(e) == 2]
        self.assertEqual(len(seam), 1)
        pos = get("brep:vertexPoint:point:position")
        ends = [pos[v] for v in get("edge:vertexIndices")[seam[0]]]
        self.assertTrue(any((p - Gf.Vec3d(0, 0, _CONE_H)).GetLength() < 1e-12 for p in ends))
        errors = UsdValidation.ValidationContext(_SolidValidators()).Validate(stage)
        self.assertEqual(
            [], list(errors),
            "\n".join("%s: %s" % (e.GetName(), e.GetMessage()) for e in errors))

    def test_PlaneWindowHoldsItsCircle(self):
        """A plane face's window (face:range) holds its whole boundary, not
        only the points sampled along it. A circle of radius 125 sampled every
        0.06 rad reaches only v = 124.945 at its samples; a window that stops
        there cuts the face, and SMLib then measures a flange's volume 5e-4
        short."""
        r = 125.0
        edge = {"ctok": "BrepCurve3dCircleAPI", "rng": (0.0, 2 * math.pi), "v": (0, 0),
                "geom": {"center": (0.0, 0.0, 0.0), "axis": (0.0, 0.0, 1.0),
                         "refDirection": (1.0, 0.0, 0.0), "radius": r}}
        verts = [(r, 0.0, 0.0)]
        samples = verts + stepToUsdSolid._edge_interior_samples(edge, verts)
        plane = {"origin": (0.0, 0.0, 0.0), "axis": (0.0, 0.0, 1.0),
                 "refDirection": (1.0, 0.0, 0.0)}
        (ulo, uhi), (vlo, vhi) = stepToUsdSolid.face_range(
            "BrepSurfacePlaneAPI", plane, samples)
        self.assertLessEqual(max(ulo, vlo), -r)
        self.assertGreaterEqual(min(uhi, vhi), r)

    @staticmethod
    def _CylinderBand(theta, r=5.0, h=10.0):
        """A full-turn cylinder face as extract_brep holds it before its radial
        chains are built: two rim circles joined by a seam ruling at angle
        theta, in one loop."""
        c, s = math.cos(theta), math.sin(theta)
        verts = [(r * c, r * s, 0.0), (r * c, r * s, h)]

        def circle(z, v):
            return dict(v=(v, v), ctok="BrepCurve3dCircleAPI", rng=(theta, theta + 2 * math.pi),
                        geom=dict(center=(0.0, 0.0, z), axis=(0.0, 0.0, 1.0),
                                  refDirection=(1.0, 0.0, 0.0), radius=r))

        edges = [circle(0.0, 0),
                 dict(v=(0, 1), ctok="BrepCurve3dLineAPI", rng=(0.0, h),
                      geom=dict(origin=verts[0], direction=(0.0, 0.0, 1.0))),
                 circle(h, 1)]
        edgeuses = [dict(edge=0, orient="same"), dict(edge=1, orient="same"),
                    dict(edge=2, orient="opposite"), dict(edge=1, orient="opposite")]
        faces = [dict(loopCount=1, stok="BrepSurfaceCylinderAPI", sense=True,
                      rng=((0.0, 2 * math.pi), (0.0, h)),
                      geom=dict(origin=(0.0, 0.0, 0.0), axis=(0.0, 0.0, 1.0),
                                refDirection=(1.0, 0.0, 0.0), radius=r))]
        return verts, edges, edgeuses, [4], [0], faces

    def test_FullTurnStartsAtItsSeam(self):
        """A full turn's window (face:range) has its ends at the seam edge,
        the one place where BGT lets a loop reach the end of the patch it
        lowers the face to. A seam at a positive angle ends the window, which
        keeps it at or below 2 pi. SMLib's importer converts each end to
        degrees separately and reads [0.012 - 2 pi, 0.012] as
        360.00000000000006 degrees wide, which it rejects, so the end moves
        down until the width is 360; the height is the rims' and no more."""
        S = stepToUsdSolid
        theta = 0.012
        self.assertGreater(S._smlib_degrees(theta) - S._smlib_degrees(theta - 2 * math.pi), 360.0)
        verts, edges, edgeuses, loops, lvidx, faces = self._CylinderBand(theta)
        seated = S._settle_face_ranges(verts, edges, edgeuses, loops, lvidx, faces,
                                       S.Config(intersect_tol=1e-3))
        self.assertEqual(seated, 1)
        (ulo, uhi), (vlo, vhi) = faces[0]["rng"]
        self.assertEqual(ulo, theta - 2 * math.pi)
        self.assertAlmostEqual(uhi, theta, delta=1e-12)
        self.assertLessEqual(S._smlib_degrees(uhi) - S._smlib_degrees(ulo), 360.0)
        self.assertAlmostEqual(vlo, 0.0, delta=1e-12)
        self.assertAlmostEqual(vhi, 10.0, delta=1e-12)

    def test_PartialWindowIsTight(self):
        """A partial face's window is the interval its loops span, with no
        margin: an octant of a sphere, bounded by an arc of the equator and two
        meridians that meet at the pole, spans a quarter turn, from the
        equator to the pole. The pole, where the angle about the axis means
        nothing, does not widen the window to a full turn."""
        S = stepToUsdSolid
        r = 2.0

        def arc(a, b, axis, ref):
            return dict(v=(a, b), ctok="BrepCurve3dCircleAPI", rng=(0.0, math.pi / 2),
                        geom=dict(center=(0.0, 0.0, 0.0), axis=axis, refDirection=ref, radius=r))

        verts = [(r, 0.0, 0.0), (0.0, r, 0.0), (0.0, 0.0, r)]
        edges = [arc(0, 1, (0.0, 0.0, 1.0), (1.0, 0.0, 0.0)),     # the equator
                 arc(1, 2, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),     # the meridian at u = pi/2
                 arc(0, 2, (0.0, -1.0, 0.0), (1.0, 0.0, 0.0))]    # the meridian at u = 0
        edgeuses = [dict(edge=0, orient="same"), dict(edge=1, orient="same"),
                    dict(edge=2, orient="opposite")]
        faces = [dict(loopCount=1, stok="BrepSurfaceSphereAPI", sense=True,
                      rng=((0.0, 2 * math.pi), (-math.pi / 2, math.pi / 2)),
                      geom=dict(center=(0.0, 0.0, 0.0), axis=(0.0, 0.0, 1.0),
                                refDirection=(1.0, 0.0, 0.0), radius=r))]
        S._settle_face_ranges(verts, edges, edgeuses, [3], [0], faces, S.Config(intersect_tol=1e-3))
        (ulo, uhi), (vlo, vhi) = faces[0]["rng"]
        for got, want in ((ulo, 0.0), (uhi, math.pi / 2), (vlo, 0.0), (vhi, math.pi / 2)):
            self.assertAlmostEqual(got, want, delta=1e-12)

    def test_TorusElbowSeamedAlongAParallel(self):
        """A quarter elbow of a torus, bounded by two circles round the tube,
        winds once round the tube and gets a seam along a parallel. The two
        circles' vertices sit at different angles round the tube, so the
        seam starts at one of them and the other circle is split where the
        parallel meets it, the only place the parallel meets that loop."""
        S = stepToUsdSolid
        R, r = 10.0, 2.0

        def tube(center, axis, ref, t0):
            return dict(ctok="BrepCurve3dCircleAPI", rng=(t0, t0 + 2 * math.pi),
                        geom=dict(center=center, axis=axis, refDirection=ref, radius=r))

        verts = [(R + r, 0.0, 0.0), (0.0, R, r)]       # v = 0 at u = 0, v = pi/2 at u = pi/2
        edges = [dict(v=(0, 0), **tube((R, 0.0, 0.0), (0.0, -1.0, 0.0), (1.0, 0.0, 0.0), 0.0)),
                 dict(v=(1, 1), **tube((0.0, R, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), math.pi / 2))]
        edgeuses = [dict(edge=0, orient="same"), dict(edge=1, orient="opposite")]
        loops, loop_vidx = [1, 1], [0, 0]
        faces = [dict(loopCount=2, stok="BrepSurfaceTorusAPI", sense=True,
                      rng=((0.0, math.pi / 2), (0.0, 2 * math.pi)),
                      geom=dict(origin=(0.0, 0.0, 0.0), axis=(0.0, 0.0, 1.0),
                                refDirection=(1.0, 0.0, 0.0), majorRadius=R, minorRadius=r))]
        minted = S._mint_seams(verts, edges, edgeuses, loops, loop_vidx, faces,
                               S.Config(intersect_tol=1e-3))
        self.assertEqual(minted, 1)
        self.assertEqual(faces[0]["loopCount"], 1)
        self.assertEqual(loops, [len(edgeuses)])
        self.assertEqual(len(edges), 4)        # the two circles, one split piece, the seam
        used = [eu["edge"] for eu in edgeuses]
        seam = [e for e in set(used) if used.count(e) == 2]
        self.assertEqual(len(seam), 1)
        g = edges[seam[0]]["geom"]
        self.assertEqual(edges[seam[0]]["ctok"], "BrepCurve3dCircleAPI")
        self.assertAlmostEqual(abs(g["axis"][2]), 1.0, delta=1e-12)
        # The parallel runs at the angle of one circle's vertex, on the torus.
        theta = math.atan2(g["center"][2], g["radius"] - R)
        self.assertTrue(min(abs(theta), abs(theta - math.pi / 2)) < 1e-9)
        for v in edges[seam[0]]["v"]:
            p = verts[v]
            self.assertAlmostEqual(math.hypot(math.hypot(p[0], p[1]) - R, p[2]), r, delta=1e-9)

    def test_TrimUnclampedCurve(self):
        """A NURBS curve trimmed to a span of its domain is the same curve
        over that span, unclamped or not. An NX robot export writes
        cubic curves whose knot vectors run past their domain's ends,
        [-0.0625, -0.0625, 0, 0, 0.0625, 0.0625, ..., 1, 1, 1.0625, 1.0625];
        trimmed at the domain's end in the last span inside the domain, a
        piece left its curve by up to 6.6 mm."""
        S = stepToUsdSolid
        knots = [-0.25, -0.25, 0.0, 0.0, 0.25, 0.25, 0.5, 0.5, 0.75, 0.75, 1.0, 1.0, 1.25, 1.25]
        n = len(knots) - 4
        cps = [(math.cos(i), math.sin(1.3 * i), 0.1 * i * i) for i in range(n)]
        weights = [1.0 + 0.1 * (i % 3) for i in range(n)]
        cg = dict(nurb=True, order=4, vertexCount=n, knots=knots, controlVertices=cps, weights=weights)
        for t0, t1 in ((0.6, 1.0), (0.0, 1.0), (0.25, 0.7)):
            piece = S._trim_nurbs_curve(cg, t0, t1)
            for i in range(21):
                t = t0 + (t1 - t0) * i / 20
                want = S._deboor_rational(4, knots, cps, weights, t)[0]
                got = S._deboor_rational(4, piece["knots"], piece["controlVertices"],
                                         piece["weights"], t)[0]
                self.assertLess(math.dist(want, got), 1e-12, (t0, t1, t))

    def test_SliverKeepsAWindow(self):
        """A face that spans no angle -- a sliver between two rulings at the
        same angle -- still gets a window PAD_MIN wide about that angle:
        usd-brep requires Umax > Umin (BA.155) and BGT a span above zero."""
        S = stepToUsdSolid
        r, h, theta = 5.0, 10.0, 1.0
        p0 = (r * math.cos(theta), r * math.sin(theta), 0.0)
        p1 = (p0[0], p0[1], h)
        up = dict(origin=p0, direction=(0.0, 0.0, 1.0))
        edges = [dict(v=(0, 1), ctok="BrepCurve3dLineAPI", rng=(0.0, h), geom=up),
                 dict(v=(0, 1), ctok="BrepCurve3dLineAPI", rng=(0.0, h), geom=dict(up))]
        edgeuses = [dict(edge=0, orient="same"), dict(edge=1, orient="opposite")]
        faces = [dict(loopCount=1, stok="BrepSurfaceCylinderAPI", sense=True,
                      rng=((0.0, 2 * math.pi), (0.0, h)),
                      geom=dict(origin=(0.0, 0.0, 0.0), axis=(0.0, 0.0, 1.0),
                                refDirection=(1.0, 0.0, 0.0), radius=r))]
        S._settle_face_ranges([p0, p1], edges, edgeuses, [2], [0], faces,
                              S.Config(intersect_tol=1e-3))
        (ulo, uhi), (vlo, vhi) = faces[0]["rng"]
        self.assertAlmostEqual(uhi - ulo, S.PAD_MIN, delta=1e-12)
        self.assertAlmostEqual(0.5 * (ulo + uhi), theta, delta=1e-12)
        self.assertAlmostEqual(vlo, 0.0, delta=1e-12)
        self.assertAlmostEqual(vhi, h, delta=1e-12)

    def test_ShortEdgeKept(self):
        """An edge shorter than the tolerance the file is read at stays,
        with its two vertices where the file puts them. Welding the two into
        one vertex moves each by half the edge, and on an NX robot export that
        left 13 faces bounded by two edges between the same two vertices:
        slivers that the geometry validator and BGT reject."""
        stage = self._Convert(_MakeShortEdgeSheetStep(), "short_edge")
        prim = self._Brep(stage).GetPrim()
        get = lambda name: list(prim.GetAttribute(name).Get())
        self.assertEqual(len(get("edge:vertexIndices")), 5)
        self.assertEqual(get("loop:edgeuseCount"), [5])
        pos = sorted(tuple(round(c, 9) for c in p) for p in get("brep:vertexPoint:point:position"))
        self.assertIn((0.0, 1.998, 0.0), pos)
        self.assertIn((0.0, 2.0, 0.0), pos)

    def test_SheetBody(self):
        """A sheet body, as NAPA Designer exports a plate, converts: a
        SHELL_BASED_SURFACE_MODEL of one OPEN_SHELL becomes one region, the
        infinite void, whose one shell holds both faceuses of the face; each
        free edge has one edgeuse, radially its own next; metersPerUnit is the
        file's metre; and every validator passes."""
        stepPath = os.path.join(self._dir, "sheet.step")
        usdPath = os.path.join(self._dir, "sheet.usda")
        with open(stepPath, "w") as f:
            f.write(_MakeSheetStep())
        stepToUsdSolid.convert(stepPath, usdPath, verbose=False)
        stage = Usd.Stage.Open(usdPath)
        self.assertEqual(UsdGeom.GetStageMetersPerUnit(stage), 1.0)
        prim = self._Brep(stage).GetPrim()
        get = lambda name: list(prim.GetAttribute(name).Get())
        self.assertEqual(get("region:type"), ["voidRegion"])
        self.assertEqual(get("region:shellCount"), [1])
        self.assertEqual(get("shell:faceuseCount"), [2])
        self.assertEqual(sorted(get("faceuse:orientationType")), ["opposite", "same"])
        nextRadial = get("edgeuse:nextRadialEUIndex")
        self.assertEqual(nextRadial, list(range(4)))
        errors = UsdValidation.ValidationContext(_SolidValidators()).Validate(stage)
        self.assertEqual(
            [], list(errors),
            "\n".join("%s: %s" % (e.GetName(), e.GetMessage()) for e in errors))

    def _Convert(self, text, name, **kw):
        stepPath = os.path.join(self._dir, name + ".step")
        usdPath = os.path.join(self._dir, name + ".usda")
        with open(stepPath, "w") as f:
            f.write(text)
        stepToUsdSolid.convert(stepPath, usdPath, verbose=False, **kw)
        return Usd.Stage.Open(usdPath)

    def _Breps(self, stage):
        return [p for p in stage.Traverse() if p.IsA(UsdSolid.BrepArray)]

    def _AssertValid(self, stage):
        errors = UsdValidation.ValidationContext(_SolidValidators()).Validate(stage)
        self.assertEqual(
            [], list(errors),
            "\n".join("%s: %s" % (e.GetName(), e.GetMessage()) for e in errors))

    def test_LengthUnitFromTheBodysContext(self):
        """metersPerUnit is the length unit of the context the body's
        representation names. A metre the file declares for a density, in a
        context no shape uses, does not count; an inch is read through its
        conversion factor; an explicit meters_per_unit wins."""
        mpu = UsdGeom.GetStageMetersPerUnit
        self.assertEqual(mpu(self._Convert(_MakeBoxStep(densityMetre=True), "density")), 0.001)
        self.assertAlmostEqual(mpu(self._Convert(_MakeBoxStep(unit="inch"), "inch")),
                               0.0254, places=12)
        self.assertEqual(mpu(self._Convert(_MakeBoxStep(unit="inch"), "inch_given",
                                           meters_per_unit=0.01)), 0.01)

    def test_ToleranceInTheFilesUnit(self):
        """brep:intersectTol3d is in the file's own unit, and its millimetre
        floor scales with the unit: a sheet in metres whose geometry meets
        exactly gets 5e-7 m, the 5e-4 mm floor, whatever accuracy it
        declares."""
        for unc in (1e-3, 1e-9):
            st = self._Convert(_MakeSheetStep(uncertainty=unc), "tolerance_%g" % unc)
            tol = UsdSolid.BrepArray(self._Breps(st)[0]).GetBrepIntersectTol3dAttr().Get()
            self.assertAlmostEqual(tol[0], 5e-7, delta=5e-16)

    def test_SheetPartsKeepTheirProduct(self):
        """A sheet that is a part's only body is named after its PRODUCT. A part
        of two sheets, as a NAPA stiffener's web and flange are, keeps the
        bodies' own names, and each body records its part (customData
        stepToUsdSolid:product)."""
        st = self._Convert(_MakeSheetStep(product="P:P1/SHELL_P"), "sheet_named")
        self.assertEqual([p.GetParent().GetName() for p in self._Breps(st)], ["P_P1_SHELL_P"])
        st = self._Convert(_MakeSheetStep(sheets=2, product="S:ABC/SHELL_P - Profile"),
                           "sheet_pair")
        holders = [p.GetParent() for p in self._Breps(st)]
        self.assertEqual([h.GetName() for h in holders], ["body_0", "body_1"])
        for h in holders:
            self.assertEqual(h.GetCustomDataByKey("stepToUsdSolid:product"),
                             "S:ABC/SHELL_P - Profile")
        self._AssertValid(st)

    def test_OrientedOpenShell(self):
        """A surface model whose shell is a reversed ORIENTED_OPEN_SHELL converts
        as the sheet of its base shell."""
        st = self._Convert(_MakeSheetStep(oriented=True), "oriented_open")
        self.assertEqual(list(self._Breps(st)[0].GetAttribute("region:type").Get()),
                         ["voidRegion"])
        self._AssertValid(st)

    def test_SurfaceModelOfAClosedShell(self):
        """A SHELL_BASED_SURFACE_MODEL bounds no material even when its shell is
        closed: the box written as one is a single region, the infinite void,
        whose shell holds both faceuses of all six faces."""
        st = self._Convert(_MakeBoxStep(surfaceModel=True), "surface_box")
        prim = self._Breps(st)[0]
        self.assertEqual(list(prim.GetAttribute("region:type").Get()), ["voidRegion"])
        self.assertEqual(list(prim.GetAttribute("shell:faceuseCount").Get()), [12])
        self._AssertValid(st)

    def test_SolidAndSheetInOneFile(self):
        """A file holding a solid and a sheet converts both."""
        st = self._Convert(_MakeSheetStep(withBox=True), "solid_and_sheet")
        regions = sorted(tuple(p.GetAttribute("region:type").Get()) for p in self._Breps(st))
        self.assertEqual(regions, [("voidRegion",), ("voidRegion", "solidRegion")])
        self._AssertValid(st)

    def test_ExtentHoldsCurvedGeometry(self):
        """brep:extent bounds the geometry, not only the vertices: a circle
        edge's arc, a sphere face's bulge, NURBS control hulls."""
        b = {"verts": [(10.0, 0.0, 0.0)],
             "edges": [{"ctok": "BrepCurve3dCircleAPI", "rng": (0.0, 2 * math.pi),
                        "geom": {"center": (0.0, 0.0, 0.0), "axis": (0.0, 0.0, 1.0),
                                 "refDirection": (1.0, 0.0, 0.0), "radius": 10.0}},
                       {"ctok": "BrepCurve3dNurbAPI", "rng": (0.0, 1.0),
                        "geom": {"nurb": True, "controlVertices": [(0.0, -30.0, 0.0)]}}],
             "faces": [{"stok": "BrepSurfaceSphereAPI",
                        "geom": {"center": (0.0, 0.0, 50.0), "axis": (0.0, 0.0, 1.0),
                                 "refDirection": (1.0, 0.0, 0.0), "radius": 5.0}},
                       {"stok": "BrepSurfaceNurbAPI",
                        "geom": {"nurb": True, "controlVertices": [(0.0, 0.0, -20.0)]}}]}
        lo, hi = stepToUsdSolid.local_extent(stepToUsdSolid.extent_hull(b))
        for k, (want_lo, want_hi) in enumerate(((-10.0, 10.0), (-30.0, 10.0), (-20.0, 55.0))):
            self.assertLessEqual(lo[k], want_lo + 1e-9)
            self.assertGreaterEqual(hi[k], want_hi - 1e-9)

    def test_RootShapeOnce(self):
        """An assembly root's own body is written once when two
        SHAPE_DEFINITION_REPRESENTATIONs reach it, whether a
        SHAPE_REPRESENTATION_RELATIONSHIP joins their representations or the
        solid is listed in both."""
        for layout in ("joined", "unjoined"):
            st = self._Convert(_MakeBoxStep(rep1IsParent=False, rootBox=layout),
                               "root_box_" + layout)
            names = [p.GetParent().GetName() for p in self._Breps(st)]
            self.assertEqual(sum(1 for n in names if n.startswith("rig")), 1,
                             "%s: %s" % (layout, names))
            self.assertEqual(len(names), 4, "%s: %s" % (layout, names))

    def _LoopRuns(self, stage):
        """Per face, per loop, the (start, end) vertex positions of each
        edgeuse in loop order, reading an edgeuse's direction from its
        orientation against its edge."""
        prim = self._Breps(stage)[0]
        get = lambda name: list(prim.GetAttribute(name).Get())
        pos = [tuple(round(c, 9) for c in p)
               for p in get("brep:vertexPoint:point:position")]
        ends = get("edge:vertexIndices")
        loopCount, euCount = get("face:loopCount"), get("loop:edgeuseCount")
        euEdge, euOrient = get("edgeuse:edgeIndex"), get("edgeuse:orientationType")
        faces, li, eo = [], 0, 0
        for count in loopCount:
            loops = []
            for _ in range(count):
                run = []
                for j in range(eo, eo + euCount[li]):
                    a, b = ends[euEdge[j]]
                    if euOrient[j] == "opposite":
                        a, b = b, a
                    run.append((pos[a], pos[b]))
                loops.append(run)
                li, eo = li + 1, eo + euCount[li]
            faces.append(loops)
        return faces

    def test_EdgeCurveAgainstItsEdge(self):
        """An EDGE_CURVE whose curve runs against the edge (same_sense .F.):
        ORIENTED_EDGE's flag is relative to the edge and the USD edge runs
        along the curve, so the two compose. Written that way, eight of the
        box's twelve edges leave every loop closed and running as in the
        plain box."""
        stage = self._Convert(_MakeBoxStep(curvesAgainst=True), "box_curves_against")
        runs = self._LoopRuns(stage)
        for fi, loops in enumerate(runs):
            for run in loops:
                self.assertEqual(
                    [], [k for k in range(len(run)) if run[k][1] != run[(k + 1) % len(run)][0]],
                    "face %d: loop does not close" % fi)
        self.assertEqual(runs, self._LoopRuns(self._stage))
        self._AssertValid(stage)

    def _RegionVolumes(self, stage):
        """Each region's volume, read from the sides its faceuses are on, for
        a BrepArray of planar faces. A faceuse lies on its region's side of
        its face, so the region's outward normal there points the other way."""
        prim = self._Breps(stage)[0]
        get = lambda name: list(prim.GetAttribute(name).Get())
        axis = get("brep:surface:plane:axis")
        runs = self._LoopRuns(stage)
        shellCount, fuCount = get("region:shellCount"), get("shell:faceuseCount")
        fuFace, fuOrient = get("faceuse:faceIndex"), get("faceuse:orientationType")

        def flux(fi, sign):
            # x.N over a planar face: its plane's offset times its area.
            pts = [a for a, _ in runs[fi][0]]
            va = [0.0, 0.0, 0.0]
            for p, q in zip(pts, pts[1:] + pts[:1]):
                va[0] += 0.5 * (p[1] * q[2] - p[2] * q[1])
                va[1] += 0.5 * (p[2] * q[0] - p[0] * q[2])
                va[2] += 0.5 * (p[0] * q[1] - p[1] * q[0])
            area = math.sqrt(sum(c * c for c in va))
            return sign * sum(a * b for a, b in zip(pts[0], axis[fi])) * area

        vols, fu, sh = [], 0, 0
        for count in shellCount:
            v = 0.0
            for _ in range(count):
                for j in range(fu, fu + fuCount[sh]):
                    v -= flux(fuFace[j], 1.0 if fuOrient[j] == "same" else -1.0) / 3.0
                fu, sh = fu + fuCount[sh], sh + 1
            vols.append(round(v, 6))
        return vols

    def test_CavityFacesTheRightWay(self):
        """A cavity wall's sides come from the volume its face normals
        enclose, not from its ORIENTED_CLOSED_SHELL's flag. ISO 10303-42's
        encoding (normals into the material, .F.), Spatial InterOp's (the same
        with .T.), Onshape's (normals into the cavity, .F.) and the fourth all
        give the exterior, the solid and the cavity regions -1000, 936 and 64
        mm3, with every other face written either way round or not."""
        for normals in ("material", "cavity"):
            for flag in ("F", "T"):
                for mixed in (False, True):
                    name = "hollow_%s_%s%s" % (normals, flag, "_mixed" if mixed else "")
                    stage = self._Convert(_MakeBoxStep(cavity=(normals, flag, mixed)), name)
                    self.assertEqual(self._RegionVolumes(stage), [-1000.0, 936.0, 64.0], name)
                    self._AssertValid(stage)

    def test_ShellVolumeOfCurvedFaces(self):
        """shell_volume, which orients a cavity, integrates each kind of
        surface to the volume its shell encloses, positive for normals out of
        it and negative for normals into it: a cylinder closed by two discs, a
        cone from its apex closed by a disc, a sphere as one face and as two
        halves cut through its poles, and a torus as one face, as two halves cut
        across its tube and as two cut along it. A NURBS face that is not flat
        leaves it unknown."""
        S = stepToUsdSolid
        o, z = (3.0, 4.0, 0.0), (0.0, 0.0, 1.0)
        x = (1.0, 0.0, 0.0)
        t30 = math.tan(math.pi / 6.0)
        sphere = dict(center=(1.0, 2.0, 3.0), axis=z, refDirection=x, radius=2.0)
        torus = dict(origin=(0.0, 0.0, 0.0), axis=z, refDirection=x, majorRadius=5.0,
                     minorRadius=1.0)
        plane = lambda p, n: ("BrepSurfacePlaneAPI", dict(origin=p, axis=n, refDirection=(
            (1.0, 0.0, 0.0) if abs(n[0]) < 0.9 else (0.0, 1.0, 0.0))))
        at = lambda h: (o[0], o[1], h)
        shells = {
            "cylinder": (math.pi * 4.0 * 5.0, [
                plane(at(1.0), (0, 0, -1)) + ([_Circle(at(1.0), z, 2.0, reverse=True)],),
                plane(at(6.0), z) + ([_Circle(at(6.0), z, 2.0)],),
                ("BrepSurfaceCylinderAPI", dict(origin=o, axis=z, refDirection=x, radius=2.0),
                 [_Circle(at(1.0), z, 2.0), _Circle(at(6.0), z, 2.0, reverse=True)])]),
            "cone": (math.pi * 3.0, [
                ("BrepSurfaceConeAPI", dict(origin=at(3.0), axis=z, refDirection=x,
                                            radius=3.0 * t30, semiAngle=math.pi / 6.0),
                 [_Circle(at(3.0), z, 3.0 * t30, reverse=True)]),
                plane(at(3.0), z) + ([_Circle(at(3.0), z, 3.0 * t30)],)]),
            "sphere": (4.0 / 3.0 * math.pi * 8.0, [
                ("BrepSurfaceSphereAPI", sphere, [])]),
            "sphere halves": (4.0 / 3.0 * math.pi * 8.0, [
                ("BrepSurfaceSphereAPI", sphere, [_Circle(sphere["center"], (0, 1, 0), 2.0)]),
                ("BrepSurfaceSphereAPI", sphere,
                 [_Circle(sphere["center"], (0, 1, 0), 2.0, reverse=True)])]),
            "torus": (2.0 * math.pi ** 2 * 5.0, [("BrepSurfaceTorusAPI", torus, [])]),
            "torus across": (2.0 * math.pi ** 2 * 5.0, [
                ("BrepSurfaceTorusAPI", torus, [_TorusMeridian(5.0, 1.0, 0.0, False),
                                                _TorusMeridian(5.0, 1.0, math.pi, True)]),
                ("BrepSurfaceTorusAPI", torus, [_TorusMeridian(5.0, 1.0, math.pi, False),
                                                _TorusMeridian(5.0, 1.0, 0.0, True)])]),
            "torus along": (2.0 * math.pi ** 2 * 5.0, [
                ("BrepSurfaceTorusAPI", torus, [_Circle((0, 0, -1.0), z, 5.0),
                                                _Circle((0, 0, 1.0), z, 5.0, reverse=True)]),
                ("BrepSurfaceTorusAPI", torus, [_Circle((0, 0, 1.0), z, 5.0),
                                                _Circle((0, 0, -1.0), z, 5.0, reverse=True)])]),
        }
        for name, (volume, faces) in shells.items():
            for sense in (True, False):
                b = dict(faces=[dict(flux=S.face_flux(
                    stok, sg, sense, loops if sense else [lp[::-1] for lp in loops]))
                    for stok, sg, loops in faces])
                got = S.shell_volume(b, range(len(faces)))
                self.assertIsNotNone(got, name)
                self.assertAlmostEqual(got / volume, 1.0 if sense else -1.0, 3,
                                       "%s %s: %s" % (name, sense, got))
        square = [[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]]
        flat, saddle = ([(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, h)] for h in (0.0, 1.0))
        nurb = lambda cvs: dict(nurb=True, controlVertices=cvs)
        self.assertIsNotNone(S.face_flux("BrepSurfaceNurbAPI", nurb(flat), True, square))
        self.assertIsNone(S.face_flux("BrepSurfaceNurbAPI", nurb(saddle), True, square))

    def test_DegenerateTorus(self):
        """A DEGENERATE_TOROIDAL_SURFACE converts. Its outer, apple-shaped
        portion is the torus formula with the torus's normal, and is authored
        as a torus. ISO 10303-42 points the inner, lemon-shaped portion's
        normal out of the lemon, against the formula's, so that portion is a
        NURBS surface of revolution: every point of it lies on the lemon,
        and its normal points away from the axis at the patch's middle."""
        S = stepToUsdSolid
        R, r = _TORUS_R, _TORUS_r
        for portion in ("outer", "inner"):
            text = _MakeSheetStep(torusPatch=portion)
            stage = self._Convert(text, "degenerate_torus_" + portion)
            self._AssertValid(stage)
            prim = self._Breps(stage)[0]
            kind = list(prim.GetAttribute("face:surfaceType").Get())
            if portion == "outer":
                self.assertEqual(kind, ["BrepSurfaceTorusAPI"])
                self.assertEqual(list(prim.GetAttribute("brep:surface:torus:majorRadius").Get()), [R])
                self.assertEqual(list(prim.GetAttribute("brep:surface:torus:minorRadius").Get()), [r])
                continue
            self.assertEqual(kind, ["BrepSurfaceNurbAPI"])
            rd = S.Reader(S.parse_step(text))
            _, g = S.surface_geom(rd, ("ref", rd.find("DEGENERATE_TOROIDAL_SURFACE")[0]), None)
            nU, nV = g["uVertexCount"], g["vVertexCount"]

            def at(u, v):
                rows = []
                for i in range(nU):
                    cvs = g["controlVertices"][i * nV:(i + 1) * nV]
                    ws = g["weights"][i * nV:(i + 1) * nV]
                    c, _ = S._deboor_rational(g["vOrder"], g["vKnots"], cvs, ws, v)
                    w, _ = S._deboor_rational(g["vOrder"], g["vKnots"],
                                              [(x, 0.0, 0.0) for x in ws], [1.0] * nV, v)
                    rows.append((c, w[0]))
                p, _ = S._deboor_rational(g["uOrder"], g["uKnots"], [c for c, _ in rows],
                                          [w for _, w in rows], u)
                return p

            (ulo, uhi), (vlo, vhi) = (g["uKnots"][0], g["uKnots"][-1]), (g["vKnots"][0], g["vKnots"][-1])
            for i in range(9):
                for j in range(9):
                    x, y, z = at(ulo + (uhi - ulo) * i / 8, vlo + (vhi - vlo) * j / 8)
                    self.assertAlmostEqual((math.hypot(x, y) + R) ** 2 + z * z, r * r, 9)
            # The patch's middle: u = pi/4 and v = pi put it across the axis,
            # in the direction of 5 pi / 4.
            out = (-math.sqrt(0.5), -math.sqrt(0.5), 0.0)
            best = min(((ulo + (uhi - ulo) * i / 64, vlo + (vhi - vlo) * j / 64)
                        for i in range(65) for j in range(65)),
                       key=lambda uv: math.dist(at(*uv), (out[0], out[1], 0.0)))
            h = 1e-6
            p0, pu, pv = at(*best), at(best[0] + h, best[1]), at(best[0], best[1] + h)
            du = [pu[k] - p0[k] for k in range(3)]
            dv = [pv[k] - p0[k] for k in range(3)]
            n = (du[1] * dv[2] - du[2] * dv[1], du[2] * dv[0] - du[0] * dv[2],
                 du[0] * dv[1] - du[1] * dv[0])
            self.assertGreater(sum(a * b for a, b in zip(n, out)), 0.0)

    def test_ColoursAreLinear(self):
        # A STEP colour is the sRGB value the CAD system shows; displayColor
        # holds linear values, so 1, 0.4, 0 (NX's deep orange) becomes
        # 1, 0.1329, 0 and 0.2 grey 0.0331, as Open CASCADE reads them.
        stage = self._Convert(_MakeBoxStep(colour=(1.0, 0.4, 0.0),
                                           faceColour=(_TOP, (0.2, 0.2, 0.2))), "colours")
        brep = self._Breps(stage)[0]
        pv = UsdGeom.PrimvarsAPI(brep).GetPrimvar("displayColor")
        self.assertEqual(pv.GetInterpolation(), UsdGeom.Tokens.uniform)
        colours = [tuple(round(c, 4) for c in v) for v in pv.Get()]
        self.assertEqual(colours[_TOP], (0.0331, 0.0331, 0.0331))
        self.assertEqual(sorted(set(colours) - {colours[_TOP]}), [(1.0, 0.1329, 0.0)])
        self.assertEqual(colours.count((1.0, 0.1329, 0.0)), len(colours) - 1)

    def test_FacesStyledAlikeBeatTheBody(self):
        # Every face styled 0.4 grey, the solid 0.2: a face's style beats its
        # solid's, so the body shows 0.4 (0.1329 linear), as Open CASCADE
        # shows four of the bodies of an NX robot export.
        stage = self._Convert(_MakeBoxStep(colour=(0.2, 0.2, 0.2),
                                           facesColour=(0.4, 0.4, 0.4)), "faces_alike")
        brep = self._Breps(stage)[0]
        pv = UsdGeom.PrimvarsAPI(brep).FindPrimvarWithInheritance("displayColor")
        self.assertEqual([tuple(round(c, 4) for c in v) for v in pv.Get()],
                         [(0.1329, 0.1329, 0.1329)])

    def test_ValidatorsCatchCorruption(self):
        """A guard on the check above: point one edge at a vertex that does not
        exist and the same suite must report it. Without this, a suite that
        silently failed to load would still pass test_ValidatorsFindNothing."""
        # Open a copy: Usd.Stage.Open caches by resolved path, so mutating the
        # stage opened from self._usdPath would corrupt it for every other test.
        corrupt = os.path.join(self._dir, "corrupt.usda")
        shutil.copyfile(self._usdPath, corrupt)
        stage = Usd.Stage.Open(corrupt)
        brep = UsdSolid.BrepArray(
            [p for p in stage.Traverse() if p.IsA(UsdSolid.BrepArray)][0])
        attr = brep.GetEdgeVertexIndicesAttr()
        pairs = list(attr.Get())
        pairs[0] = type(pairs[0])(9999, pairs[0][1])
        attr.Set(type(attr.Get())(pairs))
        errors = UsdValidation.ValidationContext(_SolidValidators()).Validate(stage)
        self.assertTrue(errors, "out-of-range vertex index went unreported")


if __name__ == "__main__":
    unittest.main(verbosity=2)
