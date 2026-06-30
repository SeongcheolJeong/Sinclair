#!/usr/bin/env python3
"""Build a Sinclair-readable index of CameraE2E lens and sensor assets."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from camera_e2e_bridge import DEFAULT_CAMERA_E2E_ROOT, DEFAULT_OUTPUT_DIR, check_live_import


def run_inner_index(camera_e2e_root: Path, python_status: dict[str, Any]) -> dict[str, Any]:
    if not python_status.get("available"):
        return {
            "schemaVersion": 1,
            "generatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
            "sourceRoot": str(camera_e2e_root),
            "lensAssets": [],
            "sensorAssets": [],
            "warnings": ["CameraE2E Python is not available; asset index could not be generated."],
        }

    code = r"""
import datetime as dt
import json
import re
import sqlite3
import sys
from pathlib import Path

import numpy as np

camera_e2e_root = Path(sys.argv[1])
sys.path.insert(0, str(camera_e2e_root / "src"))

from pyisetcam import AssetStore, oi_create, oi_get, sensor_create, sensor_get
from pyisetcam.sensor import _sensor_from_upstream_model


def rel(path, root):
    return path.relative_to(root).as_posix()


def option_id(prefix, value):
    return prefix + ":" + value.replace("/", "__").replace(" ", "_")


def summarize_oi(store, relative_path):
    try:
        oi = oi_create("ray trace", store.resolve(relative_path), asset_store=store)
        return (
            f"RT diagonal FOV {float(oi_get(oi, 'optics rt fov')):.1f} deg, "
            f"F/{float(oi_get(oi, 'optics fnumber')):.2f}, "
            f"{float(oi_get(oi, 'optics focal length', 'mm')):.2f} mm"
        ), True
    except Exception as exc:
        return f"Raytrace load check failed: {type(exc).__name__}: {exc}", False


def make_sensor(store, sensor_type, variant=None):
    if variant:
        return sensor_create(sensor_type, variant, asset_store=store)
    return sensor_create(sensor_type, asset_store=store)


def summarize_sensor(store, sensor_type, variant=None):
    try:
        sensor = make_sensor(store, sensor_type, variant)
        notes = []
        if isinstance(sensor, list):
            notes.append(f"constructor returned {len(sensor)} sensors; runner uses the first one")
            sensor = sensor[0]
        size = [int(x) for x in np.asarray(sensor_get(sensor, "size"), dtype=int).reshape(-1)]
        pixel = [float(x) * 1.0e6 for x in np.asarray(sensor_get(sensor, "pixel size"), dtype=float).reshape(-1)]
        nbits = int(sensor_get(sensor, "nbits"))
        summary = f"{size[0]}x{size[1]}, {pixel[0]:.2f} um, {nbits}-bit"
        return summary, notes, True
    except Exception as exc:
        return f"Constructor check failed: {type(exc).__name__}: {exc}", [], False


def catalog_lens_summary(relative_path, path):
    parsed = parse_catalog_lens(relative_path, path)
    if not parsed["applies"]:
        return "Catalog lens file available, but no focal/FOV metadata was found.", False
    parts = []
    if parsed.get("focalLengthMm") is not None:
        parts.append(f"{parsed['focalLengthMm']:.2f} mm")
    if parsed.get("fNumber") is not None:
        parts.append(f"F/{parsed['fNumber']:.2f}")
    if parsed.get("fovDeg") is not None:
        parts.append(f"{parsed['fovDeg']:.1f} deg FOV")
    return "Catalog approximation applies " + ", ".join(parts), True


def parse_catalog_lens(relative_path, path):
    name = path.stem
    description = ""
    focal_mm = None
    f_number = None
    fov_deg = None
    try:
        if path.suffix.lower() == ".json":
            payload = json.loads(path.read_text(encoding="utf-8"))
            name = str(payload.get("name") or name).strip() or name
            description = str(payload.get("description") or "")
            metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
            focal = metadata.get("focalLength")
            if focal is not None:
                focal_value = float(focal)
                focal_mm = focal_value * 1000.0 if focal_value < 1.0 else focal_value
            fnum = metadata.get("fNumber")
            if fnum is not None:
                f_number = float(fnum)
            surfaces = payload.get("surfaces") if isinstance(payload.get("surfaces"), list) else []
            if f_number is None and focal_mm is not None and surfaces:
                apertures = [float(surface.get("semi_aperture", 0.0)) for surface in surfaces if isinstance(surface, dict)]
                max_diameter = 2.0 * max(apertures or [0.0])
                if max_diameter > 0.0:
                    f_number = focal_mm / max_diameter
        elif path.suffix.lower() == ".dat":
            text = path.read_text(encoding="latin1", errors="ignore")
            for line in text.splitlines():
                if line.lower().startswith("# name:"):
                    name = line.split(":", 1)[1].strip() or name
                elif line.lower().startswith("# description:"):
                    description = line.split(":", 1)[1].strip()
            match = re.search(r"Focal length.*?\\n\\s*([0-9.]+)", text, flags=re.IGNORECASE | re.DOTALL)
            if match:
                focal_mm = float(match.group(1))
        elif path.suffix.lower() == ".mat":
            description = "Focus lookup table; geometry is inferred from filename."
    except Exception:
        pass

    fov_match = re.search(r"([0-9]+(?:\\.[0-9]+)?)deg", name, flags=re.IGNORECASE)
    if fov_match:
        fov_deg = float(fov_match.group(1))
    focal_match = re.search(r"([0-9]+(?:\\.[0-9]+)?)mm", name, flags=re.IGNORECASE)
    if focal_mm is None and focal_match:
        focal_mm = float(focal_match.group(1))

    return {
        "relativePath": relative_path,
        "name": name,
        "description": description,
        "focalLengthMm": focal_mm,
        "fNumber": f_number,
        "fovDeg": fov_deg,
        "applies": focal_mm is not None or f_number is not None or fov_deg is not None,
    }


def sensor_file_summary(store, relative_path):
    try:
        data = store.load_mat(relative_path)
    except Exception as exc:
        return "sensorFile", False, f"MAT load check failed: {type(exc).__name__}: {exc}", ["Unsupported by live runner."]

    data_array = np.asarray(data.get("data", np.empty(0)), dtype=float)
    wavelengths = np.asarray(data.get("wavelength", np.empty(0)), dtype=float).reshape(-1)
    lower = relative_path.lower()
    if "sensor" in data:
        try:
            sensor = _sensor_from_upstream_model(relative_path, asset_store=store)
            size = [int(x) for x in np.asarray(sensor_get(sensor, "size"), dtype=int).reshape(-1)]
            pixel = [float(x) * 1.0e6 for x in np.asarray(sensor_get(sensor, "pixel size"), dtype=float).reshape(-1)]
            return "sensorModelFile", True, f"Sensor model {size[0]}x{size[1]}, {pixel[0]:.2f} um", []
        except Exception as exc:
            return "sensorModelFile", False, f"Sensor model load failed: {type(exc).__name__}: {exc}", ["Unsupported by live runner."]
    if wavelengths.size and data_array.size:
        channels = 1 if data_array.ndim == 1 else int(data_array.shape[1])
        if "/irfilters/" in lower:
            return "irFilter", True, f"IR filter spectral curve, {wavelengths.size} samples", []
        if "/photodetectors/" in lower or (channels == 1 and "qe" in lower):
            return "photoDetectorQe", True, f"Photodetector QE curve, {wavelengths.size} samples", []
        return "spectralFilter", True, f"Spectral filter bank, {channels} channels, {wavelengths.size} samples", []
    return "sensorFile", False, "No supported sensor/filter/QE payload found.", ["Unsupported by live runner."]


def compact_metadata(values):
    clean = {}
    for key, value in values.items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            clean[key] = value
        elif isinstance(value, (list, tuple)):
            primitive = [item for item in value if isinstance(item, (str, int, float, bool))]
            if primitive:
                clean[key] = primitive[:12]
    return clean


def is_monochrome_cfa(value):
    return "mono" in str(value or "").lower()


def stack_config_metadata(stack_config, cfa_pattern=None):
    path = Path(str(stack_config or ""))
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    geometry = payload.get("geometry_um") if isinstance(payload.get("geometry_um"), dict) else {}
    materials = payload.get("materials") if isinstance(payload.get("materials"), dict) else {}
    cfa_materials = [key for key in materials if str(key).startswith("cfa_")]
    monochrome = is_monochrome_cfa(cfa_pattern)
    metadata = {
        "stackName": payload.get("name"),
        "calibrationMode": (payload.get("calibration_status") or {}).get("mode")
        if isinstance(payload.get("calibration_status"), dict)
        else None,
        "stackPixelPitchUm": geometry.get("pitch"),
        "stackCfaThicknessUm": geometry.get("cfa_thickness"),
        "stackSiliconThicknessUm": geometry.get("si_thickness"),
        "stackMicrolensHeightUm": geometry.get("lens_height"),
        "stackMicrolensEdgeGapUm": geometry.get("lens_edge_gap"),
        "metalEdgeWidthUm": geometry.get("metal_edge_width"),
        "spectralSource": "ImageSensorDB monochrome clear-filter/QE proxy stack"
        if monochrome
        else "ImageSensorDB RGB CFA n/k proxy stack"
        if {"cfa_red", "cfa_green", "cfa_blue"}.issubset(set(cfa_materials))
        else None,
        "spectralMode": "monochrome" if monochrome else "rgb_cfa" if cfa_materials else None,
        "cfaMaterialCount": len(cfa_materials),
    }
    if monochrome:
        return metadata
    for color in ("red", "green", "blue"):
        item = materials.get(f"cfa_{color}")
        if isinstance(item, dict):
            metadata[f"cfa{color.title()}NkTable"] = item.get("nk_table")
    return metadata


def load_db_catalog(camera_e2e_root):
    path = camera_e2e_root / "reports" / "db_catalog" / "camerae2e_db_catalog.json"
    if not path.exists():
        return [], f"CameraE2E DB catalog not found: {path}"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload.get("entries", []), None
    except Exception as exc:
        return [], f"CameraE2E DB catalog load failed: {type(exc).__name__}: {exc}"


def load_sensor_db_report_summary(camera_e2e_root):
    path = camera_e2e_root / "reports" / "sensor_db" / "sensor_db_summary.json"
    if not path.exists():
        return {}, path.parent, f"CameraE2E ImageSensorDB report summary not found: {path}"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {}, path.parent, f"CameraE2E ImageSensorDB report summary load failed: {type(exc).__name__}: {exc}"
    records = payload.get("records", [])
    if not isinstance(records, list):
        return {}, path.parent, f"CameraE2E ImageSensorDB report summary has unsupported records shape: {path}"
    by_code = {
        str(record.get("code") or "").strip(): record
        for record in records
        if isinstance(record, dict) and str(record.get("code") or "").strip()
    }
    return by_code, path.parent, None


