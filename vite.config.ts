import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import type { IncomingMessage, ServerResponse } from "node:http";
import path from "node:path";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

const PROJECT_ROOT = process.cwd();
const CAMERA_E2E_ROOT = "/Users/seongcheoljeong/Documents/CameraE2E";
const FDTD_ROOT = "/Users/seongcheoljeong/FDTD";
const CAMERA_E2E_PUBLIC_ROOT = path.join(PROJECT_ROOT, "public", "assets", "camera-e2e");
const sensorDesignJobs = new Map<string, Record<string, unknown>>();

function readBody(request: IncomingMessage): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    request.on("data", (chunk: Buffer) => {
      chunks.push(chunk);
    });
    request.on("end", () => {
      resolve(Buffer.concat(chunks).toString("utf-8"));
    });
    request.on("error", reject);
  });
}

function sendJson(response: ServerResponse, status: number, payload: unknown) {
  response.statusCode = status;
  response.setHeader("Content-Type", "application/json; charset=utf-8");
  response.end(JSON.stringify(payload));
}

function cameraE2EPythonCandidates() {
  return [
    process.env.CAMERA_E2E_PYTHON,
    path.join(CAMERA_E2E_ROOT, ".venv", "bin", "python"),
    "/Users/seongcheoljeong/miniforge3/envs/isetcam-py/bin/python",
    "/Users/seongcheoljeong/.micromamba/envs/isetcam-py/bin/python",
    "python3.12",
  ].filter((candidate): candidate is string => Boolean(candidate));
}

function resolveCameraE2EPython() {
  for (const candidate of cameraE2EPythonCandidates()) {
    if (candidate.includes(path.sep) && !fs.existsSync(candidate)) {
      continue;
    }
    return candidate;
  }
  throw new Error(
    "No CameraE2E Python runtime was found. Set CAMERA_E2E_PYTHON to a Python >=3.12 environment with pyisetcam dependencies installed."
  );
}

function safeParseJson(text: string): unknown {
  const trimmed = text.trim();
  if (!trimmed) return null;
  const lines = trimmed.split(/\r?\n/).filter(Boolean);
  const lastLine = lines.length ? lines[lines.length - 1] : trimmed;
  return JSON.parse(lastLine);
}

