#!/usr/bin/env python3
"""Run CameraE2E FDTD/TCAD sensor-design characterization for Sinclair."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def read_request(path_or_dash: str) -> dict[str, Any]:
    if path_or_dash == "-":
        return json.loads(sys.stdin.read())
    return json.loads(Path(path_or_dash).read_text(encoding="utf-8"))


def run_command(command: list[str], cwd: Path, timeout: int = 900) -> dict[str, Any]:
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
        return {
            "command": " ".join(command),
            "returncode": result.returncode,
            "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip(),
            "ok": result.returncode == 0,
        }
    except Exception as exc:  # pragma: no cover - host dependent.
        return {
            "command": " ".join(command),
            "returncode": None,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "ok": False,
        }


def copy_if_exists(source: Path, output_dir: Path) -> str | None:
    if not source.exists() or not source.is_file():
        return None
    destination = output_dir / source.name
    if source.resolve() != destination.resolve():
        shutil.copy2(source, destination)
    return str(destination)


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def status_rank(status: str) -> int:
    return {"fail": 3, "warn": 2, "not_run": 1, "pass": 0}.get(status, 1)


def normalize_status(value: Any) -> str:
    text = str(value or "not_run").lower()
    if text in {"pass", "warn", "fail"}:
        return text
    if text in {"ok", "completed"}:
        return "pass"
    return "not_run"


def artifact(output_dir: Path, path_text: str | None, title: str, description: str, key: str) -> dict[str, str] | None:
    if not path_text:
        return None
    path = Path(path_text)
    if not path.exists():
        path = output_dir / Path(path_text).name
    if not path.exists():
        return None
    relative = f"/assets/camera-e2e/sensor-design-runs/{output_dir.name}/{path.name}"
    return {
        "key": key,
        "title": title,
        "description": description,
        "path": str(path),
        "url": relative,
    }


def collect_figures(output_dir: Path, fdtd: dict[str, Any], physics: dict[str, Any], tcad: dict[str, Any]) -> list[dict[str, str]]:
    specs = [
        (fdtd.get("figures", {}).get("response_rolloff"), "FDTD response rolloff", "Response vs CRA/field from the selected FDTD LUT.", "fdtdResponse"),
        (fdtd.get("figures", {}).get("crosstalk_kernel"), "Crosstalk kernel", "3x3 regional-response crosstalk proxy kernel.", "fdtdCrosstalkKernel"),
        (physics.get("figures", {}).get("ri_cos4"), "Relative illumination / cos4 plausibility", "FDTD relative illumination compared with cos4 expectation.", "physicsValidation"),
        (physics.get("figures", {}).get("ocl_shift"), "OCL shift response", "Compensated vs uncompensated off-axis lens response.", "oclShift"),
        (physics.get("figures", {}).get("wavelength_absorption"), "Wavelength absorption", "Sensor stack absorption / QE proxy by wavelength.", "wavelengthAbsorption"),
        (physics.get("figures", {}).get("energy_budget"), "Energy budget", "Incident, absorbed, and response energy sanity check.", "energyBudget"),
        (physics.get("figures", {}).get("kernel_locality"), "Kernel locality", "Regional-response locality and crosstalk sanity evidence.", "kernelLocality"),
        (tcad.get("figures", {}).get("generation_maps"), "TCAD generation map", "FDTD-to-TCAD generation-map ingestion evidence.", "fdtdTcadGenerationMap"),
        (tcad.get("figures", {}).get("devsim_currents"), "DevSim currents", "Left/right terminal-current evidence from DevSim/TCAD report.", "devsimCurrents"),
        (tcad.get("figures", {}).get("split_balance"), "Split PD balance", "Split-phase / terminal-current balance proxy.", "splitBalance"),
        (fdtd.get("figures", {}).get("sensor_volts"), "Sensor volts triptych", "Baseline vs FDTD-informed sensor volts.", "sensorVoltsTriptych"),
        (fdtd.get("figures", {}).get("isp_output"), "ISP output triptych", "Downstream ISP output impact from FDTD layer.", "ispOutputTriptych"),
    ]
    return [item for item in (artifact(output_dir, *spec) for spec in specs) if item]


def fact(label: str, value: Any, unit: str = "", status: str | None = None, description: str = "") -> dict[str, str]:
    payload = {"label": label, "value": str(value if value is not None and value != "" else "-")}
    if unit:
        payload["unit"] = unit
    if status:
        payload["status"] = status
    if description:
        payload["description"] = description
    return payload


def build_result(
    request: dict[str, Any],
    output_dir: Path,
    commands: list[dict[str, Any]],
    source: str,
) -> dict[str, Any]:
    fdtd_summary = load_json(output_dir / "fdtd_sensor_summary.json")
    physics_summary = load_json(output_dir / "physics_validation_summary.json")
    tcad_summary = load_json(output_dir / "fdtd_tcad_sensor_summary.json")
    sensor_design = request.get("sensorDesign", {}) or {}
    assets = request.get("assets", {}) or {}
    image_sensor_db_asset = str(assets.get("imageSensorDbAsset", "") or "")
    fdtd_request = sensor_design.get("fdtd", {}) or {}
    tcad_request = sensor_design.get("tcad", {}) or {}
    microlens_request = sensor_design.get("microlens", {}) or {}

    gate_statuses = [
        normalize_status(fdtd_summary.get("physics_validation", {}).get("status")),
        normalize_status(physics_summary.get("primary_validation", {}).get("status")),
        normalize_status(physics_summary.get("cra_validation", {}).get("status")),
        normalize_status(tcad_summary.get("fdtd_physics_validation", {}).get("status")) if tcad_request.get("enabled", True) else "not_run",
    ]
    gate_status = max(gate_statuses, key=status_rank) if gate_statuses else "not_run"
    warnings: list[str] = [
        "Current FDTD/TCAD artifacts are smoke/proxy evidence; do not present them as product-grade quantitative sensor validation.",
        "TCAD/DevSim split-current output is sensor-design evidence only until measured profiles and accuracy gates pass.",
    ]
    if image_sensor_db_asset:
        warnings.append(
            "ImageSensorDB stack is selected as configuration/provenance. Current CameraE2E FDTD report tools consume "
            "the selected LUT path, not the generated stack_config JSON directly, unless a matching FDTD/DevSim job is run offline."
        )
    for source_summary in [fdtd_summary.get("physics_validation", {}), physics_summary.get("primary_validation", {}), tcad_summary.get("fdtd_physics_validation", {})]:
        warnings.extend(str(item) for item in source_summary.get("warnings", [])[:6])
        warnings.extend(str(item) for item in source_summary.get("failures", [])[:6])
    for command in commands:
        if not command.get("ok"):
            warnings.append(f"{command.get('command')} failed: {command.get('stderr') or command.get('stdout')}")

    figures = collect_figures(output_dir, fdtd_summary, physics_summary, tcad_summary)
    completed = all(command.get("ok") for command in commands) or (source == "precomputed" and bool(figures))
    facts = [
        fact("Evidence mode", sensor_design.get("evidenceMode", "compare"), status="proxy"),
        fact("ImageSensorDB stack", Path(image_sensor_db_asset).name if image_sensor_db_asset else "not selected", status="proxy"),
        fact("Stack preset", sensor_design.get("stackPreset", "bsiDtiDefault"), status="proxy"),
        fact("OCL mode", microlens_request.get("oclMode", "-"), status="proxy"),
        fact("Microlens n", microlens_request.get("refractiveIndex", "-"), description="Microlens material refractive index input, not relative illumination output."),
        fact("DTI", "present" if microlens_request.get("dtiEnabled", False) else "not modeled", status="proxy"),
        fact("FDTD mode", fdtd_request.get("mode", fdtd_summary.get("lut", {}).get("mode", "-")), status="proxy"),
        fact("LUT case", fdtd_request.get("caseName", "-"), status="smoke"),
        fact("CRA / field", f"{fdtd_request.get('craDeg', '-')} deg / {fdtd_request.get('fieldHeightDeg', '-')} deg"),
        fact("Crosstalk strength", fdtd_request.get("crosstalkStrength", fdtd_summary.get("report_crosstalk_strength", "-"))),
        fact("Field response", f"{fdtd_summary.get('field_map_min', '-')}-{fdtd_summary.get('field_map_max', '-')}"),
        fact("Kernel center", fdtd_summary.get("kernel_center", "-"), status=normalize_status(fdtd_summary.get("physics_validation", {}).get("checks", {}).get("crosstalk", {}).get("status"))),
        fact("Physics gate", gate_status.upper(), status=gate_status),
        fact("TCAD mode", tcad_request.get("mode", "collection") if tcad_request.get("enabled", True) else "disabled", status=normalize_status(tcad_summary.get("fdtd_physics_validation", {}).get("status"))),
    ]

    result = {
        "schemaVersion": 1,
        "runId": output_dir.name,
        "runMode": request.get("runMode", "stackCharacterization"),
        "resultOrigin": "liveRun",
        "status": "completed" if completed else "failed",
        "createdAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "elapsedMs": None,
        "request": request,
        "applied": [
            f"imageSensorDb.selected={image_sensor_db_asset}" if image_sensor_db_asset else "imageSensorDb.selected=none",
            "fdtd_sensor_lut_load",
            "sensor_attach_fdtd_lut",
            "fdtd_sensor_physics_validate",
            "tcad_sensor_db_load",
            "tcad_sensor_validate",
        ],
        "warnings": warnings,
        "summaries": {
            "sensorDesign": {
                "enabled": bool(sensor_design.get("enabled", True)),
                "imageSensorDbAsset": image_sensor_db_asset,
                "source": source,
                "evidenceMode": str(sensor_design.get("evidenceMode", "compare")),
                "stackPreset": str(sensor_design.get("stackPreset", "bsiDtiDefault")),
                "oclMode": str(microlens_request.get("oclMode", "-")),
                "fdtdMode": str(fdtd_request.get("mode", "qe+field+crosstalk")),
                "fdtdCase": str(fdtd_request.get("caseName", "edge20x_ocl")),
                "tcadEnabled": bool(tcad_request.get("enabled", True)),
                "gateStatus": gate_status,
                "evidencePolicy": str(sensor_design.get("evidencePolicy", "labelProxy")),
            }
        },
        "metrics": {
            "sensorDesign": {
                "status": "completed" if completed else "failed",
                "source": source,
                "gateStatus": gate_status,
                "evidenceBadges": ["Proxy", "Smoke LUT", "Accuracy Gate", "Product-grade unavailable"],
                "summaryFacts": facts,
                "warnings": warnings,
                "figures": figures,
                "reports": {
                    "fdtd": fdtd_summary.get("report"),
                    "physics": physics_summary.get("report"),
                    "tcad": tcad_summary.get("report"),
                },
                "fdtd": fdtd_summary,
                "physics": physics_summary,
                "tcad": tcad_summary,
            }
        },
        "artifacts": {
            item["key"]: {"path": item["path"], "url": item["url"]}
            for item in figures
        },
        "commands": commands,
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--camera-e2e-root", type=Path, default=Path("/Users/seongcheoljeong/Documents/CameraE2E"))
    parser.add_argument("--fdtd-root", type=Path, default=Path("/Users/seongcheoljeong/FDTD"))
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    request = read_request(args.request)
    output_dir = args.output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "request.json").write_text(json.dumps(request, indent=2), encoding="utf-8")

    sensor_design = request.get("sensorDesign", {}) or {}
    fdtd = sensor_design.get("fdtd", {}) or {}
    lut_source = fdtd.get("lutSource") or ""
    lut_path = Path(lut_source).expanduser() if lut_source else None

    commands: list[dict[str, Any]] = []
    tools_dir = args.camera_e2e_root / "tools"
    python = sys.executable
    tool_specs = [
        (tools_dir / "render_fdtd_sensor_report.py", "fdtd_sensor_summary.json", ["--lut", str(lut_path)] if lut_path else []),
        (tools_dir / "render_fdtd_sensor_physics_report.py", "physics_validation_summary.json", ["--lut", str(lut_path)] if lut_path else []),
    ]
    if (sensor_design.get("tcad", {}) or {}).get("enabled", True):
        tool_specs.append(
            (
                tools_dir / "render_fdtd_tcad_sensor_report.py",
                "fdtd_tcad_sensor_summary.json",
                ["--fdtd-root", str(args.fdtd_root), "--fdtd-lut", str(lut_path)] if lut_path else ["--fdtd-root", str(args.fdtd_root)],
            )
        )

    for tool, _summary_name, extra_args in tool_specs:
        command = [python, str(tool), "--output-dir", str(output_dir), *extra_args]
        commands.append(run_command(command, cwd=args.camera_e2e_root))

    source = "live" if all(command.get("ok") for command in commands) else "precomputed"
    if source == "precomputed":
        fallback_dir = args.camera_e2e_root / "reports" / "fdtd_sensor"
        for path in fallback_dir.glob("*"):
            copy_if_exists(path, output_dir)

    result = build_result(request, output_dir, commands, source)
    (output_dir / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