def load_reference_sensor_template_analysis():
    root = Path("/Users/seongcheoljeong/FDTD/runs/reference_sensor_template_analysis_all_records")
    path = root / "analysis_catalog.json"
    if not path.exists():
        return {}, root, f"Reference sensor template analysis not found: {path}"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {}, root, f"Reference sensor template analysis load failed: {type(exc).__name__}: {exc}"
    records = payload.get("records", [])
    if not isinstance(records, list):
        return {}, root, f"Reference sensor template analysis has unsupported records shape: {path}"
    by_code = {
        str(record.get("code") or "").strip(): record
        for record in records
        if isinstance(record, dict) and str(record.get("code") or "").strip()
    }
    return by_code, root, None


def resolve_report_image(report_root, report_record, image_key):
    if not isinstance(report_record, dict):
        return None
    images = report_record.get("images") if isinstance(report_record.get("images"), dict) else {}
    image_path = images.get(image_key)
    if not image_path:
        return None
    # These active_* files are generic latest-run boards, not per-sensor static DB evidence.
    # Showing them under every ImageSensorDB record makes OCL / field / impact look duplicated.
    if image_key in {"ocl_response", "field_response", "camerae2e_impact"} and Path(str(image_path)).name.startswith("active_"):
        return None
    return str((Path(report_root) / str(image_path)).resolve())


def reference_asset_filename(value):
    text = str(value or "reference_cad").strip()
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text)
    return text.strip("._-") or "reference_cad"


def reference_template_metadata(reference_record):
    if not isinstance(reference_record, dict):
        return {}
    template = reference_record.get("template") if isinstance(reference_record.get("template"), dict) else {}
    files = template.get("files") if isinstance(template.get("files"), dict) else {}
    counts = template.get("counts") if isinstance(template.get("counts"), dict) else {}
    params = reference_record.get("template_parameters") if isinstance(reference_record.get("template_parameters"), dict) else {}
    step_path = str(files.get("step") or "")
    fcstd_path = str(Path(step_path).with_name("model.FCStd")) if step_path else ""
    reference_asset_id = reference_asset_filename(reference_record.get("sensor_id") or template.get("template_id"))
    reference_render_dir = Path("public/assets/camera-e2e/reference-cad-renders")
    cad_render_path = reference_render_dir / f"{reference_asset_id}_cad_render.png"
    cad_glb_path = reference_render_dir / f"{reference_asset_id}_cad_mesh.glb"
    return {
        "referenceTemplateSensorId": reference_record.get("sensor_id"),
        "referenceTemplateSourceId": reference_record.get("source_template_id"),
        "referenceTemplateId": template.get("template_id"),
        "referenceTemplateLabel": template.get("label"),
        "referenceTemplateStatus": template.get("status"),
        "referenceTemplateTruthLevel": template.get("source_truth_level"),
        "referenceTemplateFreecadOpenable": template.get("freecad_openable"),
        "referenceTemplateStepSource": step_path or None,
        "referenceTemplateBrepSource": files.get("brep"),
        "referenceTemplateFcstdSource": fcstd_path if fcstd_path and Path(fcstd_path).exists() else None,
        "referenceTemplateGeometryImportSource": files.get("geometry_import"),
        "referenceTemplateParametersSource": files.get("parameters"),
        "referenceTemplateAssumptionLedgerSource": files.get("assumption_ledger"),
        "referenceTemplateFootprintPreviewSource": files.get("footprint_preview"),
        "referenceTemplateCadRenderSource": str(cad_render_path.resolve()) if cad_render_path.exists() else None,
        "referenceTemplateCadGlbSource": str(cad_glb_path.resolve()) if cad_glb_path.exists() else None,
        "referenceTemplateCadRenderStatus": "rendered" if cad_render_path.exists() else "not generated",
        "referenceTemplateNx": params.get("nx"),
        "referenceTemplateNz": params.get("nz"),
        "referenceTemplateCfaPattern": params.get("cfa_pattern"),
        "referenceTemplateSplitMode": params.get("split_mode"),
        "referenceTemplateShieldMode": params.get("shield_mode"),
        "referenceTemplatePitchUm": params.get("pitch_um"),
        "referenceTemplateSiThicknessUm": params.get("si_thickness_um"),
        "referenceTemplatePassivationThicknessUm": params.get("passivation_thickness_um"),
        "referenceTemplateOpticalSpacerThicknessUm": params.get("passivation_thickness_um"),
        "referenceTemplateOpticalSpacerRole": "optical_stack_residual_planarization_ild_passivation_proxy",
        "referenceTemplateCfaThicknessUm": params.get("cfa_thickness_um"),
        "referenceTemplateLensHeightUm": params.get("lens_height_um"),
        "referenceTemplateDtiWidthUm": params.get("dti_width_um"),
        "referenceTemplateDtiDepthUm": params.get("dti_depth_um"),
        "referenceTemplatePdDepthMinUm": params.get("pd_depth_min_um"),
        "referenceTemplatePdDepthMaxUm": params.get("pd_depth_max_um"),
        "referenceTemplateCountSilicon": counts.get("silicon"),
        "referenceTemplateCountCfa": counts.get("cfa"),
        "referenceTemplateCountOcl": counts.get("ocl"),
        "referenceTemplateCountDti": counts.get("dti"),
        "referenceTemplateCountPhotodiode": counts.get("photodiode"),
        "referenceTemplateNotes": [str(note) for note in (template.get("notes") or [])[:5]]
        if isinstance(template.get("notes"), list)
        else None,
    }


def add_lens_db_assets(camera_e2e_root, lens_assets, warnings):
    entries, warning = load_db_catalog(camera_e2e_root)
    if warning:
        warnings.append(warning)
        return
    seen_dbs = set()
    for entry in entries:
        if entry.get("family") != "lens" or entry.get("status") not in {"active", "available", "fallback"}:
            continue
        db_path = Path(str(entry.get("path") or ""))
        if not db_path.exists() or db_path in seen_dbs:
            continue
        seen_dbs.add(db_path)
        db_name = str(entry.get("name") or db_path.stem)
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        summary = metadata.get("summary") if isinstance(metadata.get("summary"), dict) else {}
        psf_summary = metadata.get("raytrace_psf_summary") if isinstance(metadata.get("raytrace_psf_summary"), dict) else {}
        try:
            con = sqlite3.connect(db_path)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                '''
                select
                    simulation_id, lens_id, company, publication_number, configuration,
                    readiness, simulation_status, simulation_model,
                    focal_length_mm, f_number, field_of_view_deg, image_height_mm,
                    half_field_deg, surface_count, asphere_count
                from simulation_results
                where simulation_status in ('camerae2e_ready', 'partial')
                order by
                    case simulation_status when 'camerae2e_ready' then 0 else 1 end,
                    company, lens_id, configuration
                '''
            ).fetchall()
            con.close()
        except Exception as exc:
            warnings.append(f"LensDB read failed for {db_name}: {type(exc).__name__}: {exc}")
            continue

        for row in rows:
            sim_id = str(row["simulation_id"])
            status = str(row["simulation_status"] or "")
            focal = row["focal_length_mm"]
            fnum = row["f_number"]
            fov = row["field_of_view_deg"]
            company = str(row["company"] or "Unknown")
            publication = str(row["publication_number"] or "")
            config = str(row["configuration"] or "base")
            label = f"{company} {publication} · {sim_id}"
            metrics = []
            if focal is not None:
                metrics.append(f"{float(focal):.2f} mm")
            if fnum is not None:
                metrics.append(f"F/{float(fnum):.2f}")
            if fov is not None:
                metrics.append(f"{float(fov):.1f} deg FOV")
            metrics.append(status)
            lens_assets.append({
                "id": option_id("lens-db", f"{db_name}:{sim_id}"),
                "label": label,
                "path": f"lensdb:{db_name}:{sim_id}",
                "type": str(row["simulation_model"] or "lens_db"),
                "variant": config,
                "kind": "lensDbEntry",
                "testable": status == "camerae2e_ready",
                "summary": " · ".join(metrics),
                "dbName": "LensDB",
                "source": db_name,
                "metadata": compact_metadata({
                    "dbPath": str(db_path),
                    "simulationId": sim_id,
                    "lensId": row["lens_id"],
                    "company": company,
                    "publicationNumber": publication,
                    "configuration": config,
                    "readiness": row["readiness"],
                    "simulationStatus": status,
                    "simulationModel": row["simulation_model"],
                    "focalLengthMm": float(focal) if focal is not None else None,
                    "fNumber": float(fnum) if fnum is not None else None,
                    "fieldOfViewDeg": float(fov) if fov is not None else None,
                    "imageHeightMm": float(row["image_height_mm"]) if row["image_height_mm"] is not None else None,
                    "surfaceCount": int(row["surface_count"]) if row["surface_count"] is not None else None,
                    "asphereCount": int(row["asphere_count"]) if row["asphere_count"] is not None else None,
                    "dbLensCount": int(summary.get("lenses", 0)) if summary.get("lenses") is not None else None,
                    "dbPsfGenerated": int(psf_summary.get("generated", 0)) if psf_summary.get("generated") is not None else None,
                }),
                "notes": [
                    "LensDB entry provides patent/surface/proxy optics metadata. Matched PSF evidence is used only when the CameraE2E runner can map this simulation_id to a raytrace PSF asset.",
                ],
            })


