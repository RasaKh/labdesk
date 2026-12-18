"""
Figure rendering.

The part worth reading is `layout_brackets`. Significance brackets are the
thing every plotting library does badly: they collide, they overlap the data,
and nested comparisons end up on top of each other. The algorithm here sorts
comparisons by span, then assigns each one the lowest free level whose
horizontal extent does not already contain a bracket, so wide comparisons
stack above narrow ones and nothing ever overlaps.
"""

import io
import math
import os
import threading
import time

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from . import db
from .config import FIG_DIR, get
from .plots_registry import JOURNAL_PRESETS, REGISTRY
from .stats_run import fmt_p, stars

MM = 1 / 25.4
_PLOT_LOCK = threading.RLock()
_ALLOWED_FORMATS = {"png", "pdf", "svg", "tiff", "eps"}

PALETTE_DEFS = {
    "okabe_ito": ["#0072B2", "#E69F00", "#009E73", "#CC79A7", "#56B4E9",
                  "#D55E00", "#F0E442", "#000000"],
    "viridis": ["#440154", "#414487", "#2a788e", "#22a884", "#7ad151", "#fde725"],
    "grey": ["#222222", "#555555", "#888888", "#aaaaaa", "#cccccc"],
    "hne": ["#7b6ef6", "#f0518a", "#4bbf9a", "#f2b134", "#5aa9f8", "#b06ef6"],
    "nejm": ["#20854E", "#BC3C29", "#0072B5", "#E18727", "#7876B1", "#6F99AD"],
}

THEMES = {
    "publication": {"face": "white", "fg": "#111111", "grid": "#dddddd", "font": 8},
    "minimal": {"face": "white", "fg": "#333333", "grid": "#eeeeee", "font": 8},
    "dark": {"face": "#12141a", "fg": "#e2e6eb", "grid": "#2a2f39", "font": 8},
}


def _preset(name):
    for pid, _label, cfg in JOURNAL_PRESETS:
        if pid == name:
            return cfg
    return {"width_mm": 89, "dpi": 300}


def _figure(params, aspect=0.75, panels=1):
    cfg = _preset(params.get("preset", "single_89"))
    raw_dpi = params.get("dpi")
    try:
        dpi = int(raw_dpi) if raw_dpi not in (None, "") else int(cfg["dpi"])
    except (TypeError, ValueError):
        dpi = int(cfg["dpi"])
    dpi = max(72, min(dpi, 1200))
    w = cfg["width_mm"] * MM
    h = w * aspect
    theme = THEMES.get(params.get("theme", "publication"), THEMES["publication"])
    plt.rcParams.update({
        "font.size": theme["font"],
        "font.family": "sans-serif",
        "font.sans-serif": ["DejaVu Sans", "Arial", "Helvetica"],
        "axes.labelsize": theme["font"],
        "axes.titlesize": theme["font"] + 1,
        "xtick.labelsize": theme["font"] - 1,
        "ytick.labelsize": theme["font"] - 1,
        "legend.fontsize": theme["font"] - 1,
        "axes.linewidth": 0.7,
        "xtick.major.width": 0.7,
        "ytick.major.width": 0.7,
        "figure.dpi": dpi,
        "savefig.dpi": dpi,
        "text.color": theme["fg"],
        "axes.labelcolor": theme["fg"],
        "xtick.color": theme["fg"],
        "ytick.color": theme["fg"],
        "axes.edgecolor": theme["fg"],
    })
    fig, ax = plt.subplots(panels, 1, figsize=(w, h * panels), facecolor=theme["face"])
    axes = ax if panels > 1 else [ax]
    for a in axes:
        a.set_facecolor(theme["face"])
        if params.get("despine", True):
            a.spines["top"].set_visible(False)
            a.spines["right"].set_visible(False)
        g = params.get("grid", "y")
        if g in ("y", "both"):
            a.yaxis.grid(True, color=theme["grid"], lw=0.5, zorder=0)
        if g == "both":
            a.xaxis.grid(True, color=theme["grid"], lw=0.5, zorder=0)
        a.set_axisbelow(True)
    return fig, (axes if panels > 1 else axes[0]), theme


def _colours(params, n):
    pal = PALETTE_DEFS.get(params.get("palette", "okabe_ito"), PALETTE_DEFS["okabe_ito"])
    return [pal[i % len(pal)] for i in range(n)]


def _save(fig, params, name):
    fmt = str(params.get("format") or "png").lower()
    if fmt not in _ALLOWED_FORMATS:
        plt.close(fig)
        raise ValueError(f"Unsupported figure format {fmt!r}.")
    os.makedirs(FIG_DIR, exist_ok=True)
    fname = f"{name}_{int(time.time()*1000)}_{db.new_id()[:6]}.{fmt}"
    path = os.path.join(FIG_DIR, fname)
    try:
        fig.savefig(path, format=fmt, bbox_inches="tight",
                    facecolor=fig.get_facecolor(), transparent=False)
    finally:
        plt.close(fig)
    return path


# ─────────────────────────────────────────────────────────────────────────
#  Significance bracket layout
# ─────────────────────────────────────────────────────────────────────────

def layout_brackets(comparisons, positions, heights, only_significant=True,
                    alpha=None):
    """Assign a non-overlapping stacking level to every comparison.

    comparisons: [{"a": label, "b": label, "p": float}]
    positions:   {label: x coordinate}
    heights:     {label: top of that group's drawn element}

    Returns [{"x1","x2","level","p","label_text"}] sorted for drawing.

    Levels are assigned greedily from the widest span down. A bracket may
    share a level with another only if their horizontal extents do not
    intersect, and it must clear the tallest bar underneath it.
    """
    alpha = alpha if alpha is not None else get("alpha", 0.05)
    items = []
    for c in comparisons or []:
        p = c.get("p", c.get("p_raw"))
        if p is None:
            continue
        if only_significant and p >= alpha:
            continue
        if c["a"] not in positions or c["b"] not in positions:
            continue
        x1, x2 = sorted((positions[c["a"]], positions[c["b"]]))
        items.append({"x1": x1, "x2": x2, "p": p, "span": x2 - x1,
                      "a": c["a"], "b": c["b"]})
    # Narrow spans first so adjacent pairs sit low and wide pairs bridge above.
    items.sort(key=lambda d: (d["span"], d["x1"]))

    occupied = []   # per level: list of (x1, x2)
    for it in items:
        level = 0
        while True:
            if level >= len(occupied):
                occupied.append([])
            # Strict overlap only. Two adjacent comparisons that merely share an
            # endpoint (A-B and B-C) belong on the same level, which is how these
            # are drawn in practice; only a bracket that spans another gets lifted.
            clash = any(it["x1"] < e - 0.02 and it["x2"] > s + 0.02
                        for s, e in occupied[level])
            if not clash:
                occupied[level].append((it["x1"], it["x2"]))
                it["level"] = level
                break
            level += 1
    # A bracket must also clear whatever is drawn under its span.
    for it in items:
        under = [h for lab, h in heights.items()
                 if it["x1"] - 0.01 <= positions[lab] <= it["x2"] + 0.01]
        it["floor"] = max(under) if under else 0
    return items


