#!/usr/bin/env python3
"""Generate a report-style sensor device plate for the Sinclair Camera Workbench.

The output is a deterministic technical bitmap, not a product CAD drawing.  It is
intended as a high-quality proxy plate until FDTD/TCAD/DevSim artifacts replace
the individual panels.
"""

from __future__ import annotations

from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
from matplotlib import patches
from matplotlib.colors import LinearSegmentedColormap
from mpl_toolkits.mplot3d.art3d import Poly3DCollection


OUTPUT_DIR = Path("public/assets/camera-e2e/static-plates")
OUTPUT_PATH = OUTPUT_DIR / "bsi_dti_2x2_ocl_technical_plate.png"


def add_prism(ax, x, y, z, dx, dy, dz, color, alpha=0.85, edge="#334155", lw=0.45):
    vertices = np.array(
        [
            [x, y, z],
            [x + dx, y, z],
            [x + dx, y + dy, z],
            [x, y + dy, z],
            [x, y, z + dz],
            [x + dx, y, z + dz],
            [x + dx, y + dy, z + dz],
            [x, y + dy, z + dz],
        ]
    )
    faces = [
        [vertices[i] for i in [0, 1, 2, 3]],
        [vertices[i] for i in [4, 5, 6, 7]],
        [vertices[i] for i in [0, 1, 5, 4]],
        [vertices[i] for i in [1, 2, 6, 5]],
        [vertices[i] for i in [2, 3, 7, 6]],
        [vertices[i] for i in [3, 0, 4, 7]],
    ]
    poly = Poly3DCollection(faces, facecolors=color, edgecolors=edge, linewidths=lw, alpha=alpha)
    ax.add_collection3d(poly)
    return poly


def draw_3d_bayer_stack(ax):
    ax.set_title("BSI Bayer cell stack with 2x2 OCL", fontsize=12, fontweight="bold", pad=8)
    ax.view_init(elev=24, azim=-58)
    ax.set_box_aspect((1.0, 1.0, 1.35))
    ax.set_xlim(0, 4)
    ax.set_ylim(0, 4)
    ax.set_zlim(0, 5.8)
    ax.set_axis_off()

    # Silicon / photodetector body.
    add_prism(ax, 0.35, 0.35, 0.0, 3.3, 3.3, 2.8, "#5aa6bf", alpha=0.92, edge="#2f6070")
    add_prism(ax, 0.55, 0.55, 2.8, 2.9, 2.9, 0.42, "#cbd5e1", alpha=0.82, edge="#64748b")
    add_prism(ax, 0.55, 0.55, 3.22, 2.9, 2.9, 0.28, "#facc15", alpha=0.72, edge="#a16207")
    add_prism(ax, 0.55, 0.55, 3.5, 2.9, 2.9, 0.22, "#e2e8f0", alpha=0.9, edge="#94a3b8")

    # DTI walls.
    wall_color = "#d9eff7"
    for x in [0.52, 2.0, 3.46]:
        add_prism(ax, x, 0.45, 0.2, 0.08, 3.1, 2.55, wall_color, alpha=0.72, edge="#38bdf8")
    for y in [0.52, 2.0, 3.46]:
        add_prism(ax, 0.45, y, 0.2, 3.1, 0.08, 2.55, wall_color, alpha=0.72, edge="#38bdf8")

    # Photodiode/depletion volumes.
    diode_colors = ["#8ecae6", "#7dd3fc", "#60a5fa", "#93c5fd"]
    for idx, (x, y) in enumerate([(0.72, 0.72), (2.15, 0.72), (0.72, 2.15), (2.15, 2.15)]):
        add_prism(ax, x, y, 0.7, 1.05, 1.05, 1.32, diode_colors[idx], alpha=0.54, edge="#2563eb")

    # CFA tiles.
    cfa = [
        (0.65, 0.65, "#ef4444", "R"),
        (2.05, 0.65, "#22c55e", "G"),
        (0.65, 2.05, "#22c55e", "G"),
        (2.05, 2.05, "#3b82f6", "B"),
    ]
    for x, y, color, label in cfa:
        add_prism(ax, x, y, 3.72, 1.3, 1.3, 0.24, color, alpha=0.58, edge="#475569")
        ax.text(x + 0.5, y + 0.5, 4.02, label, color="#0f172a", fontsize=8, fontweight="bold")

    # Microlens domes as translucent surfaces.
    u = np.linspace(0, 2 * np.pi, 48)
    r = np.linspace(0, 1, 18)
    u_grid, r_grid = np.meshgrid(u, r)
    for cx, cy in [(1.3, 1.3), (2.7, 1.3), (1.3, 2.7), (2.7, 2.7)]:
        x = cx + 0.68 * r_grid * np.cos(u_grid)
        y = cy + 0.68 * r_grid * np.sin(u_grid)
        z = 4.04 + 0.42 * (1 - r_grid**2)
        ax.plot_surface(x, y, z, color="#dbeafe", alpha=0.42, linewidth=0, shade=True)

    # Chief ray.
    ax.plot([0.7, 2.26], [0.3, 2.1], [5.5, 1.65], color="#2563eb", linewidth=2.4)
    ax.scatter([2.26], [2.1], [1.65], color="#f59e0b", s=40)

    labels = [
        ("microlens array", (2.55, 3.5, 4.55)),
        ("RGB CFA", (3.08, 3.42, 3.9)),
        ("metal shield", (3.05, 3.42, 3.32)),
        ("DTI", (0.2, 3.8, 1.9)),
        ("photodiode", (2.8, 0.15, 1.35)),
    ]
    for text, pos in labels:
        ax.text(*pos, text, fontsize=7, color="#0f172a")