def add_image_sensor_db_assets(camera_e2e_root, sensor_assets, warnings):
    entries, warning = load_db_catalog(camera_e2e_root)
    if warning:
        warnings.append(warning)
        return
    report_records, report_root, report_warning = load_sensor_db_report_summary(camera_e2e_root)
    if report_warning:
        warnings.append(report_warning)
    reference_records, _, reference_warning = load_reference_sensor_template_analysis()
    if reference_warning:
        warnings.append(reference_warning)
    catalog_paths = []
    for entry in entries:
        if entry.get("name") == "fdtd_sensor_stack_catalog":
            params = entry.get("parameters") if isinstance(entry.get("parameters"), dict) else {}
            catalog_paths.append(Path(str(params.get("catalog_path") or entry.get("path") or "")))
        elif entry.get("family") == "sensor" and str(entry.get("path") or "").endswith("sensor_catalog.json"):
            catalog_paths.append(Path(str(entry.get("path"))))
    if not catalog_paths:
        catalog_paths.append(Path("/Users/seongcheoljeong/FDTD/sensor_db/sensor_catalog.json"))

    seen = set()
    for catalog_path in catalog_paths:
        if catalog_path in seen:
            continue
        seen.add(catalog_path)
        if not catalog_path.exists():
            warnings.append(f"ImageSensorDB catalog not found: {catalog_path}")
            continue
        try:
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            records = catalog.get("records", [])
        except Exception as exc:
            warnings.append(f"ImageSensorDB catalog load failed: {type(exc).__name__}: {exc}")
            continue
        if not isinstance(records, list):
            warnings.append(f"ImageSensorDB catalog has unsupported records shape: {catalog_path}")
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            code = str(record.get("code") or "").strip()
            metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
            derived = record.get("derived_specs") if isinstance(record.get("derived_specs"), dict) else {}
            generated = record.get("generated_files") if isinstance(record.get("generated_files"), dict) else {}
            manufacturer = str(metadata.get("manufacturer") or "Unknown")
            device = str(metadata.get("device_name") or metadata.get("device_part_number") or code or "sensor")
            pitch = derived.get("pixel_pitch_um")
            optical_format = derived.get("optical_format")
            architecture = derived.get("pixel_architecture") or derived.get("microlens_type")
            stack_config = str(generated.get("stack_config") or "")
            tcad_profile = str(generated.get("tcad_profile") or "")
            cfa_pattern = derived.get("cfa_pattern")
            stack_meta = stack_config_metadata(stack_config, cfa_pattern)
            cfa_pattern_inferred = False
            if not cfa_pattern and stack_meta.get("spectralSource"):
                cfa_pattern = "bayer"
                cfa_pattern_inferred = True
            path_key = stack_config or f"imagesensordb:{code}"
            summary_parts = []
            if pitch is not None:
                try:
                    summary_parts.append(f"{float(pitch):.2f} um pixel")
                except Exception:
                    summary_parts.append(f"{pitch} pixel")
            if optical_format:
                summary_parts.append(str(optical_format))
            if cfa_pattern:
                summary_parts.append(f"{cfa_pattern}{' inferred' if cfa_pattern_inferred else ''}")
            if architecture:
                summary_parts.append(str(architecture))
            if not summary_parts:
                summary_parts.append("sensor stack record")
            report_record = report_records.get(code)
            report_notes = report_record.get("notes") if isinstance(report_record, dict) and isinstance(report_record.get("notes"), list) else []
            cad_template = report_record.get("cad_template") if isinstance(report_record, dict) and isinstance(report_record.get("cad_template"), dict) else {}
            reference_record = reference_records.get(code)
            reference_meta = reference_template_metadata(reference_record)
            if is_monochrome_cfa(cfa_pattern) and reference_meta:
                raw_reference_cfa = reference_meta.get("referenceTemplateCfaPattern")
                reference_notes = reference_meta.get("referenceTemplateNotes")
                if not isinstance(reference_notes, list):
                    reference_notes = []
                reference_meta = {
                    **reference_meta,
                    "referenceTemplateRawCfaPattern": raw_reference_cfa,
                    "referenceTemplateCfaPattern": "monochrome/clear",
                    "referenceTemplateFootprintPreviewSource": None,
                    "referenceTemplateNotes": [
                        "Monochrome sensor: RGB CFA footprint preview is suppressed; semantic preview uses clear/mono filter.",
                        *reference_notes,
                    ][:6],
                }
            sensor_assets.append({
                "id": option_id("image-sensor-db", code or path_key),
                "label": f"{manufacturer} {device}",
                "path": path_key,
                "type": "image_sensor_db",
                "variant": code,
                "kind": "imageSensorDbEntry",
                "testable": bool(stack_config or tcad_profile),
                "summary": " · ".join(summary_parts),
                "dbName": "ImageSensorDB",
                "source": catalog_path.name,
                "metadata": compact_metadata({
                    "catalogPath": str(catalog_path),
                    "code": code,
                    "manufacturer": manufacturer,
                    "deviceName": device,
                    "analysisYear": metadata.get("analysis_year"),
                    "reportType": metadata.get("report_type"),
                    "pixelPitchUm": float(pitch) if isinstance(pitch, (int, float)) else None,
                    "opticalFormat": str(optical_format) if optical_format else None,
                    "pixelArchitecture": str(architecture) if architecture else None,
                    "cfaPattern": str(cfa_pattern) if cfa_pattern else None,
                    "cfaPatternInferred": cfa_pattern_inferred,
                    "cfaThicknessUm": derived.get("cfa_thickness_um") or stack_meta.get("stackCfaThicknessUm"),
                    "cfaThicknessMinUm": derived.get("cfa_thickness_min_um"),
                    "cfaThicknessMaxUm": derived.get("cfa_thickness_max_um"),
                    "colorFilterPitchUm": derived.get("color_filter_pitch_um"),
                    "activeSiThicknessUm": derived.get("active_si_thickness_um") or stack_meta.get("stackSiliconThicknessUm"),
                    "resolutionMp": derived.get("resolution_mp"),
                    "resolutionX": derived.get("resolution_x"),
                    "resolutionY": derived.get("resolution_y"),
                    "opticalStackHeightUm": derived.get("optical_stack_height_um"),
                    "microlensHeightUm": stack_meta.get("stackMicrolensHeightUm"),
                    "microlensEdgeGapUm": stack_meta.get("stackMicrolensEdgeGapUm"),
                    "metalEdgeWidthUm": stack_meta.get("metalEdgeWidthUm"),
                    "spectralSource": stack_meta.get("spectralSource"),
                    "spectralMode": stack_meta.get("spectralMode"),
                    "cfaRedNkTable": stack_meta.get("cfaRedNkTable"),
                    "cfaGreenNkTable": stack_meta.get("cfaGreenNkTable"),
                    "cfaBlueNkTable": stack_meta.get("cfaBlueNkTable"),
                    "calibrationMode": stack_meta.get("calibrationMode"),
                    "stackConfig": stack_config,
                    "tcadProfile": tcad_profile,
                    "sensorDbReportLabel": report_record.get("label") if isinstance(report_record, dict) else None,
                    "sensorDbSensorId": report_record.get("sensor_id") if isinstance(report_record, dict) else None,
                    "sensorDbCadSourceStatus": report_record.get("cad_source_status") if isinstance(report_record, dict) else None,
                    "sensorDbCadTemplateId": cad_template.get("template_id") if isinstance(cad_template, dict) else None,
                    "sensorDbCadTruthLevel": cad_template.get("truth_level") if isinstance(cad_template, dict) else None,
                    "sensorDbCadTemplatePreviewSource": cad_template.get("preview_svg") if isinstance(cad_template, dict) else None,
                    "sensorDbCadTemplateImageSource": resolve_report_image(report_root, report_record, "cad_template"),
                    "sensorDbStructureImageSource": resolve_report_image(report_root, report_record, "structure"),
                    "sensorDbTcadCollectionImageSource": resolve_report_image(report_root, report_record, "tcad_collection"),
                    "sensorDbOclResponseImageSource": resolve_report_image(report_root, report_record, "ocl_response"),
                    "sensorDbFieldResponseImageSource": resolve_report_image(report_root, report_record, "field_response"),
                    "sensorDbCameraE2EImpactImageSource": resolve_report_image(report_root, report_record, "camerae2e_impact"),
                    "sensorDbNotes": [str(note) for note in report_notes[:4]],
                    **reference_meta,
                }),
                "notes": [
                    "ImageSensorDB entry selects FDTD/TCAD stack provenance and generated stack/profile paths. Product-grade metrics still require a matched live FDTD/DevSim run.",
                ],
            })


store = AssetStore.default()
snapshot = store.ensure()
warnings = []

raytrace_paths = sorted(
    p for p in (snapshot / "data" / "optics").glob("*.mat")
    if p.is_file() and any(token in p.name.lower() for token in ["zemax", "wide", "fisheye", "ray", "rt", "double"])
)
lens_reference_paths = sorted(
    p for p in (snapshot / "data" / "lens").glob("*")
    if p.is_file() and p.suffix.lower() in {".json", ".dat", ".mat"}
)[:120]

lens_assets = []
for path in raytrace_paths:
    relative_path = rel(path, snapshot)
    summary, testable = summarize_oi(store, relative_path)
    lens_assets.append({
        "id": option_id("optics", relative_path),
        "label": path.stem,
        "path": relative_path,
        "kind": "raytraceOptics",
        "testable": testable,
        "summary": summary,
        "notes": ["Applied with oi_create('ray trace', asset) before numeric overrides."],
    })
for path in lens_reference_paths:
    relative_path = rel(path, snapshot)
    summary, testable = catalog_lens_summary(relative_path, path)
    lens_assets.append({
        "id": option_id("catalog-lens", relative_path),
        "label": path.name,
        "path": relative_path,
        "kind": "catalogLens",
        "testable": testable,
        "summary": summary,
        "notes": ["Applied as a catalog approximation: focal length, F-number, FOV, and lens identity are used; surface PSF requires raytrace optics."],
    })

add_lens_db_assets(camera_e2e_root, lens_assets, warnings)

sensor_specs = [
    ("default", None, "Default Bayer GRBG"),
    ("bayer-rggb", None, "Bayer RGGB"),
    ("bayer-grbg", None, "Bayer GRBG"),
    ("bayer-gbrg", None, "Bayer GBRG"),
    ("bayer-bggr", None, "Bayer BGGR"),
    ("monochrome", None, "Monochrome"),
    ("rgbw", None, "RGBW interleaved"),
    ("rccc", None, "RCCC automotive"),
    ("grbc", None, "GRBC automotive"),
    ("ycmy", None, "YCMY"),
    ("mt9v024", "rgb", "MT9V024 RGB"),
    ("mt9v024", "rgbw", "MT9V024 RGBW"),
    ("mt9v024", "rccc", "MT9V024 RCCC"),
    ("mt9v024", "mono", "MT9V024 mono"),
    ("ar0132at", "rgb", "AR0132AT RGB"),
    ("ar0132at", "rgbw", "AR0132AT RGBW"),
    ("ar0132at", "rccc", "AR0132AT RCCC"),
    ("imx363", None, "Sony IMX363 / Pixel 4a"),
    ("imx490-small", None, "Sony IMX490 small"),
    ("imx490-large", None, "Sony IMX490 large"),
    ("nikond100", None, "Nikon D100"),
    ("ovt-small", None, "OVT small pixel"),
    ("ovt-large", None, "OVT large pair"),
    ("imec44", None, "IMEC 4x4 VIS"),
]

sensor_assets = []
for sensor_type, variant, label in sensor_specs:
    summary, notes, testable = summarize_sensor(store, sensor_type, variant)
    sensor_assets.append({
        "id": option_id("sensor", f"{sensor_type}:{variant or ''}"),
        "label": label,
        "type": sensor_type,
        "variant": variant or "",
        "kind": "sensorConstructor",
        "testable": testable,
        "summary": summary,
        "notes": notes,
    })