def draw_brackets(ax, items, params, ymax_data):
    if not items:
        return ymax_data
    mode = params.get("annotate", "stars")
    if mode == "none":
        return ymax_data
    rng = max(1e-9, ymax_data - min(0, ax.get_ylim()[0]))
    gap = float(params.get("bracket_gap", 0.06)) * rng
    tick = float(params.get("bracket_tick", 0.02)) * rng
    size = float(params.get("star_size", 10))
    top = ymax_data
    for it in items:
        y = max(it["floor"], ymax_data) + gap * (it["level"] + 1)
        ax.plot([it["x1"], it["x1"], it["x2"], it["x2"]],
                [y, y + tick, y + tick, y], lw=0.8, c=plt.rcParams["text.color"],
                solid_capstyle="butt", clip_on=False, zorder=5)
        if mode == "stars":
            txt = stars(it["p"])
        elif mode == "p":
            txt = fmt_p(it["p"]).replace("p = ", "P = ").replace("p ", "P ")
        else:
            txt = f"{stars(it['p'])} {fmt_p(it['p'])}"
        va = "bottom"
        ax.text((it["x1"] + it["x2"]) / 2, y + tick * 1.2, txt,
                ha="center", va=va, fontsize=size * 0.8, clip_on=False, zorder=6)
        top = max(top, y + tick * 3)
    ax.set_ylim(ax.get_ylim()[0], top * 1.05)
    return top


# ─────────────────────────────────────────────────────────────────────────
#  Renderers
# ─────────────────────────────────────────────────────────────────────────

def _series(result):
    """Pull group labels, centres and error from any comparison-like result."""
    labels = [str(x) for x in (result.get("levels") or [])]
    if result.get("mean"):
        centre = list(result["mean"])
        kind = "mean"
    elif result.get("median"):
        centre = list(result["median"])
        kind = "median"
    elif result.get("mean_fold_change"):
        centre = list(result["mean_fold_change"])
        kind = "mean"
    else:
        centre = []
        kind = "mean"
    return labels, centre, kind


def _err(result, params, n_groups):
    mode = params.get("error", get("error_bar_default", "ci95"))
    if mode == "none":
        return None, ""
    sd = result.get("sd") or []
    sem = result.get("sem") or []
    n = result.get("n") or []
    if mode == "sd" and sd:
        return list(sd), "SD"
    if not sem and sd and n:
        sem = [s / math.sqrt(max(1, k)) for s, k in zip(sd, n)]
    if mode == "sem" and sem:
        return list(sem), "SEM"
    if mode == "ci95" and sem:
        from scipy import stats as st
        return [s * st.t.ppf(0.975, max(1, k - 1)) for s, k in zip(sem, n or [30] * len(sem))], \
               "95% CI"
    if sem:
        return list(sem), "SEM"
    return None, ""


def bar_sig(result, params, data=None):
    labels, centre, ckind = _series(result)
    if not labels:
        raise ValueError("This result has no group summaries to plot.")
    err, err_label = _err(result, params, len(labels))
    fig, ax, theme = _figure(params)
    x = np.arange(len(labels))
    colours = _colours(params, len(labels))
    w = float(params.get("bar_width", 0.6))
    base = float(params.get("baseline", 0) or 0)
    ax.bar(x, centre, width=w, color=colours, edgecolor="none", zorder=2, bottom=base)
    if err:
        ax.errorbar(x, np.array(centre) + base, yerr=err, fmt="none",
                    ecolor=theme["fg"], elinewidth=0.8, capsize=2.5, zorder=3)
    heights = {}
    tops = []
    for i, lab in enumerate(labels):
        h = centre[i] + (err[i] if err else 0)
        heights[lab] = h
        tops.append(h)
    if params.get("points", "jitter") != "none" and data is not None:
        rng = np.random.default_rng(get("seed", 0))
        for i, lab in enumerate(labels):
            vals = data.get(lab, [])
            if not len(vals):
                continue
            jit = rng.uniform(-w * 0.28, w * 0.28, len(vals))
            ax.scatter(x[i] + jit, vals, s=5, c="none",
                       edgecolors=theme["fg"], linewidths=0.5, zorder=4, alpha=0.75)
            heights[lab] = max(heights[lab], float(np.max(vals)))
            tops.append(float(np.max(vals)))
    if params.get("log_y"):
        ax.set_yscale("log")
    if params.get("hline") not in (None, ""):
        ax.axhline(float(params["hline"]), lw=0.7, ls="--", c=theme["fg"], alpha=0.5)
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_ylabel(params.get("ylabel") or result.get("dv") or
                  ("Fold change" if result.get("kind") == "qpcr" else "Value"))
    if params.get("xlabel"):
        ax.set_xlabel(params["xlabel"])
    if params.get("title"):
        ax.set_title(params["title"])
    items = layout_brackets(result.get("comparisons"),
                            {l: i for i, l in enumerate(labels)}, heights,
                            params.get("only_significant", True))
    draw_brackets(ax, items, params, max(tops) if tops else 1)
    if err_label:
        ax.text(1.0, -0.16, f"Error bars: {err_label}", transform=ax.transAxes,
                ha="right", va="top", fontsize=plt.rcParams["font.size"] - 2,
                color=theme["fg"], alpha=0.75)
    return _save(fig, params, "bar_sig")


def box(result, params, data=None):
    labels, centre, _ = _series(result)
    fig, ax, theme = _figure(params)
    arrays = [np.asarray(data.get(l, [])) for l in labels] if data else []
    if not any(len(a) for a in arrays):
        raise ValueError("Box plots need the raw values; re-run the test with the "
                         "dataset attached.")
    whisk = {"1.5iqr": 1.5, "minmax": 0, "p5p95": (5, 95)}.get(
        params.get("whisker", "1.5iqr"), 1.5)
    bp = ax.boxplot(arrays, positions=np.arange(len(labels)), widths=0.55,
                    patch_artist=True, notch=bool(params.get("notch")),
                    whis=whisk if whisk else (0, 100),
                    medianprops=dict(color=theme["fg"], lw=1.1),
                    flierprops=dict(marker="o", ms=2, mfc="none",
                                    mec=theme["fg"], alpha=0.6))
    for patch, c in zip(bp["boxes"], _colours(params, len(labels))):
        patch.set_facecolor(c)
        patch.set_alpha(0.55)
        patch.set_edgecolor(theme["fg"])
        patch.set_linewidth(0.7)
    heights = {}
    if params.get("points", "jitter") != "none":
        rng = np.random.default_rng(get("seed", 0))
        for i, (l, a) in enumerate(zip(labels, arrays)):
            if not len(a):
                continue
            ax.scatter(i + rng.uniform(-0.15, 0.15, len(a)), a, s=5, c="none",
                       edgecolors=theme["fg"], linewidths=0.45, alpha=0.7, zorder=4)
    for i, (l, a) in enumerate(zip(labels, arrays)):
        heights[l] = float(np.max(a)) if len(a) else 0
    ax.set_xticks(np.arange(len(labels)))
    ax.set_xticklabels(labels)
    ax.set_ylabel(params.get("ylabel") or result.get("dv") or "Value")
    if params.get("title"):
        ax.set_title(params["title"])
    items = layout_brackets(result.get("comparisons"),
                            {l: i for i, l in enumerate(labels)}, heights,
                            params.get("only_significant", True))
    draw_brackets(ax, items, params, max(heights.values()) if heights else 1)
    return _save(fig, params, "box")


