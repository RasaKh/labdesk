"""
Paths, persisted configuration, and optional-dependency probing.

Mirrors TubeForge's config module. The dependency report is the direct
analogue of `dependency_report()` there: instead of asking whether ffmpeg
exists, it asks whether statsmodels exists, and the answer gates which
entries in the test registry are runnable.
"""

import importlib
import importlib.util
import json
import math
import os
import tempfile
import threading
import contextvars
from contextlib import contextmanager

HOME = os.path.expanduser("~")
CONF_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.join(HOME, ".config")), "labdesk"
)
DATA_DIR = os.path.join(CONF_DIR, "data")
FIG_DIR = os.path.join(CONF_DIR, "figures")
EXPORT_DIR = os.path.join(CONF_DIR, "exports")
BACKUP_DIR = os.path.join(CONF_DIR, "backups")
CACHE_DIR = os.path.join(CONF_DIR, "cache")
DB_PATH = os.path.join(CONF_DIR, "labdesk.db")
CONF_PATH = os.path.join(CONF_DIR, "config.json")
TMP_DIR = os.path.join(tempfile.gettempdir(), "labdesk")

for _d in (CONF_DIR, DATA_DIR, FIG_DIR, EXPORT_DIR, BACKUP_DIR, CACHE_DIR, TMP_DIR):
    os.makedirs(_d, exist_ok=True)


DEFAULT_CONFIG = {
    # Statistical defaults. These are deliberately global and visible, because
    # an alpha that lives in a settings pane is one you cannot silently change
    # per test after seeing the result.
    "alpha": 0.05,
    "ci_level": 0.95,
    "decimals": 3,
    "p_decimals": 4,
    "p_min_display": 0.001,          # below this, report as p < .001
    "exact_p_in_plots": False,       # False = asterisks, True = numeric p
    "star_thresholds": [[0.001, "***"], [0.01, "**"], [0.05, "*"]],
    "ns_label": "ns",
    "multiplicity_default": "holm",
    "error_bar_default": "ci95",     # sd | sem | ci95
    "assumption_policy": "warn",     # warn | block | auto_fallback
    "seed": 20260804,

    # Reporting
    "citation_style": "vancouver",
    "stats_report_style": "apa",     # apa | vancouver | plain
    "software_footer": True,

    # Figures
    "fig_dpi": 300,
    "fig_format": "png",
    "fig_width_mm": 89,              # single column; 183 for double
    "palette": "okabe_ito",
    "greyscale_check": True,

    # Harvest
    "ncbi_api_key": "",
    "ncbi_email": "",
    "semantic_scholar_key": "",
    "harvest_cache_hours": 24,
    "harvest_rate_limit": 3,         # requests/sec against NCBI without a key

    # Runtime
    "max_concurrent_jobs": 2,
    "keep_job_history": 500,
    "backup_keep": 5,
    # daylight matches dr.khosrofar.me and is the default; bench is the dark
    # theme. typeface: site uses Georgia/Arial as the site does,
    # instrument drops the serif display face for the denser system sans.
    "theme": "daylight",
    "typeface": "site",
    # Interface scale as a percentage. Drives --fs on :root, so every rem-based
    # size moves together. 110 is the default because 100 tested small.
    "ui_scale": 110,
    "config_version": 3,
    "confirm_destructive": True,
    "provenance_strict": True,       # refuse to run without hashing the dataset
    "multiplicity_nag_after": 10,    # tests on one dataset before we say so
}

_lock = threading.RLock()
_execution_overrides = contextvars.ContextVar("labdesk_execution_overrides", default=None)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONF_PATH, "r", encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    except Exception:
        pass
    return cfg


def save_config(cfg):
    with _lock:
        os.makedirs(os.path.dirname(CONF_PATH) or ".", exist_ok=True)
        tmp = CONF_PATH + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = None
                json.dump(cfg, fh, indent=2)
                fh.flush()
        except Exception:
            if fd is not None:
                os.close(fd)
            raise
        os.replace(tmp, CONF_PATH)