sensor_file_paths = sorted(
    p for p in (snapshot / "data" / "sensor").rglob("*")
    if p.is_file() and p.suffix.lower() == ".mat"
)[:120]
for path in sensor_file_paths:
    relative_path = rel(path, snapshot)
    kind, testable, summary, notes = sensor_file_summary(store, relative_path)
    sensor_assets.append({
        "id": option_id("sensor-file", relative_path),
        "label": path.name,
        "path": relative_path,
        "kind": kind,
        "testable": testable,
        "summary": summary,
        "notes": notes,
    })

add_image_sensor_db_assets(camera_e2e_root, sensor_assets, warnings)

print(json.dumps({
    "schemaVersion": 2,
    "generatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
    "sourceRoot": str(camera_e2e_root),
    "snapshotRoot": str(snapshot),
    "lensAssets": lens_assets,
    "sensorAssets": sensor_assets,
    "warnings": warnings,
}, indent=2))
"""

    command = [str(python_status["python"]), "-c", code, str(camera_e2e_root)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=90, check=False)
    if result.returncode != 0:
        return {
            "schemaVersion": 1,
            "generatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
            "sourceRoot": str(camera_e2e_root),
            "lensAssets": [],
            "sensorAssets": [],
            "warnings": [result.stderr.strip() or result.stdout.strip() or "CameraE2E asset index failed."],
        }
    return json.loads(result.stdout)


SENSOR_DB_IMAGE_KEYS = {
    "referenceTemplateCadRenderSource": "referenceTemplateCadRenderUrl",
    "referenceTemplateFootprintPreviewSource": "referenceTemplateFootprintPreviewUrl",
    "sensorDbCadTemplateImageSource": "sensorDbCadTemplateImageUrl",
    "sensorDbStructureImageSource": "sensorDbStructureImageUrl",
    "sensorDbTcadCollectionImageSource": "sensorDbTcadCollectionImageUrl",
    "sensorDbOclResponseImageSource": "sensorDbOclResponseImageUrl",
    "sensorDbFieldResponseImageSource": "sensorDbFieldResponseImageUrl",
    "sensorDbCameraE2EImpactImageSource": "sensorDbCameraE2EImpactImageUrl",
}


SENSOR_DB_PUBLIC_ASSET_KEYS = {
    "referenceTemplateCadGlbSource": "referenceTemplateCadGlbUrl",
}

FDTD_CRA_ANALYSIS_ROOTS = [
    Path("/Users/seongcheoljeong/FDTD/runs/reference_sensor_cra_analysis_imx900_smoke"),
    Path("/Users/seongcheoljeong/FDTD/runs/reference_sensor_cra_analysis_all_records_smoke"),
    Path("/Users/seongcheoljeong/FDTD/runs/reference_sensor_cra_analysis"),
]


FDTD_CRA_COPY_KEYS = {
    "fdtdCraCameraLutSource": "fdtdCraCameraLutUrl",
    "fdtdCraSummaryCsvSource": "fdtdCraSummaryCsvUrl",
    "fdtdCraLongCsvSource": "fdtdCraLongCsvUrl",
    "fdtdCraTcadGenerationProfileSource": "fdtdCraTcadGenerationProfileUrl",
    "fdtdCraTcadGenerationMapSource": "fdtdCraTcadGenerationMapUrl",
    "fdtdCraResponseMapsSource": "fdtdCraResponseMapsUrl",
    "fdtdCraFocalMapsSource": "fdtdCraFocalMapsUrl",
}


def public_asset_url(source_path: Path, output: Path) -> str | None:
    public_root = output.parents[2].resolve()
    try:
        relative = source_path.resolve().relative_to(public_root)
    except ValueError:
        return None
    return f"/{relative.as_posix()}"


def public_safe_asset_filename(value: Any, fallback: str = "asset") -> str:
    text = str(value or fallback).strip()
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text)
    return text.strip("._-") or fallback


def sensor_code_from_id(sensor_id: str) -> str | None:
    match = re.match(r"^(def|dep)_(\d{4})_(\d{3})_", str(sensor_id or ""), flags=re.IGNORECASE)
    if not match:
        return None
    return f"{match.group(1).upper()}-{match.group(2)}-{match.group(3)}"


def safe_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def summarize_fdtd_lut(lut_path: Path, root: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(lut_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    ocl_layout = payload.get("ocl_layout") if isinstance(payload.get("ocl_layout"), dict) else {}
    sensor_stack = payload.get("sensor_stack") if isinstance(payload.get("sensor_stack"), dict) else {}
    sensor_id = str(ocl_layout.get("name") or lut_path.parents[1].name)
    summaries = payload.get("summaries") if isinstance(payload.get("summaries"), list) else []
    cases = payload.get("cases") if isinstance(payload.get("cases"), list) else []
    channels = sorted({str(row.get("color_channel")) for row in summaries if isinstance(row, dict) and row.get("color_channel")})
    if not channels:
        channel = sensor_stack.get("color_channel") if isinstance(sensor_stack.get("color_channel"), str) else lut_path.parent.name
        channels = [str(channel)]
    wavelengths = []
    for value in payload.get("wavelengths_nm") or []:
        item = safe_float(value)
        if item is not None:
            wavelengths.append(item)
    angles = set()
    responses = []
    normalized_responses = []
    shifts = []
    focal_radii = []
    target_fractions = []
    grid_dx = None
    for row in summaries:
        if not isinstance(row, dict):
            continue
        cra_x = safe_float(row.get("cra_x_deg")) or 0.0
        cra_z = safe_float(row.get("cra_z_deg")) or 0.0
        angles.add(round(math.hypot(cra_x, cra_z), 3))
        response = safe_float(row.get("total_response"))
        if response is not None:
            responses.append(response)
        normalized = safe_float(row.get("normalized_total_response_to_first"))
        if normalized is not None:
            normalized_responses.append(normalized)
        shift_x = safe_float(row.get("focal_centroid_shift_x_um")) or 0.0
        shift_z = safe_float(row.get("focal_centroid_shift_z_um")) or 0.0
        shifts.append(math.hypot(shift_x, shift_z))
        radius = safe_float(row.get("focal_rms_radius_um"))
        if radius is not None:
            focal_radii.append(radius)
        target = safe_float(row.get("focal_target_fraction"))
        if target is not None:
            target_fractions.append(target)
        if grid_dx is None:
            grid_dx = safe_float(row.get("grid_dx_um"))
    source_files = {
        "fdtdCraCameraLutSource": str(lut_path),
        "fdtdCraSummaryCsvSource": payload.get("summary_csv"),
        "fdtdCraLongCsvSource": payload.get("long_csv"),
        "fdtdCraTcadGenerationProfileSource": payload.get("tcad_generation_profile_1d_csv"),
        "fdtdCraTcadGenerationMapSource": payload.get("tcad_generation_map_2d_npz"),
    }
    response_maps = lut_path.parent / "response_maps.png"
    focal_maps = lut_path.parent / "focal_maps.png"
    if response_maps.exists():
        source_files["fdtdCraResponseMapsSource"] = str(response_maps)
    if focal_maps.exists():
        source_files["fdtdCraFocalMapsSource"] = str(focal_maps)
    source_files = {key: str(value) for key, value in source_files.items() if isinstance(value, str) and value}
    code = sensor_code_from_id(sensor_id)
    if not code:
        name = str(sensor_stack.get("name") or "")
        match = re.search(r"\b([A-Z]{3}-\d{4}-\d{3})\b", name)
        code = match.group(1) if match else None
    return {
        "sensorId": sensor_id,
        "code": code,
        "root": str(root),
        "tier": "smoke" if "smoke" in root.name else "trend",
        "channel": ",".join(channels),
        "channels": channels,
        "caseCount": len(cases) or len(summaries),
        "craAnglesDeg": sorted(angles),
        "wavelengthsNm": wavelengths,
        "resolutionPxPerUm": payload.get("resolution_px_per_um"),
        "gridDxUm": grid_dx,
        "relativeResponseMin": min(normalized_responses) if normalized_responses else None,
        "relativeResponseMax": max(normalized_responses) if normalized_responses else None,
        "totalResponseMin": min(responses) if responses else None,
        "totalResponseMax": max(responses) if responses else None,
        "focalShiftMaxUm": max(shifts) if shifts else None,
        "focalRmsRadiusMaxUm": max(focal_radii) if focal_radii else None,
        "focalTargetFractionMin": min(target_fractions) if target_fractions else None,
        "productLutReady": False,
        "usableForTrend": True,
        "usableForCameraE2EProxy": True,
        "sourceFiles": source_files,
        "lutPath": str(lut_path),
        "summaries": summaries,
    }


def load_fdtd_cra_runs() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    by_sensor_id: dict[str, dict[str, Any]] = {}
    by_code: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for root in FDTD_CRA_ANALYSIS_ROOTS:
        if not root.exists():
            continue
        lut_paths = sorted((root / "simulations").glob("*/*/camera_lut.json"))
        for lut_path in lut_paths:
            run = summarize_fdtd_lut(lut_path, root)
            if not run:
                warnings.append(f"FDTD CRA LUT could not be summarized: {lut_path}")
                continue
            sensor_id = str(run["sensorId"])
            code = run.get("code")
            by_sensor_id.setdefault(sensor_id, run)
            if isinstance(code, str) and code:
                by_code.setdefault(code, run)
    return by_sensor_id, by_code, warnings


def read_fdtd_summary_rows(summary_csv_path: Path) -> list[dict[str, str]]:
    try:
        with summary_csv_path.open(newline="", encoding="utf-8") as handle:
            return [row for row in csv.DictReader(handle)]
    except Exception:
        return []


def read_fdtd_long_rows(long_csv_path: Path) -> list[dict[str, str]]:
    try:
        with long_csv_path.open(newline="", encoding="utf-8") as handle:
            return [row for row in csv.DictReader(handle)]
    except Exception:
        return []


def fdtd_summary_rows(run: dict[str, Any]) -> list[dict[str, str]]:
    summary_source = run.get("sourceFiles", {}).get("fdtdCraSummaryCsvSource") if isinstance(run.get("sourceFiles"), dict) else None
    if isinstance(summary_source, str):
        rows = read_fdtd_summary_rows(Path(summary_source))
        if rows:
            return rows
    return [
        {
            "case": str(row.get("case") or index),
            "normalized_total_response_to_first": str(row.get("normalized_total_response_to_first") or 1.0),
            "total_response": str(row.get("total_response") or 0.0),
            "focal_centroid_shift_x_um": str(row.get("focal_centroid_shift_x_um") or 0),
            "focal_centroid_shift_z_um": str(row.get("focal_centroid_shift_z_um") or 0),
            "focal_rms_radius_um": str(row.get("focal_rms_radius_um") or 0),
            "focal_target_fraction": str(row.get("focal_target_fraction") or 0),
            "cra_x_deg": str(row.get("cra_x_deg") or 0),
            "cra_z_deg": str(row.get("cra_z_deg") or 0),
            "field_x_norm": str(row.get("field_x_norm") or 0),
            "field_z_norm": str(row.get("field_z_norm") or 0),
        }
        for index, row in enumerate(run.get("summaries", []) if isinstance(run.get("summaries"), list) else [])
        if isinstance(row, dict)
    ]


def fdtd_long_rows(run: dict[str, Any]) -> list[dict[str, str]]:
    long_source = run.get("sourceFiles", {}).get("fdtdCraLongCsvSource") if isinstance(run.get("sourceFiles"), dict) else None
    return read_fdtd_long_rows(Path(long_source)) if isinstance(long_source, str) else []


def row_cra_deg(row: dict[str, str]) -> float:
    return math.hypot(safe_float(row.get("cra_x_deg")) or 0.0, safe_float(row.get("cra_z_deg")) or 0.0)


def row_field_norm(row: dict[str, str]) -> float:
    return math.hypot(safe_float(row.get("field_x_norm")) or 0.0, safe_float(row.get("field_z_norm")) or 0.0)


def import_plotting():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    return plt, np


def configure_plot_style(plt: Any) -> None:
    plt.rcParams.update({
        "figure.facecolor": "#f8fafc",
        "axes.facecolor": "#ffffff",
        "axes.edgecolor": "#cbd5e1",
        "axes.labelcolor": "#334155",
        "axes.titlecolor": "#0f172a",
        "xtick.color": "#64748b",
        "ytick.color": "#64748b",
        "grid.color": "#e2e8f0",
        "font.size": 9,
    })


def finish_plot(fig: Any, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout(pad=1.2)
    fig.savefig(destination, dpi=150, bbox_inches="tight")


def copy_fdtd_png(source: str | None, destination: Path) -> bool:
    if not isinstance(source, str) or not source:
        return False
    source_path = Path(source).expanduser()
    if not source_path.exists():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists() or source_path.stat().st_mtime > destination.stat().st_mtime:
        shutil.copy2(source_path, destination)
    return True


def write_fdtd_cra_summary_png(run: dict[str, Any], destination: Path) -> bool:
    try:
        plt, np = import_plotting()
        configure_plot_style(plt)
        rows = fdtd_summary_rows(run)
        if not rows:
            return False
        labels = [str(row.get("case") or index) for index, row in enumerate(rows)]
        response = np.array([safe_float(row.get("normalized_total_response_to_first")) or 0.0 for row in rows], dtype=float)
        cra = np.array([row_cra_deg(row) for row in rows], dtype=float)
        shift = np.array([
            math.hypot(safe_float(row.get("focal_centroid_shift_x_um")) or 0.0, safe_float(row.get("focal_centroid_shift_z_um")) or 0.0)
            for row in rows
        ])
        target = np.array([safe_float(row.get("focal_target_fraction")) or 0.0 for row in rows], dtype=float)
        gate = np.array([1.0 if str(row.get("grid_resolution_gate_pass")).lower() == "true" else 0.0 for row in rows])

        fig, axes = plt.subplots(2, 2, figsize=(11.5, 6.2))
        fig.suptitle(f"FDTD CRA Sensor Behavior Summary - {run.get('sensorId')}", fontsize=13, fontweight="bold")

        x = np.arange(len(labels))
        axes[0, 0].plot(x, response, color="#0891b2", marker="o", linewidth=2)
        axes[0, 0].set_title("Relative response by case")
        axes[0, 0].set_ylabel("normalized QE / response")
        axes[0, 0].set_xticks(x)
        axes[0, 0].set_xticklabels(labels, rotation=35, ha="right", fontsize=7)
        axes[0, 0].grid(True, linewidth=0.6)

        scatter = axes[0, 1].scatter(cra, response, c=shift, cmap="viridis", s=70, edgecolor="#0f172a", linewidth=0.3)
        axes[0, 1].set_title("CRA sensitivity")
        axes[0, 1].set_xlabel("chief ray angle (deg)")
        axes[0, 1].set_ylabel("normalized response")
        axes[0, 1].grid(True, linewidth=0.6)
        fig.colorbar(scatter, ax=axes[0, 1], label="focal shift (um)", fraction=0.046, pad=0.04)

        axes[1, 0].bar(x, target, color="#22c55e")
        axes[1, 0].set_title("Focal target capture")
        axes[1, 0].set_ylabel("target fraction")
        axes[1, 0].set_xticks(x)
        axes[1, 0].set_xticklabels(labels, rotation=35, ha="right", fontsize=7)
        axes[1, 0].grid(axis="y", linewidth=0.6)

        axes[1, 1].bar(["trend", "CameraE2E proxy", "product LUT"], [1, 1, float(gate.mean() if len(gate) else 0.0)], color=["#22c55e", "#06b6d4", "#f97316"])
        axes[1, 1].set_ylim(0, 1.1)
        axes[1, 1].set_title("Evidence readiness")
        axes[1, 1].set_ylabel("gate ratio")
        axes[1, 1].text(
            0.02,
            0.04,
            "Smoke/trend evidence: usable for workflow and CameraE2E proxy.\nProduct LUT requires calibrated material, mesh convergence, and validation gates.",
            transform=axes[1, 1].transAxes,
            fontsize=8,
            color="#9a3412",
            bbox={"boxstyle": "round,pad=0.45", "facecolor": "#fff7ed", "edgecolor": "#fdba74"},
        )
        finish_plot(fig, destination)
        plt.close(fig)
        return True
    except Exception:
        return False


def write_fdtd_field_response_png(run: dict[str, Any], destination: Path) -> bool:
    try:
        plt, np = import_plotting()
        configure_plot_style(plt)
        rows = fdtd_summary_rows(run)
        if not rows:
            return False
        cases = [str(row.get("case") or "") for row in rows]
        fields = []
        angles = []
        for row in rows:
            field = str(row.get("case") or "")
            field = re.sub(r"_[0-9.]+$", "", field)
            fields.append(field or "case")
            angles.append(round(row_cra_deg(row), 3))
        field_order = list(dict.fromkeys(fields))
        angle_order = sorted(set(angles))
        matrix = np.full((len(field_order), len(angle_order)), np.nan)
        for row, field, angle in zip(rows, fields, angles):
            matrix[field_order.index(field), angle_order.index(angle)] = safe_float(row.get("normalized_total_response_to_first")) or np.nan

        fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.6), gridspec_kw={"width_ratios": [1.1, 1]})
        fig.suptitle(f"Field / CRA Response - {run.get('sensorId')}", fontsize=13, fontweight="bold")
        im = axes[0].imshow(matrix, cmap="mako" if "mako" in plt.colormaps() else "viridis", aspect="auto")
        axes[0].set_title("QE(field, CRA) LUT slice")
        axes[0].set_xlabel("CRA (deg)")
        axes[0].set_ylabel("field position")
        axes[0].set_xticks(range(len(angle_order)))
        axes[0].set_xticklabels([f"{angle:g}" for angle in angle_order])
        axes[0].set_yticks(range(len(field_order)))
        axes[0].set_yticklabels(field_order)
        for y in range(matrix.shape[0]):
            for x in range(matrix.shape[1]):
                if np.isfinite(matrix[y, x]):
                    axes[0].text(x, y, f"{matrix[y, x]:.2f}", ha="center", va="center", fontsize=8, color="white")
        fig.colorbar(im, ax=axes[0], label="normalized response", fraction=0.046, pad=0.04)

        for field in field_order:
            xs = []
            ys = []
            for angle in angle_order:
                value = matrix[field_order.index(field), angle_order.index(angle)]
                if np.isfinite(value):
                    xs.append(angle)
                    ys.append(value)
            axes[1].plot(xs, ys, marker="o", linewidth=2, label=field)
        axes[1].set_title("Response roll-off by field")
        axes[1].set_xlabel("chief ray angle (deg)")
        axes[1].set_ylabel("normalized response")
        axes[1].grid(True, linewidth=0.6)
        axes[1].legend(fontsize=8, frameon=False)
        finish_plot(fig, destination)
        plt.close(fig)
        return True
    except Exception:
        return False


def write_fdtd_camerae2e_impact_png(run: dict[str, Any], destination: Path) -> bool:
    try:
        plt, np = import_plotting()
        configure_plot_style(plt)
        rows = fdtd_summary_rows(run)
        long_rows = fdtd_long_rows(run)
        if not rows:
            return False
        response = np.array([safe_float(row.get("normalized_total_response_to_first")) or 0.0 for row in rows], dtype=float)
        target = np.array([safe_float(row.get("focal_target_fraction")) or 0.0 for row in rows], dtype=float)
        shift = np.array([
            math.hypot(safe_float(row.get("focal_centroid_shift_x_um")) or 0.0, safe_float(row.get("focal_centroid_shift_z_um")) or 0.0)
            for row in rows
        ])
        selected_case = "center_20" if any(row.get("case") == "center_20" for row in rows) else str(rows[0].get("case") or "")
        pixel_rows = [row for row in long_rows if row.get("case") == selected_case and row.get("region_kind") == "pixel"]
        leakage_values = []
        if pixel_rows:
            responses = [safe_float(row.get("response")) or 0.0 for row in pixel_rows]
            total = sum(responses)
            if total > 0:
                leakage_values = [value / total for value in responses]
        metrics = [
            ("QE min", float(np.nanmin(response)), "x center"),
            ("QE max", float(np.nanmax(response)), "x center"),
            ("target min", float(np.nanmin(target)), "fraction"),
            ("shift max", float(np.nanmax(shift)), "um"),
            ("neighbor max", float(max(leakage_values) if leakage_values else 0.0), "fraction"),
        ]

        fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.6), gridspec_kw={"width_ratios": [0.95, 1.05]})
        fig.suptitle(f"CameraE2E Runtime Impact Package - {run.get('sensorId')}", fontsize=13, fontweight="bold")
        colors = ["#0891b2", "#22c55e", "#f59e0b", "#ef4444", "#8b5cf6"]
        axes[0].barh([item[0] for item in metrics], [item[1] for item in metrics], color=colors)
        axes[0].set_title("Runtime LUT proxy KPIs")
        axes[0].set_xlabel("metric value")
        axes[0].grid(axis="x", linewidth=0.6)
        for index, (_, value, unit) in enumerate(metrics):
            axes[0].text(value, index, f" {value:.3g} {unit}", va="center", fontsize=8)

        axes[1].axis("off")
        contract_lines = [
            ("CameraE2E input", "camera_lut.json + selected stack config"),
            ("Sensor volts", "QE/field/CRA response, crosstalk proxy, target fraction"),
            ("ISP impact", "shading / color correction / saturation changes"),
            ("Scene pipeline", "same lens + sensor behavior attached before perception"),
            ("Confidence", "trend/proxy only until calibrated FDTD + TCAD gates pass"),
        ]
        y = 0.92
        for title, detail in contract_lines:
            axes[1].text(0.02, y, title, fontsize=10, fontweight="bold", color="#0f172a", transform=axes[1].transAxes)
            axes[1].text(0.34, y, detail, fontsize=9, color="#475569", transform=axes[1].transAxes)
            y -= 0.15
        axes[1].text(
            0.02,
            0.08,
            "This PNG is generated from the selected FDTD CSV/LUT. It is not a hand-drawn UI sketch.",
            fontsize=9,
            color="#115e59",
            bbox={"boxstyle": "round,pad=0.45", "facecolor": "#ecfdf5", "edgecolor": "#6ee7b7"},
            transform=axes[1].transAxes,
        )
        finish_plot(fig, destination)
        plt.close(fig)
        return True
    except Exception:
        return False


def write_fdtd_tcad_generation_png(run: dict[str, Any], destination: Path) -> bool:
    source = run.get("sourceFiles", {}).get("fdtdCraTcadGenerationMapSource") if isinstance(run.get("sourceFiles"), dict) else None
    if not isinstance(source, str) or not source:
        return False
    try:
        plt, np = import_plotting()
        configure_plot_style(plt)
        data = np.load(Path(source))
        generation = data["generation_cm3_s"]
        cases = [str(item) for item in np.asarray(data["case"]).tolist()]
        selected_index = cases.index("center_20") if "center_20" in cases else 0
        image = generation[selected_index]
        x_um = data["x_um"]
        depth_um = data["depth_um_from_si_top"]
        fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.6), gridspec_kw={"width_ratios": [1.1, 0.9]})
        fig.suptitle(f"TCAD Generation Map - {run.get('sensorId')} / {cases[selected_index]}", fontsize=13, fontweight="bold")
        safe_image = np.log10(np.maximum(image.T, 1e-30))
        im = axes[0].imshow(
            safe_image,
            extent=[float(np.min(x_um)), float(np.max(x_um)), float(np.max(depth_um)), float(np.min(depth_um))],
            aspect="auto",
            cmap="inferno",
        )
        axes[0].set_title("G(x,z) carrier generation")
        axes[0].set_xlabel("x (um)")
        axes[0].set_ylabel("depth from Si top (um)")
        fig.colorbar(im, ax=axes[0], label="log10 generation (cm^-3 s^-1)", fraction=0.046, pad=0.04)

        depth_profile = np.nanmean(image, axis=0)
        axes[1].plot(depth_profile, depth_um, color="#0891b2", linewidth=2)
        axes[1].invert_yaxis()
        axes[1].set_title("Depth generation profile")
        axes[1].set_xlabel("mean generation")
        axes[1].set_ylabel("depth (um)")
        axes[1].grid(True, linewidth=0.6)
        finish_plot(fig, destination)
        plt.close(fig)
        return True
    except Exception:
        return False


def fdtd_svg_header(title: str, run: dict[str, Any], subtitle: str) -> str:
    sensor_id = html.escape(str(run.get("sensorId") or "FDTD run"))
    channel = html.escape(str(run.get("channel") or "unknown"))
    tier = html.escape(str(run.get("tier") or "smoke"))
    return f"""
  <rect width="760" height="360" fill="#f8fafc"/>
  <text x="28" y="32" font-size="18" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">{html.escape(title)}</text>
  <text x="28" y="54" font-size="11" font-family="Inter, Arial, sans-serif" fill="#64748b">{sensor_id} · {channel} channel · {tier} tier · {html.escape(subtitle)}</text>