def raincloud(result, params, data=None):
    labels, _, _ = _series(result)
    arrays = [np.asarray(data.get(l, [])) for l in labels] if data else []
    if not any(len(a) for a in arrays):
        raise ValueError("Raincloud plots need the raw values.")
    fig, ax, theme = _figure(params, aspect=0.8)
    cols = _colours(params, len(labels))
    rng = np.random.default_rng(get("seed", 0))
    heights = {}
    for i, (lab, a) in enumerate(zip(labels, arrays)):
        if not len(a):
            continue
        v = ax.violinplot([a], positions=[i], widths=0.8, showextrema=False)
        for b in v["bodies"]:
            verts = b.get_paths()[0].vertices
            verts[:, 0] = np.clip(verts[:, 0], i, np.inf)
            b.set_facecolor(cols[i]); b.set_alpha(0.45); b.set_edgecolor("none")
        ax.boxplot([a], positions=[i - 0.12], widths=0.1, patch_artist=True,
                   showfliers=False,
                   boxprops=dict(facecolor="white", edgecolor=theme["fg"], lw=0.6),
                   medianprops=dict(color=theme["fg"], lw=1.0),
                   whiskerprops=dict(color=theme["fg"], lw=0.6),
                   capprops=dict(color=theme["fg"], lw=0.6))
        ax.scatter(i - 0.28 + rng.uniform(-0.06, 0.06, len(a)), a, s=4, c=cols[i],
                   alpha=0.7, edgecolors="none", zorder=4)
        heights[lab] = float(np.max(a))
    ax.set_xticks(np.arange(len(labels)))
    ax.set_xticklabels(labels)
    ax.set_ylabel(params.get("ylabel") or result.get("dv") or "Value")
    items = layout_brackets(result.get("comparisons"),
                            {l: i for i, l in enumerate(labels)}, heights,
                            params.get("only_significant", True))
    draw_brackets(ax, items, params, max(heights.values()) if heights else 1)
    return _save(fig, params, "raincloud")


def means_ci(result, params, data=None):
    labels, centre, _ = _series(result)
    err, err_label = _err(result, params, len(labels))
    fig, ax, theme = _figure(params)
    x = np.arange(len(labels))
    ax.errorbar(x, centre, yerr=err, fmt="o", ms=4, capsize=3, lw=0.9,
                color=_colours(params, 1)[0], ecolor=theme["fg"])
    if params.get("connect"):
        ax.plot(x, centre, lw=0.8, color=_colours(params, 1)[0], alpha=0.6)
    ax.set_xticks(x); ax.set_xticklabels(labels)
    ax.set_xlim(-0.5, len(labels) - 0.5)
    ax.set_ylabel(params.get("ylabel") or result.get("dv") or "Value")
    ax.text(1.0, -0.16, f"Error bars: {err_label}", transform=ax.transAxes,
            ha="right", va="top", fontsize=plt.rcParams["font.size"] - 2, alpha=0.75)
    return _save(fig, params, "means_ci")


def forest(result, params, data=None):
    studies = result.get("studies") or []
    rows = result.get("rows") or []
    log_x = bool(params.get("log_x", result.get("log_scale", False)))
    if rows and not studies:
        studies = [{"label": r["label"], "effect": r["pooled"], "ci": r["ci"],
                    "weight": 100 / len(rows)} for r in rows]
    n = len(studies) + (2 if result.get("pooled") is not None else 0)
    fig, ax, theme = _figure(params, aspect=max(0.45, 0.055 * n + 0.22))
    ys = list(range(len(studies)))[::-1]
    weights = [s.get("weight", 5) for s in studies]
    wmax = max(weights) if weights else 1
    col = _colours(params, 2)
    for y, s in zip(ys, studies):
        lo, hi = s["ci"]
        ax.plot([lo, hi], [y, y], lw=0.9, color=theme["fg"])
        ax.plot([lo, lo], [y - 0.14, y + 0.14], lw=0.9, color=theme["fg"])
        ax.plot([hi, hi], [y - 0.14, y + 0.14], lw=0.9, color=theme["fg"])
        size = 12 + 60 * (s.get("weight", 5) / wmax) * float(params.get("marker_scale", 1))
        ax.scatter([s["effect"]], [y], s=size, marker="s", color=col[0], zorder=4)
    null = result.get("null_line", 1.0 if log_x else 0.0)
    ax.axvline(null, lw=0.7, ls="--", color=theme["fg"], alpha=0.6)
    ymin = -1.2 if result.get("pooled") is not None else -0.5
    if result.get("pooled") is not None:
        lo, hi = result["pooled_ci"]
        c = result["pooled"]
        yp = -1.0
        ax.fill([lo, c, hi, c], [yp, yp + 0.22, yp, yp - 0.22], color=col[1], zorder=5)
        if params.get("prediction_interval", True) and result.get("prediction_interval"):
            plo, phi = result["prediction_interval"]
            ax.plot([plo, phi], [yp - 0.42, yp - 0.42], lw=1.2, color=col[1], alpha=0.6)
            ax.plot([plo, plo], [yp - 0.52, yp - 0.32], lw=1.0, color=col[1], alpha=0.6)
            ax.plot([phi, phi], [yp - 0.52, yp - 0.32], lw=1.0, color=col[1], alpha=0.6)
            ymin = -1.9
    if log_x:
        ax.set_xscale("log")
    xl = params.get("xlim")
    if xl:
        try:
            a, b = [float(v) for v in str(xl).split(",")]
            ax.set_xlim(a, b)
        except Exception:
            pass
    ax.set_yticks(ys + ([-1.0] if result.get("pooled") is not None else []))
    ax.set_yticklabels([s["label"] for s in studies] +
                       (["Pooled"] if result.get("pooled") is not None else []))
    ax.set_ylim(ymin, len(studies) - 0.4)
    ax.set_xlabel(params.get("xlabel") or result.get("measure", "Effect"))
    ax.yaxis.grid(False)
    ax.spines["left"].set_visible(False)
    ax.tick_params(axis="y", length=0)
    h = result.get("heterogeneity")
    if h:
        ax.text(0.0, -0.14,
                f"Heterogeneity: I² = {h['I2']:.0f}%, τ² = {h['tau2']:.3f}, "
                f"Q({h['df']}) = {h['Q']:.2f}, {fmt_p(h['p'])}",
                transform=ax.transAxes, fontsize=plt.rcParams["font.size"] - 2,
                va="top", alpha=0.85)
    return _save(fig, params, "forest")