# Bumped when a default changes in a way a stored config should not silently
# override. Appearance keys are reset to their new defaults on a bump; nothing
# else is touched, so API keys and statistical settings survive.
CONFIG_VERSION = 3
APPEARANCE_KEYS = ("theme", "typeface", "ui_scale")


def _stored_version():
    """Read the version from the file rather than the merged dict, since the
    merge already supplies the current default and would mask an old file."""
    try:
        with open(CONF_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh).get("config_version")
    except Exception:
        return CONFIG_VERSION      # no file yet: nothing to migrate


def _migrate(cfg):
    if _stored_version() == CONFIG_VERSION:
        return cfg
    for k in APPEARANCE_KEYS:
        cfg[k] = DEFAULT_CONFIG[k]
    cfg.pop("accent", None)
    cfg.pop("font_scale", None)
    cfg["config_version"] = CONFIG_VERSION
    save_config(cfg)
    return cfg


CONFIG = _migrate(load_config())


def get(key, default=None):
    overrides = _execution_overrides.get()
    if overrides is not None and key in overrides:
        return overrides[key]
    return CONFIG.get(key, DEFAULT_CONFIG.get(key, default))


@contextmanager
def execution_settings(settings):
    """Freeze settings for one job without mutating process-wide defaults."""
    token = _execution_overrides.set(dict(settings or {}))
    try:
        yield
    finally:
        _execution_overrides.reset(token)


SECRET_KEYS = {"ncbi_api_key", "semantic_scholar_key"}
PUBLIC_KEYS = set(DEFAULT_CONFIG)


def public(cfg=None):
    out = dict(CONFIG if cfg is None else cfg)
    for key in SECRET_KEYS:
        if key in out:
            out[key] = ""
    return out


_FLOAT_RANGES = {
    "alpha": (0.0, 1.0, True),
    "ci_level": (0.0, 1.0, True),
    "p_min_display": (0.0, 1.0, True),
    "fig_width_mm": (20.0, 500.0, False),
    "harvest_cache_hours": (0.0, 720.0, False),
    "harvest_rate_limit": (0.1, 50.0, False),
}
_INT_RANGES = {
    "ui_scale": (70, 200),
    "fig_dpi": (72, 1200),
    "decimals": (0, 10),
    "p_decimals": (0, 10),
    "max_concurrent_jobs": (1, 16),
    "keep_job_history": (10, 5000),
    "backup_keep": (1, 100),
    "multiplicity_nag_after": (1, 1000),
}
_ENUMS = {
    "fig_format": {"png", "pdf", "svg", "tiff", "eps"},
    "theme": {"daylight", "bench"},
    "typeface": {"site", "instrument"},
    "assumption_policy": {"warn", "block", "auto_fallback"},
    "stats_report_style": {"apa", "vancouver", "plain"},
    "error_bar_default": {"sd", "sem", "ci95"},
}
_BOOL_KEYS = {
    "exact_p_in_plots",
    "software_footer",
    "greyscale_check",
    "confirm_destructive",
    "provenance_strict",
}
_STR_KEYS = {
    "ns_label",
    "multiplicity_default",
    "citation_style",
    "palette",
    "ncbi_api_key",
    "ncbi_email",
    "semantic_scholar_key",
}