"""


def write_fdtd_ocl_response_svg(run: dict[str, Any], destination: Path) -> None:
    summary_rows = fdtd_summary_rows(run)
    long_rows = fdtd_long_rows(run)
    selected_case = "center_20"
    if not any(row.get("case") == selected_case for row in summary_rows):
        selected_case = summary_rows[min(range(len(summary_rows)), key=lambda i: abs(row_cra_deg(summary_rows[i]) - 20))].get("case", "") if summary_rows else ""
    case_rows = [row for row in long_rows if row.get("case") == selected_case and row.get("region_kind") == "pixel"]
    if not case_rows:
        case_rows = [row for row in long_rows if row.get("region_kind") == "pixel"][:16]
    ix_values = [int(safe_float(row.get("region_ix")) or 0) for row in case_rows]
    iz_values = [int(safe_float(row.get("region_iz")) or 0) for row in case_rows]
    nx = max(ix_values) + 1 if ix_values else 4
    nz = max(iz_values) + 1 if iz_values else 4
    responses = [safe_float(row.get("response")) or safe_float(row.get("focal_region_fraction")) or 0.0 for row in case_rows]
    max_response = max(responses or [1.0])
    min_response = min(responses or [0.0])
    response_span = max(max_response - min_response, 1e-12)
    cell_w = 224 / max(nx, 1)
    cell_h = 156 / max(nz, 1)
    cells = []
    for row, response in zip(case_rows, responses):
        ix = int(safe_float(row.get("region_ix")) or 0)
        iz = int(safe_float(row.get("region_iz")) or 0)
        norm = (response - min_response) / response_span
        fill = f"rgb({30 + int(norm * 20)}, {82 + int(norm * 135)}, {140 + int(norm * 95)})"
        cells.append(
            f'<rect x="{58 + ix * cell_w:.1f}" y="{104 + iz * cell_h:.1f}" width="{cell_w - 2:.1f}" height="{cell_h - 2:.1f}" rx="4" fill="{fill}">'
            f'<title>{html.escape(str(row.get("region_id") or ""))}: {response:.4g}</title></rect>'
        )
    if not cells:
        for iz in range(nz):
            for ix in range(nx):
                cells.append(f'<rect x="{58 + ix * cell_w:.1f}" y="{104 + iz * cell_h:.1f}" width="{cell_w - 2:.1f}" height="{cell_h - 2:.1f}" rx="4" fill="#bae6fd"/>')
    selected_summary = next((row for row in summary_rows if row.get("case") == selected_case), summary_rows[0] if summary_rows else {})
    spot_x = 492 + (safe_float(selected_summary.get("focal_centroid_shift_x_um")) or 0.0) * 46
    spot_y = 166 + (safe_float(selected_summary.get("focal_centroid_shift_z_um")) or 0.0) * 46
    target_fraction = safe_float(selected_summary.get("focal_target_fraction")) or 0.0
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        f"""<svg xmlns="http://www.w3.org/2000/svg" width="760" height="360" viewBox="0 0 760 360">
{fdtd_svg_header("OCL response from FDTD LUT", run, f"case {selected_case}")}
  <rect x="36" y="82" width="296" height="220" rx="14" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="58" y="108" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Pixel / OCL response heatmap</text>
  {''.join(cells)}
  <text x="58" y="286" font-size="10" fill="#64748b">per-pixel absorption / response from camera_lut_long.csv</text>
  <rect x="376" y="82" width="300" height="220" rx="14" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="402" y="108" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Focal spot and target capture</text>
  <rect x="420" y="124" width="148" height="108" rx="10" fill="#e0f2fe" stroke="#7dd3fc"/>
  <line x1="494" y1="124" x2="494" y2="232" stroke="#38bdf8" opacity="0.45"/>
  <line x1="420" y1="178" x2="568" y2="178" stroke="#38bdf8" opacity="0.45"/>
  <circle cx="{spot_x:.1f}" cy="{spot_y:.1f}" r="14" fill="#facc15" opacity="0.72" stroke="#ca8a04"/>
  <path d="M492 88 L{spot_x:.1f} {spot_y:.1f}" stroke="#06b6d4" stroke-width="3"/>
  <text x="402" y="260" font-size="10" fill="#64748b">target fraction {target_fraction:.3f} · focal shift {math.hypot(safe_float(selected_summary.get("focal_centroid_shift_x_um")) or 0.0, safe_float(selected_summary.get("focal_centroid_shift_z_um")) or 0.0):.3f} um</text>
  <rect x="36" y="316" width="640" height="24" rx="8" fill="#ecfeff" stroke="#a5f3fc"/>
  <text x="52" y="332" font-size="10" fill="#155e75">Derived from FDTD project LUT. This is sensor-specific smoke/trend evidence, not the generic active report image.</text>