def funnel(result, params, data=None):
    pts = result.get("points")
    if not pts and result.get("studies"):
        pts = [{"yi": s["yi"], "se": s["se"]} for s in result["studies"]]
    if not pts:
        raise ValueError("No study estimates to plot.")
    yi = np.array([p["yi"] for p in pts])
    se = np.array([p["se"] for p in pts])
    centre = result.get("pooled_raw", float(np.sum(yi / se**2) / np.sum(1 / se**2)))
    fig, ax, theme = _figure(params, aspect=0.85)
    semax = se.max() * 1.1
    if params.get("contours", True):
        for z, alpha_v, shade in ((1.96, 0.05, "#e8e8e8"), (2.58, 0.01, "#f4f4f4")):
            ax.fill([centre - z * semax, centre, centre + z * semax],
                    [semax, 0, semax], color=shade, zorder=0)
        ax.plot([centre - 1.96 * semax, centre], [semax, 0], lw=0.6, ls="--",
                color=theme["fg"], alpha=0.5)
        ax.plot([centre + 1.96 * semax, centre], [semax, 0], lw=0.6, ls="--",
                color=theme["fg"], alpha=0.5)
    ax.axvline(centre, lw=0.8, color=theme["fg"], alpha=0.7)
    ax.scatter(yi, se, s=18, color=_colours(params, 1)[0], edgecolors=theme["fg"],
               linewidths=0.4, zorder=4)
    ax.set_ylim(semax, 0)
    ax.set_xlabel(params.get("xlabel") or "Effect size")
    ax.set_ylabel("Standard error")
    return _save(fig, params, "funnel")


def km_curve(result, params, data=None):
    curves = result.get("curves") or []
    fig, ax, theme = _figure(params, aspect=0.78)
    cols = _colours(params, len(curves))
    for i, c in enumerate(curves):
        pts = c["points"]
        t = [p["t"] for p in pts]
        s = [p["s"] for p in pts]
        ax.step(t, s, where="post", lw=1.1, color=cols[i], label=f"{c['label']} (n = {c['n']})")
        if params.get("ci_band", True):
            lo = [p["lo"] for p in pts]
            hi = [p["hi"] for p in pts]
            ax.fill_between(t, lo, hi, step="post", color=cols[i], alpha=0.15, lw=0)
    if params.get("y_from_zero", True):
        ax.set_ylim(0, 1.02)
    if params.get("xmax") not in (None, ""):
        ax.set_xlim(right=float(params["xmax"]))
    ax.set_xlabel(params.get("xlabel") or "Time")
    ax.set_ylabel(params.get("ylabel") or "Survival probability")
    if len(curves) > 1:
        ax.legend(frameon=False, loc="lower left")
    if params.get("p_annotation", True) and result.get("p") is not None:
        ax.text(0.98, 0.95, f"Log-rank {fmt_p(result['p'])}", transform=ax.transAxes,
                ha="right", va="top", fontsize=plt.rcParams["font.size"] - 1)
    if params.get("at_risk", True):
        xmax = ax.get_xlim()[1]
        ticks = np.linspace(0, xmax, 6)
        lines = []
        for c in curves:
            row = []
            for t in ticks:
                nr = next((p["at_risk"] for p in reversed(c["points"]) if p["t"] <= t), c["n"])
                row.append(str(nr))
            lines.append((c["label"], row))
        for j, (lab, row) in enumerate(lines):
            y = -0.22 - 0.075 * j
            ax.text(-0.02, y, lab, transform=ax.transAxes, ha="right", va="top",
                    fontsize=plt.rcParams["font.size"] - 2, color=cols[j])
            for t, v in zip(ticks, row):
                ax.text(t / xmax, y, v, transform=ax.transAxes, ha="center", va="top",
                        fontsize=plt.rcParams["font.size"] - 2)
        ax.text(-0.02, -0.14, "Number at risk", transform=ax.transAxes, ha="right",
                va="top", fontsize=plt.rcParams["font.size"] - 2, weight="bold")
    return _save(fig, params, "km_curve")


def roc(result, params, data=None):
    fig, ax, theme = _figure(params, aspect=0.95)
    curve = result.get("curve") or []
    ax.plot([p["fpr"] for p in curve], [p["tpr"] for p in curve], lw=1.2,
            color=_colours(params, 1)[0])
    if params.get("diagonal", True):
        ax.plot([0, 1], [0, 1], lw=0.7, ls="--", color=theme["fg"], alpha=0.5)
    if params.get("mark_cutpoint", True) and result.get("best"):
        b = result["best"]
        ax.scatter([1 - b["specificity"]], [b["sensitivity"]], s=26, zorder=5,
                   color=_colours(params, 2)[1], edgecolors=theme["fg"], linewidths=0.5)
        ax.annotate(f"{b['threshold']:.3g}\nSn {b['sensitivity']:.2f} / "
                    f"Sp {b['specificity']:.2f}",
                    (1 - b["specificity"], b["sensitivity"]),
                    textcoords="offset points", xytext=(8, -14),
                    fontsize=plt.rcParams["font.size"] - 2)
    if params.get("show_auc", True) and result.get("auc") is not None:
        txt = f"AUC = {result['auc']:.3f}"
        if result.get("auc_ci"):
            txt += f"\n95% CI {result['auc_ci'][0]:.3f}-{result['auc_ci'][1]:.3f}"
        ax.text(0.97, 0.06, txt, transform=ax.transAxes, ha="right", va="bottom",
                fontsize=plt.rcParams["font.size"] - 1)
    ax.set_xlim(0, 1); ax.set_ylim(0, 1.02)
    ax.set_xlabel(params.get("xlabel") or "1 - specificity")
    ax.set_ylabel(params.get("ylabel") or "Sensitivity")
    ax.set_aspect("equal")
    return _save(fig, params, "roc")


def scatter_fit(result, params, data=None):
    if not data or "x" not in data:
        raise ValueError("Scatter needs the raw x and y values.")
    x = np.asarray(data["x"], float); y = np.asarray(data["y"], float)
    ok = ~(np.isnan(x) | np.isnan(y))
    x, y = x[ok], y[ok]
    fig, ax, theme = _figure(params, aspect=0.8)
    ax.scatter(x, y, s=10, color=_colours(params, 1)[0], alpha=0.75,
               edgecolors="none", zorder=3)
    fit = params.get("fit", "linear")
    if fit != "none" and len(x) > 2:
        from scipy import stats as st
        xs = np.linspace(x.min(), x.max(), 100)
        if fit == "poly2":
            c = np.polyfit(x, y, 2)
            ax.plot(xs, np.polyval(c, xs), lw=1.1, color=theme["fg"])
        else:
            sl, ic, r, p, se = st.linregress(x, y)
            ax.plot(xs, sl * xs + ic, lw=1.1, color=theme["fg"])
            if params.get("ci_band", True):
                n = len(x)
                sy = np.sqrt(np.sum((y - (sl * x + ic)) ** 2) / (n - 2))
                sx = np.sqrt(1 / n + (xs - x.mean()) ** 2 / np.sum((x - x.mean()) ** 2))
                t = st.t.ppf(0.975, n - 2)
                ax.fill_between(xs, sl * xs + ic - t * sy * sx, sl * xs + ic + t * sy * sx,
                                color=theme["fg"], alpha=0.12, lw=0)
            if params.get("annotate_r", True):
                ax.text(0.03, 0.95, f"r = {r:.2f}, {fmt_p(p)}", transform=ax.transAxes,
                        va="top", fontsize=plt.rcParams["font.size"] - 1)
    ax.set_xlabel(params.get("xlabel") or data.get("xlabel", "x"))
    ax.set_ylabel(params.get("ylabel") or data.get("ylabel", "y"))
    return _save(fig, params, "scatter_fit")