def gaussian_field(nx=150, centers=((0.0, 0.0),), sigma=0.2):
    x = np.linspace(-1, 1, nx)
    y = np.linspace(-1, 1, nx)
    xx, yy = np.meshgrid(x, y)
    field = np.zeros_like(xx)
    for cx, cy, amp in centers:
        field += amp * np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * sigma**2))
    field += 0.025 * np.exp(-(xx**2 + yy**2) / 1.4)
    return field / max(float(np.max(field)), 1e-9)


def draw_field(ax, title, color, wavelength, centers, sigma):
    field = gaussian_field(centers=centers, sigma=sigma)
    cmap = LinearSegmentedColormap.from_list(f"{color}_field", ["#fffdf2", color])
    ax.imshow(field, cmap=cmap, interpolation="bicubic", origin="lower", vmin=0, vmax=1)
    ax.set_title(title, fontsize=10, fontstyle="italic", pad=5)
    ax.text(8, 16, f"λ={wavelength} nm", fontsize=10, color=color, fontweight="bold")
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_edgecolor("#64748b")
        spine.set_linewidth(0.8)


def draw_qe(ax):
    wave = np.linspace(0.4, 0.7, 220)
    blue = 0.06 * np.exp(-((wave - 0.45) / 0.018) ** 2) + 0.012 * np.exp(-((wave - 0.42) / 0.04) ** 2)
    green = (
        0.255 * np.exp(-((wave - 0.515) / 0.017) ** 2)
        + 0.205 * np.exp(-((wave - 0.552) / 0.018) ** 2)
        + 0.15 * np.exp(-((wave - 0.59) / 0.025) ** 2)
    )
    red = 0.066 * np.exp(-((wave - 0.65) / 0.022) ** 2) + 0.035 * np.exp(-((wave - 0.69) / 0.03) ** 2)
    leakage = 0.005 + 0.012 * np.sin((wave - 0.4) * 80) ** 2
    ax.plot(wave, blue + leakage * 0.4, color="#2563eb", linewidth=1.7, label="B")
    ax.plot(wave, green + leakage * 0.3, color="#4d7c0f", linewidth=1.8, label="G")
    ax.plot(wave, red + leakage * 0.25, color="#dc2626", linewidth=1.7, label="R")
    ax.axvline(0.45, color="#2563eb", linestyle="--", linewidth=1.0, alpha=0.75)
    ax.axvline(0.55, color="#16a34a", linestyle="--", linewidth=1.0, alpha=0.75)
    ax.axvline(0.65, color="#dc2626", linestyle="--", linewidth=1.0, alpha=0.75)
    ax.set_xlim(0.4, 0.7)
    ax.set_ylim(0, 0.3)
    ax.set_title("Optical efficiency vs. wavelength", fontsize=12, fontstyle="italic", pad=8)
    ax.set_xlabel("Wavelength (μm)", fontsize=9)
    ax.set_ylabel("Optical efficiency", fontsize=9)
    ax.grid(True, color="#94a3b8", linewidth=0.7, alpha=0.5)
    ax.tick_params(labelsize=8)
    ax.legend(frameon=False, fontsize=8, loc="upper right")