function runCameraE2ESimulation(requestBody: string): Promise<{ code: number | null; stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    const runnerPath = path.join(PROJECT_ROOT, "scripts", "camera_e2e_live_runner.py");
    const pythonPath = resolveCameraE2EPython();
    const child = spawn(pythonPath, [runnerPath, "--request", "-", "--python", pythonPath], {
      cwd: PROJECT_ROOT,
      stdio: ["pipe", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";

    child.stdout.on("data", (chunk: Buffer) => {
      stdout += chunk.toString("utf-8");
    });
    child.stderr.on("data", (chunk: Buffer) => {
      stderr += chunk.toString("utf-8");
    });
    child.on("error", reject);
    child.on("close", (code) => {
      resolve({ code, stdout, stderr });
    });
    child.stdin.end(requestBody);
  });
}

function sensorDesignJobId(requestBody: string, force: boolean) {
  const hash = crypto.createHash("sha1").update(requestBody).digest("hex").slice(0, 16);
  return force ? `sensor-design-${hash}-${Date.now()}` : `sensor-design-${hash}`;
}

function readSensorDesignResult(jobId: string) {
  const resultPath = path.join(CAMERA_E2E_PUBLIC_ROOT, "sensor-design-runs", jobId, "result.json");
  if (!fs.existsSync(resultPath)) return null;
  return JSON.parse(fs.readFileSync(resultPath, "utf-8"));
}

function startSensorDesignJob(requestBody: string) {
  const parsed = JSON.parse(requestBody);
  const runPolicy = parsed?.sensorDesign?.runPolicy ?? "useCache";
  const force = runPolicy === "forceLive";
  const jobId = sensorDesignJobId(requestBody, force);
  const cached = !force ? readSensorDesignResult(jobId) : null;
  const now = new Date().toISOString();
  if (cached) {
    const completed = {
      jobId,
      status: "completed",
      source: "cached",
      createdAt: now,
      updatedAt: now,
      message: "Cached sensor design characterization loaded.",
      result: { ...cached, resultOrigin: "liveRun" },
    };
    sensorDesignJobs.set(jobId, completed);
    return completed;
  }

  const job = {
    jobId,
    status: "running",
    source: "live",
    createdAt: now,
    updatedAt: now,
    message: "CameraE2E FDTD/TCAD sensor design job started.",
  };
  sensorDesignJobs.set(jobId, job);

  const runnerPath = path.join(PROJECT_ROOT, "scripts", "camera_e2e_sensor_design_runner.py");
  const pythonPath = resolveCameraE2EPython();
  const outputDir = path.join(CAMERA_E2E_PUBLIC_ROOT, "sensor-design-runs", jobId);
  fs.mkdirSync(outputDir, { recursive: true });
  const child = spawn(
    pythonPath,
    [
      runnerPath,
      "--request",
      "-",
      "--camera-e2e-root",
      CAMERA_E2E_ROOT,
      "--fdtd-root",
      FDTD_ROOT,
      "--output-dir",
      outputDir,
    ],
    {
      cwd: PROJECT_ROOT,
      stdio: ["pipe", "pipe", "pipe"],
      env: {
        ...process.env,
        CAMERA_E2E_PYTHON: pythonPath,
        PYISETCAM_FDTD_ROOT: FDTD_ROOT,
      },
    }
  );
  let stdout = "";
  let stderr = "";
  child.stdout.on("data", (chunk: Buffer) => {
    stdout += chunk.toString("utf-8");
  });
  child.stderr.on("data", (chunk: Buffer) => {
    stderr += chunk.toString("utf-8");
  });
  child.on("error", (error) => {
    sensorDesignJobs.set(jobId, {
      ...job,
      status: "failed",
      updatedAt: new Date().toISOString(),
      error: error.message,
    });
  });
  child.on("close", (code) => {
    const updatedAt = new Date().toISOString();
    try {
      const result = readSensorDesignResult(jobId) ?? safeParseJson(stdout);
      if (code === 0 && result && typeof result === "object") {
        sensorDesignJobs.set(jobId, {
          ...job,
          status: "completed",
          updatedAt,
          message: "CameraE2E FDTD/TCAD sensor design job completed.",
          result,
        });
        return;
      }
      sensorDesignJobs.set(jobId, {
        ...job,
        status: "failed",
        updatedAt,
        error: stderr || stdout || `CameraE2E sensor design job exited with code ${code}`,
      });
    } catch (error) {
      sensorDesignJobs.set(jobId, {
        ...job,
        status: "failed",
        updatedAt,
        error: error instanceof Error ? error.message : String(error),
      });
    }
  });
  child.stdin.end(requestBody);

  return job;
}

function runRadarSimSimulation(requestBody: string): Promise<{ code: number | null; stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    const runnerPath = path.join(PROJECT_ROOT, "scripts", "radar_sim_live_runner.py");
    const radarSimRoot = "/Users/seongcheoljeong/RadarSim";
    const pythonPath = path.join(radarSimRoot, ".venv", "bin", "python");
    const artifactDir = path.join(PROJECT_ROOT, "public", "assets", "radar-sim", "runs");
    const child = spawn(pythonPath, [runnerPath, "--request", "-", "--radarsim-root", radarSimRoot, "--artifact-dir", artifactDir], {
      cwd: PROJECT_ROOT,
      stdio: ["pipe", "pipe", "pipe"],
      env: {
        ...process.env,
        RADARSIM_ROOT: radarSimRoot,
        PYTHONPATH: radarSimRoot,
      },
    });
    let stdout = "";
    let stderr = "";

    child.stdout.on("data", (chunk: Buffer) => {
      stdout += chunk.toString("utf-8");
    });
    child.stderr.on("data", (chunk: Buffer) => {
      stderr += chunk.toString("utf-8");
    });
    child.on("error", reject);
    child.on("close", (code) => {
      resolve({ code, stdout, stderr });
    });
    child.stdin.end(requestBody);
  });
}