def bland_altman(result, params, data=None):
    m = np.asarray(result["means"], float)
    d = np.asarray(result["diffs"], float)
    fig, ax, theme = _figure(params, aspect=0.8)
    ax.scatter(m, d, s=10, color=_colours(params, 1)[0], alpha=0.8, edgecolors="none")
    ax.axhline(result["bias"], lw=1.0, color=theme["fg"])
    for v, lab in ((result["loa"][0], "-1.96 SD"), (result["loa"][1], "+1.96 SD")):
        ax.axhline(v, lw=0.8, ls="--", color=theme["fg"], alpha=0.7)
        ax.text(ax.get_xlim()[1], v, f" {lab}\n {v:.3g}", va="center",
                fontsize=plt.rcParams["font.size"] - 2)
    if params.get("show_ci", True):
        for lo, hi in (result["bias_ci"], result["loa_lower_ci"], result["loa_upper_ci"]):
            ax.axhspan(lo, hi, color=theme["fg"], alpha=0.08, lw=0)
    ax.set_xlabel(params.get("xlabel") or "Mean of the two methods")
    ax.set_ylabel(params.get("ylabel") or "Difference")
    ax.text(0.02, 0.03, f"Bias {result['bias']:.3g}, SD {result['sd_diff']:.3g}",
            transform=ax.transAxes, fontsize=plt.rcParams["font.size"] - 2)
    return _save(fig, params, "bland_altman")


def standard_curve(result, params, data=None):
    fig, ax, theme = _figure(params, aspect=0.8)
    std = result["standards"]
    curve = result["curve"]
    ax.plot([c["x"] for c in curve], [c["y"] for c in curve], lw=1.1,
            color=_colours(params, 1)[0])
    ax.scatter([s["conc"] for s in std], [s["od"] for s in std], s=18,
               color=theme["fg"], zorder=4)
    if params.get("log_x", True):
        ax.set_xscale("log")
    if params.get("show_unknowns", True):
        u = [x for x in result["unknowns"] if x.get("concentration")]
        if u:
            ax.scatter([x["concentration"] for x in u], [x["od"] for x in u], s=8,
                       marker="x", color=_colours(params, 2)[1], alpha=0.8, zorder=3)
    if params.get("annotate_r2", True):
        ax.text(0.03, 0.95, f"R² = {result['r_squared']:.4f}", transform=ax.transAxes,
                va="top", fontsize=plt.rcParams["font.size"] - 1)
    ax.set_xlabel(params.get("xlabel") or "Concentration")
    ax.set_ylabel(params.get("ylabel") or "Optical density")
    return _save(fig, params, "standard_curve")


def power_curve(result, params, data=None):
    fig, ax, theme = _figure(params, aspect=0.72)
    pts = result.get("curve") or []
    ax.plot([p["x"] for p in pts], [p["y"] for p in pts], lw=1.2,
            color=_colours(params, 1)[0])
    if params.get("reference_lines", True):
        for v in (0.8, 0.9):
            ax.axhline(v, lw=0.6, ls="--", color=theme["fg"], alpha=0.5)
            ax.text(ax.get_xlim()[1], v, f" {v:.0%}", va="center",
                    fontsize=plt.rcParams["font.size"] - 2)
    if params.get("mark_target", True) and result.get("n_per_group"):
        ax.axvline(result["n_per_group"], lw=0.7, color=_colours(params, 2)[1])
    ax.set_ylim(0, 1.02)
    ax.set_xlabel(params.get("xlabel") or result.get("curve_x", "n"))
    ax.set_ylabel("Power")
    return _save(fig, params, "power_curve")


def qq(result, params, data=None):
    from scipy import stats as st
    vals = np.asarray(data.get("values", []), float)
    vals = vals[~np.isnan(vals)]
    if not len(vals):
        raise ValueError("No values to plot.")
    fig, ax, theme = _figure(params, aspect=0.9)
    (osm, osr), (slope, ic, r) = st.probplot(vals, dist=params.get("dist", "norm"))
    ax.scatter(osm, osr, s=9, color=_colours(params, 1)[0], alpha=0.8, edgecolors="none")
    ax.plot(osm, slope * osm + ic, lw=1.0, color=theme["fg"])
    ax.set_xlabel("Theoretical quantiles")
    ax.set_ylabel("Sample quantiles")
    ax.text(0.03, 0.95, f"R = {r:.3f}", transform=ax.transAxes, va="top",
            fontsize=plt.rcParams["font.size"] - 1)
    return _save(fig, params, "qq")


def hist(result, params, data=None):
    vals = np.asarray(data.get("values", []), float)
    vals = vals[~np.isnan(vals)]
    fig, ax, theme = _figure(params, aspect=0.7)
    bins = params.get("bins", "auto")
    nb = int(params.get("n_bins", 20)) if bins == "custom" else \
        ("fd" if bins == "fd" else "sturges" if bins == "sturges" else "auto")
    ax.hist(vals, bins=nb, color=_colours(params, 1)[0], alpha=0.8, edgecolor="white",
            linewidth=0.4, density=params.get("density", True))
    if params.get("normal_overlay"):
        from scipy import stats as st
        xs = np.linspace(vals.min(), vals.max(), 200)
        ax.plot(xs, st.norm.pdf(xs, vals.mean(), vals.std(ddof=1)), lw=1.0,
                color=theme["fg"])
    ax.set_xlabel(params.get("xlabel") or data.get("label", "Value"))
    ax.set_ylabel(params.get("ylabel") or ("Density" if params.get("density", True) else "Count"))
    return _save(fig, params, "hist")


def pvalue_hist(result, params, data=None):
    ps = [r["p_raw"] for r in result.get("rows", [])]
    fig, ax, theme = _figure(params, aspect=0.7)
    ax.hist(ps, bins=int(params.get("bins", 20)), range=(0, 1),
            color=_colours(params, 1)[0], alpha=0.85, edgecolor="white", linewidth=0.4)
    ax.axhline(len(ps) / int(params.get("bins", 20)), lw=0.7, ls="--",
               color=theme["fg"], alpha=0.6)
    ax.set_xlabel("p value")
    ax.set_ylabel("Count")
    return _save(fig, params, "pvalue_hist")


