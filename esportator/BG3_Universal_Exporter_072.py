# -*- coding: utf-8 -*-
"""BG3 Universal Exporter 0.7 - character asset resolver/extractor.

This is an intermediate exporter build: it resolves appearance UUIDs, extracts
selected GR2/DDS assets from LSPK v18 archives, and converts GR2 to GLB with
LSLib/Divine. It does not yet assemble a single final character GLB/BLEND.
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import traceback
import uuid
import zipfile
import zlib
import xml.etree.ElementTree as ET
from tkinter import Tk, filedialog, messagebox

VERSION = "0.7.2"
BATCH_SIZE = 40
GUID_RE = re.compile(r"(?i)(?<![0-9a-f])([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?![0-9a-f])")
MODEL_EXTS = {".gr2"}
TEXTURE_EXTS = {".dds"}
ZERO_UUID = "00000000-0000-0000-0000-000000000000"


def say(msg: str):
    print(msg, flush=True)


def clean_uuid(value: str) -> str:
    return re.sub(r"[^0-9a-f]", "", str(value or "").lower())


def uuid_prefix(value: str) -> str:
    return clean_uuid(value)[:16]


def norm_asset(value: str) -> str:
    p = str(value or "").replace("\\", "/").strip().lstrip("/").casefold()
    while p.startswith("./"):
        p = p[2:]
    return p


def path_without_generated(value: str) -> str:
    p = norm_asset(value)
    return p[10:] if p.startswith("generated/") else p


def attrs_of(node: ET.Element) -> dict:
    result = {}
    for a in node.findall("attribute"):
        key = a.attrib.get("id", "")
        if not key:
            continue
        result[key] = a.attrib.get("value", a.attrib.get("handle", ""))
    return result


def tree_of(node: ET.Element) -> dict:
    return {
        "id": node.attrib.get("id", ""),
        "attributes": attrs_of(node),
        "children": [tree_of(c) for c in node.findall("./children/node")],
    }


def all_guids_in_node(node: ET.Element):
    for n in node.iter("node"):
        attrs = attrs_of(n)
        for aid, value in attrs.items():
            for m in GUID_RE.finditer(str(value)):
                yield m.group(1).lower(), n.attrib.get("id", ""), aid, str(value)


def run_divine(divine: pathlib.Path, args: list[str], label: str, log_lines: list[str], allow_nonzero=False, timeout=None):
    cmd = [str(divine)] + [str(x) for x in args]
    say(f"\n[{label}]")
    say("  " + subprocess.list2cmdline(cmd))
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(divine.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        log_lines.append(f"\n===== {label} | TIMEOUT =====\n{output}\n")
        raise RuntimeError(f"Divine ha superato il tempo massimo durante: {label}") from exc
    except Exception as exc:
        raise RuntimeError(f"Impossibile avviare Divine durante {label}: {exc}") from exc
    output = proc.stdout or ""
    # Keep a compact log per operation; Divine output can be very verbose.
    log_lines.append(f"\n===== {label} | exit={proc.returncode} =====\n{output[-12000:]}\n")
    if output.strip():
        for line in output.strip().splitlines()[-8:]:
            say("  " + line[:350])
    if proc.returncode != 0 and not allow_nonzero:
        raise RuntimeError(f"Divine ha restituito codice {proc.returncode} durante: {label}. Controlla il log.")
    return proc.returncode, output


def read_definitions(definitions_zip: pathlib.Path):
    records = []
    parse_errors = []
    by_uuid = {}
    by_prefix = collections.defaultdict(list)
    with zipfile.ZipFile(definitions_zip, "r") as z:
        members = [
            n for n in z.namelist()
            if n.lower().endswith(".lsx")
            and pathlib.PurePosixPath(n).name.casefold() in {
                "charactercreationappearancevisuals.lsx",
                "charactercreationsharedvisuals.lsx",
            }
        ]
        for member in members:
            try:
                root = ET.fromstring(z.read(member))
                region_node = root.find("region")
                region = region_node.attrib.get("id", "") if region_node is not None else ""
                for node in root.iter("node"):
                    attrs = attrs_of(node)
                    uid = attrs.get("UUID", "")
                    # Visual selections have UUID plus VisualResource and/or SlotName.
                    if not uid or not (attrs.get("VisualResource") or attrs.get("SlotName")):
                        continue
                    rec = {
                        "source": member,
                        "region": region,
                        "node_id": node.attrib.get("id", ""),
                        "attributes": attrs,
                    }
                    records.append(rec)
                    full = clean_uuid(uid)
                    if len(full) == 32:
                        by_uuid[full] = rec
                        by_prefix[full[:16]].append(rec)
            except Exception as exc:
                parse_errors.append({"file": member, "error": str(exc)})
    collisions = {k: v for k, v in by_prefix.items() if len(v) > 1}
    return records, by_uuid, by_prefix, parse_errors, collisions


def extract_and_convert_save(divine: pathlib.Path, save_file: pathlib.Path, work: pathlib.Path, log_lines: list[str]):
    extracted = work / "save_extracted"
    converted = work / "save_lsx"
    extracted.mkdir(parents=True, exist_ok=True)
    converted.mkdir(parents=True, exist_ok=True)
    run_divine(divine, ["-g", "bg3", "-a", "extract-package", "-s", str(save_file), "-d", str(extracted)], "Estrazione salvataggio", log_lines)
    lsf_files = list(extracted.rglob("*.lsf"))
    if not lsf_files:
        raise RuntimeError("Divine non ha estratto file LSF dal salvataggio. Il log contiene i dettagli.")
    run_divine(
        divine,
        ["-g", "bg3", "-a", "convert-resources", "--input-format", "lsf", "--output-format", "lsx", "-s", str(extracted), "-d", str(converted)],
        "Conversione salvataggio in formato leggibile",
        log_lines,
        allow_nonzero=True,
    )
    lsx_files = list(converted.rglob("*.lsx"))
    if not lsx_files:
        raise RuntimeError("Divine ha estratto il salvataggio ma non ha prodotto file LSX.")
    return extracted, converted, lsx_files


def read_save_components(lsx_files: list[pathlib.Path], save_extracted_dir: pathlib.Path | None = None):
    components = []
    all_save_guids = []
    errors = []
    save_info = None
    for path in lsx_files:
        try:
            root = ET.parse(path).getroot()
        except Exception as exc:
            errors.append({"file": str(path), "error": str(exc)})
            continue
        for g, node_id, attr, value in all_guids_in_node(root):
            all_save_guids.append({"guid": g, "file": path.name, "node_id": node_id, "attribute": attr, "value": value})
        # Prefer top-level AppearanceComponent nodes; if a nested one exists, it is still captured.
        for node in root.iter("node"):
            node_id = node.attrib.get("id", "")
            if "appearancecomponent" not in node_id.casefold():
                continue
            guids = []
            for g, child_id, attr, value in all_guids_in_node(node):
                guids.append({"guid": g, "node_id": child_id, "attribute": attr, "value": value})
            unique = sorted({x["guid"] for x in guids})
            if not unique:
                continue
            components.append({
                "file": path.name,
                "node_id": node_id,
                "tree": tree_of(node),
                "guid_records": guids,
                "guids": unique,
            })
    # Some BG3 versions wrap the component in a differently named node. If no explicit
    # AppearanceComponent was found, keep a fallback bucket of all save GUIDs.
    if not components and all_save_guids:
        components.append({
            "file": "fallback_all_save_guids",
            "node_id": "FallbackAllSaveGuids",
            "tree": None,
            "guid_records": all_save_guids,
            "guids": sorted({x["guid"] for x in all_save_guids}),
            "fallback": True,
        })
    search_root = save_extracted_dir if save_extracted_dir and save_extracted_dir.is_dir() else (lsx_files[0].parents[-2] if lsx_files and len(lsx_files[0].parents) > 1 else None)
    info_files = list(search_root.rglob("SaveInfo.json")) if search_root else []
    if info_files:
        try:
            save_info = json.loads(info_files[0].read_text(encoding="utf-8-sig"))
        except Exception:
            pass
    return components, all_save_guids, errors, save_info


def match_component_definitions(components, by_uuid, by_prefix, collisions):
    output = []
    total_matched = 0
    for ci, component in enumerate(components, 1):
        found = {}
        unmatched = []
        ambiguous = []
        for guid in component.get("guids", []):
            key = clean_uuid(guid)
            rec = by_uuid.get(key)
            method = "exact"
            if rec is None and len(key) == 32:
                prefix = key[:16]
                hits = by_prefix.get(prefix, [])
                if len(hits) == 1:
                    rec = hits[0]
                    method = "prefix64_unique"
                elif len(hits) > 1 or prefix in collisions:
                    ambiguous.append(guid)
                    continue
            if rec is None:
                unmatched.append(guid)
                continue
            uid = clean_uuid(rec.get("attributes", {}).get("UUID", ""))
            if uid:
                found[uid] = {
                    "save_guid": guid,
                    "match_method": method,
                    "definition": rec,
                }
        records = list(found.values())
        total_matched += len(records)
        output.append({
            "component_index": ci,
            "source_file": component.get("file"),
            "node_id": component.get("node_id"),
            "fallback": bool(component.get("fallback", False)),
            "save_guids": component.get("guids", []),
            "matched_visual_definitions": records,
            "unmatched_save_guids": unmatched,
            "ambiguous_save_guids": ambiguous,
        })
    return output, total_matched


def load_asset_index(index_zip: pathlib.Path | None):
    if not index_zip:
        return None
    with zipfile.ZipFile(index_zip, "r") as z:
        candidates = [n for n in z.namelist() if n.casefold().endswith("index.json")]
        if not candidates:
            raise RuntimeError("Il catalogo selezionato non contiene index.json.")
        data = json.loads(z.read(candidates[0]).decode("utf-8"))
    exact = {}
    by_base = collections.defaultdict(list)
    for archive in data.get("archives", []):
        for item in archive.get("matches", []):
            p = str(item.get("path", ""))
            rec = {"pak": archive.get("pak", ""), "path": p, "size": item.get("size")}
            exact[norm_asset(p)] = rec
            exact[path_without_generated(p)] = rec
            by_base[pathlib.PurePosixPath(p).name.casefold()].append(rec)
    return {"exact": exact, "by_base": by_base, "summary": data.get("summary", {})}


def parse_bank_tree(path: pathlib.Path, source_name: str, target_visual_ids: set, resource_matches: dict, body_catalog: dict):
    try:
        root = ET.parse(path).getroot()
    except Exception as exc:
        return f"XML non leggibile: {exc}"
    for node in root.iter("node"):
        attrs = attrs_of(node)
        src = attrs.get("SourceFile", "")
        name = attrs.get("Name", "")
        if src.casefold().endswith(".gr2") and ("body" in name.casefold() or "body" in src.casefold()):
            body_catalog.setdefault(source_name, {})[norm_asset(src)] = {
                "name": name,
                "source_file": src,
                "attributes": attrs,
            }
        rid = clean_uuid(attrs.get("ID", ""))
        matched = []
        if rid and rid in target_visual_ids:
            matched.append(rid)
        if not matched:
            # Some bank schemas expose the resource identifier under a non-ID attribute.
            for value in attrs.values():
                for m in GUID_RE.finditer(str(value)):
                    g = clean_uuid(m.group(1))
                    if g in target_visual_ids:
                        matched.append(g)
        if matched:
            rec = {
                "bank": source_name,
                "node_id": node.attrib.get("id", ""),
                "attributes": attrs,
                "tree": tree_of(node),
            }
            for guid in sorted(set(matched)):
                resource_matches.setdefault(guid, []).append(rec)
    return None


def convert_and_resolve_banks(divine: pathlib.Path, definitions_zip: pathlib.Path, work: pathlib.Path,
                              target_visual_ids: set, log_lines: list[str]):
    resource_matches = {}
    body_catalog = {}
    errors = []
    with zipfile.ZipFile(definitions_zip, "r") as z:
        bank_members = []
        for name in z.namelist():
            low = name.casefold()
            if not low.endswith(".lsf"):
                continue
            base = pathlib.PurePosixPath(low).name
            if base == "_merged.lsf" or base in {"charactercreationappearancevisuals.lsf", "charactercreationsharedvisuals.lsf"}:
                bank_members.append(name)
        if not bank_members:
            raise RuntimeError("Nel pacchetto non trovo i resource bank _merged.lsf.")
        say(f"\nResource bank da analizzare: {len(bank_members)}")
        for start in range(0, len(bank_members), BATCH_SIZE):
            batch = bank_members[start:start + BATCH_SIZE]
            batch_no = start // BATCH_SIZE + 1
            batch_in = work / f"bank_in_{batch_no:03d}"
            batch_out = work / f"bank_out_{batch_no:03d}"
            batch_in.mkdir(parents=True, exist_ok=True)
            batch_out.mkdir(parents=True, exist_ok=True)
            name_map = {}
            for offset, member in enumerate(batch):
                seq = start + offset + 1
                temp_name = f"bank_{seq:05d}_{pathlib.Path(member).name}"
                (batch_in / temp_name).write_bytes(z.read(member))
                name_map[pathlib.Path(temp_name).with_suffix(".lsx").name.casefold()] = member
            say(f"  Gruppo {batch_no}/{(len(bank_members) + BATCH_SIZE - 1) // BATCH_SIZE}: {len(batch)} file")
            rc, _ = run_divine(
                divine,
                ["-g", "bg3", "-a", "convert-resources", "--input-format", "lsf", "--output-format", "lsx", "-s", str(batch_in), "-d", str(batch_out)],
                f"Conversione resource bank {batch_no}",
                log_lines,
                allow_nonzero=True,
            )
            converted = list(batch_out.rglob("*.lsx"))
            if not converted:
                errors.append({"batch": batch_no, "files": batch, "error": f"Nessun LSX prodotto (codice {rc})."})
            for out in converted:
                original = name_map.get(out.name.casefold(), out.name)
                err = parse_bank_tree(out, original, target_visual_ids, resource_matches, body_catalog)
                if err:
                    errors.append({"source": original, "error": err})
            shutil.rmtree(batch_in, ignore_errors=True)
            shutil.rmtree(batch_out, ignore_errors=True)
            say(f"    Bank con risorse collegate: {len(resource_matches)} | Errori: {len(errors)}")
    return resource_matches, body_catalog, errors, len(bank_members)


def model_aliases(model_path: str):
    stem = pathlib.PurePosixPath(model_path).stem
    aliases = {stem.casefold()}
    replacements = [
        ("TIF_F_", "TIF_"), ("TIF_M_", "TIF_"),
        ("HUM_F_", "HUM_"), ("HUM_M_", "HUM_"),
        ("ELF_F_", "ELF_"), ("ELF_M_", "ELF_"),
        ("DRO_F_", "DRO_"), ("DRO_M_", "DRO_"),
    ]
    for old, new in replacements:
        if stem.startswith(old):
            aliases.add((new + stem[len(old):]).casefold())
    # Some BG3 head/hair texture sets use a shorter shared prefix.
    return sorted(aliases, key=len, reverse=True)


def derive_body_from_head(head_path: str):
    p = pathlib.PurePosixPath(head_path)
    stem = p.stem
    m = re.search(r"(?i)_Head_", stem)
    if not m:
        return None
    new_stem = stem[:m.start()] + "_Body_" + stem[m.end():]
    parent = str(p.parent).replace("\\_Anims\\", "\\_Models\\").replace("/_Anims/", "/_Models/")
    return str(pathlib.Path(parent) / (new_stem + p.suffix))


def is_pose_animation_asset(model_path: str) -> bool:
    """True for facial/body pose resources, not for the actual skinned mesh."""
    stem = pathlib.PurePosixPath(norm_asset(model_path)).stem.casefold()
    markers = (
        "_rig_", "_pose_", "_idle_", "_additive_", "_eyedarts_",
        "_tpose", "_rom_", "_pm_head_", "_talking_",
    )
    return any(marker in stem for marker in markers)


def head_family_from_path(head_path: str):
    """Return race folder and sex folder inferred from the head asset path."""
    parts = norm_asset(head_path).split("/")
    race = ""
    sex = ""
    try:
        idx = parts.index("characters")
        tail = parts[idx + 1:]
        if tail and tail[0] in {"_models", "_anims"}:
            tail = tail[1:]
        if tail:
            race = tail[0]
        for part in tail[1:]:
            if part in {"_female", "female"}:
                sex = "female"
                break
            if part in {"_male", "male"}:
                sex = "male"
                break
    except ValueError:
        pass
    return race, sex


def choose_body_candidates(component, body_catalog, resource_matches):
    """Find the race/gender NakedBody resource, rather than guessing from filename alone."""
    heads = []
    for item in component.get("matched_visual_definitions", []):
        attrs = item["definition"].get("attributes", {})
        if attrs.get("SlotName", "").casefold() != "head":
            continue
        vr = clean_uuid(attrs.get("VisualResource", ""))
        for rm in resource_matches.get(vr, []):
            src = rm.get("attributes", {}).get("SourceFile", "")
            if src.casefold().endswith(".gr2") and not is_pose_animation_asset(src):
                heads.append((src, rm.get("bank", "")))

    candidates = []
    seen_head = set()
    for head_path, head_bank in heads:
        hkey = norm_asset(head_path)
        if hkey in seen_head:
            continue
        seen_head.add(hkey)

        head_stem = pathlib.PurePosixPath(head_path).stem.casefold()
        prefix = re.split(r"_head_", head_stem, maxsplit=1)[0]
        variant = head_stem.split("_head_", 1)[1] if "_head_" in head_stem else ""
        race, sex = head_family_from_path(head_path)
        race_token = f"/characters/{race}/" if race else ""
        body_bank_token = f"[pak]_{sex}_body" if sex else ""
        derived = derive_body_from_head(head_path)
        derived_norm = norm_asset(derived) if derived else ""

        for candidate_bank, bank_records in body_catalog.items():
            bank_norm = norm_asset(candidate_bank)
            in_race_bank = bool(race_token and race_token in bank_norm)
            in_gender_body_bank = bool(body_bank_token and body_bank_token in bank_norm)
            in_mod_bank = bank_norm.startswith("mods/")
            for src, rec in bank_records.items():
                attrs = rec.get("attributes", {})
                slot = str(attrs.get("Slot", "")).casefold()
                name = str(rec.get("name") or attrs.get("Name", "")).casefold()
                src_norm = norm_asset(rec.get("source_file", src))
                stem = pathlib.PurePosixPath(src_norm).stem.casefold()

                # A character's base body is the NakedBody slot. Genitals, modesty
                # leaves, armor, clothing and pose resources are separate assets.
                if slot != "nakedbody" or not src_norm.endswith(".gr2"):
                    continue
                if is_pose_animation_asset(src_norm):
                    continue

                name_prefix_match = bool(prefix and name.startswith(prefix + "_body_"))
                source_prefix_match = bool(prefix and stem.startswith(prefix + "_body_"))
                derived_match = bool(derived_norm and src_norm == derived_norm)

                score = 100
                reasons = ["slot NakedBody"]
                if in_race_bank:
                    score += 1000
                    reasons.append("resource bank della stessa razza")
                if in_gender_body_bank:
                    score += 400
                    reasons.append("resource bank dello stesso sesso")
                if name_prefix_match:
                    score += 250
                    reasons.append("nome risorsa della stessa famiglia")
                if source_prefix_match:
                    score += 200
                    reasons.append("percorso modello della stessa famiglia")
                if derived_match:
                    score += 500
                    reasons.append("corrispondenza esatta col corpo derivato dalla testa")
                if variant and name_prefix_match:
                    suffix = name.split("_body_", 1)[1]
                    if suffix == variant or suffix.startswith(variant + "_"):
                        score += 250
                        reasons.append("variante coerente con la testa")
                if in_mod_bank:
                    score += 25
                    reasons.append("risorsa fornita da una mod")
                if "mannequin" in bank_norm or "mannequin" in name:
                    score -= 500
                if any(token in bank_norm for token in ("_cine/", "_world/", "_armor/", "_clothing/")):
                    score -= 1000
                # Do not let a same-race but wrong-sex/strong/child body outrank
                # the actual character body. A gender-specific bank or exact
                # family/path match is required.
                if not ((in_race_bank and in_gender_body_bank) or name_prefix_match or source_prefix_match or derived_match):
                    continue

                candidates.append({
                    "score": score,
                    "source_file": rec.get("source_file", src),
                    "bank": candidate_bank,
                    "name": rec.get("name", ""),
                    "slot": attrs.get("Slot", ""),
                    "reason": "; ".join(reasons),
                })

        # If no matching NakedBody resource exists, retain a low-confidence
        # derived path as a diagnostic fallback. It is not auto-selected.
        if derived and not any(norm_asset(c["source_file"]) == derived_norm for c in candidates):
            candidates.append({
                "score": 25,
                "source_file": derived,
                "bank": head_bank,
                "name": pathlib.PurePosixPath(derived).stem,
                "slot": "inferred",
                "reason": "percorso derivato dalla testa (da verificare)",
            })

    # Deduplicate by actual GR2 path, keeping the strongest race-specific record.
    best = {}
    for item in candidates:
        key = norm_asset(item["source_file"])
        if key not in best or item["score"] > best[key]["score"]:
            best[key] = item
    return sorted(best.values(), key=lambda x: (-x["score"], x["source_file"]))

def read_lspk_entries(pak: pathlib.Path, lz4_block):
    with pak.open("rb") as f:
        header = f.read(40)
        if len(header) < 40 or header[:4] != b"LSPK":
            raise ValueError("intestazione LSPK non valida")
        version = struct.unpack_from("<I", header, 4)[0]
        if version != 18:
            raise ValueError(f"versione PAK {version}, supportata solo la 18")
        archive_flags = header[20]
        if archive_flags & 4:
            raise ValueError("archivio solid: non supportato da questo estrattore")
        index_offset = struct.unpack_from("<Q", header, 8)[0]
        f.seek(index_offset)
        raw = f.read(8)
        if len(raw) != 8:
            raise ValueError("indice PAK incompleto")
        count, compressed_size = struct.unpack("<II", raw)
        if count > 3_000_000 or compressed_size > 512 * 1024 * 1024:
            raise ValueError("indice PAK oltre i limiti di sicurezza")
        compressed = f.read(compressed_size)
        index = lz4_block.decompress(compressed, uncompressed_size=count * 272)
        if len(index) != count * 272:
            raise ValueError("dimensione indice PAK non coerente")
        for i in range(count):
            rec = index[i * 272:(i + 1) * 272]
            name = rec[:256].split(b"\0", 1)[0].decode("utf-8", "replace")
            offset = int.from_bytes(rec[256:262], "little")
            part = rec[262]
            flags = rec[263]
            compressed_len, uncompressed_len = struct.unpack_from("<II", rec, 264)
            yield {
                "path": name,
                "offset": offset,
                "part": part,
                "flags": flags,
                "compressed_size": compressed_len,
                "size": uncompressed_len,
            }


def extract_lspk_entry(pak: pathlib.Path, entry: dict, lz4_block, zstd_module):
    part = int(entry["part"])
    data_file = pak if part == 0 else pak.with_name(f"{pak.stem}_{part}{pak.suffix}")
    if not data_file.is_file():
        raise FileNotFoundError(f"parte PAK mancante: {data_file.name}")
    with data_file.open("rb") as f:
        f.seek(int(entry["offset"]))
        payload = f.read(int(entry["compressed_size"]))
    if len(payload) != int(entry["compressed_size"]):
        raise IOError("dati PAK troncati")
    method = int(entry["flags"]) & 15
    expected = int(entry["size"])
    if method == 0:
        result = payload
    elif method == 1:
        result = zlib.decompress(payload)
    elif method == 2:
        result = lz4_block.decompress(payload, uncompressed_size=expected)
    elif method == 3:
        result = zstd_module.ZstdDecompressor().decompress(payload, max_output_size=expected)
    else:
        raise ValueError(f"metodo compressione {method} non supportato")
    if expected and len(result) != expected:
        raise IOError(f"dimensione estratta errata ({len(result)} != {expected})")
    return result


def scan_save_binary_for_visuals(save_file: pathlib.Path, by_uuid: dict, log_lines: list[str]):
    """Fallback reader for BG3 saves whose AppearanceComponent GUID arrays are not
    exposed as ordinary UUID strings by the LSF->LSX conversion.

    BG3 stores these values as .NET Guid byte arrays. The first 8 bytes identify
    the CharacterCreation UUID; the remaining 8 bytes are instance-specific.
    We index the unique 64-bit prefixes from the definition catalog and scan the
    decompressed LSF payloads in the LSV container.
    """
    import lz4.block
    import zstandard

    prefix_map = collections.defaultdict(list)
    for uid, rec in by_uuid.items():
        try:
            prefix = uuid.UUID(hex=uid).bytes_le[:8]
        except Exception:
            continue
        prefix_map[prefix].append(rec)

    collisions = {k.hex(): len(v) for k, v in prefix_map.items() if len(v) > 1}
    hits = []
    scanned_files = []
    skipped_files = []
    with save_file.open("rb") as f:
        header = f.read(40)
        if len(header) < 40 or header[:4] != b"LSPK":
            raise ValueError("Il salvataggio non ha un contenitore LSPK riconosciuto.")
        version = struct.unpack_from("<I", header, 4)[0]
        if version != 18:
            raise ValueError(f"Versione contenitore salvataggio {version}: il lettore binario supporta la 18.")
        if header[20] & 4:
            raise ValueError("Il salvataggio usa un archivio solid non supportato dal lettore binario.")

    for entry in read_lspk_entries(save_file, lz4.block):
        rel = str(entry.get("path", ""))
        if not rel.casefold().endswith(".lsf"):
            continue
        try:
            data = extract_lspk_entry(save_file, entry, lz4.block, zstandard)
        except Exception as exc:
            skipped_files.append({"file": rel, "error": str(exc)})
            continue
        scanned_files.append({"file": rel, "bytes": len(data)})
        # Fixed-size 8-byte dictionary lookup; avoids a huge regex and is fast
        # enough for the small LSF files in a save.
        for pos in range(max(0, len(data) - 7)):
            prefix = data[pos:pos + 8]
            records = prefix_map.get(prefix)
            if not records:
                continue
            if len(records) != 1 or pos + 16 > len(data):
                continue
            try:
                full_guid = str(uuid.UUID(bytes_le=data[pos:pos + 16]))
            except Exception:
                continue
            hits.append({
                "file": rel,
                "offset": pos,
                "guid": full_guid,
                "definition_uuid": records[0].get("attributes", {}).get("UUID", ""),
                "slot": records[0].get("attributes", {}).get("SlotName", ""),
                "definition_source": records[0].get("source", ""),
            })

    # Appearance selections are stored as contiguous 16-byte Guid fields.
    # A gap larger than 24 bytes starts a new group; preserve offsets in the
    # diagnostic so unusual mod/save layouts can be reviewed instead of guessed.
    hits.sort(key=lambda x: (x["file"].casefold(), x["offset"]))
    groups = []
    for hit in hits:
        if (not groups or groups[-1][0]["file"] != hit["file"]
                or hit["offset"] - groups[-1][-1]["offset"] > 24):
            groups.append([hit])
        else:
            groups[-1].append(hit)

    components = []
    for i, group in enumerate(groups, 1):
        unique = []
        seen = set()
        for hit in group:
            key = clean_uuid(hit["guid"])
            if key not in seen:
                seen.add(key)
                unique.append(hit["guid"])
        components.append({
            "file": group[0]["file"],
            "node_id": f"BinaryAppearanceGroup_{i}",
            "tree": None,
            "guid_records": [
                {"guid": h["guid"], "node_id": f"offset_{h['offset']}",
                 "attribute": "binary_uuid_prefix64", "value": h["guid"]}
                for h in group
            ],
            "guids": unique,
            "fallback": True,
            "binary_scan": True,
            "offset_start": group[0]["offset"],
            "offset_end": group[-1]["offset"],
        })

    diagnostic = {
        "method": "LSV raw LSF scan / .NET Guid prefix64",
        "save_file": save_file.name,
        "definition_prefix_count": len(prefix_map),
        "definition_prefix_collisions": collisions,
        "scanned_lsf_files": scanned_files,
        "skipped_lsf_files": skipped_files,
        "matched_guid_count": len(hits),
        "groups": [
            {"file": c["file"], "node_id": c["node_id"], "guid_count": len(c["guids"]),
             "offset_start": c["offset_start"], "offset_end": c["offset_end"],
             "slots": [h["slot"] for h in hits if h["file"] == c["file"] and c["offset_start"] <= h["offset"] <= c["offset_end"]]}
            for c in components
        ],
        "hits": hits,
    }
    log_lines.append("\n===== FALLBACK LETTURA BINARIA DEL SALVATAGGIO =====\n" +
                     json.dumps(diagnostic, ensure_ascii=False, indent=2) + "\n")
    say(f"  Lettura binaria di emergenza: {len(hits)} identificatori estetici in {len(components)} gruppi.")
    return components, diagnostic


def scan_archives(data_dir: pathlib.Path, mods_dir: pathlib.Path | None, model_paths: list[str], texture_aliases: set,
                  work: pathlib.Path, log_lines: list[str]):
    try:
        import lz4.block
        import zstandard
    except ImportError as exc:
        raise RuntimeError("Mancano i moduli Python lz4 e/o zstandard. Avvia il BAT che li installa automaticamente.") from exc

    wanted_exact = set()
    wanted_without_generated = set()
    wanted_bases = collections.defaultdict(list)
    for p in model_paths:
        wanted_exact.add(norm_asset(p))
        wanted_without_generated.add(path_without_generated(p))
        wanted_bases[pathlib.PurePosixPath(p).name.casefold()].append(p)

    archives = []
    for root in [data_dir, mods_dir]:
        if root and root.is_dir():
            archives.extend(sorted(root.rglob("*.pak")))
    archives = list(dict.fromkeys(p.resolve() for p in archives))
    # Textures_1.pak, VirtualTextures_2.pak, etc. are data shards referenced
    # by the parent PAK index, not independent LSPK archives. Scan only the
    # parent; extract_lspk_entry() will open the correct shard when needed.
    archive_paths = {p.resolve() for p in archives}
    filtered_archives = []
    for pak in archives:
        match = re.match(r"^(.*)_\d+$", pak.stem)
        parent_pak = pak.with_name((match.group(1) if match else "") + ".pak") if match else None
        if match and parent_pak and parent_pak.resolve() in archive_paths:
            continue
        filtered_archives.append(pak)
    archives = filtered_archives

    model_candidates = collections.defaultdict(list)
    texture_candidates = []
    loose_candidates = []
    archive_errors = []
    scanned = 0
    say(f"\nArchivio PAK da controllare: {len(archives)}")
    for ai, pak in enumerate(archives, 1):
        say(f"  [{ai}/{len(archives)}] {pak.name}")
        try:
            for entry in read_lspk_entries(pak, lz4.block):
                scanned += 1
                p = norm_asset(entry["path"])
                no_gen = path_without_generated(entry["path"])
                ext = pathlib.PurePosixPath(p).suffix.casefold()
                if ext == ".gr2":
                    if p in wanted_exact or no_gen in wanted_without_generated:
                        model_candidates[norm_asset(entry["path"])].append((pak, entry, "exact"))
                    else:
                        base = pathlib.PurePosixPath(p).name.casefold()
                        if base in wanted_bases:
                            model_candidates[norm_asset(entry["path"])].append((pak, entry, "basename_fallback"))
                elif ext == ".dds":
                    base = pathlib.PurePosixPath(p).name.casefold()
                    if any(base.startswith(alias + "_") or base == alias + ".dds" for alias in texture_aliases):
                        texture_candidates.append((pak, entry))
        except Exception as exc:
            archive_errors.append({"archive": str(pak), "error": str(exc)})

    # Resolve exact model paths first. If absent, use a unique basename candidate.
    selected_models = []
    missing_models = []
    for wanted in model_paths:
        exact_hits = []
        base_hits = []
        wnorm = norm_asset(wanted)
        wno = path_without_generated(wanted)
        wbase = pathlib.PurePosixPath(wanted).name.casefold()
        for cand_path, vals in model_candidates.items():
            for pak, entry, kind in vals:
                cno = path_without_generated(cand_path)
                if cand_path == wnorm or cno == wno:
                    exact_hits.append((pak, entry, cand_path))
                elif pathlib.PurePosixPath(cand_path).name.casefold() == wbase:
                    base_hits.append((pak, entry, cand_path))
        hits = exact_hits if exact_hits else base_hits
        if not hits:
            missing_models.append(wanted)
            continue
        # Keep unique archive/path pairs. Prefer exact path hits and include collisions for diagnostics.
        seen = set()
        for pak, entry, actual_path in hits:
            k = (str(pak), actual_path)
            if k in seen:
                continue
            seen.add(k)
            selected_models.append({"requested_path": wanted, "actual_path": actual_path, "pak": str(pak), "entry": entry, "match": "exact" if exact_hits else "basename_fallback"})

    # Include loose files in Mods when they match model names or texture aliases.
    if mods_dir and mods_dir.is_dir():
        model_bases = {pathlib.PurePosixPath(x).name.casefold() for x in model_paths}
        for f in mods_dir.rglob("*"):
            if not f.is_file():
                continue
            ext = f.suffix.casefold()
            base = f.name.casefold()
            if ext == ".gr2" and base in model_bases:
                loose_candidates.append({"path": str(f), "type": "model"})
            elif ext == ".dds" and any(base.startswith(alias + "_") for alias in texture_aliases):
                loose_candidates.append({"path": str(f), "type": "texture"})

    extract_dir = work / "extracted_assets"
    model_dir = extract_dir / "GR2"
    texture_dir = extract_dir / "DDS"
    model_dir.mkdir(parents=True, exist_ok=True)
    texture_dir.mkdir(parents=True, exist_ok=True)
    extracted_models = []
    extracted_textures = []
    extraction_errors = []

    # Extract selected models.
    for i, item in enumerate(selected_models, 1):
        pak = pathlib.Path(item["pak"])
        entry = item["entry"]
        actual = item["actual_path"]
        key = hashlib.sha1((str(pak) + "|" + actual).encode("utf-8")).hexdigest()[:10]
        dest = model_dir / f"{key}_{pathlib.PurePosixPath(actual).name}"
        try:
            dest.write_bytes(extract_lspk_entry(pak, entry, lz4.block, zstandard))
            item["extracted_path"] = str(dest)
            item["asset_key"] = key
            extracted_models.append(item)
        except Exception as exc:
            extraction_errors.append({"path": actual, "pak": str(pak), "error": str(exc)})

    # Textures may be present in several archives; preserve distinct source paths.
    texture_seen = set()
    for pak, entry in texture_candidates:
        p = norm_asset(entry["path"])
        key = (str(pak), p)
        if key in texture_seen:
            continue
        texture_seen.add(key)
        asset_key = hashlib.sha1((str(pak) + "|" + p).encode("utf-8")).hexdigest()[:10]
        dest = texture_dir / f"{asset_key}_{pathlib.PurePosixPath(p).name}"
        try:
            dest.write_bytes(extract_lspk_entry(pak, entry, lz4.block, zstandard))
            extracted_textures.append({"path": entry["path"], "pak": str(pak), "extracted_path": str(dest), "asset_key": asset_key, "size": dest.stat().st_size})
        except Exception as exc:
            extraction_errors.append({"path": entry["path"], "pak": str(pak), "error": str(exc)})

    # Loose files: copy only exact model names and related DDS candidates.
    for item in loose_candidates:
        src = pathlib.Path(item["path"])
        key = hashlib.sha1(str(src).encode("utf-8")).hexdigest()[:10]
        try:
            if item["type"] == "model":
                dest = model_dir / f"{key}_{src.name}"
                shutil.copy2(src, dest)
                extracted_models.append({"requested_path": src.name, "actual_path": str(src), "pak": "LOOSE_MOD", "extracted_path": str(dest), "asset_key": key, "match": "loose_mod"})
            else:
                dest = texture_dir / f"{key}_{src.name}"
                shutil.copy2(src, dest)
                extracted_textures.append({"path": str(src), "pak": "LOOSE_MOD", "extracted_path": str(dest), "asset_key": key, "size": dest.stat().st_size})
        except Exception as exc:
            extraction_errors.append({"path": str(src), "error": str(exc)})

    return {
        "pak_archives_scanned": len(archives),
        "pak_entries_scanned": scanned,
        "archive_errors": archive_errors,
        "selected_models": selected_models,
        "missing_models": missing_models,
        "extracted_models": extracted_models,
        "extracted_textures": extracted_textures,
        "extraction_errors": extraction_errors,
        "extract_dir": extract_dir,
    }


def convert_models_to_glb(divine: pathlib.Path, extracted_models: list, output_zip: zipfile.ZipFile, log_lines: list[str]):
    report = []
    for i, item in enumerate(extracted_models, 1):
        src = pathlib.Path(item["extracted_path"])
        key = item.get("asset_key") or hashlib.sha1(str(src).encode()).hexdigest()[:10]
        out = src.with_suffix(".glb")
        say(f"\n[Modello {i}/{len(extracted_models)}] {src.name}")
        try:
            if out.exists():
                out.unlink()
            rc, output = run_divine(
                divine,
                ["--loglevel", "all", "-g", "bg3", "-s", str(src), "-d", str(out), "-i", "gr2", "-o", "glb", "-a", "convert-model", "-e", "flip-uvs"],
                f"Conversione GR2 {src.name}",
                log_lines,
                allow_nonzero=True,
                timeout=240,
            )
            valid = False
            if out.is_file() and out.stat().st_size >= 20:
                with out.open("rb") as f:
                    header = f.read(12)
                valid = header[:4] == b"glTF" and struct.unpack_from("<I", header, 4)[0] == 2 and struct.unpack_from("<I", header, 8)[0] == out.stat().st_size
            if rc != 0 or not valid:
                raise RuntimeError(f"Conversione non valida (codice {rc})")
            zip_name = f"models_glb/{key}_{src.stem}.glb"
            output_zip.write(out, zip_name)
            report.append({"source_path": item.get("actual_path"), "pak": item.get("pak"), "glb": zip_name, "status": "ok", "bytes": out.stat().st_size})
            say("  GLB creato")
        except Exception as exc:
            report.append({"source_path": item.get("actual_path"), "pak": item.get("pak"), "status": "error", "error": str(exc)})
            # Keep raw GR2 so the asset is not lost if the local converter needs fixing.
            try:
                output_zip.write(src, f"models_gr2/{key}_{src.name}")
            except Exception:
                pass
            say(f"  ERRORE: {exc}")
    return report


def build_model_plan(component_matches, resource_matches, body_catalog):
    all_model_paths = []
    component_output = []
    for comp in component_matches:
        selected = []
        for item in comp.get("matched_visual_definitions", []):
            definition = item["definition"]
            attrs = definition.get("attributes", {})
            vr = clean_uuid(attrs.get("VisualResource", ""))
            linked = resource_matches.get(vr, []) if vr and vr != clean_uuid(ZERO_UUID) else []
            item_models = []
            skipped_animations = []
            for rm in linked:
                src = rm.get("attributes", {}).get("SourceFile", "")
                if not src.casefold().endswith(".gr2"):
                    continue
                model_info = {
                    "source_file": src,
                    "bank": rm.get("bank"),
                    "name": rm.get("attributes", {}).get("Name", ""),
                    "resource_id": vr,
                }
                if is_pose_animation_asset(src):
                    skipped_animations.append(model_info)
                    continue
                item_models.append(model_info)
                all_model_paths.append(src)
            selected.append({
                "save_guid": item.get("save_guid"),
                "match_method": item.get("match_method"),
                "definition_source": definition.get("source"),
                "definition_node": definition.get("node_id"),
                "definition": attrs,
                "resource_id": vr,
                "resource_matches": linked,
                "models": item_models,
                "animation_models_skipped": skipped_animations,
                "status": "model_found" if item_models else (
                    "animation_only" if skipped_animations else
                    ("resource_found_no_model" if linked else "resource_not_resolved")
                ),
            })
        comp_out = {
            "component_index": comp.get("component_index"),
            "source_file": comp.get("source_file"),
            "node_id": comp.get("node_id"),
            "fallback": comp.get("fallback"),
            "matched_visuals": selected,
        }
        body_candidates = choose_body_candidates(comp, body_catalog, resource_matches)
        comp_out["body_candidates"] = body_candidates[:20]
        if body_candidates:
            top = body_candidates[0]
            next_score = body_candidates[1]["score"] if len(body_candidates) > 1 else -1
            if top["score"] > next_score and top.get("slot", "").casefold() == "nakedbody":
                comp_out["inferred_body"] = top
                all_model_paths.append(top["source_file"])
        component_output.append(comp_out)

    dedup = {}
    for p in all_model_paths:
        if p and p.casefold().endswith(".gr2"):
            dedup.setdefault(norm_asset(p), p)
    return component_output, list(dedup.values())

def main():
    root = Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    definitions_path = filedialog.askopenfilename(
        parent=root,
        title="Seleziona BG3_Definizioni_Universali.zip",
        filetypes=[("Pacchetto definizioni", "*.zip"), ("Tutti i file", "*.*")],
    )
    if not definitions_path:
        root.destroy(); return
    save_path = filedialog.askopenfilename(
        parent=root,
        title="Seleziona il salvataggio BG3 (.lsv)",
        filetypes=[("Salvataggi BG3", "*.lsv"), ("Tutti i file", "*.*")],
    )
    if not save_path:
        root.destroy(); return
    divine_path = filedialog.askopenfilename(
        parent=root,
        title="Seleziona Divine.exe (LSLib)",
        filetypes=[("Divine.exe", "Divine.exe"), ("Eseguibili", "*.exe"), ("Tutti i file", "*.*")],
    )
    if not divine_path:
        root.destroy(); return
    data_path = filedialog.askdirectory(
        parent=root,
        title="Seleziona la cartella Data di Baldur's Gate 3",
        initialdir=r"G:\Baldurs Gate 3\Data" if pathlib.Path(r"G:\Baldurs Gate 3\Data").is_dir() else str(pathlib.Path(save_path).parent),
    )
    if not data_path:
        root.destroy(); return
    local = os.environ.get("LOCALAPPDATA", "")
    default_mods = pathlib.Path(local) / "Larian Studios" / "Baldur's Gate 3" / "Mods"
    mods_path = filedialog.askdirectory(
        parent=root,
        title="Seleziona la cartella Mods (facoltativo: Annulla per saltare)",
        initialdir=str(default_mods) if default_mods.is_dir() else str(pathlib.Path(data_path)),
    )
    output_path = filedialog.asksaveasfilename(
        parent=root,
        title="Dove salvare il pacchetto di esportazione?",
        initialfile="BG3_Universal_Export_072.zip",
        defaultextension=".zip",
        filetypes=[("Archivio ZIP", "*.zip")],
    )
    root.destroy()
    if not output_path:
        return

    definitions = pathlib.Path(definitions_path).resolve()
    save_file = pathlib.Path(save_path).resolve()
    divine = pathlib.Path(divine_path).resolve()
    data_dir = pathlib.Path(data_path).resolve()
    mods_dir = pathlib.Path(mods_path).resolve() if mods_path else None
    output = pathlib.Path(output_path).resolve()
    log_lines = []
    report = {
        "format": "BG3 Universal Exporter intermediate asset package",
        "version": VERSION,
        "status": "started",
        "definitions_package": definitions.name,
        "save_file": save_file.name,
        "data_folder": data_dir.name,
        "mods_folder_selected": bool(mods_dir),
        "divine_exe": divine.name,
        "warnings": [],
    }
    log_path = output.with_suffix(".log.txt")

    try:
        for p, label in [(definitions, "Pacchetto definizioni"), (save_file, "Salvataggio"), (divine, "Divine.exe"), (data_dir, "Cartella Data")]:
            if not p.exists():
                raise FileNotFoundError(f"{label} non trovato: {p}")
        if divine.name.casefold() != "divine.exe":
            raise ValueError("Devi selezionare il file Divine.exe di LSLib.")
        granny_candidates = [divine.parent / "granny2.dll", divine.parent.parent / "granny2.dll"]
        granny_found = any(p.is_file() for p in granny_candidates)
        if not granny_found:
            report["warnings"].append("granny2.dll non trovato accanto a Divine.exe o nella cartella superiore: la conversione GR2 potrebbe fallire.")
            say("ATTENZIONE: granny2.dll non trovato. I modelli verranno comunque estratti; la conversione potrebbe non riuscire.")

        say("============================================================")
        say(f" BG3 UNIVERSAL EXPORTER {VERSION}")
        say("============================================================")
        say("Non modifica il gioco, i PAK, le mod o il salvataggio.")
        say("Il risultato contiene i modelli statici selezionati e le texture trovate; le pose facciali vengono escluse dalla conversione. Non è ancora un singolo personaggio assemblato.")

        with tempfile.TemporaryDirectory(prefix="BG3_Universal_072_") as tmp:
            work = pathlib.Path(tmp)

            say("\n[1/6] Lettura del catalogo di razze e componenti...")
            definitions, by_uuid, by_prefix, def_errors, collisions = read_definitions(definitions)
            report["definition_records"] = len(definitions)
            report["definition_uuid_count"] = len(by_uuid)
            report["definition_prefix_collisions"] = len(collisions)
            report["definition_parse_errors"] = len(def_errors)
            if collisions:
                report["warnings"].append("Alcuni UUID condividono lo stesso prefisso a 64 bit: questi casi non verranno associati automaticamente.")

            say("\n[2/6] Lettura del personaggio nel salvataggio...")
            save_extracted, save_lsx_dir, save_lsx_files = extract_and_convert_save(divine, save_file, work, log_lines)
            components, all_save_guids, save_errors, save_info = read_save_components(save_lsx_files, save_extracted)
            report["save_lsf_count"] = len(list(save_extracted.rglob("*.lsf")))
            report["save_lsx_count"] = len(save_lsx_files)
            report["appearance_component_count"] = len(components)
            report["save_guid_count"] = len(all_save_guids)
            report["save_parse_errors"] = len(save_errors)
            report["save_info"] = save_info
            if not components:
                raise RuntimeError("Non ho trovato GUID nel salvataggio da collegare alle definizioni.")

            say("\n[3/6] Collegamento automatico delle scelte estetiche...")
            component_matches, total_matched = match_component_definitions(components, by_uuid, by_prefix, collisions)
            report["matched_visual_definitions"] = total_matched
            report["components_with_matches"] = sum(bool(x["matched_visual_definitions"]) for x in component_matches)
            if total_matched == 0:
                say("  Il formato leggibile non ha esposto gli identificatori estetici. Provo la lettura binaria diretta del salvataggio...")
                binary_components, binary_diagnostic = scan_save_binary_for_visuals(save_file, by_uuid, log_lines)
                report["binary_save_scan"] = {
                    "matched_guid_count": binary_diagnostic["matched_guid_count"],
                    "groups": binary_diagnostic["groups"],
                    "skipped_lsf_files": binary_diagnostic["skipped_lsf_files"],
                }
                if binary_components:
                    components = binary_components
                    component_matches, total_matched = match_component_definitions(components, by_uuid, by_prefix, collisions)
                    report["appearance_component_count"] = len(components)
                    report["matched_visual_definitions"] = total_matched
                    report["components_with_matches"] = sum(bool(x["matched_visual_definitions"]) for x in component_matches)
                    report["save_guid_count"] = sum(len(x.get("guids", [])) for x in components)
                    say(f"  Collegamento recuperato: {total_matched} definizioni in {len(components)} gruppi.")
            if total_matched == 0:
                raise RuntimeError("Non sono riuscito a collegare gli identificatori del salvataggio al catalogo. Invia il file .log.txt e il .diagnostic.json creati accanto al risultato.")
            target_visual_ids = set()
            for comp in component_matches:
                for item in comp["matched_visual_definitions"]:
                    vr = clean_uuid(item["definition"].get("attributes", {}).get("VisualResource", ""))
                    if len(vr) == 32 and vr != clean_uuid(ZERO_UUID):
                        target_visual_ids.add(vr)
            report["visual_resource_ids_to_resolve"] = len(target_visual_ids)

            say("\n[4/6] Ricerca dei modelli nei resource bank...")
            resource_matches, body_catalog, bank_errors, bank_total = convert_and_resolve_banks(
                divine, definitions_path and pathlib.Path(definitions_path), work, target_visual_ids, log_lines
            )
            report["resource_banks_total"] = bank_total
            report["visual_resources_resolved"] = len(resource_matches)
            report["resource_bank_errors"] = len(bank_errors)

            component_plan, model_paths = build_model_plan(component_matches, resource_matches, body_catalog)
            report["model_paths_requested"] = len(model_paths)
            report["body_models_selected"] = sum(1 for c in component_plan if c.get("inferred_body"))
            report["facial_animation_models_skipped"] = sum(
                len(v.get("animation_models_skipped", []))
                for c in component_plan for v in c.get("matched_visuals", [])
            )
            if not model_paths:
                raise RuntimeError("Le scelte estetiche sono state trovate, ma non ho ricavato percorsi GR2 dai resource bank.")

            say("\n[5/6] Estrazione dei modelli e delle texture dai PAK...")
            aliases = set()
            for p in model_paths:
                aliases.update(model_aliases(p))
            extraction = scan_archives(data_dir, mods_dir, model_paths, aliases, work, log_lines)
            report["pak_archives_scanned"] = extraction["pak_archives_scanned"]
            report["pak_entries_scanned"] = extraction["pak_entries_scanned"]
            report["models_extracted"] = len(extraction["extracted_models"])
            report["textures_extracted"] = len(extraction["extracted_textures"])
            report["models_missing"] = extraction["missing_models"]
            report["pak_errors"] = len(extraction["archive_errors"])
            report["asset_extraction_errors"] = len(extraction["extraction_errors"])

            say("\n[6/6] Conversione dei modelli GR2 in GLB...")
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as outzip:
                model_conversion = convert_models_to_glb(divine, extraction["extracted_models"], outzip, log_lines)
                for item in extraction["extracted_textures"]:
                    p = pathlib.Path(item["extracted_path"])
                    try:
                        outzip.write(p, f"textures_dds/{item['asset_key']}_{p.name.split('_', 1)[-1]}")
                    except Exception as exc:
                        extraction["extraction_errors"].append({"path": item.get("path"), "error": f"ZIP texture: {exc}"})
                outzip.writestr("character_manifest.json", json.dumps(component_plan, ensure_ascii=False, indent=2))
                outzip.writestr("resource_resolution.json", json.dumps({
                    "resource_matches": resource_matches,
                    "body_catalog_summary": {k: list(v.values()) for k, v in body_catalog.items()},
                }, ensure_ascii=False, indent=2))
                outzip.writestr("save_appearance_components.json", json.dumps(components, ensure_ascii=False, indent=2))
                outzip.writestr("definition_parse_errors.json", json.dumps(def_errors, ensure_ascii=False, indent=2))
                outzip.writestr("save_parse_errors.json", json.dumps(save_errors, ensure_ascii=False, indent=2))
                outzip.writestr("resource_bank_errors.json", json.dumps(bank_errors, ensure_ascii=False, indent=2))
                outzip.writestr("asset_extraction_report.json", json.dumps({
                    "selected_models": [{k: v for k, v in x.items() if k != "entry"} for x in extraction["selected_models"]],
                    "missing_models": extraction["missing_models"],
                    "extracted_models": [{k: v for k, v in x.items() if k != "entry"} for x in extraction["extracted_models"]],
                    "extracted_textures": [{k: v for k, v in x.items() if k != "entry"} for x in extraction["extracted_textures"]],
                    "archive_errors": extraction["archive_errors"],
                    "extraction_errors": extraction["extraction_errors"],
                }, ensure_ascii=False, indent=2))
                outzip.writestr("model_conversion_report.json", json.dumps(model_conversion, ensure_ascii=False, indent=2))
                report["models_converted"] = sum(x.get("status") == "ok" for x in model_conversion)
                report["model_conversion_errors"] = sum(x.get("status") != "ok" for x in model_conversion)
                report["status"] = "completed_with_assets" if report["models_converted"] else "completed_without_glb"
                outzip.writestr("report.json", json.dumps(report, ensure_ascii=False, indent=2))
                outzip.writestr("divine_log.txt", "\n".join(log_lines))
                outzip.writestr("LEGGIMI.txt", (
                    f"BG3 UNIVERSAL EXPORTER {VERSION}\n\n"
                    "Questo pacchetto contiene i modelli del personaggio convertiti singolarmente in GLB e le texture DDS trovate.\n"
                    "Non è ancora un unico personaggio assemblato: la fusione di corpo, testa, capelli, corna, piercing, vestiti e scheletro è il passaggio successivo.\n\n"
                    "File principali:\n"
                    "- character_manifest.json: componenti estetiche riconosciute e modelli collegati\n"
                    "- models_glb/: modelli GR2 convertiti in GLB\n"
                    "- textures_dds/: texture originali estratte\n"
                    "- resource_resolution.json: collegamenti tra definizioni e modelli\n"
                    "- report.json: riepilogo dell'operazione\n"
                    "- divine_log.txt: log di LSLib\n"
                ))

            log_path.write_text("\n".join(log_lines), encoding="utf-8", errors="replace")
            say("\n============================================================")
            say("PACCHETTO CREATO")
            say(f"Definizioni estetiche collegate: {total_matched}")
            say(f"Modelli estratti: {report.get('models_extracted', 0)}")
            say(f"Modelli convertiti in GLB: {report.get('models_converted', 0)}")
            say(f"Texture DDS estratte: {report.get('textures_extracted', 0)}")
            say(f"Risultato: {output}")
            say(f"Log: {log_path}")
            say("============================================================")
            try:
                r = Tk(); r.withdraw(); r.attributes("-topmost", True)
                messagebox.showinfo(
                    "BG3 Universal Exporter",
                    f"Pacchetto creato:\n{output}\n\n"
                    f"Componenti estetiche collegate: {total_matched}\n"
                    f"Modelli convertiti: {report.get('models_converted', 0)}\n"
                    f"Texture estratte: {report.get('textures_extracted', 0)}\n\n"
                    "Carica qui BG3_Universal_Export_071.zip.\n"
                    "Questo passaggio prepara le parti: l'assemblaggio in un unico personaggio è ancora da completare."
                )
                r.destroy()
            except Exception:
                pass
    except Exception as exc:
        report["status"] = "error"
        report["error"] = str(exc)
        try:
            log_path.write_text("\n".join(log_lines) + "\n\nERROR:\n" + traceback.format_exc(), encoding="utf-8", errors="replace")
            diagnostic_path = output.with_suffix(".diagnostic.json")
            diagnostic_path.write_text(json.dumps({
                "report": report,
                "log_path": str(log_path),
                "traceback": traceback.format_exc(),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        traceback.print_exc()
        say("\nERRORE: " + str(exc))
        say("Log: " + str(log_path))
        try:
            r = Tk(); r.withdraw(); r.attributes("-topmost", True)
            messagebox.showerror("BG3 Universal Exporter interrotto", str(exc) + "\n\nIl log è stato salvato accanto al risultato, se il percorso era valido.")
            r.destroy()
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        try:
            input("Errore non gestito. Premi Invio per chiudere...")
        except Exception:
            pass
        sys.exit(1)
