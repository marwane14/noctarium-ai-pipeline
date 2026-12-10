"""Rendu galerie + statistiques d'un .glb, exécuté par Blender en arrière-plan.

Usage :
    blender -b --factory-startup -P scripts/render_glb.py -- <fichier.glb> <dossier_sortie> [taille_px]

Produit dans <dossier_sortie> :
    front.png, three_quarter.png, side.png, top.png  (fond transparent)
    stats.json  (triangles, sommets, matériaux, textures, dimensions, pivot)

Les dimensions sont exprimées dans le repère Godot (Y vers le haut) :
largeur = X, hauteur = Y Godot (Z Blender), profondeur = Z Godot (Y Blender).
"""

import json
import math
import sys
from pathlib import Path

import bpy
from mathutils import Vector

VIEWS = {
    # nom : direction caméra -> objet (repère Blender, la face avant glTF regarde vers -Y)
    "three_quarter": Vector((0.85, -1.0, 0.55)),
    "front": Vector((0.0, -1.0, 0.12)),
    "side": Vector((1.0, 0.0, 0.12)),
    "top": Vector((0.0, -0.18, 1.0)),
}


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if len(argv) < 2:
        raise SystemExit("usage: render_glb.py -- <fichier.glb> <dossier_sortie> [taille_px]")
    size = int(argv[2]) if len(argv) > 2 else 640
    return Path(argv[0]).resolve(), Path(argv[1]).resolve(), size


def reset_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def mesh_objects():
    return [o for o in bpy.context.scene.objects if o.type == "MESH"]


def collect_stats(glb_path: Path) -> dict:
    depsgraph = bpy.context.evaluated_depsgraph_get()
    tris = verts = 0
    materials = set()
    images = {}
    lo = Vector((math.inf, math.inf, math.inf))
    hi = Vector((-math.inf, -math.inf, -math.inf))
    meshes = mesh_objects()
    for obj in meshes:
        ev = obj.evaluated_get(depsgraph)
        me = ev.to_mesh()
        try:
            verts += len(me.vertices)
            tris += sum(len(p.vertices) - 2 for p in me.polygons)
            for v in me.vertices:
                w = obj.matrix_world @ v.co
                lo = Vector((min(lo.x, w.x), min(lo.y, w.y), min(lo.z, w.z)))
                hi = Vector((max(hi.x, w.x), max(hi.y, w.y), max(hi.z, w.z)))
        finally:
            ev.to_mesh_clear()
        for slot in obj.material_slots:
            mat = slot.material
            if not mat:
                continue
            materials.add(mat.name)
            if mat.node_tree:
                for node in mat.node_tree.nodes:
                    img = getattr(node, "image", None)
                    if node.type == "TEX_IMAGE" and img:
                        images[img.name] = [int(img.size[0]), int(img.size[1])]

    if not meshes or math.isinf(lo.x):
        lo = hi = Vector((0.0, 0.0, 0.0))
    size = hi - lo
    center = (hi + lo) / 2
    max_tex = max((max(s) for s in images.values()), default=0)
    return {
        "file": glb_path.name,
        "size_bytes": glb_path.stat().st_size,
        "objects": len(meshes),
        "triangles": int(tris),
        "vertices": int(verts),
        "materials": sorted(materials),
        "textures": images,
        "max_texture_px": int(max_tex),
        "dimensions_m": {
            "width": round(size.x, 4),
            "height": round(size.z, 4),
            "depth": round(size.y, 4),
        },
        # Décalage du pivot : 0 = objet posé au sol et centré sur l'origine
        "pivot": {
            "floor_offset_m": round(lo.z, 4),
            "center_offset_m": round(math.hypot(center.x, center.y), 4),
        },
        "_bbox": [list(lo), list(hi)],
    }


def setup_render(size: int):
    scene = bpy.context.scene
    for engine in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
        try:
            scene.render.engine = engine
            break
        except TypeError:
            continue
    try:
        scene.eevee.taa_render_samples = 24
    except AttributeError:
        pass
    scene.render.resolution_x = size
    scene.render.resolution_y = size
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"

    world = bpy.data.worlds.new("GalleryWorld")
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    bg.inputs["Color"].default_value = (0.32, 0.34, 0.40, 1.0)
    bg.inputs["Strength"].default_value = 0.9
    scene.world = world

    for name, energy, rot in (
        ("Key", 3.2, (math.radians(50), 0.0, math.radians(35))),
        ("Rim", 1.6, (math.radians(65), 0.0, math.radians(200))),
    ):
        light = bpy.data.lights.new(name, "SUN")
        light.energy = energy
        light.angle = math.radians(8)
        obj = bpy.data.objects.new(name, light)
        obj.rotation_euler = rot
        scene.collection.objects.link(obj)


def render_views(stats: dict, out_dir: Path):
    scene = bpy.context.scene
    lo, hi = (Vector(v) for v in stats.pop("_bbox"))
    center = (lo + hi) / 2
    radius = max((hi - lo).length / 2, 0.01)

    cam_data = bpy.data.cameras.new("GalleryCam")
    cam_data.lens = 50
    cam_data.clip_start = radius * 0.01
    cam_data.clip_end = radius * 100
    cam = bpy.data.objects.new("GalleryCam", cam_data)
    scene.collection.objects.link(cam)
    scene.camera = cam

    half_fov = cam_data.angle / 2
    distance = radius / math.sin(half_fov) * 0.92
    rendered = []
    for name, direction in VIEWS.items():
        d = direction.normalized()
        cam.location = center + d * distance
        cam.rotation_euler = (-d).to_track_quat("-Z", "Y").to_euler()
        scene.render.filepath = str(out_dir / f"{name}.png")
        bpy.ops.render.render(write_still=True)
        rendered.append(name)
    stats["views"] = rendered


def main():
    glb_path, out_dir, size = parse_args()
    out_dir.mkdir(parents=True, exist_ok=True)
    reset_scene()
    bpy.ops.import_scene.gltf(filepath=str(glb_path))
    stats = collect_stats(glb_path)
    setup_render(size)
    render_views(stats, out_dir)
    (out_dir / "stats.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")
    print("GALLERY_STATS " + json.dumps(stats))


main()
