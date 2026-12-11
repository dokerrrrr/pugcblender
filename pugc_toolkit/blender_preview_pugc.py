"""Blender 5.x renderer with REAL UGC meshes, not placeholder cubes.
blender -b --python blender_preview_pugc.py -- --pugc map.pugc --meshes ugc_meshes.zip --out preview.png
Use --save-blend filename.blend to save reviewed scene separately (not in this kit).
"""
import argparse
from contextlib import ExitStack
from math import dist, isfinite, radians
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
from mathutils import Vector
import numpy as np

from . import cli_protocol as cli
from .base_level import (
    ISLAND_BOUNDS_M, ISLAND_Z_RANGE_M, WATER_Z_M, add_arguments, base_level_candidates,
    environment_metadata, resolve_base_level,
)
from .blender_base_level import add_base_level
from .blender_render import GameMaterials, configure_cycles, mesh, overview_camera
from .materials import BINDING_POLICIES, fallback_textures, open_asset_archives
from .mesh_library import MeshLibrary
from .resources import MESHES
from .ugc_project import read_with_receipt
from .ugc_storage import lock_outputs, output_paths

def args(machine=False):
    tail=sys.argv[sys.argv.index('--')+1:] if '--' in sys.argv else []
    parser_type = cli.MachineParser if machine else argparse.ArgumentParser
    p = parser_type(prog="pugc blender preview" if machine else None, description=__doc__)
    p.add_argument('--pugc',required=True);p.add_argument('--meshes',default=MESHES)
    p.add_argument('--out',required=True);p.add_argument('--save-blend',default=None)
    p.add_argument('--view',choices=['iso','top','side'],default='iso')
    p.add_argument("--mode", choices=("geometry", "textured"), default="geometry")
    p.add_argument("--textures", type=Path, help="Native texture ZIP for textured mode")
    p.add_argument("--bindings", type=Path, help="Confirmed material-path → ZIP-entry JSON")
    p.add_argument("--binding-policy", choices=BINDING_POLICIES, default="best-effort")
    p.add_argument("--samples", type=int, default=18, help="Cycles sample count in textured mode")
    p.add_argument("--frame", choices=("objects", "island", "all"), default="objects",
                   help="Frame the placed objects, the island, or both (default: %(default)s)")
    p.add_argument("--eye-m", type=float, nargs=3, metavar=("X", "Y", "Z"),
                   help="Perspective camera position in authoring XYZ metres (requires --target-m)")
    p.add_argument("--target-m", type=float, nargs=3, metavar=("X", "Y", "Z"),
                   help="Perspective camera target in authoring XYZ metres (requires --eye-m)")
    p.add_argument("--eye-cm", type=float, nargs=3, metavar=("X", "Y", "Z"),
                   help="Perspective camera position in game XYZ centimetres (requires --target-cm)")
    p.add_argument("--target-cm", type=float, nargs=3, metavar=("X", "Y", "Z"),
                   help="Perspective camera target in game XYZ centimetres (requires --eye-cm)")
    p.add_argument("--fov-deg", type=float,
                   help="Horizontal FOV for a perspective camera (default: 60)")
    p.add_argument("--size", type=int, nargs=2, metavar=("WIDTH", "HEIGHT"), default=(1250, 880),
                   help="Output size in pixels (default: 1250 880)")
    p.add_argument("--receipt")
    p.add_argument("--origin-x-cm", type=float)
    add_arguments(p)
    options = p.parse_args(tail)
    if options.samples < 1:
        p.error("--samples must be positive")
    if not all(4 <= n <= 16384 for n in options.size):
        p.error("--size requires dimensions from 4 to 16384 pixels")
    native = options.eye_cm is not None or options.target_cm is not None
    if native and (options.eye_m is not None or options.target_m is not None):
        p.error("Use one coordinate system for the camera position and target")
    eye, target, unit, units_per_metre = (
        (options.eye_cm, options.target_cm, "cm", 100) if native
        else (options.eye_m, options.target_m, "m", 1)
    )
    if (eye is None) != (target is None):
        p.error(f"--eye-{unit} and --target-{unit} must be supplied together")
    if eye is not None:
        if not all(isfinite(n) and abs(n) <= 1e9 * units_per_metre for n in (*eye, *target)):
            p.error(f"--eye-{unit} and --target-{unit} must contain finite coordinates within ±1e9 metres")
        if dist(eye, target) < 1e-5 * units_per_metre:
            p.error(f"--eye-{unit} and --target-{unit} must be distinct")
        fov = 60 if options.fov_deg is None else options.fov_deg
        if not 1 <= fov <= 170:
            p.error("--fov-deg must be between 1 and 170 degrees")
        options.fov_deg = fov
    elif options.fov_deg is not None:
        p.error("--fov-deg requires a camera position and target")
    cli.archive_argument(options, p, "--meshes")
    if options.mode == "textured" and options.textures:
        cli.archive_argument(options, p, "--textures")
    return options, p

