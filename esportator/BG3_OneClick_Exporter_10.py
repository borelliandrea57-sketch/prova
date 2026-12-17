# -*- coding: utf-8 -*-
"""BG3 One-Click Character Exporter 1.0

The only interactive input is a BG3 .lsv save file. The tool uses the bundled
appearance/resource catalogue, auto-detects Divine.exe and BG3 Data/Mods, finds
or downloads a portable Blender runtime, and writes one textured GLB per
appearance group into a folder on the Desktop.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
import zipfile
from datetime import datetime
from tkinter import Tk, filedialog, messagebox

VERSION = "1.0.0"
DIVINE_DEFAULTS = [
    pathlib.Path(r"G:\Baldurs Gate 3\Nuova cartella\Packed\Tools\Divine.exe"),
    pathlib.Path(r"G:\Baldurs Gate 3\Packed\Tools\Divine.exe"),
    pathlib.Path(r"G:\Baldurs Gate 3\LSLib\Tools\Divine.exe"),
    pathlib.Path(r"C:\Program Files\LSLib\Tools\Divine.exe"),
    pathlib.Path(r"C:\Program Files\Norbyte\LSLib\Tools\Divine.exe"),
    pathlib.Path(r"C:\LSLib\Tools\Divine.exe"),
]
DATA_DEFAULTS = [
    pathlib.Path(r"G:\Baldurs Gate 3\Data"),
    pathlib.Path(r"G:\SteamLibrary\steamapps\common\Baldurs Gate 3\Data"),
    pathlib.Path(r"C:\Program Files (x86)\Steam\steamapps\common\Baldurs Gate 3\Data"),
    pathlib.Path(r"C:\Program Files\Steam\steamapps\common\Baldurs Gate 3\Data"),
]
BLENDER_VERSION = "4.5.17"
BLENDER_DIR_URL = "https://download.blender.org/release/Blender4.5/"
BLENDER_ZIP_NAME = f"blender-{BLENDER_VERSION}-windows-x64.zip"
BLENDER_SHA_NAME = f"blender-{BLENDER_VERSION}.sha256"
BLENDER_DOWNLOAD_SIZE = 398_351_060


def say(message: str):
    print(message, flush=True)


def ensure_module(module_name: str, pip_name: str | None = None):
    try:
        __import__(module_name)
    except Exception:
        say(f"Installazione libreria Python: {pip_name or module_name}")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--user", pip_name or module_name])
        __import__(module_name)


def load_module(path: pathlib.Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Non riesco a caricare il modulo: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def find_divine(base_dir: pathlib.Path) -> pathlib.Path:
    candidates: list[pathlib.Path] = []
    env = os.environ.get("BG3_DIVINE_EXE")
    if env:
        candidates.append(pathlib.Path(env))
    candidates.extend(DIVINE_DEFAULTS)
    candidates.extend([
        base_dir / "Tools" / "Divine.exe",
        base_dir.parent / "Tools" / "Divine.exe",
        pathlib.Path.home() / "Downloads" / "LSLib" / "Tools" / "Divine.exe",
        pathlib.Path.home() / "Desktop" / "LSLib" / "Tools" / "Divine.exe",
    ])
    which = shutil.which("Divine.exe") or shutil.which("divine")
    if which:
        candidates.insert(0, pathlib.Path(which))
    for path in candidates:
        try:
            if path.is_file() and path.name.casefold() == "divine.exe":
                return path.resolve()
        except OSError:
            pass

    # Search only likely LSLib folders if the remembered path has changed.
    search_roots = [
        pathlib.Path(r"G:\Baldurs Gate 3\Nuova cartella"),
        pathlib.Path(r"G:\Baldurs Gate 3\Packed"),
        pathlib.Path(r"C:\Program Files\LSLib"),
        pathlib.Path(r"C:\Program Files\Norbyte\LSLib"),
        pathlib.Path(r"C:\LSLib"),
        pathlib.Path.home() / "Downloads" / "LSLib",
    ]
    for root in search_roots:
        if root.is_dir():
            try:
                for path in root.rglob("Divine.exe"):
                    return path.resolve()
            except OSError:
                continue
    raise FileNotFoundError(
        "Non trovo Divine.exe di LSLib. Ho cercato anche nel percorso che avevi usato "
        "prima: G:\\Baldurs Gate 3\\Nuova cartella\\Packed\\Tools\\Divine.exe. "
        "Controlla che LSLib sia ancora in quella cartella."
    )


def parse_steam_libraries() -> list[pathlib.Path]:
    roots = [
        pathlib.Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Steam" / "steamapps" / "libraryfolders.vdf",
        pathlib.Path(r"C:\Program Files\Steam\steamapps\libraryfolders.vdf"),
        pathlib.Path(r"G:\SteamLibrary\steamapps\libraryfolders.vdf"),
    ]
    found = []
    for vdf in roots:
        if not vdf.is_file():
            continue
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
            for raw in re.findall(r'"path"\s*"([^"]+)"', text):
                raw = raw.replace("\\\\", "\\")
                found.append(pathlib.Path(raw) / "steamapps" / "common" / "Baldurs Gate 3" / "Data")
        except OSError:
            pass
    return found


def find_data_dir() -> pathlib.Path:
    candidates = []
    env = os.environ.get("BG3_DATA_DIR")
    if env:
        candidates.append(pathlib.Path(env))
    candidates.extend(DATA_DEFAULTS)
    candidates.extend(parse_steam_libraries())
    for path in candidates:
        try:
            if path.is_dir() and (path / "Models.pak").is_file():
                return path.resolve()
        except OSError:
            pass
    raise FileNotFoundError(
        "Non trovo la cartella Data di Baldur's Gate 3. Ho cercato nel percorso "
        "che avevi usato prima: G:\\Baldurs Gate 3\\Data e nelle librerie Steam."
    )


def find_mods_dir() -> pathlib.Path | None:
    local = pathlib.Path(os.environ.get("LOCALAPPDATA", pathlib.Path.home() / "AppData" / "Local"))
    roaming = pathlib.Path(os.environ.get("APPDATA", pathlib.Path.home() / "AppData" / "Roaming"))
    candidates = [
        local / "Larian Studios" / "Baldur's Gate 3" / "Mods",
        roaming / "Larian Studios" / "Baldur's Gate 3" / "Mods",
        pathlib.Path(r"G:\Baldurs Gate 3\Data\Mods"),
    ]
    for p in candidates:
        if p.is_dir():
            return p.resolve()
    return None


def blender_candidates() -> list[pathlib.Path]:
    result: list[pathlib.Path] = []
    env = os.environ.get("BLENDER_EXE")
    if env:
        result.append(pathlib.Path(env))
    which = shutil.which("blender")
    if which:
        result.append(pathlib.Path(which))
    program_files = [
        pathlib.Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")),
        pathlib.Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")),
        pathlib.Path(os.environ.get("LOCALAPPDATA", pathlib.Path.home() / "AppData" / "Local")) / "Programs",
        pathlib.Path(os.environ.get("APPDATA", pathlib.Path.home() / "AppData" / "Roaming")),
    ]
    for root in program_files:
        for folder in [root / "Blender Foundation", root / "Programs" / "Blender Foundation"]:
            if folder.is_dir():
                try:
                    result.extend(folder.glob("Blender*/blender.exe"))
                    result.extend(folder.glob("*/blender.exe"))
                except OSError:
                    pass
    # A portable Blender may already be beside the exporter or in Downloads.
    for root in [pathlib.Path(__file__).resolve().parent, pathlib.Path.home() / "Downloads", pathlib.Path.home() / "Desktop"]:
        if root.is_dir():
            try:
                result.extend(root.glob("blender-*/blender.exe"))
                result.extend(root.glob("Blender*/blender.exe"))
            except OSError:
                pass
    # De-duplicate and keep newest-looking version paths first.
    unique = {}
    for p in result:
        try:
            if p.is_file() and p.name.casefold() == "blender.exe":
                unique[str(p.resolve()).casefold()] = p.resolve()
        except OSError:
            pass
    return sorted(unique.values(), key=lambda p: str(p).casefold(), reverse=True)


def check_blender(path: pathlib.Path) -> bool:
    try:
        proc = subprocess.run([str(path), "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding="utf-8", errors="replace", timeout=25, check=False)
        if proc.returncode != 0:
            return False
        first = (proc.stdout or "").splitlines()[0:1]
        if not first:
            return False
        match = re.search(r"Blender\s+(\d+)\.(\d+)", first[0])
        if not match:
            return False
        major, minor = int(match.group(1)), int(match.group(2))
        return (major, minor) >= (4, 2)
    except Exception:
        return False


def download_portable_blender() -> pathlib.Path:
    local = pathlib.Path(os.environ.get("LOCALAPPDATA", pathlib.Path.home() / "AppData" / "Local"))
    install_root = local / "BG3_Character_Exporter" / f"Blender_{BLENDER_VERSION}"
    if install_root.is_dir():
        for exe in install_root.rglob("blender.exe"):
            if check_blender(exe):
                return exe.resolve()

    install_root.mkdir(parents=True, exist_ok=True)
    zip_path = install_root / BLENDER_ZIP_NAME
    sha_url = BLENDER_DIR_URL + BLENDER_SHA_NAME
    zip_url = BLENDER_DIR_URL + BLENDER_ZIP_NAME
    say("Blender non installato: scarico la versione portatile ufficiale 4.5.17 (circa 380 MiB).")
    say("Il download viene fatto una sola volta e poi riutilizzato.")

    request = urllib.request.Request(sha_url, headers={"User-Agent": "BG3-OneClick-Exporter/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        sha_text = response.read().decode("utf-8", errors="replace")
    expected = None
    for line in sha_text.splitlines():
        if BLENDER_ZIP_NAME.casefold() in line.casefold():
            match = re.search(r"\b([0-9a-fA-F]{64})\b", line)
            if match:
                expected = match.group(1).lower()
                break
    if not expected:
        raise RuntimeError("Non riesco a leggere il checksum ufficiale del pacchetto Blender. Nessun file è stato installato.")

    part_path = zip_path.with_suffix(zip_path.suffix + ".part")
    if not zip_path.is_file():
        request = urllib.request.Request(zip_url, headers={"User-Agent": "BG3-OneClick-Exporter/1.0"})
        downloaded = 0
        last_percent = -1
        with urllib.request.urlopen(request, timeout=90) as response, part_path.open("wb") as out:
            total = int(response.headers.get("Content-Length", BLENDER_DOWNLOAD_SIZE))
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                percent = int(downloaded * 100 / max(total, 1))
                if percent >= last_percent + 5:
                    say(f"  Download Blender: {percent}%")
                    last_percent = percent
        part_path.replace(zip_path)

    digest = hashlib.sha256()
    with zip_path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest().lower() != expected:
        zip_path.unlink(missing_ok=True)
        raise RuntimeError("Il controllo SHA-256 del download Blender non è riuscito. Il file scaricato è stato eliminato.")

    say("  Verifica completata. Estraggo Blender portatile...")
    with zipfile.ZipFile(zip_path, "r") as z:
        bad = z.testzip()
        if bad:
            raise RuntimeError(f"Archivio Blender danneggiato: {bad}")
        root_resolved = install_root.resolve()
        for info in z.infolist():
            target = (install_root / info.filename).resolve()
            if target != root_resolved and root_resolved not in target.parents:
                raise RuntimeError("Percorso non sicuro nell'archivio Blender; estrazione interrotta.")
        z.extractall(install_root)
    zip_path.unlink(missing_ok=True)
    for exe in install_root.rglob("blender.exe"):
        if check_blender(exe):
            return exe.resolve()
    raise RuntimeError("Blender è stato scaricato, ma non trovo blender.exe nell'archivio estratto.")


def find_blender() -> pathlib.Path:
    for path in blender_candidates():
        if check_blender(path):
            return path
    return download_portable_blender()


def output_directory(save_file: pathlib.Path) -> pathlib.Path:
    profile = pathlib.Path(os.environ.get("USERPROFILE", pathlib.Path.home()))
    desktop = profile / "Desktop"
    if not desktop.is_dir():
        desktop = profile / "Documents"
    if not desktop.is_dir():
        desktop = save_file.parent
    root = desktop / "BG3_Exports"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", save_file.stem).strip("._-") or "Save"
    out = root / f"{name}_{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    return out


def valid_glb(path: pathlib.Path) -> bool:
    try:
        with path.open("rb") as f:
            h = f.read(12)
        return h[:4] == b"glTF" and int.from_bytes(h[4:8], "little") == 2 and int.from_bytes(h[8:12], "little") == path.stat().st_size
    except Exception:
        return False


def write_log(path: pathlib.Path, lines: list[str]):
    try:
        path.write_text("\n".join(lines), encoding="utf-8", errors="replace")
    except Exception:
        pass


def main():
    root = Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    save_path = filedialog.askopenfilename(
        parent=root,
        title="Scegli il salvataggio BG3 da esportare",
        filetypes=[("Salvataggio Baldur's Gate 3", "*.lsv"), ("Tutti i file", "*.*")],
    )
    root.destroy()
    if not save_path:
        return

    save_file = pathlib.Path(save_path).resolve()
    if not save_file.is_file():
        raise FileNotFoundError("Il salvataggio selezionato non esiste più.")

    base_dir = pathlib.Path(__file__).resolve().parent
    definitions_zip = base_dir / "data" / "BG3_Definizioni_Universali.zip"
    core_path = base_dir / "BG3_Universal_Exporter_072.py"
    legacy_path = base_dir / "BG3_Complete_Character_Exporter_09.py"
    output_dir = output_directory(save_file)
    log_path = output_dir / "BG3_OneClick_Export.log.txt"
    report_path = output_dir / "BG3_OneClick_Export_report.json"
    log_lines: list[str] = []
    report = {
        "tool_version": VERSION,
        "save_file": save_file.name,
        "output_directory": str(output_dir),
        "status": "started",
        "characters": [],
        "warnings": [],
    }

    try:
        if not definitions_zip.is_file():
            raise FileNotFoundError("Manca il catalogo interno delle risorse. Estrai di nuovo tutto lo ZIP dell'esportatore, senza spostare i singoli file.")
        if not core_path.is_file() or not legacy_path.is_file():
            raise FileNotFoundError("Mancano i moduli interni dell'esportatore. Estrai di nuovo tutto lo ZIP.")

        say("============================================================")
        say(f" BG3 ONE-CLICK CHARACTER EXPORTER {VERSION}")
        say(" Un solo input: il file .lsv")
        say("============================================================")
        say("\n[1/7] Riconoscimento automatico dell'installazione...")
        divine = find_divine(base_dir)
        data_dir = find_data_dir()
        mods_dir = find_mods_dir()
        blender = find_blender()
        report["detected_paths"] = {
            "divine": str(divine),
            "data": str(data_dir),
            "mods": str(mods_dir) if mods_dir else None,
            "blender": str(blender),
        }
        say("  Divine: " + str(divine))
        say("  Data: " + str(data_dir))
        say("  Mods: " + (str(mods_dir) if mods_dir else "non trovata (uso gli archivi base del gioco)"))
        say("  Blender: " + str(blender))

        granny_candidates = [
            divine.parent / "granny2.dll",
            divine.parent.parent / "granny2.dll",
            divine.parent / "Tools" / "granny2.dll",
            divine.parent.parent / "Tools" / "granny2.dll",
        ]
        granny = next((p for p in granny_candidates if p.is_file()), None)
        if granny is None:
            raise FileNotFoundError(
                "Non trovo granny2.dll vicino a Divine.exe. Copia granny2.dll nella stessa cartella di Divine.exe "
                "(nel tuo caso la cartella Tools di LSLib) e riavvia."
            )
        report["detected_paths"]["granny2"] = str(granny)

        say("\n[2/7] Controllo delle librerie Python...")
        ensure_module("lz4.block", "lz4")
        ensure_module("zstandard", "zstandard")
        ensure_module("PIL", "Pillow")
        from PIL import Image  # noqa: F401

        core = load_module(core_path, "bg3_universal_core_072")
        legacy = load_module(legacy_path, "bg3_legacy_assembler_09")

        say("\n[3/7] Lettura del salvataggio e del catalogo integrato...")
        with tempfile.TemporaryDirectory(prefix="BG3_OneClick_10_", dir=str(output_dir)) as temp_dir:
            work = pathlib.Path(temp_dir)
            models_dir = work / "models_glb"
            dds_dir = work / "textures_dds"
            png_dir = work / "textures_png"
            blender_out = work / "assembled"
            for p in [models_dir, dds_dir, png_dir, blender_out]:
                p.mkdir(parents=True, exist_ok=True)

            definitions, by_uuid, by_prefix, def_errors, collisions = core.read_definitions(definitions_zip)
            report["definition_records"] = len(definitions)
            report["definition_parse_errors"] = len(def_errors)
            if collisions:
                report["warnings"].append(f"Prefissi UUID ambigui nel catalogo: {len(collisions)}; le corrispondenze ambigue sono escluse.")

            save_extracted, save_lsx_dir, save_lsx_files = core.extract_and_convert_save(divine, save_file, work, log_lines)
            components, all_save_guids, save_errors, save_info = core.read_save_components(save_lsx_files, save_extracted)

            # MaterialPresetResource references carry the player's chosen skin,
            # hair, eye and other appearance colours. The previous pipeline
            # resolved only VisualResource meshes and silently discarded these.
            def collect_material_preset_refs(tree):
                refs = []
                def walk(node):
                    if not isinstance(node, dict):
                        return
                    attrs = node.get("attributes", {})
                    preset_id = attrs.get("MaterialPresetResource", "")
                    if preset_id:
                        group_name = attrs.get("GroupName") or attrs.get("MapKey") or ""
                        preset_id = core.clean_uuid(preset_id)
                        if len(preset_id) == 32 and preset_id != core.clean_uuid(core.ZERO_UUID):
                            refs.append({"group_name": group_name, "guid": preset_id})
                    for child in node.get("children", []):
                        walk(child)
                walk(tree)
                unique = {}
                for ref in refs:
                    unique[(ref["group_name"].casefold(), ref["guid"])] = ref
                return list(unique.values())

            preset_refs_by_component = {
                str(index): collect_material_preset_refs(component.get("tree"))
                for index, component in enumerate(components, 1)
            }
            report["appearance_material_presets_found"] = sum(len(v) for v in preset_refs_by_component.values())
            report["save_info"] = save_info
            report["save_lsf_count"] = len(list(save_extracted.rglob("*.lsf")))
            report["save_lsx_count"] = len(save_lsx_files)
            report["appearance_groups_found"] = len(components)
            if not components:
                raise RuntimeError("Nel salvataggio non ho trovato gruppi estetici riconoscibili.")

            component_matches, total_matched = core.match_component_definitions(components, by_uuid, by_prefix, collisions)
            if total_matched == 0:
                say("  Il salvataggio usa un formato alternativo: provo la scansione binaria...")
                binary_components, binary_diagnostic = core.scan_save_binary_for_visuals(save_file, by_uuid, log_lines)
                report["binary_scan"] = binary_diagnostic
                if binary_components:
                    components = binary_components
                    component_matches, total_matched = core.match_component_definitions(components, by_uuid, by_prefix, collisions)
            report["appearance_definitions_matched"] = total_matched
            if total_matched == 0:
                raise RuntimeError("Non sono riuscito ad associare le scelte estetiche del salvataggio al catalogo interno.")

            # Rebuild preset references after the optional binary fallback too.
            preset_refs_by_component = {
                str(index): collect_material_preset_refs(component.get("tree"))
                for index, component in enumerate(components, 1)
            }
            report["appearance_material_presets_found"] = sum(len(v) for v in preset_refs_by_component.values())

            target_visual_ids = set()
            for comp in component_matches:
                for item in comp.get("matched_visual_definitions", []):
                    vr = core.clean_uuid(item.get("definition", {}).get("attributes", {}).get("VisualResource", ""))
                    if len(vr) == 32 and vr != core.clean_uuid(core.ZERO_UUID):
                        target_visual_ids.add(vr)
            target_material_preset_ids = {
                ref["guid"]
                for refs in preset_refs_by_component.values()
                for ref in refs
            }
            target_resource_ids = target_visual_ids | target_material_preset_ids
            report["visual_resources_to_resolve"] = len(target_visual_ids)
            report["material_preset_resources_to_resolve"] = len(target_material_preset_ids)

            say("\n[4/7] Collegamento delle definizioni, dei colori e dei modelli...")
            resource_matches, body_catalog, bank_errors, bank_total = core.convert_and_resolve_banks(
                divine, definitions_zip, work, target_resource_ids, log_lines
            )
            report["resource_banks_scanned"] = bank_total
            report["visual_resources_resolved"] = sum(1 for x in target_visual_ids if resource_matches.get(x))
            report["material_preset_resources_resolved"] = sum(1 for x in target_material_preset_ids if resource_matches.get(x))
            report["resource_bank_errors"] = len(bank_errors)
            component_plan, model_paths = core.build_model_plan(component_matches, resource_matches, body_catalog)
            appearance_preset_matches = {}
            for component_index, refs in preset_refs_by_component.items():
                appearance_preset_matches[component_index] = [
                    {
                        **ref,
                        "resources": resource_matches.get(ref["guid"], []),
                    }
                    for ref in refs
                ]
            resource_data = {
                "resource_matches": resource_matches,
                "body_catalog_summary": {k: list(v.values()) for k, v in body_catalog.items()},
                "appearance_preset_matches": appearance_preset_matches,
            }
            groups, all_model_paths = legacy.character_model_plan(core, component_plan, resource_data)
            if not groups:
                raise RuntimeError("Non ho trovato gruppi di personaggi da esportare.")
            report["characters_detected"] = len(groups)
            report["model_paths_requested"] = len(all_model_paths)
            report["appearance_colors_extracted"] = {
                group["name"]: {
                    key: value for key, value in (group.get("appearance_colors") or {}).items()
                    if isinstance(value, (list, tuple)) and len(value) >= 3
                }
                for group in groups
            }
            for group in groups:
                colors_found = [k for k, v in (group.get("appearance_colors") or {}).items() if v]
                say(f"  {group['name']}: {len(group['models'])} componenti; corpo {pathlib.PurePosixPath(group['body_source']).name}")
                say("    Colori preset recuperati: " + (", ".join(colors_found) if colors_found else "nessuno: uso tinte di ripiego"))

            say("\n[5/7] Estrazione automatica di modelli e texture dai PAK...")
            texture_aliases = set()
            for model_path in all_model_paths:
                texture_aliases.update(legacy.aliases_for_model(core, model_path))
            extraction = core.scan_archives(data_dir, mods_dir, all_model_paths, texture_aliases, work, log_lines)
            report["pak_archives_scanned"] = extraction["pak_archives_scanned"]
            report["pak_entries_scanned"] = extraction["pak_entries_scanned"]
            report["models_extracted"] = len(extraction["extracted_models"])
            report["textures_extracted"] = len(extraction["extracted_textures"])
            report["models_missing_from_archives"] = extraction["missing_models"]
            report["pak_archive_errors"] = len(extraction["archive_errors"])
            report["asset_extraction_errors"] = len(extraction["extraction_errors"])

            say("\n[6/7] Conversione dei modelli e collegamento delle texture...")
            source_to_glb = {}
            for i, item in enumerate(extraction["extracted_models"], 1):
                src = pathlib.Path(item["extracted_path"])
                out = models_dir / f"{item.get('asset_key', 'asset')}_{src.stem}.glb"
                say(f"  Modello {i}/{len(extraction['extracted_models'])}: {src.name}")
                legacy.convert_gr2(core, divine, item, out, log_lines)
                actual = item.get("actual_path", item.get("requested_path", ""))
                source_to_glb[core.norm_asset(actual)] = out

            by_base = {}
            for key, path in source_to_glb.items():
                by_base.setdefault(pathlib.PurePosixPath(key).name.casefold(), []).append(path)
            missing_required = []
            missing_optional = []
            for group in groups:
                kept_models = []
                for model in group["models"]:
                    key = core.norm_asset(model["source_path"])
                    glb = source_to_glb.get(key)
                    if glb is None:
                        candidates = by_base.get(pathlib.PurePosixPath(key).name.casefold(), [])
                        if len(candidates) == 1:
                            glb = candidates[0]
                    if glb is None or not glb.is_file():
                        if model.get("slot", "").casefold() in {"nakedbody", "head"}:
                            missing_required.append(f"{group['name']}: {model['source_path']}")
                        else:
                            missing_optional.append(f"{group['name']}: {model['source_path']}")
                        continue
                    model["glb_path"] = str(glb)
                    kept_models.append(model)
                group["models"] = kept_models
            if missing_required:
                raise RuntimeError("Mancano componenti obbligatorie (corpo o testa):\n" + "\n".join(missing_required))
            if missing_optional:
                report["warnings"].append("Alcuni accessori opzionali non sono stati trovati: " + "; ".join(missing_optional[:20]))

            for item in extraction["extracted_textures"]:
                src = pathlib.Path(item["extracted_path"])
                dest = dds_dir / f"{item['asset_key']}_{src.name.split('_', 1)[-1]}"
                if not dest.exists():
                    shutil.copy2(src, dest)

            texture_files = list(dds_dir.glob("*.dds"))
            texture_sets = legacy.parse_texture_sets(texture_files)
            report["texture_sets_found"] = len(texture_sets)
            for group in groups:
                is_tiefling = "tif_" in (group.get("head_source", "") + group["body_source"]).casefold()
                group["skin_tint"] = (0.67, 0.37, 0.32) if is_tiefling else (0.70, 0.55, 0.46)
                for model in group["models"]:
                    base, maps = legacy.match_texture_set(core, model["source_path"], texture_sets)
                    model["texture_set_base"] = base
                    model["texture_maps"] = maps
                    if maps:
                        say(f"    Texture {model['name']}: {base} [{', '.join(sorted(maps))}]")
                legacy.prepare_texture_images(texture_sets, [group], png_dir, {
                    "skin": group["skin_tint"],
                    "hair": (0.16, 0.075, 0.04) if is_tiefling else (0.07, 0.055, 0.045),
                    "horn": (0.38, 0.25, 0.22),
                    "metal": (0.60, 0.62, 0.66),
                    "standard": (0.65, 0.65, 0.65),
                })
                for model in group["models"]:
                    if model.get("png_maps") is not None:
                        model["png_maps"]["texture_set"] = model.get("texture_set_base") or ""

            manifest_path = work / "blender_manifest.json"
            manifest_path.write_text(json.dumps({"characters": groups}, ensure_ascii=False, indent=2), encoding="utf-8")
            blender_script = work / "blender_assembler.py"
            legacy.build_blender_script(blender_script)

            say("\n[7/7] Assemblaggio: un GLB completo per ogni personaggio...")
            cmd = [str(blender), "--background", "--factory-startup", "--python", str(blender_script), "--", str(manifest_path), str(blender_out)]
            say("  Avvio Blender in modalità automatica...")
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                  encoding="utf-8", errors="replace", timeout=2400, check=False)
            blender_output = proc.stdout or ""
            log_lines.append("\n===== BLENDER ASSEMBLY =====\n" + blender_output[-60000:])
            for line in blender_output.splitlines()[-40:]:
                say("  " + line[:350])
            if proc.returncode != 0:
                raise RuntimeError("Blender non è riuscito ad assemblare i personaggi. Vedi il log nella cartella di esportazione.")

            glb_outputs = sorted(blender_out.glob("*.glb"))
            if len(glb_outputs) != len(groups):
                raise RuntimeError(f"Sono stati creati {len(glb_outputs)} GLB su {len(groups)} personaggi rilevati.")
            assembly_report_path = blender_out / "blender_assembly_report.json"
            if not assembly_report_path.is_file():
                raise RuntimeError("Manca il report dell'assemblaggio Blender.")
            assembly_report = json.loads(assembly_report_path.read_text(encoding="utf-8"))
            assembly_by_name = {x.get("name"): x for x in assembly_report.get("characters", [])}

            blend_dir = output_dir / "Progetti_Blender"
            blend_dir.mkdir(exist_ok=True)
            for group, glb in zip(groups, glb_outputs):
                item_report = assembly_by_name.get(group["name"], {})
                statuses = item_report.get("models", [])
                body_ok = any(x.get("slot", "").casefold() == "nakedbody" and x.get("status") == "ok" for x in statuses)
                head_ok = any(x.get("slot", "").casefold() == "head" and x.get("status") == "ok" for x in statuses)
                if not body_ok or not head_ok:
                    raise RuntimeError(f"Il file {glb.name} non contiene sia corpo sia testa.")
                stats = legacy.inspect_glb(glb)
                if stats["meshes"] < 2:
                    raise RuntimeError(f"Il file {glb.name} contiene solo {stats['meshes']} mesh: assemblaggio incompleto.")
                if stats["images"] < 1:
                    report["warnings"].append(f"{glb.name}: nessuna immagine texture incorporata rilevata nel GLB.")
                dest_glb = output_dir / glb.name
                shutil.copy2(glb, dest_glb)
                blend_src = blender_out / (group["name"] + ".blend")
                if blend_src.is_file():
                    shutil.copy2(blend_src, blend_dir / blend_src.name)
                report["characters"].append({
                    "name": group["name"],
                    "body": group["body_source"],
                    "head": group["head_source"],
                    "models_requested": len(group["models"]),
                    "models_imported": sum(x.get("status") == "ok" for x in statuses),
                    "glb": dest_glb.name,
                    "glb_bytes": dest_glb.stat().st_size,
                    "glb_stats": stats,
                    "texture_sets": sorted({m.get("texture_set_base") for m in group["models"] if m.get("texture_set_base")}),
                    "texture_maps_by_model": [
                        {
                            "model": m.get("name"),
                            "texture_set": m.get("texture_set_base"),
                            "maps_found": sorted((m.get("texture_maps") or {}).keys()),
                        }
                        for m in group["models"]
                    ],
                    "appearance_colors": group.get("appearance_colors", {}),
                    "warnings": item_report.get("warnings", []),
                })

            # Preserve the source DDS maps too; the GLB has its converted images embedded.
            if texture_files:
                original_dir = output_dir / "Texture_DDS_originali"
                original_dir.mkdir(exist_ok=True)
                for tex in texture_files:
                    shutil.copy2(tex, original_dir / tex.name)
            png_files = list(png_dir.glob("*.png"))
            if png_files:
                png_out = output_dir / "Texture_PNG_usate"
                png_out.mkdir(exist_ok=True)
                for tex in png_files:
                    shutil.copy2(tex, png_out / tex.name)

            report["status"] = "completed"
            report["texture_dds_extracted"] = len(texture_files)
            report["texture_png_generated"] = len(png_files)
            report["optional_components_missing"] = missing_optional
            report["bank_errors"] = bank_errors[:100]
            report["archive_errors"] = extraction["archive_errors"][:100]
            report["extraction_errors"] = extraction["extraction_errors"][:100]
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            write_log(log_path, log_lines)

        say("\n============================================================")
        say("ESPORTAZIONE COMPLETATA")
        for item in report["characters"]:
            say(f"  {item['glb']} ({item['glb_bytes'] / 1024 / 1024:.1f} MB)")
        say("Cartella: " + str(output_dir))
        say("============================================================")
        try:
            if os.name == "nt":
                os.startfile(str(output_dir))
        except Exception:
            pass
        try:
            r = Tk(); r.withdraw(); r.attributes("-topmost", True)
            messagebox.showinfo("BG3 One-Click Exporter", f"Creati {len(report['characters'])} GLB completi.\n\nCartella:\n{output_dir}")
            r.destroy()
        except Exception:
            pass

    except Exception as exc:
        report["status"] = "error"
        report["error"] = str(exc)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log_lines.append("\n===== ERRORE =====\n" + traceback.format_exc())
        write_log(log_path, log_lines)
        say("\nERRORE: " + str(exc))
        say("Report: " + str(report_path))
        say("Log: " + str(log_path))
        try:
            r = Tk(); r.withdraw(); r.attributes("-topmost", True)
            messagebox.showerror("BG3 One-Click Exporter", str(exc) + f"\n\nLog:\n{log_path}")
            r.destroy()
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