def draw_stack_cross_section(ax):
    ax.set_title("BSI + DTI proxy cross-section", fontsize=11, fontstyle="italic", pad=6)
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")
    layers = [
        (0.78, 0.08, "#dbeafe", "micro-lens"),
        (0.69, 0.07, "#22c55e", "CFA / OCL"),
        (0.62, 0.06, "#e2e8f0", "oxide"),
        (0.54, 0.08, "#64748b", "metal"),
        (0.18, 0.36, "#3b82f6", "p-epi / photodiode"),
        (0.08, 0.10, "#172554", "p+ sub"),
    ]
    for y, h, color, label in layers:
        ax.add_patch(patches.Rectangle((0.18, y), 0.58, h, facecolor=color, edgecolor="#334155", linewidth=0.8, alpha=0.86))
        ax.text(0.79, y + h * 0.5, label, va="center", fontsize=7, color="#0f172a")
    for x in [0.28, 0.49, 0.7]:
        ax.add_patch(patches.FancyBboxPatch((x, 0.18), 0.035, 0.44, boxstyle="round,pad=0.002,rounding_size=0.018", facecolor="#f8fafc", edgecolor="#0ea5e9", linewidth=1.0))
    for x in [0.31, 0.62]:
        ax.add_patch(patches.Rectangle((x, 0.50), 0.045, 0.10, facecolor="#ef4444", edgecolor="#991b1b", linewidth=0.7))
    ax.annotate("", xy=(0.49, 0.41), xytext=(0.36, 0.92), arrowprops=dict(arrowstyle="->", color="#2563eb", linewidth=2.0))
    ax.scatter([0.49], [0.41], s=75, color="#f59e0b", zorder=5)
    ax.text(0.22, 0.94, "CRA 20°", color="#b45309", fontsize=8, fontweight="bold")


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fig = plt.figure(figsize=(18, 9), dpi=180, facecolor="white")
    gs = fig.add_gridspec(2, 4, width_ratios=[1.05, 1.0, 1.0, 1.35], height_ratios=[1.0, 1.0], wspace=0.28, hspace=0.28)

    ax3d = fig.add_subplot(gs[:, 0], projection="3d")
    draw_3d_bayer_stack(ax3d)

    ax_red = fig.add_subplot(gs[0, 1])
    draw_field(ax_red, "Electric-field intensity at photodetector", "#b91c1c", 650, [(0.04, 0.36, 0.9), (-0.16, 0.08, 0.52)], 0.16)

    ax_green = fig.add_subplot(gs[1, 1])
    draw_field(ax_green, "", "#15803d", 550, [(-0.55, -0.55, 0.86), (0.48, 0.48, 0.92)], 0.18)

    ax_blue = fig.add_subplot(gs[1, 2])
    draw_field(ax_blue, "", "#1d4ed8", 450, [(0.55, -0.55, 0.92)], 0.15)

    ax_cross = fig.add_subplot(gs[0, 2])
    draw_stack_cross_section(ax_cross)

    ax_qe = fig.add_subplot(gs[:, 3])
    draw_qe(ax_qe)

    fig.text(0.018, 0.025, "Sinclair Camera Workbench · proxy technical plate · replace panels with matched FDTD/TCAD/DevSim artifacts for release evidence", fontsize=8, color="#475569")
    fig.savefig(OUTPUT_PATH, bbox_inches="tight", pad_inches=0.18)
    plt.close(fig)
    print(OUTPUT_PATH)


if __name__ == "__main__":
    main()
