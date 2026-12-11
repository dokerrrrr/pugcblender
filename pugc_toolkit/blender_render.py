"""Shared Blender rendering, framing, and game materials."""
import base64
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import bpy
from mathutils import Vector
import numpy as np

from .resources import CATALOG
from .materials import (MaterialBindings, archive_item, image_entry, material_counts, material_issue,
                        read_bindings, unmatched_binding_diagnostics)
from .ugc_project import load_json


def material(name, color, path=None, packed=None, *, pack_image=False, alpha_test=0, alpha_mask=None):
    mat = bpy.data.materials.new(name)
    mat.diffuse_color = color
    mat.use_nodes = True
    node = mat.node_tree.nodes.get("Principled BSDF")
    node.inputs["Base Color"].default_value = color
    node.inputs["Roughness"].default_value = .8
    image = None
    issue = None
    if path or packed:
        try:
            if packed:
                with TemporaryDirectory() as temporary:
                    image_file = Path(temporary) / "source-image"
                    image_file.write_bytes(base64.b64decode(packed))
                    image = bpy.data.images.load(str(image_file))
                    image.pack()
            else:
                image = bpy.data.images.load(str(path), check_existing=True)
            if not all(image.size):
                issue = "missing_image"
            elif tuple(image.size) == (1, 1):
                issue = "possible_placeholder_1x1"
            else:
                if pack_image and not image.packed_file:
                    image.pack()
                tex = mat.node_tree.nodes.new("ShaderNodeTexImage")
                tex.image = image
                mat.node_tree.links.new(tex.outputs["Color"], node.inputs["Base Color"])
                if alpha_test:
                    alpha = None
                    if image.depth in {32, 64, 128}:
                        alpha = tex.outputs["Alpha"]
                    elif alpha_mask:
                        try:
                            mask = bpy.data.images.load(str(alpha_mask), check_existing=True)
                        except (RuntimeError, OSError):
                            mask = None
                        if mask is not None and all(mask.size):
                            if pack_image and not mask.packed_file:
                                mask.pack()
                            mask.colorspace_settings.name = "Non-Color"
                            mask_node = mat.node_tree.nodes.new("ShaderNodeTexImage")
                            mask_node.image = mask
                            alpha = mask_node.outputs["Alpha" if mask.depth in {32, 64, 128} else "Color"]
                    if alpha is not None:
                        cutout = mat.node_tree.nodes.new("ShaderNodeMath")
                        cutout.operation = "GREATER_THAN"
                        cutout.inputs[1].default_value = float(np.nextafter(np.float32(alpha_test), np.float32(0)))
                        mat.node_tree.links.new(alpha, cutout.inputs[0])
                        mat.node_tree.links.new(cutout.outputs[0], node.inputs["Alpha"])
                        if hasattr(mat, "alpha_threshold"):
                            mat.blend_method = "CLIP"
                            mat.alpha_threshold = alpha_test
        except (RuntimeError, OSError):
            issue = "missing_image"
    return mat, issue


def mesh(name, vertices, triangles, uv, materials, indices):
    data = bpy.data.meshes.new(name)
    data.from_pydata(vertices.tolist(), [], triangles.tolist())
    for item in materials:
        data.materials.append(item)
    if indices is not None and len(triangles):
        data.polygons.foreach_set("material_index", np.asarray(indices, dtype=np.int32))
    if uv is not None and len(triangles):
        layer = data.uv_layers.new(name="UVMap")
        layer.data.foreach_set("uv", uv.astype(np.float32).ravel())
    data.update()
    return data


