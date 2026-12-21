import os
import re
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


class JobCancelled(Exception):
    """Raised inside the pipeline when the user requested cancellation."""


try:
    import sif_parser
except ImportError:  # optional at runtime; only .sif reading needs it
    sif_parser = None


# Accepted spectrum file extensions: plain two-column exports (.txt), Andor
# camera ASCII exports (.asc) and Andor camera raw files (.sif).  .txt/.asc
# are whitespace/tab-separated wavelength + intensity with no header; .sif is
# parsed with sif_parser (data block + wavelength calibration polynomial).
# Order = priority when the same stem exists in several formats (.sif wins:
# it is the camera original, .asc/.txt are Solis exports of it).
DATA_EXTENSIONS = (".sif", ".asc", ".txt")

# Filename flag marking a Solis-derived file (background already subtracted
# in software).  Such files are skipped when the raw counterpart exists.
_DERIVED_FLAGS = {"bgsub"}

# Filename flags marking a background spectrum.  Case-insensitive,
# whole-token match (a flag token is compared as a whole, so "bg" never
# collides with "bgsub").  "novis" is the lab's original Solis convention
# and "noir" its IR-blocked counterpart; bg/bkg/background are the common
# standard abbreviations (IUCr CIF-recommended).
BACKGROUND_FLAGS = {"novis", "noir", "bg", "bkg", "background"}


def parse_filename(fn_stem):
    """
    Parse SFG filename: {sample}_{wavenumber}_{flag1}_{flag2}_...

    The sample name itself may contain underscores (e.g. ``sample_water``),
    so we scan the tokens left-to-right and treat the FIRST token that is
    purely numeric as the wavenumber; everything before it is the sample
    name, everything after it is flags.

    Returns: (sample, wavenumber, flags_without_background, is_background)
    """
    parts = fn_stem.split("_")
    if len(parts) < 2:
        raise ValueError(f"Cannot parse filename: {fn_stem}")
    wave_idx = None
    for i, p in enumerate(parts):
        if p.isdigit():
            wave_idx = i
            break
    if wave_idx is None or wave_idx == 0:
        raise ValueError(f"Cannot parse wavenumber: {fn_stem}")
    sample = "_".join(parts[:wave_idx])
    wave = int(parts[wave_idx])
    flags = parts[wave_idx + 1:]
    is_background = any(f.lower() in BACKGROUND_FLAGS for f in flags)
    other_flags = [f for f in flags if f.lower() not in BACKGROUND_FLAGS]
    return sample, wave, other_flags, is_background