def main(*, machine=False):
    a, parser = args(machine)
    png = bpy.path.abspath(a.out)
    if not png.lower().endswith(".png"):
        png += ".png"
    requested = [png]
    if a.save_blend:
        blend = bpy.path.abspath(a.save_blend)
        if not blend.lower().endswith(".blend"):
            blend += ".blend"
        requested.append(blend)
    receipt = a.receipt if a.receipt is not None else str(a.pugc) + ".json"
    base_inputs = (a.base_level,) if a.base_level is not None else base_level_candidates()
    fallback = fallback_textures(a.textures) if a.mode == "textured" else None
    checked = output_paths(requested, inputs=(a.pugc, receipt, a.meshes,
                           a.textures if a.mode == "textured" else None, fallback, a.bindings,
                           bpy.data.filepath or None, *base_inputs))
    a.out = str(checked[0])
    if a.save_blend:
        a.save_blend = str(checked[1])
    with lock_outputs(checked):
        if a.mode == "geometry":
            return render_preview(a, parser, machine, None)
        with ExitStack() as stack:
            sources = open_asset_archives(stack, a.textures, a.meshes, fallback)
            directory = stack.enter_context(TemporaryDirectory())
            materials = GameMaterials(sources[0], a.bindings, Path(directory), pack_images=bool(a.save_blend),
                                      mesh_archive=sources[1] if len(sources) > 1 else None, policy=a.binding_policy)
            return render_preview(a, parser, machine, materials)


