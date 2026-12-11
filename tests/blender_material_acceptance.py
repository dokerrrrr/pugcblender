"""Run with blender -b --python-exit-code 1 --python tests/blender_material_acceptance.py."""
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pugc_toolkit.blender_render import GameMaterials, material


def png(channels):
    def chunk(kind, data):
        payload = kind + data
        return struct.pack(">I", len(data)) + payload + struct.pack(">I", zlib.crc32(payload))

    color_type = 2 if len(channels) == 6 else 6
    header = struct.pack(">IIBBBBB", 2, 2, 8, color_type, 0, 0, 0)
    scanlines = (b"\0" + bytes(channels)) * 2
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b"")


def linked(mat):
    return mat.node_tree.nodes["Principled BSDF"].inputs["Alpha"].is_linked


def main():
    name = "TslGame/Content/Blueprints/Mod/Object/ProxyAssets/Material/MI_Baltic_Gantry_Crane01_Proxy"
    with TemporaryDirectory() as temporary:
        work = Path(temporary)
        rgb, rgba = work / "color.png", work / "cutout.png"
        rgb.write_bytes(png([170, 110, 50, 170, 110, 50]))
        rgba.write_bytes(png([170, 110, 50, 0, 170, 110, 50, 255]))
        neutral = (.45, .48, .52, 1)
        assert linked(material("embedded", neutral, rgba, alpha_test=.5)[0])
        assert linked(material("separate", neutral, rgb, alpha_test=.5, alpha_mask=rgba)[0])
        assert not linked(material("missing", neutral, rgb, alpha_test=.5)[0])

        source = work / "textures.zip"
        with ZipFile(source, "w") as archive:
            archive.writestr("TslGame/Content/Assets/World/Baltic/Props/Common/Textures/T_Baltic_Gantry_Crane01_A.webp",
                             rgb.read_bytes())
        with ZipFile(source) as archive:
            renderer = GameMaterials(archive, None, work)
            row, = renderer.resolver.rows(10074, [name])
            assert row["binding"] == "source_alias"
            runtime = renderer.create(10074, row)
            assert runtime.node_tree.nodes["Principled BSDF"].inputs["Base Color"].is_linked
            assert renderer.coverage()["state"] == "complete"
    print("Native material resolution and Blender embedded/separate alpha cutouts passed")


if __name__ == "__main__":
    main()