def coef_forest(result, params, data=None):
    coefs = result.get("coefficients") or []
    if params.get("drop_intercept", True):
        coefs = [c for c in coefs if c["term"] != "(Intercept)"]
    if params.get("sort"):
        coefs = sorted(coefs, key=lambda c: c["estimate"])
    fig, ax, theme = _figure(params, aspect=max(0.4, 0.075 * len(coefs) + 0.24))
    ys = list(range(len(coefs)))[::-1]
    for y, c in zip(ys, coefs):
        ax.plot(c["ci"], [y, y], lw=0.9, color=theme["fg"])
        ax.scatter([c["estimate"]], [y], s=20, color=_colours(params, 1)[0], zorder=4)
    # A ratio's null is 1 and its scale is multiplicative; 0 cannot sit on a log axis.
    ratio = bool(result.get("ratio_scale"))
    null = 1.0 if ratio else float(params.get("null_line", 0))
    ax.axvline(null, lw=0.7, ls="--", color=theme["fg"], alpha=0.6)
    if ratio or params.get("log_x"):
        ax.set_xscale("log")
        # Plain 0.5, 1, 2 rather than 5x10^-1, 10^0.
        from matplotlib.ticker import FuncFormatter, LogLocator
        ax.xaxis.set_major_locator(LogLocator(base=2.0, subs=(1.0,)))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
        ax.xaxis.set_minor_formatter(FuncFormatter(lambda v, _: ""))
    ax.set_yticks(ys); ax.set_yticklabels([c["term"] for c in coefs])
    ax.set_xlabel(params.get("xlabel") or result.get("measure", "Estimate"))
    ax.yaxis.grid(False)
    ax.spines["left"].set_visible(False)
    ax.tick_params(axis="y", length=0)
    return _save(fig, params, "coef_forest")


def embedding(result, params, data=None):
    pts = result.get("points") or []
    fig, ax, theme = _figure(params, aspect=0.85)
    labs = sorted({p["label"] for p in pts if p.get("label")})
    if labs:
        cols = _colours(params, len(labs))
        for i, l in enumerate(labs):
            sel = [p for p in pts if p["label"] == l]
            ax.scatter([p["x"] for p in sel], [p["y"] for p in sel],
                       s=float(params.get("point_size", 20)), color=cols[i], label=l,
                       alpha=0.8, edgecolors="none")
        ax.legend(frameon=False, fontsize=plt.rcParams["font.size"] - 2)
    else:
        ax.scatter([p["x"] for p in pts], [p["y"] for p in pts],
                   s=float(params.get("point_size", 20)),
                   color=_colours(params, 1)[0], alpha=0.8, edgecolors="none")
    al = result.get("axis_labels", ["1", "2"])
    ax.set_xlabel(params.get("xlabel") or al[0])
    ax.set_ylabel(params.get("ylabel") or al[1])
    return _save(fig, params, "embedding")


pca_biplot = embedding


def scree(result, params, data=None):
    exp = result.get("explained") or []
    fig, ax, theme = _figure(params, aspect=0.7)
    x = np.arange(1, len(exp) + 1)
    ax.bar(x, exp, color=_colours(params, 1)[0], width=0.6)
    if params.get("cumulative", True):
        ax2 = ax.twinx()
        ax2.plot(x, np.cumsum(exp), lw=1.0, marker="o", ms=3, color=theme["fg"])
        ax2.set_ylabel("Cumulative %")
        ax2.set_ylim(0, 105)
    ax.set_xlabel("Component"); ax.set_ylabel("Variance explained (%)")
    ax.set_xticks(x)
    return _save(fig, params, "scree")


def tost_plot(result, params, data=None):
    fig, ax, theme = _figure(params, aspect=0.45)
    lo, hi = result["bounds"]
    if params.get("show_bounds", True):
        ax.axvspan(lo, hi, color=_colours(params, 2)[1], alpha=0.15, lw=0)
    ax.axvline(0, lw=0.7, ls="--", color=theme["fg"], alpha=0.6)
    ax.axvline(lo, lw=0.8, color=_colours(params, 2)[1])
    ax.axvline(hi, lw=0.8, color=_colours(params, 2)[1])
    ci = result["tost_ci"]
    ax.plot(ci, [0, 0], lw=1.4, color=theme["fg"])
    ax.scatter([result["mean_diff"]], [0], s=30, color=_colours(params, 1)[0], zorder=4)
    ax.set_yticks([])
    ax.set_ylim(-0.5, 0.5)
    ax.set_xlabel(params.get("xlabel") or "Difference")
    ax.spines["left"].set_visible(False)
    return _save(fig, params, "tost_plot")


def null_distribution(result, params, data=None):
    vals = result.get("null_sample") or result.get("boot_sample") or []
    fig, ax, theme = _figure(params, aspect=0.6)
    ax.hist(vals, bins=40, color=_colours(params, 1)[0], alpha=0.85,
            edgecolor="white", linewidth=0.3)
    if params.get("mark_observed", True):
        ax.axvline(result["statistic"], lw=1.1, color=_colours(params, 2)[1])
    ax.set_xlabel("Statistic under the null")
    ax.set_ylabel("Count")
    return _save(fig, params, "null_distribution")


def bootstrap_dist(result, params, data=None):
    vals = result.get("boot_sample") or []
    if not vals:
        raise ValueError("No bootstrap sample is stored in this result.")
    fig, ax, theme = _figure(params, aspect=0.6)
    ax.hist(vals, bins=40, color=_colours(params, 1)[0], alpha=0.85,
            edgecolor="white", linewidth=0.3)
    if params.get("mark_ci", True) and result.get("diff_ci"):
        lo, hi = result["diff_ci"]
        ax.axvspan(lo, hi, color=_colours(params, 2)[1], alpha=0.15, lw=0)
    if result.get("statistic") is not None:
        ax.axvline(result["statistic"], lw=1.1, color=_colours(params, 2)[1])
    ax.set_xlabel("Bootstrap statistic")
    ax.set_ylabel("Count")
    return _save(fig, params, "bootstrap_dist")


def stacked_bar(result, params, data=None):
    counts = np.array(result.get("counts") or [], float)
    if counts.size == 0:
        raise ValueError("No counts to plot.")
    rows = result.get("levels_row") or []
    cols_l = result.get("levels_col") or []
    if result.get("kind") == "proportions":
        rows = result.get("levels", [])
        cols_l = result.get("outcome_levels", [])
    fig, ax, theme = _figure(params)
    cols = _colours(params, counts.shape[1])
    mode = params.get("mode", "stacked")
    x = np.arange(len(rows))
    if mode == "grouped":
        w = 0.8 / counts.shape[1]
        for j in range(counts.shape[1]):
            ax.bar(x + j * w - 0.4 + w / 2, counts[:, j], width=w, color=cols[j],
                   label=str(cols_l[j]) if j < len(cols_l) else str(j))
    else:
        vals = counts / counts.sum(axis=1, keepdims=True) * 100 if mode == "filled" else counts
        bottom = np.zeros(len(rows))
        for j in range(counts.shape[1]):
            ax.bar(x, vals[:, j], bottom=bottom, width=0.6, color=cols[j],
                   label=str(cols_l[j]) if j < len(cols_l) else str(j))
            bottom += vals[:, j]
    if params.get("labels", True):
        for patch in ax.patches:
            h = patch.get_height()
            if not np.isfinite(h) or h == 0:
                continue
            y = patch.get_y() + h / 2 if mode != "grouped" else patch.get_y() + h
            va = "center" if mode != "grouped" else "bottom"
            txt = f"{h:.1f}%" if mode == "filled" else f"{h:g}"
            ax.text(patch.get_x() + patch.get_width() / 2, y, txt,
                    ha="center", va=va, fontsize=plt.rcParams["font.size"] - 3)
    ax.set_xticks(x); ax.set_xticklabels([str(r) for r in rows])
    ax.set_ylabel(params.get("ylabel") or ("Percent" if mode == "filled" else "Count"))
    ax.legend(frameon=False, fontsize=plt.rcParams["font.size"] - 2)
    return _save(fig, params, "stacked_bar")


