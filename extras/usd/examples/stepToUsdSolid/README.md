# stepToUsdSolid — STEP → UsdSolid B-rep importer

## Overview

`stepToUsdSolid.py` converts a **STEP** file (ISO 10303-21/-42, the common CAD
interchange format) into a **UsdSolid** B-rep stage, authored through the
`pxr.UsdSolid` schema API. The schema is proposed at
https://github.com/PixarAnimationStudios/OpenUSD-proposals/pull/109.

It is pure Python plus USD — no CAD kernel is involved. That makes it a
self-contained way to produce B-rep test data for the schema and its validators:
a STEP file becomes a `BrepArray` that `usdSolidValidators` can check without any
tessellator in the loop.

```
python stepToUsdSolid.py part.step part.usdc
python stepToUsdSolid.py assembly.step assembly.usda --up-axis Z
python stepToUsdSolid.py assembly.step assembly.usdc --units mm
```

Output format follows the extension: `.usda` for text, `.usdc` for a binary crate.

## Supported STEP constructs

The converter takes no modes or presets; it converts every construct below that
the file contains:

- **Analytic surfaces** — plane, cylinder, cone, sphere, torus — and **NURBS**
  surfaces, authored to the matching `BrepSurface*API`. A degenerate torus
  (`DEGENERATE_TOROIDAL_SURFACE`, its major radius below its minor) is a torus
  when its outer, apple-shaped portion is selected; its inner, lemon-shaped
  portion, whose normal ISO 10303-42 points against the torus formula's, is
  lowered to an exact NURBS surface of revolution.
- **Analytic curves** — line, circle, ellipse — and **NURBS** curves, bare or
  wrapped in `SURFACE_CURVE` / `SEAM_CURVE`. A NURBS curve is trimmed, to its
  edge's vertices or where a seam splits its edge, by knot insertion, which
  keeps it the same curve whether or not its knot vector is clamped at the
  domain's ends.
- **Swept surfaces** — linear extrusion and revolution — lowered to NURBS with
  exact rational-arc control points.
- **Void shells** (`BREP_WITH_VOIDS` / `ORIENTED_CLOSED_SHELL`), each cavity's
  sides read from its geometry, and **vertex loops**.
- **Sheet bodies** (`SHELL_BASED_SURFACE_MODEL`, as NAPA Designer exports a plate),
  beside any solids the file holds: the infinite void is the only region, each
  shell holds both faceuses of its faces, and a free edge's one edgeuse is its own
  radial next. The proposal exempts such shells from the closed-solid rule. A
  surface model's shells are sheets whether open or closed, and an
  `ORIENTED_OPEN_SHELL` is read through to its base shell.
- **Face UV windows** (`face:range`): a NURBS face, including a lowered swept
  surface, takes its surface's knot domain, and a plane's window holds its
  trimming edges with a margin. A cylinder, cone, sphere or torus face's window
  is settled once its loops are final, because BGT, the GPU tessellator, lowers
  the face to a patch over exactly this window and lets a loop reach the
  window's end in a full-turn direction only along a seam edge. A full turn
  therefore has its ends at its seam, an edge the face uses twice at one angle,
  or, on a cone or sphere cap closed by a vertex loop round a single rim edge,
  at the rim's vertex, where BGT mints the seam itself. A seam at a positive
  angle ends the window, so no window ends past 2π, which the geometry validator
  fails. SMLib's importer converts each end to degrees separately, and the width
  of [s - 2π, s] can come out as 360.00000000000006°, which it rejects, so the
  end moves down by units in the last place until the width is 360°. Every other
  direction gets the interval its loops span and nothing more, found on the edge
  curves themselves; a margin past a cap's rim would put the patch's edge off
  the rim. An interval narrower than 1e-4, such as the angle of a sliver
  between two rulings at one angle, is widened to 1e-4 about its middle, as
  usd-brep requires Umax > Umin and BGT a span above zero. The angle about the
  axis is not read within half the tolerance of the axis, at a cone's apex or a
  sphere's pole, where it means nothing.
- **Colors** — per-body and per-face `displayColor` read from STEP styled items.
  A STEP colour is the sRGB value the CAD system displays, and Open CASCADE reads it
  so too; `displayColor` is linear, so each component is decoded with sRGB's transfer
  function: NX's deep orange, 1, 0.4, 0, becomes 1, 0.133, 0. A face's style beats its
  solid's, so a body whose faces are all styled alike shows the faces' colour.