</svg>
""",
        encoding="utf-8",
    )


def write_fdtd_field_response_svg(run: dict[str, Any], destination: Path) -> None:
    rows = fdtd_summary_rows(run)[:12]
    values = [safe_float(row.get("normalized_total_response_to_first")) or 0.0 for row in rows]
    vmax = max(values or [1.0])
    vmin = min(values or [0.0])
    span = max(vmax - vmin, 0.05)
    points = []
    bars = []
    for index, (row, value) in enumerate(zip(rows, values)):
        x = 62 + index * (302 / max(len(rows) - 1, 1))
        y = 178 - ((value - vmin) / span) * 94
        points.append(f"{x:.1f},{y:.1f}")
        bar_h = max(6, ((value - vmin) / span) * 100)
        field = row_field_norm(row)
        cra = row_cra_deg(row)
        color = "#22c55e" if field < 0.2 else "#06b6d4" if cra < 1 else "#f59e0b"
        bars.append(f'<rect x="{414 + index * 20:.1f}" y="{222 - bar_h:.1f}" width="14" height="{bar_h:.1f}" rx="3" fill="{color}"><title>{html.escape(str(row.get("case") or ""))}: RI {value:.3f}</title></rect>')
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        f"""<svg xmlns="http://www.w3.org/2000/svg" width="760" height="360" viewBox="0 0 760 360">
{fdtd_svg_header("Field / CRA response from FDTD LUT", run, "relative response vs field and chief ray angle")}
  <rect x="36" y="82" width="352" height="180" rx="14" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="62" y="106" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Relative illumination curve</text>
  <line x1="62" y1="178" x2="364" y2="178" stroke="#94a3b8"/>
  <line x1="62" y1="84" x2="62" y2="178" stroke="#94a3b8"/>
  <polyline points="{" ".join(points)}" fill="none" stroke="#0891b2" stroke-width="3"/>
  <text x="68" y="94" font-size="9" fill="#64748b">max {vmax:.3f}</text>
  <text x="68" y="194" font-size="9" fill="#64748b">min {vmin:.3f}</text>
  <rect x="408" y="82" width="288" height="180" rx="14" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="430" y="106" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Case response bars</text>
  <line x1="414" y1="222" x2="674" y2="222" stroke="#94a3b8"/>
  {''.join(bars)}
  <text x="430" y="246" font-size="10" fill="#64748b">green=center, cyan=field edge, amber=CRA case</text>
  <rect x="36" y="284" width="660" height="40" rx="12" fill="#f0fdfa" stroke="#99f6e4"/>
  <text x="58" y="306" font-size="11" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#115e59">CameraE2E use</text>
  <text x="58" y="321" font-size="10" fill="#115e59">Feeds sensor QE/field/CRA response interpolation and shading proxy. Requires calibrated material stack before product LUT release.</text>