def forest_effect(result, params, data=None):
    items = []
    for m in result.get("metrics", []):
        if m.get("ci"):
            items.append((m["name"], m["value"], m["ci"]))
    eff = result.get("effects") or {}
    for key, lab in (("risk_ratio", "Risk ratio"), ("odds_ratio", "Odds ratio"),
                     ("risk_difference", "Risk difference")):
        if eff.get(key) is not None:
            ci = eff.get(key.split("_")[0][:2] + "_ci") or eff.get(f"{key}_ci")
            items.append((lab, eff[key], ci or [eff[key], eff[key]]))
    if not items:
        raise ValueError("No interval estimates in this result.")
    fig, ax, theme = _figure(params, aspect=max(0.35, 0.1 * len(items) + 0.22))
    ys = list(range(len(items)))[::-1]
    for y, (lab, v, ci) in zip(ys, items):
        ax.plot(ci, [y, y], lw=0.9, color=theme["fg"])
        ax.scatter([v], [y], s=22, color=_colours(params, 1)[0], zorder=4)
    ax.axvline(float(params.get("null_line", 1.0)), lw=0.7, ls="--",
               color=theme["fg"], alpha=0.6)
    if params.get("log_x"):
        if any(min(ci) <= 0 for _, _, ci in items):
            raise ValueError("Log x axis requires every plotted confidence interval to be positive.")
        ax.set_xscale("log")
    ax.set_yticks(ys); ax.set_yticklabels([i[0] for i in items])
    ax.yaxis.grid(False); ax.spines["left"].set_visible(False)
    ax.tick_params(axis="y", length=0)
    return _save(fig, params, "forest_effect")


def missing_map(result, params, data=None):
    cols = result.get("columns") or []
    per = {r["column"]: r["pct"] for r in result.get("per_column", [])}
    fig, ax, theme = _figure(params, aspect=0.6)
    vals = [per.get(c, 0) for c in cols]
    order = np.argsort(vals)[::-1]
    ax.barh([cols[i] for i in order][:40], [vals[i] for i in order][:40],
            color=_colours(params, 1)[0], height=0.7)
    ax.set_xlabel("Missing (%)")
    ax.invert_yaxis()
    return _save(fig, params, "missing_map")


def plate_heatmap(result, params, data=None):
    unknowns = result.get("unknowns") or []
    fmt = params.get("plate", "96")
    nrow, ncol = (8, 12) if fmt == "96" else (16, 24)
    grid = np.full((nrow, ncol), np.nan)
    for u in unknowns:
        lab = str(u.get("label") or "")
        if len(lab) < 2:
            continue
        r = ord(lab[0].upper()) - 65
        try:
            c = int(lab[1:]) - 1
        except ValueError:
            continue
        if 0 <= r < nrow and 0 <= c < ncol:
            grid[r, c] = u["od"]
    fig, ax, theme = _figure(params, aspect=nrow / ncol * 1.1)
    im = ax.imshow(grid, cmap="viridis", aspect="auto")
    ax.set_xticks(range(ncol)); ax.set_xticklabels(range(1, ncol + 1),
                                                   fontsize=plt.rcParams["font.size"] - 3)
    ax.set_yticks(range(nrow)); ax.set_yticklabels([chr(65 + i) for i in range(nrow)],
                                                   fontsize=plt.rcParams["font.size"] - 3)
    if params.get("annotate", True):
        for r in range(nrow):
            for c in range(ncol):
                if np.isfinite(grid[r, c]):
                    ax.text(c, r, f"{grid[r, c]:.2g}", ha="center", va="center",
                            fontsize=max(4, plt.rcParams["font.size"] - 5), color="white")
    fig.colorbar(im, ax=ax, shrink=0.8, label="OD")
    ax.yaxis.grid(False); ax.xaxis.grid(False)
    return _save(fig, params, "plate_heatmap")


def ct_qc(result, params, data=None):
    flags = result.get("qc_flags") or []
    fig, ax, theme = _figure(params, aspect=0.6)
    if flags:
        labs = [f"{f['sample']}/{f['gene']}" for f in flags][:30]
        ax.barh(labs, [f["sd"] for f in flags][:30], color=_colours(params, 2)[1],
                height=0.7)
    ax.axvline(float(params.get("threshold", 0.5)), lw=0.8, ls="--", color=theme["fg"])
    ax.set_xlabel("Replicate SD (Ct)")
    ax.invert_yaxis()
    return _save(fig, params, "ct_qc")


def corr_matrix(result, params, data=None):
    m = result.get("matrix")
    if not m:
        raise ValueError("Select three or more variables to draw a matrix.")
    vals = np.array(m["values"], float)
    labs = m["labels"]
    if params.get("mask", "lower") == "lower":
        vals = np.where(np.triu(np.ones_like(vals), 1) > 0, np.nan, vals)
    elif params.get("mask") == "upper":
        vals = np.where(np.tril(np.ones_like(vals), -1) > 0, np.nan, vals)
    fig, ax, theme = _figure(params, aspect=1.0)
    im = ax.imshow(vals, cmap="RdBu_r", vmin=-1, vmax=1)
    ax.set_xticks(range(len(labs))); ax.set_xticklabels(labs, rotation=45, ha="right")
    ax.set_yticks(range(len(labs))); ax.set_yticklabels(labs)
    if params.get("show_values", True):
        for i in range(len(labs)):
            for j in range(len(labs)):
                if not np.isnan(vals[i, j]):
                    ax.text(j, i, f"{vals[i, j]:.2f}", ha="center", va="center",
                            fontsize=plt.rcParams["font.size"] - 3,
                            color="white" if abs(vals[i, j]) > 0.6 else theme["fg"])
    fig.colorbar(im, ax=ax, shrink=0.7)
    ax.xaxis.grid(False); ax.yaxis.grid(False)
    return _save(fig, params, "corr_matrix")


