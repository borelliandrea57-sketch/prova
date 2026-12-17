# -*- coding: utf-8 -*-
"""BG3 Complete Character Exporter 0.9
Builds one textured GLB per appearance group from a BG3 Universal Export package.
Requires the companion BG3_Universal_Exporter_072.py, Divine.exe, BG3 Data/Mods and Blender.
"""
from __future__ import annotations
import collections, hashlib, importlib.util, json, os, pathlib, re, shutil, struct, subprocess, sys, tempfile, traceback, zipfile
from tkinter import Tk, filedialog, messagebox

VERSION = "0.9.0"
MAP_SUFFIXES = {"bm", "nm", "normal", "pm", "msk", "clea", "hmvy"}
HASH_PREFIX = re.compile(r"^[0-9a-f]{10}_", re.I)


def say(s):
    print(s, flush=True)


def ensure_module(module_name, pip_name=None):
    try:
        __import__(module_name)
    except Exception:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--user", pip_name or module_name])
        __import__(module_name)


def load_core(folder):
    path = folder / "BG3_Universal_Exporter_072.py"
    if not path.is_file():
        raise FileNotFoundError("Manca BG3_Universal_Exporter_072.py accanto al programma.")
    spec = importlib.util.spec_from_file_location("bg3core", str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def clean_stem(p):
    s = pathlib.Path(p).stem.casefold()
    s = HASH_PREFIX.sub("", s)
    return s


def aliases_for_model(core, model_path):
    stem = pathlib.PurePosixPath(model_path).stem.casefold()
    aliases = set(core.model_aliases(model_path))
    # Elven male heads and bodies can point to shared human GR2 assets/material sets.
    for race_prefix, shared_prefix in (("elf_m_", "hum_m_"), ("elf_f_", "hum_f_"),
                                       ("tif_f_", "tif_"), ("tif_m_", "tif_")):
        if stem.startswith(race_prefix):
            aliases.add((shared_prefix + stem[len(race_prefix):]).casefold())
    # Some shared hair/face assets are named without the race prefix.
    if stem.startswith("elf_m_nkd_"):
        aliases.add(stem.replace("elf_m_nkd_", "hum_m_nkd_", 1))

    # Hair GR2 files and their DDS sets do not always use the same word order.
    # Example: HAIR_HUM_F_Gnome_* can use HUM_F_HAIR_Gnome_* texture names.
    hair_prefixes = (
        ("hair_hum_f_", ("hum_f_hair_", "hum_f_")),
        ("hair_hum_m_", ("hum_m_hair_", "hum_m_")),
        ("hair_tif_f_", ("tif_f_hair_", "tif_hair_", "tif_f_")),
        ("hair_tif_m_", ("tif_m_hair_", "tif_hair_", "tif_m_")),
        ("hair_elf_f_", ("elf_f_hair_", "elf_hair_", "elf_f_")),
        ("hair_elf_m_", ("elf_m_hair_", "elf_hair_", "elf_m_")),
        ("hair_dro_f_", ("dro_f_hair_", "dro_hair_", "dro_f_")),
        ("hair_dro_m_", ("dro_m_hair_", "dro_hair_", "dro_m_")),
    )
    for source_prefix, target_prefixes in hair_prefixes:
        if stem.startswith(source_prefix):
            suffix = stem[len(source_prefix):]
            for target_prefix in target_prefixes:
                aliases.add(target_prefix + suffix)
    return sorted(aliases, key=len, reverse=True)


def parse_texture_sets(texture_files):
    sets = collections.defaultdict(dict)
    for p in texture_files:
        stem = clean_stem(p)
        if "_" not in stem:
            continue
        base, suffix = stem.rsplit("_", 1)
        if suffix in MAP_SUFFIXES:
            old = sets[base].get(suffix)
            if old is None or pathlib.Path(p).stat().st_size > pathlib.Path(old).stat().st_size:
                sets[base][suffix] = str(p)
    return sets


def match_texture_set(core, model_path, texture_sets):
    aliases = aliases_for_model(core, model_path)
    best = None
    best_score = -1
    for base, maps in texture_sets.items():
        for alias in aliases:
            if base == alias:
                score = 100000 + len(alias) * 10 + len(maps)
            elif base.startswith(alias + "_"):
                # Avoid corpse variants when an exact non-corpse set exists.
                score = 1000 + len(alias) * 10 + len(maps)
                if "corpse" in base:
                    score -= 500
            else:
                continue
            if score > best_score:
                best, best_score = (base, maps), score
    return best if best_score >= 0 else (None, {})


def body_catalog_as_dict(summary, core):
    out = {}
    for bank, items in summary.items():
        records = {}
        for item in items:
            src = item.get("source_file", "")
            if src:
                records[core.norm_asset(src)] = item
        out[bank] = records
    return out


def walk_resource_tree(tree):
    if not isinstance(tree, dict):
        return
    yield tree
    for child in tree.get("children", []):
        yield from walk_resource_tree(child)


def parse_vector_value(value):
    if value is None:
        return None
    try:
        values = [float(x) for x in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", str(value))]
        return values[:3] if len(values) >= 3 else None
    except Exception:
        return None


def extract_material_preset_parameters(resources):
    """Read only active Vector3 material-preset entries, not disabled shader defaults."""
    parameters = {}
    for resource in resources or []:
        root = resource.get("tree", {})
        pending = [root]
        while pending:
            node = pending.pop()
            if not isinstance(node, dict):
                continue
            node_id = str(node.get("id", "")).casefold()
            attrs = node.get("attributes", {})

            # A MaterialPresetResource can also contain nested per-material
            # overrides. Those are not the character-creation colour swatches.
            if node_id in {"materials", "materialoverrides", "realmaterialoverrides"}:
                continue

            if node_id == "vector3parameters":
                enabled = str(attrs.get("Enabled", "")).casefold()
                name = attrs.get("Parameter") or attrs.get("ParameterName") or ""
                value = parse_vector_value(attrs.get("Value") or attrs.get("BaseValue"))
                if enabled in {"true", "1"} and name and value:
                    parameters[str(name)] = value

            pending.extend(reversed(node.get("children", [])))
    return parameters


def first_color_parameter(parameters, names):
    lowered = {str(k).casefold(): v for k, v in parameters.items()}
    for name in names:
        value = lowered.get(name.casefold())
        if value and len(value) >= 3:
            return [max(0.0, min(1.0, float(x))) for x in value[:3]]
    return None


def appearance_colors_for_component(component_index, resource_data):
    preset_map = resource_data.get("appearance_preset_matches", {})
    refs = preset_map.get(str(component_index), [])
    grouped = collections.defaultdict(dict)
    for ref in refs:
        group_name = str(ref.get("group_name", "")).casefold()
        params = extract_material_preset_parameters(ref.get("resources", []))
        if not params:
            continue
        if "hair" in group_name or "beard" in group_name:
            grouped["hair"].update(params)
        elif "skin" in group_name:
            grouped["skin"].update(params)
        elif "eye" in group_name:
            grouped["eyes"].update(params)
        elif "horn" in group_name:
            grouped["horns"].update(params)

    colors = {}
    colors["skin"] = first_color_parameter(grouped["skin"], ("Skin_Color", "SkinColor", "Color_01"))
    # Skin presets also define the colour used by non-skin regions such as
    # horns and nails through the NonSkinColor vector.
    colors["horns"] = first_color_parameter(grouped["skin"], ("NonSkinColor",)) or colors.get("horns")
    colors["hair"] = first_color_parameter(grouped["hair"], ("Hair_Color", "HairColor", "Color_01"))
    colors["hair_highlight"] = first_color_parameter(grouped["hair"], ("Highlight_Color", "Hair_Highlight_Color"))
    colors["hair_grey"] = first_color_parameter(grouped["hair"], ("Hair_Graying_Color", "Hair_Gray_Color"))
    colors["beard"] = first_color_parameter(grouped["hair"], ("Beard_Color",))
    colors["eyelashes"] = first_color_parameter(grouped["hair"], ("Eyelashes_Color", "Eyelash_Color"))
    colors["eyes"] = first_color_parameter(grouped["eyes"], ("Eye_Color", "Eyes_Color", "Color_01"))
    colors["horns"] = (
        first_color_parameter(grouped["horns"], ("Horn_Color", "Color_01"))
        or first_color_parameter(grouped["skin"], ("NonSkinColor",))
    )
    colors["horns_tip"] = first_color_parameter(grouped["horns"], ("Horn_Tip_Color", "HornTip_Color", "Color_02"))
    return colors


def character_model_plan(core, manifest, resource_data):
    resource_matches = resource_data.get("resource_matches", {})
    body_catalog = body_catalog_as_dict(resource_data.get("body_catalog_summary", {}), core)
    groups = []
    all_paths = []
    for comp in manifest:
        visuals = comp.get("matched_visuals", [])
        appearance_colors = appearance_colors_for_component(comp.get("component_index"), resource_data)
        # Adapt the manifest to the body resolver used by 0.7.2.
        comp_for_body = {"matched_visual_definitions": [
            {"definition": {"attributes": v.get("definition", {})}} for v in visuals
        ]}
        candidates = core.choose_body_candidates(comp_for_body, body_catalog, resource_matches)
        if not candidates:
            raise RuntimeError(f"Non trovo un corpo base per il gruppo estetico {comp.get('component_index')}.")
        top = candidates[0]
        second = candidates[1]["score"] if len(candidates) > 1 else -1
        if top.get("slot", "").casefold() != "nakedbody" or top["score"] <= second:
            raise RuntimeError(
                f"Il corpo del gruppo {comp.get('component_index')} non è univoco. "
                f"Candidato migliore: {top.get('name')} ({top.get('score')}); secondo punteggio: {second}."
            )

        instances = []
        for visual in visuals:
            definition = visual.get("definition", {})
            slot = definition.get("SlotName", "Unknown")
            bone_name = definition.get("BoneName") or ""
            for rm in visual.get("resource_matches", []):
                attrs = rm.get("attributes", {})
                src = attrs.get("SourceFile", "")
                if not src or not src.casefold().endswith(".gr2"):
                    continue
                if core.is_pose_animation_asset(src):
                    continue
                name = attrs.get("Name") or pathlib.PurePosixPath(src).stem
                kind = kind_for_model(src, slot)
                instances.append({
                    "source_path": src,
                    "name": name,
                    "slot": slot,
                    "bone_name": bone_name,
                    "kind": kind,
                    "resource_bank": rm.get("bank", ""),
                    "appearance_colors": appearance_colors,
                })
                if kind == "hair" and appearance_colors.get("hair"):
                    instances[-1]["color_override"] = appearance_colors["hair"]
                elif kind == "horn" and appearance_colors.get("horns"):
                    instances[-1]["color_override"] = appearance_colors["horns"]
                elif kind == "skin" and appearance_colors.get("skin"):
                    instances[-1]["color_override"] = appearance_colors["skin"]
        # Add the complete NakedBody mesh resolved from the resource-bank catalog.
        body_src = top["source_file"]
        instances.append({
            "source_path": body_src,
            "name": top.get("name") or pathlib.PurePosixPath(body_src).stem,
            "slot": "NakedBody",
            "bone_name": "",
            "kind": "skin",
            "resource_bank": top.get("bank", ""),
            "is_base_body": True,
            "body_resolution": top,
            "appearance_colors": appearance_colors,
        })
        if appearance_colors.get("skin"):
            instances[-1]["color_override"] = appearance_colors["skin"]

        # Keep duplicate piercing instances if they use different attachment bones.
        unique = {}
        for item in instances:
            key = (core.norm_asset(item["source_path"]), item.get("bone_name", ""), item.get("slot", ""))
            unique.setdefault(key, item)
        instances = list(unique.values())
        for item in instances:
            all_paths.append(item["source_path"])

        head = next((x["source_path"] for x in instances if x.get("slot", "").casefold() == "head"), "")
        if not head:
            head = next((x["source_path"] for x in instances if "_head_" in x["source_path"].casefold()), "")
        stem = pathlib.PurePosixPath(head or body_src).stem.casefold()
        if stem.startswith("tif_f_"):
            label = "Tiefling_F"
        elif stem.startswith("elf_m_"):
            label = "Elf_M"
        elif stem.startswith("hum_m_"):
            label = "Human_M"
        elif stem.startswith("hum_f_"):
            label = "Human_F"
        else:
            label = stem
        group_name = safe_name(f"Personaggio_{int(comp.get('component_index', len(groups)+1)):02d}_{label}")
        groups.append({
            "component_index": comp.get("component_index"),
            "name": group_name,
            "head_source": head,
            "body_source": body_src,
            "body_resolution": top,
            "appearance_colors": appearance_colors,
            "models": instances,
        })
    # Preserve order but deduplicate extraction paths.
    dedup = {}
    for p in all_paths:
        dedup.setdefault(core.norm_asset(p), p)
    return groups, list(dedup.values())


def kind_for_model(path, slot):
    n = pathlib.PurePosixPath(path).stem.casefold()
    s = (slot or "").casefold()
    if s in {"nakedbody", "head", "private parts", "beard"} or any(x in n for x in ("_head_", "_body_", "genital")):
        return "skin"
    if s == "hair" or "hair_" in n or n.startswith("hair"):
        return "hair"
    if s == "horns" or "horn" in n:
        return "horn"
    if s == "piercing" or n.startswith("prc_") or "ring_" in n or "stud_" in n:
        return "metal"
    return "standard"


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(s)).strip("_")[:90] or "Personaggio"


def valid_glb(path):
    try:
        with open(path, "rb") as f:
            h = f.read(12)
        return h[:4] == b"glTF" and int.from_bytes(h[4:8], "little") == 2 and int.from_bytes(h[8:12], "little") == pathlib.Path(path).stat().st_size
    except Exception:
        return False




def inspect_glb(path):
    p = pathlib.Path(path)
    with p.open("rb") as f:
        header = f.read(12)
        if len(header) != 12 or header[:4] != b"glTF":
            raise RuntimeError("File GLB non valido: " + p.name)
        total = struct.unpack_from("<I", header, 8)[0]
        offset = 12
        document = None
        while offset + 8 <= total:
            chunk_len, chunk_type = struct.unpack("<II", f.read(8))
            chunk = f.read(chunk_len)
            offset += 8 + chunk_len
            if chunk_type == 0x4E4F534A:
                document = json.loads(chunk.decode("utf-8"))
                break
        if document is None:
            raise RuntimeError("Il GLB non contiene il documento JSON: " + p.name)
    return {
        "meshes": len(document.get("meshes", [])),
        "skins": len(document.get("skins", [])),
        "images": len(document.get("images", [])),
        "materials": len(document.get("materials", [])),
    }


def convert_gr2(core, divine, extracted, out_path, log_lines):
    src = pathlib.Path(extracted["extracted_path"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rc, _ = core.run_divine(
        divine,
        ["--loglevel", "all", "-g", "bg3", "-s", str(src), "-d", str(out_path), "-i", "gr2", "-o", "glb", "-a", "convert-model", "-e", "flip-uvs"],
        f"Conversione corpo/modello {src.name}", log_lines, allow_nonzero=True, timeout=300,
    )
    if rc != 0 or not valid_glb(out_path):
        raise RuntimeError(f"Non riesco a convertire {src.name} in GLB (codice {rc}).")
    return out_path


def prepare_texture_images(texture_sets, model_records, png_dir, group_skin_tints):
    from PIL import Image, ImageChops, ImageStat
    png_dir.mkdir(parents=True, exist_ok=True)
    cache = {}
    for group in model_records:
        for model in group["models"]:
            tex_base, maps = model.get("texture_set_base"), model.get("texture_maps", {})
            tint = tuple(model.get("color_override") or group_skin_tints.get(model["kind"], (0.62, 0.62, 0.62)))
            if not maps:
                model["png_maps"] = {
                    "fallback_color": list(tint),
                    "texture_set": tex_base or "",
                    "appearance_colors": model.get("appearance_colors", {}),
                }
                continue
            appearance_colors = model.get("appearance_colors", {}) or {}
            appearance_key = tuple(sorted(
                (k, tuple(v) if isinstance(v, (list, tuple)) else v)
                for k, v in appearance_colors.items()
            ))
            key = (tuple(sorted(maps.items())), model["kind"], tint, appearance_key)
            if key in cache:
                model["png_maps"] = cache[key]
                continue
            out = {
                "fallback_color": list(tint),
                "texture_set": tex_base or "",
                "appearance_colors": model.get("appearance_colors", {}),
            }
            # Base map: BG3 BM is frequently a grayscale mask, so tint it for a usable PBR albedo.
            if maps.get("bm"):
                src = maps["bm"]
                im = Image.open(src).convert("RGBA")
                rgb = im.convert("RGB")
                st = ImageStat.Stat(rgb)
                gray = max(st.mean) - min(st.mean) < 4 and max(st.stddev) - min(st.stddev) < 4
                # Character-creation presets are shader tints in BG3. Apply
                # them even when the BM contains some baked colour; otherwise
                # the extracted white/neutral hair and horn material wins.
                has_saved_tint = bool(model.get("color_override"))
                if model["kind"] in {"skin", "hair", "horn"} and (gray or has_saved_tint):
                    r, g, b, a = im.split()
                    rr = r.point(lambda v: max(0, min(255, int(v * tint[0]))))
                    gg = g.point(lambda v: max(0, min(255, int(v * tint[1]))))
                    bb = b.point(lambda v: max(0, min(255, int(v * tint[2]))))
                    im = Image.merge("RGBA", (rr, gg, bb, a))
                dest = png_dir / (safe_name(pathlib.Path(src).stem) + f"_{model['kind']}_basecolor.png")
                im.save(dest, format="PNG", compress_level=1)
                out["basecolor"] = str(dest)
            # BG3 normal: X is packed in alpha, Y/Z in G/B.
            normal_src = maps.get("nm") or maps.get("normal")
            if normal_src:
                im = Image.open(normal_src).convert("RGBA")
                r, g, b, a = im.split()
                dest = png_dir / (safe_name(pathlib.Path(normal_src).stem) + "_normal.png")
                Image.merge("RGB", (a, g, b)).save(dest, format="PNG", compress_level=1)
                out["normal"] = str(dest)
            # BG3 PM: R=metallic, G=roughness, B=AO. glTF uses B=metallic, G=roughness.
            if maps.get("pm"):
                im = Image.open(maps["pm"]).convert("RGBA")
                r, g, b, a = im.split()
                zero = Image.new("L", im.size, 0)
                dest = png_dir / (safe_name(pathlib.Path(maps["pm"]).stem) + "_metalrough.png")
                Image.merge("RGBA", (zero, g, r, a)).save(dest, format="PNG", compress_level=1)
                ao = png_dir / (safe_name(pathlib.Path(maps["pm"]).stem) + "_ao.png")
                b.save(ao, format="PNG", compress_level=1)
                out["metalrough"] = str(dest)
                out["ao"] = str(ao)
            # Skin detail maps are not ordinary albedo maps. Keep their RGBA
            # channels intact so Blender can reconstruct pores, brows, lips,
            # freckles, pigmentation and other face/body details.
            for suffix in ("clea", "hmvy", "msk"):
                src = maps.get(suffix)
                if src:
                    im = Image.open(src).convert("RGBA")
                    dest = png_dir / (safe_name(pathlib.Path(src).stem) + f"_{suffix}.png")
                    im.save(dest, format="PNG", compress_level=1)
                    out[suffix] = str(dest)

            model["png_maps"] = out
            cache[key] = out


def build_blender_script(path):
    code = r'''# -*- coding: utf-8 -*-
import bpy, json, pathlib, re, sys, traceback
from mathutils import Matrix


def args_after_double_dash():
    a = sys.argv
    if "--" not in a: raise RuntimeError("Argomenti Blender mancanti")
    i = a.index("--")
    return a[i+1:]


def clear_scene():
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    for datablocks in (bpy.data.meshes, bpy.data.curves, bpy.data.cameras, bpy.data.lights, bpy.data.armatures):
        pass


def image_node(nodes, filepath, label, non_color=False, location=(-700, 300)):
    if not filepath or not pathlib.Path(filepath).is_file(): return None
    img = bpy.data.images.load(filepath, check_existing=True)
    img.filepath = filepath
    tex = nodes.new("ShaderNodeTexImage")
    tex.image = img
    tex.label = label
    tex.name = label
    tex.location = location
    if non_color:
        try: tex.image.colorspace_settings.name = "Non-Color"
        except Exception: pass
    return tex


def create_material(name, kind, png_maps):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    fallback = png_maps.get("fallback_color")
    appearance_colors = png_maps.get("appearance_colors", {}) or {}
    if fallback and len(fallback) >= 3:
        mat.diffuse_color = (float(fallback[0]), float(fallback[1]), float(fallback[2]), 1.0)
    else:
        mat.diffuse_color = (0.62, 0.42, 0.36, 1.0) if kind == "skin" else (0.15, 0.08, 0.05, 1.0)
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    bsdf = nodes.get("Principled BSDF")
    if bsdf is None:
        bsdf = nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (0, 100)
    out = nodes.get("Material Output")
    if out is None: out = nodes.new("ShaderNodeOutputMaterial")
    out.location = (300, 100)
    if not any(l.from_node == bsdf and l.to_node == out for l in links):
        links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    if fallback and len(fallback) >= 3:
        bsdf.inputs["Base Color"].default_value = (float(fallback[0]), float(fallback[1]), float(fallback[2]), 1.0)
    if kind == "skin":
        bsdf.inputs["Roughness"].default_value = 0.58
        if "Subsurface Weight" in bsdf.inputs: bsdf.inputs["Subsurface Weight"].default_value = 0.045
        elif "Subsurface" in bsdf.inputs: bsdf.inputs["Subsurface"].default_value = 0.045
    elif kind == "hair":
        bsdf.inputs["Roughness"].default_value = 0.72
    elif kind == "horn":
        bsdf.inputs["Roughness"].default_value = 0.52
    elif kind == "metal":
        bsdf.inputs["Metallic"].default_value = 0.78
        bsdf.inputs["Roughness"].default_value = 0.28
        bsdf.inputs["Base Color"].default_value = (0.58, 0.60, 0.64, 1.0)
    else:
        bsdf.inputs["Roughness"].default_value = 0.62

    bm = image_node(nodes, png_maps.get("basecolor"), "BG3 BM - Base Color", False, (-1100, 420))
    base_color_output = bm.outputs["Color"] if bm else None

    # Load the face/body-specific maps. BG3 stores many details outside BM:
    # CLEA = pores/brows/lips/AO; HMVY = skin tint/freckles/veins; MSK = pigmentation.
    clea = image_node(nodes, png_maps.get("clea"), "BG3 CLEA - Face Details", True, (-1100, 80))
    hmvy = image_node(nodes, png_maps.get("hmvy"), "BG3 HMVY - Skin Pigments", True, (-1100, -180))
    msk = image_node(nodes, png_maps.get("msk"), "BG3 MSK - Skin Masks", True, (-1100, -440))

    def channel(image_tex, channel_name):
        if image_tex is None:
            return None
        separate = nodes.new("ShaderNodeSeparateColor")
        separate.mode = "RGB"
        links.new(image_tex.outputs["Color"], separate.inputs["Color"])
        return separate.outputs[channel_name]

    def tint_layer(source_socket, mask_socket, color, strength, label):
        if source_socket is None or mask_socket is None:
            return source_socket
        scaled = nodes.new("ShaderNodeMath")
        scaled.operation = "MULTIPLY"
        scaled.inputs[1].default_value = strength
        scaled.label = label + " strength"
        links.new(mask_socket, scaled.inputs[0])
        mix = nodes.new("ShaderNodeMixRGB")
        mix.blend_type = "MIX"
        mix.label = label
        links.new(scaled.outputs[0], mix.inputs["Fac"])
        links.new(source_socket, mix.inputs["Color1"])
        mix.inputs["Color2"].default_value = (*color, 1.0)
        return mix.outputs["Color"]

    # Approximate the proprietary BG3 skin shader with the documented channels.
    # The original game applies these procedurally; low blend strengths avoid
    # turning the masks into painted-on blocks in a standard glTF viewer.
    if kind in {"skin", "standard"} and base_color_output is not None:
        if hmvy:
            base_color_output = tint_layer(base_color_output, channel(hmvy, "Red"),
                                           (0.48, 0.16, 0.12), 0.10, "HMVY hemoglobin")
            base_color_output = tint_layer(base_color_output, channel(hmvy, "Green"),
                                           (0.24, 0.12, 0.08), 0.10, "HMVY melanin/freckles")
            base_color_output = tint_layer(base_color_output, channel(hmvy, "Blue"),
                                           (0.28, 0.34, 0.42), 0.045, "HMVY veins")
            base_color_output = tint_layer(base_color_output, hmvy.outputs["Alpha"],
                                           (0.46, 0.37, 0.22), 0.035, "HMVY yellowing")
        if clea:
            base_color_output = tint_layer(base_color_output, channel(clea, "Green"),
                                           (0.12, 0.055, 0.035), 0.65, "CLEA eyebrows")
            base_color_output = tint_layer(base_color_output, channel(clea, "Blue"),
                                           (0.42, 0.12, 0.13), 0.48, "CLEA lips")
        if msk:
            # Green stores pigmentation intensity (lighter = less pigment).
            inverse_pigment = nodes.new("ShaderNodeMath")
            inverse_pigment.operation = "SUBTRACT"
            inverse_pigment.inputs[0].default_value = 1.0
            links.new(channel(msk, "Green"), inverse_pigment.inputs[1])
            base_color_output = tint_layer(base_color_output, inverse_pigment.outputs[0],
                                           (0.25, 0.12, 0.085), 0.075, "MSK pigmentation")
            base_color_output = tint_layer(base_color_output, channel(msk, "Red"),
                                           (0.42, 0.28, 0.20), 0.12, "MSK non-skin/keratin")
            base_color_output = tint_layer(base_color_output, channel(msk, "Blue"),
                                           (0.30, 0.11, 0.12), 0.18, "MSK tear/lip lines")

    if base_color_output is not None:
        # PM blue is ambient occlusion; keep the creases and contact shading.
        ao = image_node(nodes, png_maps.get("ao"), "BG3 PM - Ambient Occlusion", True, (-600, 700))
        if ao:
            multiply = nodes.new("ShaderNodeMixRGB")
            multiply.blend_type = "MULTIPLY"
            multiply.inputs["Fac"].default_value = 0.32
            multiply.label = "BG3 physical-map ambient occlusion"
            links.new(base_color_output, multiply.inputs["Color1"])
            links.new(ao.outputs["Color"], multiply.inputs["Color2"])
            base_color_output = multiply.outputs["Color"]

        # CLEA alpha is the face/body ambient-occlusion channel.
        if clea and kind in {"skin", "standard"}:
            combine_ao = nodes.new("ShaderNodeCombineColor")
            combine_ao.mode = "RGB"
            for socket_name in ("Red", "Green", "Blue"):
                links.new(clea.outputs["Alpha"], combine_ao.inputs[socket_name])
            clea_ao_mix = nodes.new("ShaderNodeMixRGB")
            clea_ao_mix.blend_type = "MULTIPLY"
            clea_ao_mix.inputs["Fac"].default_value = 0.22
            clea_ao_mix.label = "BG3 CLEA ambient occlusion"
            links.new(base_color_output, clea_ao_mix.inputs["Color1"])
            links.new(combine_ao.outputs["Color"], clea_ao_mix.inputs["Color2"])
            base_color_output = clea_ao_mix.outputs["Color"]

        # BG3 hair presets expose a separate highlight tint. Use the brighter
        # regions of the BM as a restrained mask rather than tinting every strand.
        highlight = appearance_colors.get("hair_highlight")
        if kind == "hair" and bm and isinstance(highlight, (list, tuple)) and len(highlight) >= 3:
            bw = nodes.new("ShaderNodeRGBToBW")
            links.new(bm.outputs["Color"], bw.inputs["Color"])
            ramp = nodes.new("ShaderNodeMapRange")
            ramp.inputs["From Min"].default_value = 0.58
            ramp.inputs["From Max"].default_value = 0.92
            ramp.inputs["To Min"].default_value = 0.0
            ramp.inputs["To Max"].default_value = 1.0
            ramp.clamp = True
            links.new(bw.outputs["Val"], ramp.inputs["Value"])
            base_color_output = tint_layer(base_color_output, ramp.outputs["Result"],
                                           tuple(highlight[:3]), 0.28, "Hair highlight preset")
        links.new(base_color_output, bsdf.inputs["Base Color"])

    nm = image_node(nodes, png_maps.get("normal"), "BG3 NM - Normal", True, (-800, 40))
    normal_output = None
    if nm:
        normal = nodes.new("ShaderNodeNormalMap"); normal.location = (-250, 20)
        normal.inputs["Strength"].default_value = 0.85
        links.new(nm.outputs["Color"], normal.inputs["Color"])
        normal_output = normal.outputs["Normal"]

    # CLEA red contains pores/cavities; layer it over the normal map as subtle relief.
    if clea:
        clea_red = channel(clea, "Red")
        bump = nodes.new("ShaderNodeBump")
        bump.location = (-80, -40)
        bump.inputs["Strength"].default_value = 0.12
        bump.inputs["Distance"].default_value = 0.012
        if normal_output is not None:
            links.new(normal_output, bump.inputs["Normal"])
        links.new(clea_red, bump.inputs["Height"])
        normal_output = bump.outputs["Normal"]
    if normal_output is not None:
        links.new(normal_output, bsdf.inputs["Normal"])

    mr = image_node(nodes, png_maps.get("metalrough"), "BG3 PM - Metallic Roughness", True, (-800, -300))
    if mr:
        try:
            sep = nodes.new("ShaderNodeSeparateColor")
            sep.mode = "RGB"
            links.new(mr.outputs["Color"], sep.inputs["Color"])
            blue_out, green_out = sep.outputs["Blue"], sep.outputs["Green"]
        except Exception:
            sep = nodes.new("ShaderNodeSeparateRGB")
            links.new(mr.outputs["Color"], sep.inputs["Image"])
            blue_out, green_out = sep.outputs["B"], sep.outputs["G"]
        sep.location = (-500, -300)
        links.new(blue_out, bsdf.inputs["Metallic"])
        links.new(green_out, bsdf.inputs["Roughness"])
    appearance_colors = png_maps.get("appearance_colors", {}) or {}
    for key in ("eyes", "beard", "eyelashes", "hair_highlight", "hair_grey", "horns_tip"):
        value = appearance_colors.get(key)
        if isinstance(value, (list, tuple)) and len(value) >= 3:
            mat["BG3_" + key] = [float(value[0]), float(value[1]), float(value[2])]
    mat["BG3_kind"] = kind
    mat["BG3_texture_set"] = png_maps.get("texture_set", "")
    return mat


def special_material(name, color, roughness, metallic=0.0):
    mat = bpy.data.materials.new(name); mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    bsdf.inputs["Base Color"].default_value = (*color, 1.0)
    bsdf.inputs["Roughness"].default_value = roughness
    bsdf.inputs["Metallic"].default_value = metallic
    return mat


def material_has_basecolor_image(mat):
    """Return True only when an image texture actually feeds a Principled Base Color."""
    if mat is None or not getattr(mat, "use_nodes", False) or mat.node_tree is None:
        return False

    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    principled_nodes = [n for n in nodes if n.type == "BSDF_PRINCIPLED"]
    for principled in principled_nodes:
        socket = principled.inputs.get("Base Color")
        if socket is None:
            continue
        pending = [link.from_node for link in links if link.to_node == principled and link.to_socket == socket]
        visited = set()
        while pending:
            node = pending.pop()
            if node in visited:
                continue
            visited.add(node)
            if node.type == "TEX_IMAGE" and getattr(node, "image", None) is not None:
                return True
            for input_socket in node.inputs:
                pending.extend(link.from_node for link in links if link.to_node == node and link.to_socket == input_socket)
    return False


def assign_mesh_material(obj, main_mat, model_name):
    # GR2 conversions often create placeholder materials named Dummy. Those
    # placeholders can have a green/white diffuse color but no usable albedo.
    # Keep genuine imported image-textured materials, but replace placeholders
    # with the per-model PBR material built from the extracted BG3 DDS maps.
    if obj.type != "MESH":
        return []

    n = obj.name.casefold()
    special = None
    if "mouth_interior" in n or "tongue" in n:
        special = special_material("BG3_Mouth_Interior", (0.22, 0.035, 0.045), 0.48)
    elif "fang" in n or "teeth" in n:
        special = special_material("BG3_Teeth", (0.78, 0.70, 0.53), 0.32)
    elif "eyes_mesh" in n or re.search(r"_eyes($|_)", n):
        eye_color = main_mat.get("BG3_eyes", (0.16, 0.075, 0.035))
        special = special_material("BG3_Eyes", tuple(eye_color), 0.24)
    elif "eyelash" in n or "eyeshadow" in n:
        lash_color = main_mat.get("BG3_eyelashes", main_mat.get("BG3_beard", (0.045, 0.018, 0.014)))
        special = special_material("BG3_Eyelashes", tuple(lash_color), 0.65)
    elif "horn" in n and "tip" in n:
        tip_color = main_mat.get("BG3_horns_tip", (0.52, 0.38, 0.30))
        special = special_material("BG3_Horn_Tip", tuple(tip_color), 0.58)

    slots = obj.data.materials
    replaced = []
    if len(slots) == 0:
        slots.append(special or main_mat)
        return replaced

    # The imported GR2 materials may contain only a white/neutral placeholder
    # image. They are not a reliable substitute for the extracted BG3 texture
    # sets and, in particular, can erase the selected hair/horn/skin colours.
    # Replace each slot with the material reconstructed for this exact model.
    # Keep the slot count and polygon indices intact; special facial meshes
    # continue to use their dedicated materials.
    replacement = special or main_mat
    for index in range(len(slots)):
        previous = slots[index]
        if previous is not None and previous.name != replacement.name:
            replaced.append(previous.name)
        slots[index] = replacement

    return sorted(set(replaced))


def attach_to_bone(objects, bone_name):
    if not bone_name: return False
    arm = next((o for o in bpy.data.objects if o.type == "ARMATURE" and bone_name in o.data.bones), None)
    if arm is None: return False
    for obj in objects:
        if obj.type != "MESH": continue
        obj.parent = arm
        obj.parent_type = "BONE"
        obj.parent_bone = bone_name
        obj.matrix_parent_inverse = Matrix.Identity(4)
        obj.location = (0.0, 0.0, 0.0)
        obj.rotation_euler = (0.0, 0.0, 0.0)
        obj.scale = (1.0, 1.0, 1.0)
    return True


def export_character(path, objects):
    bpy.ops.object.select_all(action="DESELECT")
    exportable = [o for o in objects if o.name in bpy.context.view_layer.objects]
    for o in exportable: o.select_set(True)
    active = next((o for o in exportable if o.type == "ARMATURE"), None)
    if active is None: active = next((o for o in exportable if o.type == "MESH"), None)
    if active: bpy.context.view_layer.objects.active = active
    bpy.ops.export_scene.gltf(
        filepath=str(path), export_format="GLB", use_selection=True,
        export_materials="EXPORT", export_image_format="AUTO",
        export_skins=True, export_animations=False, export_apply=False,
        export_yup=True,
    )


def main():
    args = args_after_double_dash()
    manifest_path = pathlib.Path(args[0]); outdir = pathlib.Path(args[1])
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    report = {"characters": []}
    for ci, character in enumerate(data["characters"], 1):
        clear_scene()
        all_objects = []
        character_report = {"name": character["name"], "models": [], "warnings": []}
        priority = {"nakedbody": 0, "head": 1, "hair": 2, "horns": 3, "private parts": 4, "beard": 5, "piercing": 6}
        ordered_models = sorted(character["models"], key=lambda m: (priority.get(str(m.get("slot", "")).casefold(), 4), m.get("name", "")))
        for mi, model in enumerate(ordered_models, 1):
            src = pathlib.Path(model["glb_path"])
            if not src.is_file():
                character_report["warnings"].append("GLB mancante: " + str(src)); continue
            before = set(bpy.data.objects)
            bpy.ops.import_scene.gltf(filepath=str(src))
            imported = [o for o in bpy.data.objects if o not in before]
            # The GR2 export contains several LOD copies; keep only the highest detail mesh.
            for obj in list(imported):
                if obj.type == "MESH" and re.search(r"_LOD[1-9][0-9]*$", obj.name, re.I):
                    bpy.data.objects.remove(obj, do_unlink=True)
                    imported.remove(obj)
            meshes = [o for o in imported if o.type == "MESH"]
            if not meshes:
                for obj in list(imported):
                    try: bpy.data.objects.remove(obj, do_unlink=True)
                    except Exception: pass
                character_report["models"].append({"model": model["name"], "status": "no_mesh_skipped"})
                continue
            mat = create_material("BG3_" + safe_blender_name(model["name"]), model["kind"], model.get("png_maps", {}))
            for obj in meshes: assign_mesh_material(obj, mat, model["name"])
            attached = False
            if model.get("bone_name"):
                attached = attach_to_bone(imported, model["bone_name"])
                if not attached:
                    character_report["warnings"].append("Attacco osso non trovato: " + model["bone_name"] + " (" + model["name"] + ")")
            for obj in imported:
                obj["BG3_source_model"] = model["source_path"]
                obj["BG3_slot"] = model.get("slot", "")
                all_objects.append(obj)
            character_report["models"].append({
                "model": model["name"], "slot": model.get("slot"), "meshes": len(meshes),
                "bone_name": model.get("bone_name"), "attached_to_bone": attached,
                "texture_set": model.get("texture_set_base"), "status": "ok",
            })
        if not any(o.type == "MESH" for o in all_objects):
            raise RuntimeError("Nessuna mesh importata per " + character["name"])
        out_glb = outdir / (character["name"] + ".glb")
        export_character(out_glb, all_objects)
        if not out_glb.is_file() or out_glb.stat().st_size < 1000:
            raise RuntimeError("Blender non ha prodotto il GLB completo: " + str(out_glb))
        # Save an editable Blender project for each assembled character.
        for img in bpy.data.images:
            try:
                if img.source == "FILE" and not img.packed_file: img.pack()
            except Exception: pass
        blend_path = outdir / (character["name"] + ".blend")
        bpy.ops.wm.save_as_mainfile(filepath=str(blend_path))
        character_report["glb"] = str(out_glb)
        character_report["blend"] = str(blend_path)
        report["characters"].append(character_report)
        print("BG3_CHARACTER_EXPORTED", character["name"], out_glb.stat().st_size)
    (outdir / "blender_assembly_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def safe_blender_name(s):
    return re.sub(r"[^A-Za-z0-9_]+", "_", str(s))[:70]


try:
    main()
except Exception:
    traceback.print_exc()
    raise
'''
    path.write_text(code, encoding="utf-8")


def main():
    root = Tk(); root.withdraw(); root.attributes("-topmost", True)
    input_path = filedialog.askopenfilename(parent=root, title="Seleziona BG3_Universal_Export_071.zip", filetypes=[("Pacchetto BG3", "*.zip"), ("Tutti i file", "*.*")])
    if not input_path: root.destroy(); return
    divine_path = filedialog.askopenfilename(parent=root, title="Seleziona Divine.exe di LSLib", filetypes=[("Divine.exe", "Divine.exe"), ("Eseguibili", "*.exe"), ("Tutti i file", "*.*")])
    if not divine_path: root.destroy(); return
    data_path = filedialog.askdirectory(parent=root, title="Seleziona la cartella Data di Baldur's Gate 3", initialdir=r"G:\Baldurs Gate 3\Data" if pathlib.Path(r"G:\Baldurs Gate 3\Data").is_dir() else None)
    if not data_path: root.destroy(); return
    local = os.environ.get("LOCALAPPDATA", "")
    default_mods = pathlib.Path(local) / "Larian Studios" / "Baldur's Gate 3" / "Mods"
    mods_path = filedialog.askdirectory(parent=root, title="Seleziona la cartella Mods (facoltativa: Annulla per saltare)", initialdir=str(default_mods) if default_mods.is_dir() else data_path)
    blender_path = filedialog.askopenfilename(parent=root, title="Seleziona blender.exe", filetypes=[("Blender", "blender.exe"), ("Eseguibili", "*.exe"), ("Tutti i file", "*.*")])
    if not blender_path: root.destroy(); return
    output_path = filedialog.asksaveasfilename(parent=root, title="Dove salvare i GLB completi?", initialfile="BG3_Personaggi_Completi_09.zip", defaultextension=".zip", filetypes=[("Archivio ZIP", "*.zip")])
    root.destroy()
    if not output_path: return

    input_zip = pathlib.Path(input_path).resolve(); divine = pathlib.Path(divine_path).resolve()
    data_dir = pathlib.Path(data_path).resolve(); mods_dir = pathlib.Path(mods_path).resolve() if mods_path else None
    blender = pathlib.Path(blender_path).resolve(); output_zip = pathlib.Path(output_path).resolve()
    log_lines = []
    log_path = output_zip.with_suffix(".log.txt")
    report = {"version": VERSION, "status": "started", "input": input_zip.name, "characters": [], "warnings": []}
    try:
        if not input_zip.is_file(): raise FileNotFoundError("Pacchetto sorgente non trovato.")
        if divine.name.casefold() != "divine.exe" or not divine.is_file(): raise FileNotFoundError("Seleziona Divine.exe.")
        if not data_dir.is_dir(): raise FileNotFoundError("Cartella Data non trovata.")
        if blender.name.casefold() != "blender.exe" or not blender.is_file(): raise FileNotFoundError("Seleziona blender.exe, non il collegamento.")
        core = load_core(pathlib.Path(__file__).resolve().parent)
        ensure_module("lz4.block", "lz4")
        ensure_module("zstandard", "zstandard")
        ensure_module("PIL", "Pillow")
        from PIL import Image

        say("============================================================")
        say(f" BG3 COMPLETE CHARACTER EXPORTER {VERSION}")
        say(" Un GLB completo per ogni gruppo estetico del salvataggio")
        say("============================================================")
        granny_candidates = [divine.parent / "granny2.dll", divine.parent.parent / "granny2.dll", divine.parent / "Tools" / "granny2.dll"]
        if not any(x.is_file() for x in granny_candidates):
            report["warnings"].append("granny2.dll non trovato vicino a Divine.exe: la conversione GR2 potrebbe non riuscire.")

        with tempfile.TemporaryDirectory(prefix="BG3_Complete_09_") as td:
            work = pathlib.Path(td)
            models_dir = work / "models_glb"; models_dir.mkdir()
            dds_dir = work / "textures_dds"; dds_dir.mkdir()
            png_dir = work / "textures_png"; png_dir.mkdir()
            blender_out = work / "assembled"; blender_out.mkdir()

            say("\n[1/5] Lettura del pacchetto di esportazione precedente...")
            with zipfile.ZipFile(input_zip, "r") as z:
                required = ["character_manifest.json", "resource_resolution.json", "model_conversion_report.json"]
                missing = [n for n in required if n not in z.namelist()]
                if missing: raise RuntimeError("Il pacchetto non contiene: " + ", ".join(missing))
                manifest = json.loads(z.read("character_manifest.json"))
                resource_data = json.loads(z.read("resource_resolution.json"))
                conversion_report = json.loads(z.read("model_conversion_report.json"))
                for n in z.namelist():
                    if n.casefold().startswith("models_glb/") and n.casefold().endswith(".glb"):
                        dest = models_dir / pathlib.Path(n).name
                        dest.write_bytes(z.read(n))
                    elif n.casefold().startswith("textures_dds/") and n.casefold().endswith(".dds"):
                        dest = dds_dir / pathlib.Path(n).name
                        dest.write_bytes(z.read(n))
            groups, all_model_paths = character_model_plan(core, manifest, resource_data)
            if not groups: raise RuntimeError("Nel pacchetto non ci sono gruppi estetici da assemblare.")
            report["characters_detected"] = len(groups)
            for g in groups:
                say(f"  {g['name']}: {len(g['models'])} componenti; corpo base {pathlib.PurePosixPath(g['body_source']).name}")

            say("\n[2/5] Collegamento dei GLB già convertiti e recupero dei corpi mancanti...")
            source_to_glb = {}
            for item in conversion_report:
                if item.get("status") == "ok" and item.get("glb"):
                    member = item["glb"]
                    p = models_dir / pathlib.Path(member).name
                    if p.is_file(): source_to_glb[core.norm_asset(item.get("source_path", ""))] = p
            missing_models = [p for p in all_model_paths if core.norm_asset(p) not in source_to_glb]
            aliases = set()
            for p in all_model_paths: aliases.update(aliases_for_model(core, p))
            say(f"  Modelli già disponibili: {len(source_to_glb)}; da recuperare: {len(missing_models)}")

            say("\n[3/5] Ricerca dei modelli e delle texture nei PAK del gioco e delle mod...")
            extraction = core.scan_archives(data_dir, mods_dir, missing_models, aliases, work, log_lines)
            report["pak_archives_scanned"] = extraction["pak_archives_scanned"]
            report["pak_entries_scanned"] = extraction["pak_entries_scanned"]
            report["pak_archive_errors"] = len(extraction["archive_errors"])
            report["missing_models"] = extraction["missing_models"]
            if extraction["missing_models"]:
                say("  Modelli non trovati:")
                for p in extraction["missing_models"]: say("   - " + p)
            for item in extraction["extracted_textures"]:
                src = pathlib.Path(item["extracted_path"])
                dest = dds_dir / f"{item['asset_key']}_{src.name.split('_',1)[-1]}"
                if not dest.exists(): shutil.copy2(src, dest)
            for item in extraction["extracted_models"]:
                src = pathlib.Path(item["extracted_path"])
                out = models_dir / f"{item.get('asset_key','body')}_{src.stem}.glb"
                convert_gr2(core, divine, item, out, log_lines)
                source_to_glb[core.norm_asset(item.get("actual_path", item.get("requested_path", "")))] = out
            # Resolve basename fallback if paths differ only by Generated/ prefix.
            by_base = collections.defaultdict(list)
            for k, v in source_to_glb.items(): by_base[pathlib.PurePosixPath(k).name.casefold()].append(v)
            for g in groups:
                for m in g["models"]:
                    key = core.norm_asset(m["source_path"])
                    glb = source_to_glb.get(key)
                    if glb is None:
                        candidates = by_base.get(pathlib.PurePosixPath(key).name.casefold(), [])
                        if len(candidates) == 1: glb = candidates[0]
                    if glb is None or not glb.is_file():
                        raise RuntimeError("Modello non disponibile per il personaggio: " + m["source_path"])
                    m["glb_path"] = str(glb)

            say("\n[4/5] Preparazione delle texture PBR...")
            texture_files = list(dds_dir.glob("*.dds"))
            texture_sets = parse_texture_sets(texture_files)
            # Tints are deliberately neutral approximations: BG3 stores skin/hair colors in proprietary shader data.
            for g in groups:
                is_tiefling = "tif_" in (g.get("head_source", "") + g["body_source"]).casefold()
                g["skin_tint"] = (0.67, 0.37, 0.32) if is_tiefling else (0.70, 0.55, 0.46)
                for m in g["models"]:
                    base, maps = match_texture_set(core, m["source_path"], texture_sets)
                    m["texture_set_base"] = base
                    m["texture_maps"] = maps
                    if maps:
                        say(f"  {m['name']}: {base} ({', '.join(sorted(maps))})")
                    else:
                        say(f"  {m['name']}: nessuna mappa dedicata, materiale PBR di base")
                prepare_texture_images(texture_sets, [g], png_dir, {
                    "skin": g["skin_tint"], "hair": (0.16, 0.075, 0.04) if is_tiefling else (0.07, 0.055, 0.045),
                    "horn": (0.38, 0.25, 0.22), "metal": (0.60, 0.62, 0.66), "standard": (0.65, 0.65, 0.65),
                })
                # Texture-set label is passed as metadata to the Blender material.
                for m in g["models"]:
                    if m.get("png_maps") is not None:
                        m["png_maps"]["texture_set"] = m.get("texture_set_base") or ""

            blender_manifest = work / "blender_manifest.json"
            blender_manifest.write_text(json.dumps({"characters": groups}, ensure_ascii=False, indent=2), encoding="utf-8")
            blender_script = work / "blender_assembler.py"
            build_blender_script(blender_script)

            say("\n[5/5] Assemblaggio: un GLB completo per ogni personaggio...")
            cmd = [str(blender), "--background", "--python", str(blender_script), "--", str(blender_manifest), str(blender_out)]
            say("  " + subprocess.list2cmdline(cmd))
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=1800, check=False)
            blender_output = proc.stdout or ""
            log_lines.append("\n===== BLENDER ASSEMBLY =====\n" + blender_output[-50000:])
            for line in blender_output.splitlines()[-35:]: say("  " + line[:350])
            if proc.returncode != 0:
                raise RuntimeError("Blender non è riuscito ad assemblare i personaggi. Controlla il log.")
            glb_outputs = sorted(blender_out.glob("*.glb"))
            if len(glb_outputs) != len(groups):
                raise RuntimeError(f"Blender ha creato {len(glb_outputs)} GLB su {len(groups)} gruppi estetici.")
            assembly_report_path = blender_out / "blender_assembly_report.json"
            if not assembly_report_path.is_file():
                raise RuntimeError("Blender non ha prodotto il report di assemblaggio.")
            assembly_report = json.loads(assembly_report_path.read_text(encoding="utf-8"))
            assembly_by_name = {x.get("name"): x for x in assembly_report.get("characters", [])}
            for g, glb in zip(groups, glb_outputs):
                item_report = assembly_by_name.get(g["name"], {})
                model_statuses = item_report.get("models", [])
                body_ok = any(x.get("slot", "").casefold() == "nakedbody" and x.get("status") == "ok" for x in model_statuses)
                head_ok = any(x.get("slot", "").casefold() == "head" and x.get("status") == "ok" for x in model_statuses)
                if not body_ok or not head_ok:
                    raise RuntimeError(f"Il GLB {glb.name} non contiene sia corpo base sia testa convertiti correttamente.")
                glb_stats = inspect_glb(glb)
                if glb_stats["meshes"] < 2:
                    raise RuntimeError(f"Il GLB {glb.name} contiene troppo poche mesh ({glb_stats['meshes']}).")
                if glb_stats["images"] < 1:
                    raise RuntimeError(f"Il GLB {glb.name} non contiene immagini texture incorporate.")
                report["characters"].append({
                    "name": g["name"], "body": g["body_source"],
                    "models_requested": len(g["models"]),
                    "models_with_mesh": sum(x.get("status") == "ok" for x in model_statuses),
                    "glb": glb.name, "glb_stats": glb_stats,
                    "model_names": [m["name"] for m in g["models"]],
                    "warnings": item_report.get("warnings", []),
                })

            say("\nCreazione del pacchetto finale...")
            with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
                for p in glb_outputs: z.write(p, p.name)
                for p in blender_out.glob("*.blend"): z.write(p, "blend/" + p.name)
                for p in blender_out.glob("blender_assembly_report.json"): z.write(p, p.name)
                z.writestr("report.json", json.dumps({**report, "status": "completed"}, ensure_ascii=False, indent=2))
                z.writestr("LEGGIMI.txt", (
                    "BG3 COMPLETE CHARACTER EXPORTER 0.9\n\n"
                    "Ogni file .glb contiene un personaggio assemblato: corpo base, testa, capelli, corna, genitali e componenti estetiche presenti nel salvataggio.\n"
                    "Le texture PBR standard sono incorporate nei GLB. Le mappe proprietarie CLEA/HMVY di BG3 non vengono ricostruite fedelmente dallo shader originale: i materiali della pelle usano una tinta neutra approssimata e la normal map disponibile.\n"
                    "Gli accessori con BoneName vengono agganciati all'osso facciale corrispondente quando presente.\n"
                    "Il salvataggio di prova contiene gruppi estetici separati: ogni gruppo viene esportato in un GLB distinto.\n"
                    "Se nel salvataggio non è presente una scelta estetica per vestiti/armature, questi non vengono inventati né aggiunti.\n"
                ))
            log_path.write_text("\n".join(log_lines), encoding="utf-8", errors="replace")
            say("============================================================")
            say("ESPORTAZIONE COMPLETATA")
            for p in glb_outputs: say(f"  {p.name} ({p.stat().st_size/1024/1024:.1f} MB)")
            say(f"Pacchetto: {output_zip}")
            say("============================================================")
            try:
                r = Tk(); r.withdraw(); r.attributes("-topmost", True)
                messagebox.showinfo("BG3 Complete Character Exporter", f"Creati {len(glb_outputs)} GLB completi.\n\n{output_zip}")
                r.destroy()
            except Exception: pass
    except Exception as exc:
        report["status"] = "error"; report["error"] = str(exc)
        try: log_path.write_text("\n".join(log_lines) + "\n\n" + traceback.format_exc(), encoding="utf-8", errors="replace")
        except Exception: pass
        say("\nERRORE: " + str(exc))
        say("Log: " + str(log_path))
        try:
            r = Tk(); r.withdraw(); r.attributes("-topmost", True)
            messagebox.showerror("BG3 Complete Character Exporter", str(exc) + "\n\nLog: " + str(log_path))
            r.destroy()
        except Exception: pass
        raise


if __name__ == "__main__":
    main()