def _validate_patch(patch):
    if not isinstance(patch, dict):
        raise ValueError("Settings update must be a JSON object.")
    unknown = set(patch) - PUBLIC_KEYS - {"active_project"}
    if unknown:
        raise ValueError("Unknown setting(s): " + ", ".join(sorted(unknown)))
    clean = {}
    for key, val in patch.items():
        if key in _FLOAT_RANGES:
            lo, hi, strict = _FLOAT_RANGES[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"{key} must be a number.")
            num = float(val)
            if not math.isfinite(num) or ((num <= lo or num >= hi) if strict else (num < lo or num > hi)):
                op = f"between {lo} and {hi}"
                raise ValueError(f"{key} must be {op}.")
            clean[key] = num
        elif key in _INT_RANGES:
            lo, hi = _INT_RANGES[key]
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{key} must be an integer.")
            if val < lo or val > hi:
                raise ValueError(f"{key} must be between {lo} and {hi}.")
            clean[key] = val
        elif key in _ENUMS:
            if not isinstance(val, str) or val not in _ENUMS[key]:
                raise ValueError(f"{key} must be one of: {', '.join(sorted(_ENUMS[key]))}.")
            clean[key] = val
        elif key in _BOOL_KEYS:
            if not isinstance(val, bool):
                raise ValueError(f"{key} must be a boolean.")
            clean[key] = val
        elif key in _STR_KEYS:
            if not isinstance(val, str):
                raise ValueError(f"{key} must be a string.")
            clean[key] = val
        elif key in ("seed", "config_version"):
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{key} must be an integer.")
            clean[key] = val
        elif key == "star_thresholds":
            if not isinstance(val, list) or not all(
                isinstance(item, (list, tuple))
                and len(item) == 2
                and not isinstance(item[0], bool)
                and isinstance(item[0], (int, float))
                and math.isfinite(float(item[0]))
                and 0.0 < float(item[0]) < 1.0
                and isinstance(item[1], str)
                for item in val
            ):
                raise ValueError("star_thresholds must be a list of [threshold, label] pairs.")
            clean[key] = [[float(item[0]), item[1]] for item in val]
        elif key == "active_project":
            if val is not None and not isinstance(val, str):
                raise ValueError("active_project must be a string or null.")
            clean[key] = val
    return clean


def update(patch):
    clean = _validate_patch(patch)
    with _lock:
        for key in SECRET_KEYS:
            if clean.get(key) == "":
                clean.pop(key)
        CONFIG.update(clean)
        save_config(CONFIG)
    return CONFIG


# ─────────────────────────────────────────────────────────────────────────
#  Optional dependencies
#
#  Every registry entry declares which of these it needs. The UI greys out
#  anything unavailable and tells you the exact pip line, rather than
#  failing at run time with an ImportError in a job log.
# ─────────────────────────────────────────────────────────────────────────

OPTIONAL_DEPS = {
    "numpy":        ("numpy", "Arrays and numerics", True),
    "pandas":       ("pandas", "Data frames and import/export", True),
    "scipy":        ("scipy", "Core statistical tests", True),
    "matplotlib":   ("matplotlib", "Figure rendering", True),
    "pyarrow":      ("pyarrow", "Typed, immutable Parquet dataset versions", True),
    "statsmodels":  ("statsmodels", "Regression, GLM, GEE, mixed models, multiplicity", False),
    "pingouin":     ("pingouin", "ANOVA family, effect sizes, ICC, sphericity", False),
    "lifelines":    ("lifelines", "Kaplan-Meier, Cox, competing risks", False),
    "sklearn":      ("scikit-learn", "ROC, calibration, penalised regression, clustering", False),
    "seaborn":      ("seaborn", "Distribution plot styles", False),
    "requests":     ("requests", "Literature and registry APIs", False),
    "docx":         ("python-docx", "Word export of tables and methods text", False),
    "openpyxl":     ("openpyxl", "Excel import/export", False),
    "pyreadstat":   ("pyreadstat", "SPSS .sav and Stata .dta import", False),
    "rapidfuzz":    ("rapidfuzz", "Fuzzy title matching for deduplication", False),
    "umap":         ("umap-learn", "UMAP embedding", False),
}

_dep_cache = {}


def have(mod):
    if mod not in _dep_cache:
        try:
            _dep_cache[mod] = importlib.util.find_spec(mod) is not None
        except Exception:
            _dep_cache[mod] = False
    return _dep_cache[mod]


def dependency_report():
    out = []
    for mod, (pipname, why, required) in OPTIONAL_DEPS.items():
        ok = have(mod)
        ver = ""
        if ok:
            try:
                import importlib.metadata as im
                ver = im.version(pipname)
            except Exception:
                ver = "?"
        out.append({
            "module": mod, "pip": pipname, "why": why,
            "required": required, "ok": ok, "version": ver,
            "install": f"pip install {pipname}",
        })
    return out


def missing_deps(deps):
    return [d for d in (deps or []) if not have(d)]