def residual_plots(result, params, data=None):
    fitted = np.asarray(result.get("fitted", []), float)
    resid = np.asarray(result.get("residuals", []), float)
    if not len(fitted):
        raise ValueError("No fitted values in this result.")
    which = params.get("which") or ["resid_fitted", "qq"]
    n = len(which)
    fig, axes, theme = _figure(params, aspect=0.55, panels=n)
    axes = axes if n > 1 else [axes]
    from scipy import stats as st
    for ax, w in zip(axes, which):
        if w == "resid_fitted":
            ax.scatter(fitted, resid, s=8, alpha=0.7, color=_colours(params, 1)[0],
                       edgecolors="none")
            ax.axhline(0, lw=0.7, ls="--", color=theme["fg"], alpha=0.6)
            ax.set_xlabel("Fitted"); ax.set_ylabel("Residual")
        elif w == "qq":
            (osm, osr), (sl, ic, r) = st.probplot(resid, dist="norm")
            ax.scatter(osm, osr, s=8, alpha=0.7, color=_colours(params, 1)[0],
                       edgecolors="none")
            ax.plot(osm, sl * osm + ic, lw=0.9, color=theme["fg"])
            ax.set_xlabel("Theoretical quantiles"); ax.set_ylabel("Residual")
        elif w == "scale_location":
            s = np.sqrt(np.abs(resid / (resid.std(ddof=1) or 1)))
            ax.scatter(fitted, s, s=8, alpha=0.7, color=_colours(params, 1)[0],
                       edgecolors="none")
            ax.set_xlabel("Fitted"); ax.set_ylabel("√|standardised residual|")
        else:
            ax.scatter(np.arange(len(resid)), resid, s=8, alpha=0.7,
                       color=_colours(params, 1)[0], edgecolors="none")
            ax.set_xlabel("Observation"); ax.set_ylabel("Residual")
    fig.tight_layout()
    return _save(fig, params, "residual_plots")


def prisma(result, params, data=None):
    """Boxes and arrows drawn directly, so the counts always match the database."""
    c = result.get("counts", {})
    fig, ax, theme = _figure(params, aspect=1.25)
    ax.axis("off")
    boxes = [
        (0.5, 0.94, f"Records identified\nDatabases: {c.get('identified_db', 0)}\n"
                    f"Registers: {c.get('identified_reg', 0)}"),
        (0.5, 0.76, f"Records after duplicates removed\nn = {c.get('after_dedup', 0)}"),
        (0.5, 0.58, f"Records screened\nn = {c.get('screened', 0)}"),
        (0.5, 0.38, f"Full texts assessed\nn = {c.get('fulltext', 0)}"),
        (0.5, 0.16, f"Studies included\nn = {c.get('included', 0)}"),
    ]
    excl = [
        (0.88, 0.58, f"Excluded\nn = {c.get('excluded_ta', 0)}"),
        (0.88, 0.38, f"Excluded\nn = {c.get('excluded_ft', 0)}"),
    ]
    for x, y, t in boxes:
        ax.text(x, y, t, ha="center", va="center", fontsize=plt.rcParams["font.size"] - 1,
                bbox=dict(boxstyle="round,pad=0.5", fc="none", ec=theme["fg"], lw=0.8))
    for x, y, t in excl:
        ax.text(x, y, t, ha="center", va="center", fontsize=plt.rcParams["font.size"] - 2,
                bbox=dict(boxstyle="round,pad=0.4", fc="none", ec=theme["fg"], lw=0.6))
    for i in range(len(boxes) - 1):
        ax.annotate("", xy=(0.5, boxes[i + 1][1] + 0.05), xytext=(0.5, boxes[i][1] - 0.05),
                    arrowprops=dict(arrowstyle="->", lw=0.8, color=theme["fg"]))
    for y in (0.58, 0.38):
        ax.annotate("", xy=(0.78, y), xytext=(0.58, y),
                    arrowprops=dict(arrowstyle="->", lw=0.7, color=theme["fg"]))
    ax.set_xlim(0, 1.1); ax.set_ylim(0, 1)
    return _save(fig, params, "prisma")


def rob_traffic(result, params, data=None):
    rows = result.get("rows") or []
    domains = result.get("domains") or []
    if not rows:
        raise ValueError("No risk-of-bias judgements recorded yet.")
    colour = {"low": "#3ad29f", "some": "#f2b134", "moderate": "#f2b134",
              "serious": "#ff4d5e", "high": "#ff4d5e", "critical": "#b3122b",
              "unclear": "#8a919c", "0": "#ff4d5e", "1": "#3ad29f", "2": "#3ad29f"}
    fig, ax, theme = _figure(params, aspect=max(0.4, 0.07 * len(rows) + 0.3))
    for i, r in enumerate(rows):
        for j, dmn in enumerate(domains):
            v = str(r["judgements"].get(dmn, "unclear")).lower()
            ax.scatter(j, len(rows) - i - 1, s=90, color=colour.get(v, "#8a919c"),
                       edgecolors=theme["fg"], linewidths=0.5, zorder=3)
    ax.set_xticks(range(len(domains)))
    ax.set_xticklabels(domains, rotation=45, ha="right",
                       fontsize=plt.rcParams["font.size"] - 2)
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels([r["study"] for r in rows][::-1],
                       fontsize=plt.rcParams["font.size"] - 2)
    ax.xaxis.grid(False); ax.yaxis.grid(False)
    ax.set_xlim(-0.6, len(domains) - 0.4)
    return _save(fig, params, "rob_traffic")


RENDERERS = {
    "bar_sig": bar_sig, "box": box, "raincloud": raincloud,
    "means_ci": means_ci,
    "hist": hist, "qq": qq, "missing_map": missing_map,
    "scatter_fit": scatter_fit, "corr_matrix": corr_matrix,
    "residual_plots": residual_plots, "coef_forest": coef_forest,
    "bland_altman": bland_altman,
    "km_curve": km_curve, "roc": roc, "forest": forest, "funnel": funnel,
    "forest_effect": forest_effect, "stacked_bar": stacked_bar,
    "standard_curve": standard_curve, "plate_heatmap": plate_heatmap, "ct_qc": ct_qc,
    "scree": scree, "embedding": embedding,
    "prisma": prisma, "rob_traffic": rob_traffic, "power_curve": power_curve,
    "null_distribution": null_distribution, "bootstrap_dist": bootstrap_dist,
    "pvalue_hist": pvalue_hist, "tost_plot": tost_plot,
}


def render(plot_id, result, params, data=None):
    entry = REGISTRY.get(plot_id)
    if not entry:
        raise ValueError(f"Unknown plot {plot_id!r}.")
    fn = RENDERERS.get(plot_id)
    if fn is None:
        raise NotImplementedError(
            f"{entry['label']} is declared but not drawn yet.\n"
            f"Add to labdesk/plots_run.py: def {plot_id}(result, params, data) -> path")
    merged = {p["id"]: p.get("default") for p in entry["params"]}
    from .plots_registry import COMMON
    from .schema import validate_spec
    for p in COMMON:
        merged.setdefault(p["id"], p.get("default"))
    merged.update({k: v for k, v in (params or {}).items() if v is not None})
    errors, clean_params = validate_spec(
        {"roles": [], "params": list(entry["params"]) + list(COMMON)},
        {"roles": {}, "params": merged},
    )
    if errors:
        raise ValueError("; ".join(errors))
    merged.update(clean_params)
    with _PLOT_LOCK:
        before = set(plt.get_fignums())
        try:
            path = fn(result, merged, data)
        finally:
            for num in set(plt.get_fignums()) - before:
                plt.close(num)
    db.insert("figure", {"project_id": result.get("project_id"),
                         "run_id": result.get("run_id"), "plot_id": plot_id,
                         "spec": merged, "path": path, "created_at": time.time()})
    return path