The plane-angle unit (degrees vs radians) is read from the file. Each body's length
unit and reading tolerance are read from the context of the representation that
holds it. The length unit is the one that context assigns, so a unit the file
declares for something else (a density's metre) does not count; an inch or other
`CONVERSION_BASED_UNIT` is read through its conversion factor. The reading
tolerance, at which the reader takes its decisions, is the context's
`UNCERTAINTY_MEASURE` over 20, floored at 5e-4 mm. Parts declare their own: the 37
parts of the AmazingHand's right hand, exported by Onshape, declare 1e-8, 2e-5,
1e-6 and 2.59e-5 m. A context that declares no uncertainty takes the file's, with a
bounding-box fallback.

The tolerance written, `brep:intersectTol3d`, is each body's own, measured from its
gaps: the smallest that holds every gap within the share of it SMLib's geometry
validator allows, with a tenth to spare, and at least 5e-4 mm. The validator allows
half for the distance from an edge's curve to the surface of a face that uses it,
and a quarter for the distance from a vertex to the end of an edge's curve or to the
surface's point nearest that end. The reader measures each edge at nine points, and
between the two either side of the largest where that could be the body's largest.
On an NX export of an industrial robot, read at 0.005 mm, the bodies get from 5e-4 mm (seven
whose geometry meets exactly) to 0.337 mm (body_1, whose ellipse edges end 0.076 mm
from their vertices); measuring took 80 s of the 175 s conversion.

Holding every gap costs elsewhere. On the robot export at these tolerances, usd-brep
2.0.0's geometry validator finds no gap but fails more of its other checks, among
them 622 edges shorter than half the tolerance against 136 at 0.005 mm, and its
tessellator fails 208 faces against 25.

Lengths are written in the unit of the first body's context, as the file writes
them, and the stage's `metersPerUnit` names it. `--units mm`, or
`--meters-per-unit 0.001`, writes them in millimetres: every length is scaled
(vertices, curve and surface origins, radii and control points, the length
parameters of edge ranges and face windows, extents, tolerances and the
translations of placements) and `metersPerUnit` is set to match. The reader takes
every decision in each body's own unit and scales the result, so a body has the
same topology in any unit. A body whose context names another unit than the
stage's is scaled to the stage's in every case, so a part in millimetres placed in
an assembly in metres keeps its size.

The unit matters to healing: usd-brep 1.0.1's healer sets its thresholds in the
file's unit. The right hand written in metres and healed comes out with tolerances
up to 3.83 mm (`R-Palm_Shell`), and written in millimetres up to 0.033 mm. An
importer that heals passes `--units mm`.

`brep:extent` bounds the geometry: the vertices, every NURBS control vertex, the
rational poles of each circle and ellipse edge, and the box of each sphere and
torus face. It is loose where a face trims a larger surface.

## Scope

An assembly comes through as its product tree. Each
`NEXT_ASSEMBLY_USAGE_OCCURRENCE` becomes an `Xform` under its parent's that carries
its own placement, the child's `ITEM_DEFINED_TRANSFORMATION` item mapped onto the
parent's, so a subassembly's placement carries down to its parts. Writers disagree
on which of a `REPRESENTATION_RELATIONSHIP`'s two representations is the parent's:
Open CASCADE names the child's first, SolidWorks the parent's. The importer takes
the parent from the occurrence itself, through the `SHAPE_DEFINITION_REPRESENTATION`
that names each product definition's representation. An identity placement
authors no transform, and an occurrence is placed once.

Each distinct part is written once. Its bodies, in the part's own coordinate
system, are `BrepArray` children of an `Xform` under `/World/Parts`, a `class` prim,
and every placement of the part references that `Xform` (an internal reference):
the right hand's 294 placements reference 37 parts. A part's bodies are every body
its representations hold, pooled over the representations a plain
`SHAPE_REPRESENTATION_RELATIONSHIP` joins. usd-brep's `heal_file` (1.0.0 and 1.0.1)
heals each part once, and every placement shows the healed part.

The placements are not instanceable: `UsdStage::Traverse` and usd-brep's
`import_breps` do not descend into instances, so neither would find the bodies.
`import_breps` does read prims under a `class`, so it returns each part once more,
unplaced, beside its placements.

A body that no placement reaches, like every body of a file with no assembly
structure, becomes a top-level prim in its own coordinates. When a part's bodies
differ in colour, each `BrepArray` takes its own.

Prims are named after STEP `PRODUCT`s. Names become valid USD identifiers: ASCII
letters, digits and single underscores, never a leading digit (`PB13-23-M_5_1`
becomes `PB13_23_M_5_1`, `112__4_15` becomes `_112_4_15`). A placement is its
product's name with `__<n>`, the n-th placement of that product in the file:
`PB13_23_M_5__2` is the second placement of `PB13-23-M_5`, a name no product can
have, so it cannot be mistaken for the product `PB13-23-M_5_1`, whose first
placement is `PB13_23_M_5_1__1`. Placement names are unique across the stage, not
only among siblings, because the viewers key a body by the name of the prim that
holds it. A root, a part under `/World/Parts` and a body outside the assembly keep
their product's name, and one that would repeat an earlier name gets `__2`, `__3`.
A part with several bodies keeps the bodies' own names, since one product name
cannot tell them apart; a body with no name is `body_<i>`.

`customData` (`stepToUsdSolid`) keeps what the names cannot: on each `Xform`,
`product`, the `PRODUCT` name as the file writes it; on a placement, `instance`, the
occurrence's id, and `instanceName`, its name where that is not the product's; and
beside each body colour, `colour`, the sRGB value the file writes. A placement
composes its part's `colour`.

This is a **reference / sample importer**, in the spirit of the Gaussian-splat
`py3dgsPlyToUsd.py` sample under `extras/imaging/examples/hdParticleField`: enough to
exercise the schema end to end and to generate test assets, not a production STEP
importer.

### Optional features

Two of the features above are conveniences. Either can be dropped without touching
the B-rep path:

- **Color** (`resolve_colors`, ~90 lines) reads `STYLED_ITEM` chains to author
  `displayColor`. Color is not part of a boundary representation; it is here so
  converted assets are legible in a viewer.
- **Assembly structure** (`assembly_tree`, `_emit_tree` and their helpers, ~300 lines)
  writes the `NEXT_ASSEMBLY_USAGE_OCCURRENCE` tree as nested `Xform` prims and each
  part once. Assembly structure is a USD composition concern, not a `UsdSolid` one.

Together they are about 400 lines. They are kept because they make the output usable
on production CAD assemblies. A reviewer who wants this sample smaller should take
these first, ahead of anything that reads geometry.

## Where STEP and UsdSolid disagree

STEP and UsdSolid do not accept the same B-reps, so a translator has to convert
between the two rule sets rather than copy topology across. Four differences show
up on almost any production CAD file.

**Every edge is kept.** A tolerant modeller emits an edge wherever its own
topology has one, including where the two ends have already closed to within
the file's declared tolerance -- an NX export of an industrial robot carries 149 edges
that fit inside a sphere of radius 0.005 mm, the tolerance it is read at, which
the proposal's rule 7.ii forbids for a sphere of radius `brep:intersectTol3d`. The importer keeps each of them, with its two vertices where
the file puts them. Welding the two vertices into one moves each by half the
edge's length, up to 0.0047 mm on the robot export, and left 13 faces bounded by two
edges between the same two vertices: slivers that the geometry validator and
BGT reject. The usdSolid validator reports an edge kept this way as degenerate
(`DegenerateEdge`, proposal rule 381) while it is shorter than the tolerance.

**The outer loop is put first.** The proposal's rule 424 makes a face's first
loop its outer loop. STEP names that loop with `FACE_OUTER_BOUND`, which is
optional: the robot export writes each of its 2,729 multi-loop faces with
`FACE_BOUND` only and lists a hole first on 1,050 of them. Where no bound is named
outer, the importer puts first the loop whose boundary spans the largest box. A
bound whose orientation flag is `.F.` runs its edge loop backwards, as STEP
defines it; the robot export has 252.

**A reversed face is turned around.** STEP winds a face's loops about the face
normal, and an `ADVANCED_FACE` whose `same_sense` is `.F.` has a face normal
opposite its surface's. UsdSolid winds loops as seen from the surface-normal side
and names the outward side with the faceuse. On a reversed face the importer
reverses the loops and makes the outward faceuse `opposite`; each edgeuse enters
the radial order from the top when it runs along its edge curve and from the
bottom otherwise, as SMLib's own exporter writes them. The robot export has 4,374
reversed faces.

**An edge whose curve runs against it keeps its loops closed.** An `EDGE_CURVE`
whose `same_sense` is `.F.` has its curve running from its end vertex to its
start. The USD edge runs along the curve, so an `ORIENTED_EDGE`'s flag, which is
relative to the STEP edge, is flipped for such an edge. Onshape's suspension
export has 657.

**A cavity's sides come from its geometry.** A cavity is an
`ORIENTED_CLOSED_SHELL` round a base `CLOSED_SHELL`. ISO 10303-42 points the base
shell's face normals out of the cavity, into the material, and sets the flag
`.F.`. Writers differ: Open CASCADE and NX write exactly that, Spatial InterOp
writes `.T.` round the same base shell, and Onshape writes `.F.` round a base
shell whose normals point into the cavity. The importer ignores the flag and
integrates the volume the face normals enclose; a positive volume puts the
cavity against them. Planes, cylinders, cones, spheres, tori and flat NURBS faces
integrate exactly from their boundaries. A cavity with a curved NURBS face is
read the ISO way. All 50 cavities in the robot export are written the ISO way.

**Seam edges are synthesised.** UsdSolid rule 5.iv requires a face to have a
single outer loop carrying a seam edge; STEP does not, and exports a full
revolution as a face that closes on itself with its boundary split across two
loops. BGT and SMLib's tessellator need the seam as well: BGT lets a loop reach
the end of a full turn's window only along a seam edge.

Two passes mint seams. The first takes a cylinder or cone face with two loops
where one is a single closed rim: it mints the surface's own ruling from the
rim's vertex to a vertex of the other loop and joins the two into one loop --
round the rim, up the seam, round the other loop from that vertex, and back
down it. A ruling only exists where both ends sit at the same angle about the
axis. Where they do not, the rim's vertex is slid around its own circle to meet
the other, which re-parameterizes the circle without changing its shape. That
is available only while the vertex belongs to no other edge and no earlier seam
ends on it, since two coaxial faces can share one rim.

The second pass takes every other full turn: torus elbows and bands, sphere and
cone caps, and cylinder and cone bands whose rims are shared or split, or whose
other loop has no vertex the first pass can use. It joins a band's two loops
along an isocurve of the surface -- a ruling of a cylinder or cone, a meridian
of a sphere, a meridian or parallel of a torus -- and a cap's loop to its pole
or apex, where the seam replaces the vertex loop, if there is one. It tries the
angle of each vertex of the loops it joins, then the middle of the widest gaps
between the angles of the face's vertices. Where an end of the seam falls
inside an edge, the edge is split there, in every face that uses it.

In both passes the seam becomes the end of the face's window, so the isocurve
may meet the face's loops only at the seam's two ends: it must not touch a
loop, run along an edge, or cross a loop within the tolerance of a vertex, and
a split lies at least twice the tolerance from the edge's vertices. On the robot
export the first pass authors 1,112 seams and the second 893. Three
kinds of face get none: a sphere face whose loop passes through the pole, a
face with a slit (an edge the face uses twice that does not run from one rim to
the other), and a torus face whose single loop wraps round the tube without
winding round it.

## Requirements

- A USD build with the **UsdSolid** schema (this repository), so `from pxr import
  UsdSolid` resolves and `BrepArray` is a registered type.
- No third-party Python packages: the STEP reader uses only the standard library.

## Checking the output

```
python stepToUsdSolid.py part.step part.usdc   # STEP -> UsdSolid B-rep
usdchecker part.usdc                           # runs the usdSolid validators
```

`testenv/testStepToUsdSolid.py` does this end to end on a box it generates
itself, and asserts that `usdSolidValidators` reports nothing. A box exercises
neither difference above; a production CAD file will report findings, and the
seam gap is the reason.

A validator establishes that the B-rep is well formed. Establishing that the shape
is correct needs a tessellator, which this sample does not include.