def wavelength_to_ir(sfg_nm, lambda_vis_nm=1030.0):
    """Convert SFG wavelength (nm) to IR wavenumber (cm^-1)."""
    sfg = np.array(sfg_nm, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        ir_cm1 = 1e7 * ((1.0 / sfg) - (1.0 / lambda_vis_nm))
    return ir_cm1


def scan_folder(folder_path):
    """Recursively scan folder for spectrum files, return metadata list.

    Accepts .sif/.asc/.txt (case-insensitive).  When the same stem exists in
    several formats (e.g. camera original .sif next to its Solis .asc export)
    only the highest-priority one is kept, so a measurement is never counted
    twice.  Solis-derived ``*_BGsub`` files are skipped when the raw
    counterpart for the same sample/wavenumber is present.
    """
    prio = {ext: i for i, ext in enumerate(DATA_EXTENSIONS)}
    by_stem = {}  # stem -> (priority, path)
    for root, dirs, files in os.walk(folder_path):
        for f in files:
            ext = "." + f.rsplit(".", 1)[-1].lower() if "." in f else ""
            if ext not in prio:
                continue
            stem = f[: -len(ext)] if ext else f
            cand = os.path.join(root, f)
            prev = by_stem.get(stem)
            if prev is None or prio[ext] < prev[0]:
                if prev is not None:
                    warnings.warn(
                        f"Duplicate stem '{stem}': keeping {cand}, "
                        f"skipping {prev[1]} (extension priority .sif > .asc > .txt)")
                by_stem[stem] = (prio[ext], cand)
            else:
                warnings.warn(
                    f"Duplicate stem '{stem}': keeping {prev[1]}, skipping {cand} "
                    f"(extension priority .sif > .asc > .txt)")

    if not by_stem:
        raise FileNotFoundError(
            "No .sif/.asc/.txt spectrum files found; check the path.")

    meta_list = []
    for stem, (_p, fpath) in by_stem.items():
        try:
            sample, wave, flags, is_bg = parse_filename(stem)
        except ValueError as e:
            warnings.warn(f"Skipping unparseable file {stem}: {e}")
            continue
        meta_list.append({
            "stem": stem, "path": fpath, "sample": sample,
            "wave": wave, "flags": flags, "is_background": is_bg,
        })

    # Drop Solis-derived BGsub files whose raw counterpart exists — the raw
    # file (with its own matched background) is what the pipeline wants; the
    # BGsub export would otherwise re-appear as a second signal column.
    has_raw = {(m["sample"], m["wave"]) for m in meta_list
               if not m["is_background"]
               and not _DERIVED_FLAGS.intersection(f.lower() for f in m["flags"])}
    kept = []
    for m in meta_list:
        derived = _DERIVED_FLAGS.intersection(f.lower() for f in m["flags"])
        if derived and not m["is_background"] and (m["sample"], m["wave"]) in has_raw:
            warnings.warn(
                f"Skipping derived file {m['stem']} (flag "
                f"{sorted(derived)}): raw measurement for {m['sample']} @ "
                f"{m['wave']} already present")
            continue
        kept.append(m)
    return kept


def get_sample_names(meta_list):
    """Extract unique sample names from metadata."""
    return sorted({m["sample"] for m in meta_list})


def scan_experiment_folders(parent_path):
    """Immediate subfolders of ``parent_path`` that contain parseable spectrum data (.sif/.asc/.txt).

    Multi-folder mode: each such subfolder is one independent experiment
    (its own samples + its own reference). Subfolders without data files are
    ignored. Returns a list of {name, path, samples} sorted by folder name.
    """
    entries = []
    for name in sorted(os.listdir(parent_path)):
        sub = os.path.join(parent_path, name)
        if not os.path.isdir(sub):
            continue
        try:
            meta = scan_folder(sub)
        except (FileNotFoundError, ValueError):
            continue
        entries.append({"name": name, "path": sub, "samples": get_sample_names(meta)})
    return entries


def _read_sif(fpath):
    """Read an Andor .sif camera file → DataFrame (SFG_nm, Intensity).

    Uses sif_parser for the data block.  The wavelength axis comes from the
    calibration polynomial stored in the file header:
    λ(x) = c0 + c1·x + c2·x² + c3·x³, x = 1..N (pixel number).
    Multi-frame / image-mode files are averaged down to one spectrum
    (mean over all axes except the spectral axis).
    """
    if sif_parser is None:
        raise ImportError(
            "Reading .sif files requires the 'sif-parser' package "
            "(pip install sif-parser)")
    data, info = sif_parser.np_open(str(fpath))
    arr = np.asarray(data, dtype=float)
    if arr.ndim > 1:
        arr = arr.reshape(-1, arr.shape[-1]).mean(axis=0)
    cal = info.get("Calibration_data") if hasattr(info, "get") else None
    if not cal or len(cal) < 2:
        raise ValueError(
            f"{fpath}: .sif file carries no wavelength calibration; "
            f"calibrate in Solis first or export as .asc/.txt")
    lam = np.polyval(np.asarray(cal, dtype=float)[::-1],
                     np.arange(1, len(arr) + 1))
    return pd.DataFrame({"SFG_nm": lam, "Intensity": arr})


def read_sfg_data(fpath):
    """Read a single spectrum file (.sif/.asc/.txt), return DataFrame
    (SFG_nm, Intensity).

    .txt/.asc: two whitespace- or tab-separated columns (wavelength,
    intensity), no header (Andor .asc exports may carry trailing whitespace
    per row).  .sif: Andor camera original, parsed via ``_read_sif``.
    """
    if str(fpath).lower().endswith(".sif"):
        return _read_sif(fpath)
    df = pd.read_csv(fpath, sep=r"\s+|\t", header=None, engine="python",
                     names=["SFG_nm", "Intensity"])
    df["SFG_nm"] = pd.to_numeric(df["SFG_nm"], errors="coerce")
    df["Intensity"] = pd.to_numeric(df["Intensity"], errors="coerce")
    return df


def _set_nature_style():
    """Publication (Nature/Science) figure style: Helvetica, thin borders, clean."""
    plt.style.use("default")
    plt.rcParams.update({
        "figure.dpi": 200,
        "font.family": "sans-serif",
        "font.sans-serif": ["DejaVu Sans", "Arial", "Helvetica"],
        "font.size": 11,
        "axes.linewidth": 0.9,
        "axes.edgecolor": "#111111",
        "axes.labelcolor": "#111111",
        "axes.labelsize": 12,
        "axes.labelweight": "bold",
        "axes.titlesize": 12,
        "axes.titleweight": "bold",
        "axes.spines.top": True,
        "axes.spines.right": True,
        "xtick.direction": "in",
        "ytick.direction": "in",
        "xtick.major.size": 4,
        "ytick.major.size": 4,
        "xtick.minor.size": 2.5,
        "ytick.minor.size": 2.5,
        "xtick.major.width": 0.9,
        "ytick.major.width": 0.9,
        "xtick.color": "#111111",
        "ytick.color": "#111111",
        "legend.frameon": False,
        "legend.fontsize": 9.5,
        "mathtext.default": "regular",
        "mathtext.fontset": "dejavusans",
    })


def _smooth_fit(x, y):
    """Robust smoothed fit curve through noisy (x, y) data via Savitzky-Golay.

    Returns (x, y_raw, y_fit) sorted ascending, all the same length, on the
    finite (non-NaN) subset. Falls back to a moving average if Savitzky-Golay
    cannot be applied.
    """
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    order = np.argsort(x)
    x, y = x[order], y[order]
    finite = np.isfinite(x) & np.isfinite(y)
    x, y = x[finite], y[finite]
    n = len(x)
    if n < 7:
        return x, y, y
    # odd window ~ 15% of points, clamped, must be odd and < n
    window = int(np.clip(round(n * 0.15) | 1, 7, 401))
    if window >= n:
        window = n - 1 if n % 2 == 0 else n - 2
    if window < 7:
        return x, y, y
    try:
        from scipy.signal import savgol_filter
        poly = 3 if window > 4 else 1
        yf = savgol_filter(y, window_length=window, polyorder=poly)
    except Exception:
        k = max(3, window)
        yf = np.convolve(y, np.ones(k) / k, mode="same")
    return x, y, yf


def _multi_peak_fit(x, y, max_peaks=6, peaks_hint=None, cancel_check=None):
    """Physically-correct SFG fit: I(ω) = |χ_NR·e^{iφ} + Σ A_q/(ω_q-ω-iΓ_q)|².

    Builds the complex χ⁽²⁾ (non-resonant with phase + resonant complex
    Lorentzians), takes the modulus squared — preserving interference (the
    physically correct target, vs. naively adding real Lorentzians to the
    intensity). Multi-start initial guesses; keeps the best-R² result.
    ``peaks_hint`` (list of wavenumbers) fixes the initial centres (manual).
    ``cancel_check`` (callable → bool) is polled between starts; raises
    JobCancelled when the user cancelled.
    Returns dict {yfit, comps, table, r2, chi_nr, phi} or None on failure.
    """
    from scipy.signal import find_peaks, savgol_filter
    from scipy.optimize import curve_fit
    x = np.asarray(x, float); y = np.asarray(y, float)
    n = len(x)
    fin = np.isfinite(x) & np.isfinite(y)
    if fin.sum() < 12:
        return None
    x, y = x[fin], y[fin]
    order = np.argsort(x); x, y = x[order], y[order]
    xlo, xhi = float(x[0]), float(x[-1])
    span = xhi - xlo or 1.0
    dx = np.median(np.diff(x)) or (span / n)

    # --- initial peak centres (manual hint or auto-detect) ---
    win = int(np.clip(n // 6 | 1, 5, 101))
    if win >= n:
        win = n - 1 if n % 2 == 0 else n - 2
    try:
        ys = savgol_filter(y, win, 3) if win >= 5 else y
    except Exception:
        ys = y
    base = float(np.nanmedian(ys)); amp = float(np.nanmax(ys) - base) or 1.0
    if peaks_hint:
        idx = np.clip(np.searchsorted(x, np.array(peaks_hint, float)), 1, n - 2)
        centers = [float(x[i]) for i in sorted(set(idx))]
    else:
        pk, _ = find_peaks(ys - base, prominence=amp * 0.06,
                           distance=max(3, int(15 / dx)) if dx else 5)
        if len(pk) > max_peaks:
            pk = pk[np.argsort((ys[pk] - base))[-max_peaks:]]
            pk.sort()
        centers = [float(x[i]) for i in pk]
    if not centers:
        return None
    n_modes = len(centers)

    # --- model: I = |χ_NR·e^{iφ} + Σ A_q/(ω_q-ω-iΓ_q)|² ---
    def sfg_model(w, chi_nr, phi, *params):
        chi = np.full_like(w, chi_nr * np.exp(1j * phi), dtype=complex)
        for q in range(len(params) // 3):
            A, wq, gq = params[3 * q], params[3 * q + 1], params[3 * q + 2]
            chi = chi + A / (wq - w - 1j * gq)
        return np.abs(chi) ** 2

    def make_fit_func(m):
        return lambda w, *p: sfg_model(w, p[0], p[1], *p[2:])

    chi_nr0 = np.sqrt(max(base, 1e-6))
    lb = [0.0, -np.pi]; ub = [np.inf, np.pi]
    for _ in centers:
        lb += [-np.inf, xlo, 1e-3]; ub += [np.inf, xhi, 300.0]

    # --- multi-start guesses, keep best R² ---
    guess_sets = []
    for fac in (0.8, 1.2, 0.5):
        g = [chi_nr0, 0.0]
        for c in centers:
            g += [fac * chi_nr0, c, 50.0]
        guess_sets.append(g)
    for ph in (1.0, -1.5, 2.5):
        g = [chi_nr0, ph]
        for c in centers:
            g += [1.0 * chi_nr0, c, 45.0]
        guess_sets.append(g)

    f = make_fit_func(n_modes)
    ss_tot = float(np.sum((y - np.mean(y)) ** 2)) or 1.0
    best = None
    for g in guess_sets:
        if cancel_check and cancel_check():
            raise JobCancelled("Cancelled during multi-peak fit")
        try:
            popt, pcov = curve_fit(f, x, y, p0=g, bounds=(lb, ub), maxfev=200000)
        except Exception:
            continue
        yfit = f(x, *popt)
        r2 = 1.0 - float(np.sum((y - yfit) ** 2)) / ss_tot
        if best is None or r2 > best["r2"]:
            best = {"popt": popt, "pcov": pcov, "yfit": yfit, "r2": r2}
    if best is None:
        return None

    popt = best["popt"]; perr = np.sqrt(np.diag(best["pcov"]))
    chi_nr = float(popt[0]); phi = float(popt[1])
    comps = []; table = []
    for q in range(n_modes):
        A, wq, gq = popt[2 + 3 * q], popt[3 + 3 * q], abs(popt[4 + 3 * q])
        # clean per-mode Lorentzian intensity |A/(ωq-ω-iΓ)|² = A²/((ωq-ω)²+Γ²)
        comp = (A * A) / ((wq - x) ** 2 + gq * gq)
        comps.append((float(wq), comp))
        table.append({
            "center_cm-1": round(float(wq), 1),
            "FWHM_cm-1": round(2 * gq, 1),
            "A": round(float(A), 5),
            "gamma_cm-1": round(float(gq), 1),
            "area": round(float(abs(A) * np.pi * gq), 5),
            "err_center": round(float(perr[3 + 3 * q]), 1),
        })
    table.sort(key=lambda r: r["center_cm-1"])
    return {"yfit": best["yfit"], "comps": comps, "table": table,
            "r2": round(best["r2"], 4), "chi_nr": chi_nr, "phi": phi}


def remove_cosmics(y, win=7, thresh=6.0):
    """Detect and replace sharp cosmic-ray spikes.

    Uses a moving-median filter: points whose deviation from the local median
    exceeds ``thresh`` robust sigma (MAD-based) are treated as cosmic spikes and
    replaced by the median. NaNs are preserved (only finite points are cleaned).
    """
    y = np.asarray(y, dtype=float)
    finite = np.isfinite(y)
    if finite.sum() < win * 2:
        return y
    try:
        from scipy.ndimage import median_filter
    except Exception:
        return y
    filled = np.where(finite, y, 0.0)
    med = median_filter(filled, size=win, mode="nearest")
    resid = np.where(finite, y - med, 0.0)
    rfin = resid[finite]
    mad = np.median(np.abs(rfin - np.median(rfin)))
    sigma = 1.4826 * mad if mad > 0 else float(np.std(rfin)) or 0.0
    if sigma <= 0:
        return y
    spike = finite & (np.abs(resid) > thresh * sigma)
    out = y.copy()
    out[spike] = med[spike]
    return out


def smooth_curve(y, frac=0.05):
    """Light Savitzky–Golay smoothing of a (possibly NaN-bearing) curve.

    Smooths only finite segments; NaNs left untouched so gaps are preserved.
    Window ≈ frac of finite-point count (odd, clamped). Reduces point-to-point
    noise without flattening real peaks.
    """
    from scipy.signal import savgol_filter
    y = np.asarray(y, dtype=float)
    finite = np.isfinite(y)
    nfin = int(finite.sum())
    if nfin < 9:
        return y
    idx = np.where(finite)[0]
    yy = y[idx]
    win = int(np.clip(round(nfin * frac) | 1, 5, 101))
    if win >= nfin:
        win = nfin - 1 if nfin % 2 == 0 else nfin - 2
    if win < 5:
        return y
    poly = 3 if win > 4 else 1
    try:
        ys = savgol_filter(yy, win, poly)
    except Exception:
        return y
    out = y.copy()
    out[idx] = ys
    return out


def _plot_nature(norm_df, sample, ref_sample, save_path, xlim=None, mode="fit",
                 peaks_hint=None, cancel_check=None):
    """Nature-style spectrum.

    mode: 'line' (line only), 'scatter' (points only), 'fit' (points + fit).
    In 'fit' mode a multi-Lorentzian fit is attempted; peak centres are
    annotated and a peak table is returned for export (None otherwise).
    Returns the peak table (list of dicts) or None.
    """
    x = norm_df["IR_wavenumber_cm-1"].values
    y = norm_df["normalized_sum"].values
    if xlim is not None:
        sel = (x >= xlim[0]) & (x <= xlim[1])
    else:
        sel = np.isfinite(x) & np.isfinite(y)
    if sel.sum() < 7:
        return None
    x, y = x[sel], y[sel]
    o = np.argsort(x); x, y = x[o], y[o]

    xs, ys, yf = _smooth_fit(x, y)
    if len(xs) < 7:
        return None

    peak_table = None
    fit_res = (_multi_peak_fit(x, y, peaks_hint=peaks_hint, cancel_check=cancel_check)
               if mode == "fit" else None)

    # y-axis starts from 0; upper bound from the raw data so every point shows
    y_top = float(np.nanmax(ys))
    y_hi = y_top + (y_top * 0.06 if y_top > 0 else 1.0)
    y_lo = 0.0

    if xlim is None:
        xlim = (float(xs.min()), float(xs.max()))
        title_range = "full range"
    else:
        title_range = f"{xlim[0]}-{xlim[1]} cm⁻¹"

    fig, ax = plt.subplots(figsize=(5.4, 3.6))
    if mode == "line":
        ax.plot(x, y, color="#1b3a4b", linewidth=1.6, zorder=3)
    else:
        ax.scatter(x, y, s=11, c="#c9ced6", edgecolors="none", alpha=0.85,
                   zorder=2, label="data")
        if mode == "fit":
            if fit_res is not None:
                peak_table = fit_res["table"]
                ax.plot(x, fit_res["yfit"], color="#1b3a4b", linewidth=1.8,
                        zorder=4, label="fit")
                # label each peak centre on the fit curve (single line kept)
                for c, comp in fit_res["comps"]:
                    yc = float(np.nanmax(comp)) if np.nanmax(comp) > 0 else y_hi * 0.92
                    ax.annotate(f"{c:.0f}", (c, yc), ha="center", fontsize=8,
                                color="#1b3a4b")
            else:
                ax.plot(xs, yf, color="#1b3a4b", linewidth=1.7, zorder=3,
                        label="smooth")
    ax.set_xlim(xlim)
    ax.set_ylim(y_lo, y_hi)
    ax.set_xlabel("Wavenumber (cm⁻¹)")
    ax.set_ylabel("SFG signal (a.u.)")
    ax.set_title(f"{sample} / {ref_sample}   ({title_range})",
                 loc="left", pad=8)
    ax.minorticks_on()
    if mode == "fit":
        ax.legend(loc="upper right", handletextpad=0.4, borderaxespad=0.4)
    fig.tight_layout()
    fig.savefig(save_path, dpi=300)
    plt.close(fig)
    return peak_table


def _plot_denoised(df, sample, save_path):
    """Plot denoised spectrum (per-wavenumber components)."""
    plt.figure(figsize=(6, 4))
    for col in df.columns:
        if col not in ["IR_wavenumber_cm-1", "sum"]:
            plt.plot(df["IR_wavenumber_cm-1"], df[col], label=col)
    plt.xlabel("IR Wavenumber (cm⁻¹)")
    plt.ylabel("SFG Intensity")
    plt.title(f"SFG Spectrum (denoised): {sample}")
    plt.legend(loc="upper right")
    plt.tight_layout()
    plt.savefig(save_path, dpi=300)
    plt.close()


def _plot_sum_curve(df, sample, save_path):
    """Plot the 'sum' column vs wavenumber for a sample sheet."""
    if "sum" not in df.columns or "IR_wavenumber_cm-1" not in df.columns:
        return
    x = df["IR_wavenumber_cm-1"].values
    y = df["sum"].values
    plt.figure(figsize=(6, 4))
    plt.plot(x, y, color="#1b3a4b", linewidth=1.5)
    plt.xlabel("Wavenumber (cm⁻¹)")
    plt.ylabel("Sum intensity (a.u.)")
    plt.title(f"Sum spectrum: {sample}")
    plt.tight_layout()
    plt.savefig(save_path, dpi=300)
    plt.close()


def process_experiment(folder_path, ref_sample_name, lambda_vis=1030.0,
                       x_ranges=None, progress_callback=None,
                       cosmic=False, peaks_hint=None, do_fit=False,
                       cancel_check=None):
    """
    Main processing: scan, denoise, normalize, output Excel and plots.

    Args:
        folder_path: experiment folder path
        ref_sample_name: reference sample name (e.g. "quartz")
        lambda_vis: visible light wavelength (nm)
        x_ranges: list of (min, max) for zoomed plots
        progress_callback: callback(current, total, message)
        cosmic: remove cosmic-ray spikes from the normalised spectrum
        peaks_hint: manual peak centres (list of wavenumbers) for the fit
        do_fit: run the χ⁽²⁾ multi-peak fit (fit figures + peak tables);
            when False only line/scatter figures are produced
        cancel_check: callable → bool, polled between stages/samples;
            raises JobCancelled once it returns True

    Returns:
        output_excel path
    """
    def _cancel():
        if cancel_check and cancel_check():
            raise JobCancelled("Cancelled by user")

    if x_ranges is None:
        x_ranges = [(3000, 3800)]
    # all outputs go into a dedicated post-processing subfolder
    out_dir = os.path.join(folder_path, "processed")
    os.makedirs(out_dir, exist_ok=True)
    output_excel = os.path.join(out_dir, "processed_SFG.xlsx")

    # 1. Scan files
    if progress_callback:
        progress_callback(0, 5, "Scanning files...")
    _cancel()
    meta_list = scan_folder(folder_path)

    # 2. Read and convert data
    if progress_callback:
        progress_callback(1, 5, "Reading data...")
    data_series = {}
    for meta in meta_list:
        _cancel()
        df = read_sfg_data(meta["path"])
        ir = wavelength_to_ir(df["SFG_nm"].values, lambda_vis)
        series = pd.Series(df["Intensity"].values, index=ir, name=meta["stem"])
        data_series[meta["stem"]] = series

    all_ir = np.sort(np.unique(np.concatenate(
        [s.index.values for s in data_series.values()]
    )))

    # 3. Build denoised data per sample
    if progress_callback:
        progress_callback(2, 5, "Denoising...")
    samples = sorted({m["sample"] for m in meta_list})
    meta_lookup = {
        (m["sample"], m["wave"], tuple(sorted(f.lower() for f in m["flags"])), m["is_background"]): m
        for m in meta_list
    }
    sample_sheets = {}
    col_wave = {}  # sample -> {column name: nominal wavenumber}
    for sample in samples:
        _cancel()
        metas = [m for m in meta_list if m["sample"] == sample and not m["is_background"]]
        if not metas:
            continue
        df_samp = pd.DataFrame({"IR_wavenumber_cm-1": all_ir})
        used_cols = []
        col_wave[sample] = {}
        for m in sorted(metas, key=lambda x: (x["wave"], "_".join(x["flags"]))):
            colname = str(m["wave"])
            i = 1
            while colname in used_cols:
                colname = f"{colname}_{i}"
                i += 1
            used_cols.append(colname)
            col_wave[sample][colname] = m["wave"]
            sfg_series = data_series[m["stem"]].reindex(all_ir).values
            bg_key = (m["sample"], m["wave"],
                      tuple(sorted(f.lower() for f in m["flags"])), True)
            if bg_key in meta_lookup:
                bg_series = data_series[meta_lookup[bg_key]["stem"]].reindex(all_ir).values
                cleaned = sfg_series - bg_series
            else:
                cleaned = sfg_series
                warnings.warn(f"Sample {sample} wavenumber {m['wave']} flags {m['flags']} has no background file; keeping raw")
            df_samp[colname] = cleaned
        df_samp["sum"] = df_samp.iloc[:, 1:].sum(axis=1)
        sample_sheets[sample] = df_samp

    # 4. Normalize — only over wavenumbers present in BOTH sample and
    #    reference, so numerator and denominator cover the same sweeps
    #    (mismatched wavenumbers are dropped and reported).
    if progress_callback:
        progress_callback(3, 5, "Normalising...")
    test_samples = [s for s in samples if s != ref_sample_name]
    matched_df = None  # combined x / matched-sum / normalised sheet
    for sample in test_samples:
        _cancel()
        if sample not in sample_sheets or ref_sample_name not in sample_sheets:
            warnings.warn(f"Sample {sample} or reference {ref_sample_name} missing data; skipping normalisation")
            continue
        df_w = sample_sheets[sample]
        df_ref = sample_sheets[ref_sample_name]
        waves_w = set(col_wave.get(sample, {}).values())
        waves_r = set(col_wave.get(ref_sample_name, {}).values())
        matched = sorted(waves_w & waves_r)
        dropped = sorted(waves_w - waves_r)
        if dropped:
            warnings.warn(
                f"Sample {sample}: wavenumber(s) {dropped} have no counterpart in "
                f"reference '{ref_sample_name}'; excluded from normalisation")
        if not matched:
            warnings.warn(
                f"Sample {sample}: no wavenumber overlap with reference "
                f"'{ref_sample_name}'; skipping normalisation")
            continue
        # pair columns per wavenumber so both sides cover the SAME sweeps:
        # with duplicate-wave files (e.g. "3200" and "3200_1") a pooled sum
        # would skew the ratio by the sweep-count difference — instead pair
        # them 1:1 and drop (with a warning) the unpaired excess on either side
        cols_w, cols_r = [], []
        for w in matched:
            cw = [c for c, cwv in col_wave[sample].items() if cwv == w]
            cr = [c for c, cwv in col_wave[ref_sample_name].items() if cwv == w]
            n = min(len(cw), len(cr))
            cols_w += cw[:n]
            cols_r += cr[:n]
            if len(cw) != len(cr):
                extra = cw[n:] if len(cw) > len(cr) else cr[n:]
                warnings.warn(
                    f"Sample {sample}: wavenumber {w} has {len(cw)} sweep(s) but "
                    f"reference '{ref_sample_name}' has {len(cr)}; excluded "
                    f"{extra} so both sides cover the same sweeps")
        sum_w = df_w[cols_w].sum(axis=1)
        sum_r = df_ref[cols_r].sum(axis=1)

        norm_df = pd.DataFrame()
        norm_df["IR_wavenumber_cm-1"] = df_w["IR_wavenumber_cm-1"]
        with np.errstate(divide="ignore", invalid="ignore"):
            norm_df["normalized_sum"] = sum_w / sum_r
        # optional cosmic-ray spike removal on the normalised spectrum
        if cosmic:
            norm_df["normalized_sum"] = remove_cosmics(norm_df["normalized_sum"].values)
        sample_sheets[sample + "_normalized"] = norm_df

        # 4-column layout per test sample: wavenumber · sample matched sum ·
        # reference matched sum · normalised value (so the ratio's numerator
        # and denominator are both visible in the sheet)
        one = pd.DataFrame({
            "IR_wavenumber_cm-1": df_w["IR_wavenumber_cm-1"],
            f"{sample}_sum_matched": sum_w,
            f"{ref_sample_name}_sum_matched": sum_r,
            f"{sample}_normalized": norm_df["normalized_sum"],
        })
        if matched_df is None:
            matched_df = one
        else:
            # the reference column already exists from the first sample; a
            # later sample may pair different sweeps, so its own reference
            # sum gets a sample-specific column instead of colliding
            one = one.rename(columns={
                f"{ref_sample_name}_sum_matched":
                    f"{ref_sample_name}_sum_matched_for_{sample}"})
            matched_df = matched_df.merge(
                one, on="IR_wavenumber_cm-1", how="outer")

    # 5. Write Excel
    with pd.ExcelWriter(output_excel, engine="xlsxwriter") as writer:
        all_df = pd.DataFrame({"IR_wavenumber_cm-1": all_ir})
        with np.errstate(divide="ignore", invalid="ignore"):
            sfg_from_ir = 1.0 / ((1.0 / lambda_vis) + all_ir * 1e-7)
        all_df.insert(0, "SFG_wavelength_nm", sfg_from_ir)
        for meta in sorted(meta_list, key=lambda m: (m["sample"].lower(), m["wave"])):
            all_df[meta["stem"]] = data_series[meta["stem"]].reindex(all_ir).values
        all_df.to_excel(writer, sheet_name="AllData", index=False)
        for sample, df in sample_sheets.items():
            df.to_excel(writer, sheet_name=sample[:31], index=False)

    # 6. Plot — all figure types into the processed/ subfolder.
    if progress_callback:
        progress_callback(4, 5, "Plotting...")
    _set_nature_style()
    peak_sheets = {}  # sample -> DataFrame of peak parameters
    # 6a. per-sample denoised + sum-curve (all samples incl. reference)
    for sample in samples:
        _cancel()
        if sample not in sample_sheets:
            continue
        df = sample_sheets[sample]
        _plot_denoised(df, sample, os.path.join(out_dir, f"{sample}_denoised.png"))
        _plot_sum_curve(df, sample, os.path.join(out_dir, f"{sample}_sum.png"))
    # 6b. normalised figures for test samples
    for sample in test_samples:
        _cancel()
        norm_key = sample + "_normalized"
        if norm_key not in sample_sheets:
            continue
        norm_df = sample_sheets[norm_key]
        # full-range: line + scatter
        _plot_nature(norm_df, sample, ref_sample_name,
                     os.path.join(out_dir, f"{sample}_full_line.png"), mode="line")
        _plot_nature(norm_df, sample, ref_sample_name,
                     os.path.join(out_dir, f"{sample}_full_scatter.png"), mode="scatter")
        # each selected range: line + scatter (+ fit when enabled)
        for x_min, x_max in x_ranges:
            _cancel()
            _plot_nature(norm_df, sample, ref_sample_name,
                         os.path.join(out_dir, f"{sample}_{x_min}_{x_max}_line.png"),
                         mode="line", xlim=(x_min, x_max))
            _plot_nature(norm_df, sample, ref_sample_name,
                         os.path.join(out_dir, f"{sample}_{x_min}_{x_max}_scatter.png"),
                         mode="scatter", xlim=(x_min, x_max))
            if not do_fit:
                continue
            tbl = _plot_nature(norm_df, sample, ref_sample_name,
                               os.path.join(out_dir, f"{sample}_{x_min}_{x_max}_fit.png"),
                               mode="fit", xlim=(x_min, x_max), peaks_hint=peaks_hint,
                               cancel_check=cancel_check)
            if tbl:
                rows = [{"range": f"{x_min}-{x_max}", **r} for r in tbl]
                if sample in peak_sheets:
                    peak_sheets[sample] = pd.concat(
                        [peak_sheets[sample], pd.DataFrame(rows)], ignore_index=True)
                else:
                    peak_sheets[sample] = pd.DataFrame(rows)

    # 7. Append peak-fit tables and the matched-normalisation summary
    #    (wavenumber axis + per-sample matched sums of sample AND reference
    #    + normalised values)
    if peak_sheets or matched_df is not None:
        with pd.ExcelWriter(output_excel, engine="openpyxl",
                            mode="a", if_sheet_exists="replace") as writer:
            for sample, df in peak_sheets.items():
                df.to_excel(writer, sheet_name=(sample + "_peaks")[:31], index=False)
            if matched_df is not None:
                matched_df.to_excel(writer, sheet_name="Matched_norm", index=False)

    if progress_callback:
        progress_callback(5, 5, "Done!")
    return output_excel