</svg>
""",
        encoding="utf-8",
    )


def write_fdtd_camerae2e_impact_svg(run: dict[str, Any], destination: Path) -> None:
    rows = fdtd_summary_rows(run)
    values = [safe_float(row.get("normalized_total_response_to_first")) or 0.0 for row in rows]
    target = [safe_float(row.get("focal_target_fraction")) or 0.0 for row in rows]
    shift = [math.hypot(safe_float(row.get("focal_centroid_shift_x_um")) or 0.0, safe_float(row.get("focal_centroid_shift_z_um")) or 0.0) for row in rows]
    metrics = [
        ("RI min", min(values or [0.0]), 1.0, "#0891b2"),
        ("RI max", max(values or [0.0]), 1.2, "#22c55e"),
        ("target min", min(target or [0.0]), 1.0, "#f59e0b"),
        ("shift max", max(shift or [0.0]), max(max(shift or [1.0]), 1.0), "#ef4444"),
    ]
    bars = []
    for index, (label, value, scale, color) in enumerate(metrics):
        bar_w = max(8, min(220, value / max(scale, 1e-9) * 220))
        y = 104 + index * 40
        bars.append(
            f'<text x="62" y="{y + 14}" font-size="11" fill="#334155">{html.escape(label)}</text>'
            f'<rect x="150" y="{y}" width="220" height="18" rx="9" fill="#e2e8f0"/>'
            f'<rect x="150" y="{y}" width="{bar_w:.1f}" height="18" rx="9" fill="{color}"/>'
            f'<text x="382" y="{y + 14}" font-size="10" fill="#475569">{value:.3f}</text>'
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        f"""<svg xmlns="http://www.w3.org/2000/svg" width="760" height="360" viewBox="0 0 760 360">
{fdtd_svg_header("CameraE2E impact package from FDTD LUT", run, "runtime proxy readiness and risk gates")}
  <rect x="36" y="82" width="402" height="210" rx="14" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="62" y="108" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Proxy impact KPIs</text>
  {''.join(bars)}
  <rect x="472" y="82" width="224" height="210" rx="14" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="498" y="108" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Export boundary</text>
  <text x="498" y="136" font-size="10" fill="#475569">QE(field, CRA, wavelength, pixel_type)</text>
  <text x="498" y="158" font-size="10" fill="#475569">OCL focus / target fraction</text>
  <text x="498" y="180" font-size="10" fill="#475569">crosstalk and binning proxy</text>
  <text x="498" y="202" font-size="10" fill="#475569">CameraE2E shading / sensor volts hook</text>
  <rect x="498" y="224" width="162" height="30" rx="15" fill="#fff7ed" stroke="#fdba74"/>
  <text x="516" y="244" font-size="11" font-weight="700" fill="#9a3412">not product LUT ready</text>
  <rect x="36" y="314" width="660" height="24" rx="8" fill="#eff6ff" stroke="#bfdbfe"/>
  <text x="52" y="330" font-size="10" fill="#1d4ed8">This replaces generic active_camerae2e_impact.png for selected sensors with matched FDTD run data.</text>
</svg>
""",
        encoding="utf-8",
    )


def write_fdtd_cra_summary_svg(run: dict[str, Any], destination: Path) -> None:
    summary_source = run.get("sourceFiles", {}).get("fdtdCraSummaryCsvSource") if isinstance(run.get("sourceFiles"), dict) else None
    rows = read_fdtd_summary_rows(Path(summary_source)) if isinstance(summary_source, str) else []
    if not rows:
        rows = [
            {
                "case": str(row.get("case") or index),
                "normalized_total_response_to_first": str(row.get("normalized_total_response_to_first") or 1.0),
                "focal_centroid_shift_x_um": str(row.get("focal_centroid_shift_x_um") or 0),
                "focal_centroid_shift_z_um": str(row.get("focal_centroid_shift_z_um") or 0),
                "cra_x_deg": str(row.get("cra_x_deg") or 0),
                "cra_z_deg": str(row.get("cra_z_deg") or 0),
            }
            for index, row in enumerate(run.get("summaries", []) if isinstance(run.get("summaries"), list) else [])
            if isinstance(row, dict)
        ]
    rows = rows[:12]
    response_values = [safe_float(row.get("normalized_total_response_to_first")) or 0.0 for row in rows]
    response_max = max(response_values or [1.0])
    response_min = min(response_values or [0.0])
    response_span = max(response_max - response_min, 0.05)
    points = []
    for index, value in enumerate(response_values):
        x = 58 + index * (256 / max(len(response_values) - 1, 1))
        y = 176 - ((value - response_min) / response_span) * 96
        points.append(f"{x:.1f},{y:.1f}")
    shifts = []
    for row in rows:
        shift_x = safe_float(row.get("focal_centroid_shift_x_um")) or 0.0
        shift_z = safe_float(row.get("focal_centroid_shift_z_um")) or 0.0
        cra_x = safe_float(row.get("cra_x_deg")) or 0.0
        cra_z = safe_float(row.get("cra_z_deg")) or 0.0
        shifts.append((shift_x, shift_z, math.hypot(cra_x, cra_z), str(row.get("case") or "")))
    max_shift = max([math.hypot(x, z) for x, z, _, _ in shifts] or [1.0])
    shift_points = []
    for shift_x, shift_z, angle, case_name in shifts:
        sx = 455 + (shift_x / max(max_shift, 0.01)) * 68
        sz = 156 + (shift_z / max(max_shift, 0.01)) * 68
        shift_points.append((sx, sz, angle, case_name))
    rows_text = "".join(
        f'<text x="58" y="{205 + i * 13}" font-size="9" fill="#475569">{html.escape(str(row.get("case") or ""))}: '
        f'RI {safe_float(row.get("normalized_total_response_to_first")) or 0:.3f}, '
        f'CRA {math.hypot(safe_float(row.get("cra_x_deg")) or 0, safe_float(row.get("cra_z_deg")) or 0):.1f} deg</text>'
        for i, row in enumerate(rows[:5])
    )
    shift_circles = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{3.2 + min(angle, 35) / 12:.1f}" fill="#22d3ee" opacity="0.72">'
        f'<title>{html.escape(case_name)} · CRA {angle:.1f} deg</title></circle>'
        for x, y, angle, case_name in shift_points
    )
    response_polyline = " ".join(points)
    title = html.escape(str(run.get("sensorId") or "FDTD CRA run"))
    channel = html.escape(str(run.get("channel") or "unknown"))
    tier = html.escape(str(run.get("tier") or "smoke"))
    angles = ", ".join(f"{float(angle):g}" for angle in run.get("craAnglesDeg", [])[:8])
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        f"""<svg xmlns="http://www.w3.org/2000/svg" width="760" height="360" viewBox="0 0 760 360">
  <rect width="760" height="360" fill="#f8fafc"/>
  <text x="28" y="32" font-size="18" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">FDTD CRA / ImageSensorDB smoke evidence</text>
  <text x="28" y="54" font-size="11" font-family="Inter, Arial, sans-serif" fill="#64748b">{title} · channel {channel} · {tier} tier · CRA {html.escape(angles)} deg</text>
  <rect x="36" y="78" width="306" height="112" rx="12" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="58" y="101" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Normalized response by case</text>
  <line x1="58" y1="176" x2="318" y2="176" stroke="#94a3b8"/>
  <line x1="58" y1="80" x2="58" y2="176" stroke="#94a3b8"/>
  <polyline points="{response_polyline}" fill="none" stroke="#0891b2" stroke-width="3"/>
  <circle cx="58" cy="176" r="2" fill="#0891b2"/>
  <text x="64" y="90" font-size="9" fill="#64748b">max {run.get("relativeResponseMax") or 0:.3g}</text>
  <text x="64" y="185" font-size="9" fill="#64748b">min {run.get("relativeResponseMin") or 0:.3g}</text>
  <rect x="382" y="78" width="326" height="178" rx="12" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="406" y="101" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Focal centroid shift map</text>
  <line x1="455" y1="156" x2="590" y2="156" stroke="#cbd5e1"/>
  <line x1="522" y1="90" x2="522" y2="224" stroke="#cbd5e1"/>
  <circle cx="522" cy="156" r="56" fill="#e0f2fe" stroke="#bae6fd"/>
  {shift_circles}
  <text x="406" y="236" font-size="10" fill="#64748b">dot radius scales with CRA; position is focal centroid shift (um)</text>
  <rect x="36" y="204" width="306" height="118" rx="12" fill="#ffffff" stroke="#cbd5e1"/>
  <text x="58" y="226" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#0f172a">Selected cases</text>
  {rows_text}
  <rect x="382" y="274" width="326" height="48" rx="12" fill="#fff7ed" stroke="#fdba74"/>
  <text x="406" y="296" font-size="12" font-family="Inter, Arial, sans-serif" font-weight="700" fill="#9a3412">Confidence gate</text>
  <text x="406" y="313" font-size="10" font-family="Inter, Arial, sans-serif" fill="#9a3412">Usable for trend / CameraE2E proxy. Not product-LUT-ready until calibrated FDTD/TCAD validation passes.</text>