def render_preview(a, parser, machine, materials):
    bpy.ops.object.select_all(action='SELECT');bpy.ops.object.delete(use_global=False)
    data, receipt = read_with_receipt(a.pugc, a.receipt, a.origin_x_cm)
    objects=data.get('objects',[])
    ids=sorted({int(x['objectId']) for x in objects})
    with MeshLibrary(a.meshes, authoring=True) as library:
        missing = set(ids) - library.ids
        if missing:
            if machine:
                return cli.response(diagnostics=[cli.missing_mesh(a.meshes, object_id=oid) for oid in sorted(missing)],
                                    exit_code=cli.RESOURCE)
            raise KeyError(f"Missing real mesh IDs in zip: {sorted(missing)}")
        meshes = {}
        for oid in ids:
            geometry = library.geometry(oid)
            meshes[oid] = (materials.mesh(oid, geometry) if materials else
                           mesh(f"Actual_UGC_Mesh_{oid}", geometry.vertices, geometry.triangles, None, [], None))
    island = resolve_base_level(a, parser)
    scene = bpy.context.scene
    group = bpy.data.collections.new("PUGC_RECONSTRUCTED_REAL_MESHES")
    scene.collection.children.link(group)
    for index, entry in enumerate(objects):
        oid = entry["objectId"]
        placement = entry["spawnTransform"]
        obj = bpy.data.objects.new(f"UGC_{index:04d}_ID_{oid}", meshes[oid])
        group.objects.link(obj)
        obj.location = tuple(placement["translation"][axis] / 100 for axis in "xyz")
        obj.rotation_mode = "QUATERNION"
        obj.rotation_quaternion = tuple(placement["rotation"][axis] for axis in "wxyz")
        obj.scale = tuple(placement["scale3D"][axis] for axis in "xyz")
        obj.color = (.60, .62, .66, 1) if oid == 12016 else (.47, .52, .57, 1)

    origin_x_cm = receipt["origin_x_cm"]
    datum_x = 2 * origin_x_cm / 100
    eye, target = a.eye_m, a.target_m
    if a.eye_cm is not None:
        eye, target = ([datum_x - x / 100, y / 100, z / 100] for x, y, z in (a.eye_cm, a.target_cm))
    x0, y0, x1, y1 = ISLAND_BOUNDS_M
    island_bounds = [(datum_x - x1, y0, WATER_Z_M), (datum_x - x0, y1, ISLAND_Z_RANGE_M[1])]
    frame = "custom" if eye is not None else a.frame if objects else "island"
    bounds = []
    if frame in ("objects", "all"):
        bpy.context.view_layer.update()
        bounds.extend(tuple(obj.matrix_world @ Vector(corner))
                      for obj in group.objects for corner in obj.bound_box)
    if frame in ("island", "all"):
        bounds.extend(island_bounds)
    bounds = np.asarray(bounds)
    add_base_level(scene, island, origin_x_cm=origin_x_cm)
    if materials:
        configure_cycles(scene, a.samples)
    else:
        scene.render.engine='BLENDER_WORKBENCH'
        scene.display.shading.light='STUDIO';scene.display.shading.color_type='OBJECT'
        scene.display.shading.show_cavity=False;scene.display.shading.show_shadows=False
        if scene.world is None:
            scene.world = bpy.data.worlds.new("Preview world")
        scene.world.color=(.17,.2,.24)
    scene.render.resolution_x, scene.render.resolution_y = a.size
    scene.render.resolution_percentage = 100
    scene.render.pixel_aspect_x = scene.render.pixel_aspect_y = 1
    scene.render.image_settings.file_format='PNG'
    scene.render.use_file_extension = False
    camera_data = bpy.data.cameras.new("QA_Camera")
    cam = bpy.data.objects.new("QA_Camera", camera_data)
    scene.collection.objects.link(cam)
    aspect = scene.render.resolution_x / scene.render.resolution_y
    if frame == "custom":
        cam.data.type = "PERSP"
        cam.data.sensor_fit = "HORIZONTAL"
        cam.data.angle = radians(a.fov_deg)
        cam.location = eye
        direction = Vector(tuple(aim - start for start, aim in zip(eye, target)))
        cam.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
        cam.data.clip_start, cam.data.clip_end = .05, max(10000, 2 * dist(eye, target))
    else:
        cam.data.type = "ORTHO"
        cam.matrix_world, cam.data.ortho_scale, cam.data.clip_end = overview_camera(bounds, a.view, aspect)
    scene.camera = cam
    scene.render.filepath = a.out
    bpy.ops.render.render(write_still=True)
    if a.save_blend:
        bpy.ops.wm.save_as_mainfile(filepath=a.save_blend, compress=True)
    if machine:
        artifacts = {"preview": a.out}
        if a.save_blend:
            artifacts["blend"] = bpy.data.filepath
        camera = {"projection": cam.data.type, "resolution": list(a.size)}
        if frame == "custom":
            camera.update(eye_m=eye, target_m=target, fov_deg=a.fov_deg)
            if a.eye_cm is not None:
                camera.update(eye_cm=a.eye_cm, target_cm=a.target_cm)
        else:
            camera["view"] = a.view
        data = {"objects": len(objects), "object_ids": ids, "frame": frame, "camera": camera,
                "pugc_sha256": receipt["pugc_sha256"], "environment": environment_metadata()}
        data["geometry_coverage"] = "complete"
        if materials:
            bindings, diagnostics = materials.report(ids)
            data.update(material_coverage=materials.coverage(), result_materials=materials.rows, bindings=bindings)
            return cli.response(data, artifacts=artifacts, diagnostics=diagnostics,
                                exit_code=cli.RESOURCE if materials.diagnostics else 0)
        return cli.response(data, artifacts=artifacts)
    print(f'QA OK: {len(objects)} objects, IDs {ids}, file {a.out}')
    if materials:
        counts = materials.coverage()
        print(f'Textures applied to {counts["textured"]}/{counts["materials"]} materials '
              f'({counts["missing_bindings"]} missing bindings, {counts["image_issues"]} image issues).')
if __name__=='__main__':main()