function simulationApiPlugin(): Plugin {
  return {
    name: "sinclair-simulation-api",
    configureServer(server) {
      server.middlewares.use(async (request, response, next) => {
        const requestUrl = new URL(request.url ?? "", "http://127.0.0.1");
        if (!requestUrl.pathname.startsWith("/api/camera-e2e/sensor-design/jobs")) {
          next();
          return;
        }

        if (request.method === "POST" && requestUrl.pathname === "/api/camera-e2e/sensor-design/jobs") {
          try {
            const requestBody = await readBody(request);
            JSON.parse(requestBody);
            const job = startSensorDesignJob(requestBody);
            sendJson(response, job.status === "completed" ? 200 : 202, job);
          } catch (error) {
            sendJson(response, 500, {
              jobId: "unstarted",
              status: "failed",
              createdAt: new Date().toISOString(),
              updatedAt: new Date().toISOString(),
              error: error instanceof Error ? error.message : String(error),
            });
          }
          return;
        }

        if (request.method === "GET") {
          const prefix = "/api/camera-e2e/sensor-design/jobs/";
          const jobId = decodeURIComponent(requestUrl.pathname.slice(prefix.length));
          const job = sensorDesignJobs.get(jobId);
          if (job) {
            sendJson(response, 200, job);
            return;
          }
          const cached = readSensorDesignResult(jobId);
          if (cached) {
            sendJson(response, 200, {
              jobId,
              status: "completed",
              source: "cached",
              createdAt: cached.createdAt ?? new Date().toISOString(),
              updatedAt: cached.createdAt ?? new Date().toISOString(),
              message: "Cached sensor design characterization loaded.",
              result: cached,
            });
            return;
          }
          sendJson(response, 404, {
            jobId,
            status: "failed",
            createdAt: new Date().toISOString(),
            updatedAt: new Date().toISOString(),
            error: "Sensor design job not found.",
          });
          return;
        }

        sendJson(response, 405, {
          jobId: "invalid-method",
          status: "failed",
          createdAt: new Date().toISOString(),
          updatedAt: new Date().toISOString(),
          error: "POST or GET required",
        });
      });

      server.middlewares.use("/api/camera-e2e/run", async (request, response) => {
        if (request.method !== "POST") {
          sendJson(response, 405, { status: "failed", reason: "POST required" });
          return;
        }

        try {
          const requestBody = await readBody(request);
          JSON.parse(requestBody);
          const result = await runCameraE2ESimulation(requestBody);
          const payload = result.stdout ? JSON.parse(result.stdout) : { status: "failed", reason: "empty runner output" };
          if (result.code === 0) {
            sendJson(response, 200, payload);
            return;
          }
          sendJson(response, 500, { ...payload, stderr: result.stderr, returncode: result.code });
        } catch (error) {
          sendJson(response, 500, {
            status: "failed",
            reason: error instanceof Error ? error.message : String(error),
          });
        }
      });

      server.middlewares.use("/api/radar-sim/run", async (request, response) => {
        if (request.method !== "POST") {
          sendJson(response, 405, { status: "failed", reason: "POST required" });
          return;
        }

        try {
          const requestBody = await readBody(request);
          JSON.parse(requestBody);
          const result = await runRadarSimSimulation(requestBody);
          const payload = result.stdout ? JSON.parse(result.stdout) : { status: "failed", reason: "empty runner output" };
          if (result.code === 0 && payload.status !== "failed") {
            sendJson(response, 200, payload);
            return;
          }
          sendJson(response, 500, { ...payload, stderr: result.stderr, returncode: result.code });
        } catch (error) {
          sendJson(response, 500, {
            status: "failed",
            reason: error instanceof Error ? error.message : String(error),
          });
        }
      });
    },
  };
}

export default defineConfig({
  plugins: [react(), simulationApiPlugin()],
  server: {
    watch: {
      ignored: [
        "**/public/assets/camera-e2e/live-runs/**",
        "**/public/assets/camera-e2e/sensor-design-runs/**",
        "**/public/assets/radar-sim/runs/**",
      ],
    },
  },
});