class GameMaterials:
    def __init__(self, textures, bindings, directory, *, pack_images=False, mesh_archive=None, policy="best-effort"):
        self.archives = [archive for archive in (textures, mesh_archive) if archive is not None]
        self.directory = directory
        self.pack_images = pack_images
        self.rows = []
        self.diagnostics = []
        self.resolver = MaterialBindings(self.archives, load_json(CATALOG / "texture_material_candidates.json"),
                                         read_bindings(bindings), self.diagnostics, policy=policy)

    def _local_image(self, entry, *, mask=False):
        if not entry or not image_entry(entry, mask=mask):
            return None
        path = self.directory / (hashlib.sha256(entry.encode()).hexdigest() + Path(entry).suffix)
        if not path.exists():
            raw = archive_item(entry, self.archives)
            if raw is None:
                return None
            path.write_bytes(raw)
        return path

    def create(self, oid, row):
        local = self._local_image(row["texture"])
        mask = self._local_image(row.get("alpha_mask"), mask=True) if row["alpha_test"] else None
        mat, issue = material(row["material"], (.45, .48, .52, 1), local, pack_image=self.pack_images,
                              alpha_test=row["alpha_test"], alpha_mask=mask)
        alpha = mat.node_tree.nodes.get("Principled BSDF").inputs["Alpha"].is_linked
        diagnostic = material_issue(row, oid, available=local is not None and issue is None,
                                    has_alpha=alpha, detail=issue, archive=self.archives[0].filename)
        if diagnostic:
            self.diagnostics.append(diagnostic)
        self.rows.append({"objectId": oid, **row})
        return mat

    def mesh(self, oid, geometry):
        materials = [material("Unassigned", (.45, .48, .52, 1))[0]]
        indices = np.zeros(len(geometry.triangles), dtype=np.int32)
        rows = self.resolver.rows(oid, (section.material for section in geometry.sections))
        assigned = {row["material"]: index for index, row in enumerate(rows, 1)}
        materials.extend(self.create(oid, row) for row in rows)
        for section in geometry.sections:
            first = section.first_triangle
            indices[first:first + section.triangle_count] = assigned.get(section.material, 0)
        return mesh(f"UGC {oid}", geometry.vertices, geometry.triangles, geometry.triangle_uvs, materials, indices)

    def coverage(self):
        counts = material_counts([{"materials": self.rows}])
        return {**counts,
            "state": "partial" if self.diagnostics else "complete",
            "materials": len(self.rows),
            "textured": sum(bool(row["texture"]) and "image_issue" not in row for row in self.rows),
            "confirmed": sum(row["binding"] == "confirmed" for row in self.rows),
            "inferred": sum(row["binding"] == "name_similarity" for row in self.rows),
            "missing_bindings": sum(row["binding"] == "missing_binding" for row in self.rows),
            "image_issues": sum("image_issue" in row for row in self.rows),
        }

    def report(self, ids):
        bindings = self.resolver.binding_report(ids)
        return bindings, [*self.diagnostics, *unmatched_binding_diagnostics(bindings)]


def configure_cycles(scene, samples):
    scene.render.engine = "CYCLES"
    scene.cycles.samples = samples
    scene.cycles.use_denoising = False
    scene.world = bpy.data.worlds.new("Sky")
    scene.world.use_nodes = True
    scene.world.node_tree.nodes["Background"].inputs[0].default_value = (.37, .48, .64, 1)
    scene.world.node_tree.nodes["Background"].inputs[1].default_value = .45
    light = bpy.data.lights.new("Sun", "SUN")
    light.energy = 2.4
    sun = bpy.data.objects.new("Sun", light)
    scene.collection.objects.link(sun)
    sun.rotation_euler = (.66, -.57, -.2)


def overview_camera(bounds, view, aspect):
    span = np.ptp(bounds, axis=0)
    focus = Vector((bounds.min(axis=0) + bounds.max(axis=0)) / 2)
    largest = max(*span, 10)
    direction = {"iso": (.86, -1.2, .9), "top": (0, 0, 2.5), "side": (2.0, 0, .35)}
    offset = Vector(direction[view]) * largest
    rotation = (-offset).to_track_quat("-Z", "Y").to_matrix()
    screen_span = np.abs(np.asarray(rotation.transposed())) @ span
    pose = rotation.to_4x4()
    pose.translation = focus + offset
    return pose, 1.15 * max(screen_span[0], screen_span[1] * aspect, 10), max(10000, largest * 10)