</svg>
""",
        encoding="utf-8",
    )


def attach_fdtd_cra_artifacts(index: dict[str, Any], output: Path) -> None:
    by_sensor_id, by_code, warnings = load_fdtd_cra_runs()
    index.setdefault("warnings", []).extend(warnings)
    if not by_sensor_id and not by_code:
        index.setdefault("warnings", []).append("No FDTD CRA analysis runs were found under /Users/seongcheoljeong/FDTD/runs.")
        return
    copied = 0
    attached = 0
    for asset in index.get("sensorAssets", []):
        metadata = asset.get("metadata")
        if not isinstance(metadata, dict):
            continue
        candidates = [
            metadata.get("referenceTemplateSensorId"),
            metadata.get("sensorDbSensorId"),
            metadata.get("referenceTemplateId"),
        ]
        code = metadata.get("code")
        run = None
        for candidate in candidates:
            if isinstance(candidate, str) and candidate in by_sensor_id:
                run = by_sensor_id[candidate]
                break
        if not run and isinstance(code, str):
            run = by_code.get(code)
        if not run:
            continue
        source_files = run.get("sourceFiles") if isinstance(run.get("sourceFiles"), dict) else {}
        metadata.update({
            "fdtdCraAvailable": True,
            "fdtdCraSensorId": run.get("sensorId"),
            "fdtdCraCode": run.get("code"),
            "fdtdCraRunRootSource": run.get("root"),
            "fdtdCraTier": run.get("tier"),
            "fdtdCraChannel": run.get("channel"),
            "fdtdCraChannels": run.get("channels"),
            "fdtdCraCaseCount": run.get("caseCount"),
            "fdtdCraAnglesDeg": run.get("craAnglesDeg"),
            "fdtdCraWavelengthsNm": run.get("wavelengthsNm"),
            "fdtdCraResolutionPxPerUm": run.get("resolutionPxPerUm"),
            "fdtdCraGridDxUm": run.get("gridDxUm"),
            "fdtdCraRelativeResponseMin": run.get("relativeResponseMin"),
            "fdtdCraRelativeResponseMax": run.get("relativeResponseMax"),
            "fdtdCraTotalResponseMin": run.get("totalResponseMin"),
            "fdtdCraTotalResponseMax": run.get("totalResponseMax"),
            "fdtdCraFocalShiftMaxUm": run.get("focalShiftMaxUm"),
            "fdtdCraFocalRmsRadiusMaxUm": run.get("focalRmsRadiusMaxUm"),
            "fdtdCraFocalTargetFractionMin": run.get("focalTargetFractionMin"),
            "fdtdCraProductLutReady": False,
            "fdtdCraUsableForTrend": True,
            "fdtdCraUsableForCameraE2EProxy": True,
            "fdtdCraEvidenceNote": "Attached from /Users/seongcheoljeong/FDTD smoke/trend CRA analysis; use as workflow/design trend evidence, not product-grade LUT.",
        })
        for source_key, source in source_files.items():
            metadata[source_key] = source
        sensor_id = public_safe_asset_filename(run.get("sensorId") or code or asset.get("id"), "sensor")
        channel = public_safe_asset_filename(run.get("channel") or "channel", "channel")
        destination_dir = output.parent / "fdtd-cra-analysis" / sensor_id / channel
        destination_dir.mkdir(parents=True, exist_ok=True)
        summary_png = destination_dir / "fdtd_cra_summary.png"
        if write_fdtd_cra_summary_png(run, summary_png):
            metadata["fdtdCraSummaryImageSource"] = str(summary_png.resolve())
            metadata["fdtdCraSummaryImageUrl"] = public_asset_url(summary_png, output)

        response_maps_png = destination_dir / "response_maps.png"
        if copy_fdtd_png(source_files.get("fdtdCraResponseMapsSource"), response_maps_png):
            metadata["fdtdCraOclResponseImageSource"] = source_files.get("fdtdCraResponseMapsSource")
            metadata["fdtdCraOclResponseImageUrl"] = public_asset_url(response_maps_png, output)
            metadata["fdtdCraResponseMapsImageSource"] = source_files.get("fdtdCraResponseMapsSource")
            metadata["fdtdCraResponseMapsImageUrl"] = public_asset_url(response_maps_png, output)

        focal_maps_png = destination_dir / "focal_maps.png"
        if copy_fdtd_png(source_files.get("fdtdCraFocalMapsSource"), focal_maps_png):
            metadata["fdtdCraFocalMapsImageSource"] = source_files.get("fdtdCraFocalMapsSource")
            metadata["fdtdCraFocalMapsImageUrl"] = public_asset_url(focal_maps_png, output)

        field_png = destination_dir / "fdtd_field_response.png"
        if write_fdtd_field_response_png(run, field_png):
            metadata["fdtdCraFieldResponseImageSource"] = str(field_png.resolve())
            metadata["fdtdCraFieldResponseImageUrl"] = public_asset_url(field_png, output)

        impact_png = destination_dir / "fdtd_camerae2e_impact.png"
        if write_fdtd_camerae2e_impact_png(run, impact_png):
            metadata["fdtdCraCameraE2EImpactImageSource"] = str(impact_png.resolve())
            metadata["fdtdCraCameraE2EImpactImageUrl"] = public_asset_url(impact_png, output)

        tcad_png = destination_dir / "fdtd_tcad_generation_map.png"
        if write_fdtd_tcad_generation_png(run, tcad_png):
            metadata["fdtdCraTcadGenerationImageSource"] = str(tcad_png.resolve())
            metadata["fdtdCraTcadGenerationImageUrl"] = public_asset_url(tcad_png, output)
        for source_key, url_key in FDTD_CRA_COPY_KEYS.items():
            source = metadata.get(source_key)
            if not isinstance(source, str) or not source:
                continue
            source_path = Path(source).expanduser()
            if not source_path.exists():
                index.setdefault("warnings", []).append(f"FDTD CRA artifact not found: {source_path}")
                continue
            destination = destination_dir / source_path.name
            if not destination.exists() or source_path.stat().st_mtime > destination.stat().st_mtime:
                shutil.copy2(source_path, destination)
                copied += 1
            metadata[url_key] = public_asset_url(destination, output)
        attached += 1
    index.setdefault("warnings", []).append(
        f"Attached FDTD CRA smoke/trend artifacts to {attached} ImageSensorDB assets; copied {copied} files."
    )


def copy_sensor_db_images(index: dict[str, Any], output: Path) -> None:
    images_dir = output.parent / "sensor-db-images"
    copied = 0
    for asset in index.get("sensorAssets", []):
        metadata = asset.get("metadata")
        if not isinstance(metadata, dict):
            continue
        for source_key, url_key in SENSOR_DB_IMAGE_KEYS.items():
            source = metadata.get(source_key)
            if not isinstance(source, str) or not source:
                continue
            source_path = Path(source).expanduser()
            if not source_path.exists():
                index.setdefault("warnings", []).append(f"ImageSensorDB image not found: {source_path}")
                continue
            existing_public_url = public_asset_url(source_path, output)
            if existing_public_url:
                metadata[url_key] = existing_public_url
                continue
            images_dir.mkdir(parents=True, exist_ok=True)
            destination_name = (
                f"{source_path.parent.name}_{source_path.name}"
                if source_key.startswith("referenceTemplate")
                else source_path.name
            )
            destination = images_dir / destination_name
            if not destination.exists() or source_path.stat().st_mtime > destination.stat().st_mtime:
                shutil.copy2(source_path, destination)
                copied += 1
            metadata[url_key] = f"/assets/camera-e2e/sensor-db-images/{destination.name}"
        for source_key, url_key in SENSOR_DB_PUBLIC_ASSET_KEYS.items():
            source = metadata.get(source_key)
            if not isinstance(source, str) or not source:
                continue
            source_path = Path(source).expanduser()
            if not source_path.exists():
                index.setdefault("warnings", []).append(f"ImageSensorDB asset not found: {source_path}")
                continue
            existing_public_url = public_asset_url(source_path, output)
            if not existing_public_url:
                index.setdefault("warnings", []).append(f"ImageSensorDB asset is not under Sinclair public assets: {source_path}")
                continue
            metadata[url_key] = existing_public_url
    if copied:
        index.setdefault("warnings", []).append(f"Copied {copied} ImageSensorDB report images into Sinclair public assets.")


def normalize_monochrome_stack_configs(index: dict[str, Any], output: Path) -> None:
    stack_dir = output.parent / "sensor-db-stack-configs"
    generated = 0
    for asset in index.get("sensorAssets", []):
        metadata = asset.get("metadata")
        if not isinstance(metadata, dict):
            continue
        cfa_pattern = str(metadata.get("cfaPattern") or "").lower()
        spectral_mode = str(metadata.get("spectralMode") or "").lower()
        if "mono" not in cfa_pattern and "mono" not in spectral_mode:
            continue
        stack_config = metadata.get("stackConfig")
        if not isinstance(stack_config, str) or not stack_config:
            continue
        source_path = Path(stack_config).expanduser()
        if not source_path.exists():
            index.setdefault("warnings", []).append(f"Monochrome stack config not found: {source_path}")
            continue
        try:
            payload = json.loads(source_path.read_text(encoding="utf-8"))
        except Exception as exc:
            index.setdefault("warnings", []).append(f"Monochrome stack config load failed: {source_path}: {type(exc).__name__}: {exc}")
            continue
        materials = payload.get("materials") if isinstance(payload.get("materials"), dict) else {}
        if not {"cfa_red", "cfa_green", "cfa_blue"}.intersection(materials):
            continue
        cleaned_materials = {
            key: value
            for key, value in materials.items()
            if key not in {"cfa_red", "cfa_green", "cfa_blue"}
        }
        passivation = materials.get("passivation") if isinstance(materials.get("passivation"), dict) else {}
        cleaned_materials["mono_filter"] = {
            "nk_table": passivation.get("nk_table") or "../../materials/nk/sio2_visible_proxy.csv",
            "measured": False,
            "source": "Sinclair normalized monochrome proxy: RGB CFA materials suppressed because ImageSensorDB cfa_pattern is monochrome.",
            "usage": "monochrome clear filter / cover layer proxy",
        }
        payload["materials"] = cleaned_materials
        payload["spectral_mode"] = "monochrome"
        payload["source_stack_config"] = str(source_path)
        payload.setdefault("calibration_status", {})
        if isinstance(payload["calibration_status"], dict):
            payload["calibration_status"]["note"] = (
                str(payload["calibration_status"].get("note") or "")
                + " Sinclair normalized this monochrome stack to suppress RGB CFA proxy materials."
            ).strip()
        stack_dir.mkdir(parents=True, exist_ok=True)
        destination = stack_dir / f"{source_path.stem}_monochrome_stack.json"
        destination.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        metadata["sourceStackConfig"] = str(source_path)
        metadata["stackConfig"] = str(destination.resolve())
        metadata["stackConfigUrl"] = f"/assets/camera-e2e/sensor-db-stack-configs/{destination.name}"
        generated += 1
    if generated:
        index.setdefault("warnings", []).append(f"Generated {generated} monochrome-normalized stack configs for Sinclair.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera-e2e-root", type=Path, default=DEFAULT_CAMERA_E2E_ROOT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_DIR / "asset-index.json")
    parser.add_argument("--python", default="auto")
    args = parser.parse_args()

    camera_e2e_root = args.camera_e2e_root.expanduser().resolve()
    python_status = check_live_import(camera_e2e_root, args.python)
    index = run_inner_index(camera_e2e_root, python_status)

    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    copy_sensor_db_images(index, output)
    normalize_monochrome_stack_configs(index, output)
    attach_fdtd_cra_artifacts(index, output)
    output.write_text(json.dumps(index, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(output), "lensAssets": len(index["lensAssets"]), "sensorAssets": len(index["sensorAssets"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
