<div align="center">

# SFG Processor

**A desktop tool for batch Sum-Frequency Generation (SFG) vibrational spectroscopy data processing.**

Read `.sif`/`.asc`/`.txt` spectra · auto-detect reference & samples · background subtraction · reference normalisation · publication-style scatter-with-fit figures.

![License](https://img.shields.io/badge/license-MIT-blue.svg)
![Python](https://img.shields.io/badge/python-3.8+-blue.svg)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)
![Status](https://img.shields.io/badge/status-v1.7.0-success.svg)

**English** · [简体中文](README.zh-CN.md)

</div>

---

<p align="center">
  <img src="docs/img/spectrum_example.png?v=4" width="560" alt="Example normalised SFG spectrum with scatter points and a smooth fit">
</p>

<p align="center"><em>Example output — normalised water O–H stretch SFG spectrum (3100–3800 cm⁻¹), experimental scatter points with a Savitzky–Golay fit, journal-ready style.</em></p>

---

## ✨ Features

- **Reads `.sif`, `.asc` and `.txt` spectra** — Andor camera originals (`.sif`, wavelength calibration read from the file header), Solis ASCII exports (`.asc`) and plain two-column exports (`.txt`). When the same measurement exists in several formats only the highest-priority one (`.sif` > `.asc` > `.txt`) is used, and Solis-derived `*_BGsub` files are skipped when the raw file is present.
- **One-click batch processing** — point it at a single experiment folder. It recursively finds every sample, matches each background (`NoVis`, `NoIR`, `BG`, `bkg`, `background`), and normalises all test samples against **one shared reference** (e.g. quartz). No more copying reference files around.
- **Multi-folder batches** — a parent folder holding one experiment per subfolder is processed in a single run: each subfolder's reference is auto-detected (`quartz` preferred, changeable), and its `processed/` output lands right next to its data.
- **Wavenumber-matched normalisation** — if a test sample was measured at wavenumbers the reference lacks, those wavenumbers are excluded from the normalisation automatically (original data untouched); a final `Matched_norm` sheet lists, per test sample: wavenumber · matched sample sum · matched reference sum · normalised value.
- **Optional χ² fit & cosmic-ray removal** — both are switches (off by default). The fit adds the multi-peak Lorentzian curve, per-range fit figures, and a peak table; manual peak centres can be given and refined via instant re-fit.
- **Cancellable runs** — the run button turns into ✕ Cancel while working; even a slow fit stops within moments, keeping partial results.
- **Publication-grade figures** — scatter points + smooth fit curve, Helvetica typography, thin axes, no grid. Y-axis auto-scales to the fit, so a single noise spike can't squash the figure.
- **Always-on full-range figure** — every run emits a full-range normalised plot, plus one zoomed plot for each wavenumber window you select.
- **Refined interface** — a clean desktop-window UI with a native folder picker, live progress bar, inline result gallery, and an EN / 中文 language toggle.
- **Version label and in-app updates** — the footer shows the running version; "Check for updates" compares it with the latest GitHub release and, after your confirmation, downloads the new program, verifies it and restarts (needs access to GitHub).
- **Standalone executable** — package it as a single Windows `.exe`; recipients need no Python.

## 📦 Installation

### Option A — Standalone executable (no Python required)

1. Download `SFG_Processor.exe` from the [latest Release](../../releases).
2. Double-click to run. A browser window opens automatically.
3. To upgrade later, use **Check for updates** in the app's footer (needs access to GitHub).

### Option B — Run from source

```bash
git clone https://github.com/<your-user>/sfg-processor.git
cd sfg-processor
pip install -r requirements.txt
python sfg_app.py
```

Then open the URL printed in the console (default <http://127.0.0.1:5127>).

## 🚀 Usage

1. Click **Select** and pick your experiment folder (a parent folder of experiment subfolders works too — each subfolder is processed with its own auto-detected reference).
2. The tool scans and previews every detected sample — the reference is auto-selected (`quartz` if present) and you can change it in the dropdown.
3. Adjust the visible-light wavelength and add/remove zoomed wavenumber windows as needed; switch on χ² fit / cosmic-ray removal if you want them.
4. Click **Process & Plot**. When the progress bar finishes, the gallery shows the figures and the Excel workbook is ready in the data folder.

### Output (written into `processed/` inside your data folder)

| File | Content |
|------|---------|
| `processed_SFG.xlsx` | AllData · per-sample denoised / normalised sheets · peak tables (χ² fit) · `Matched_norm` (wavenumber · matched sample/reference sums · normalised values) |
| `{sample}_denoised.png` | Per-wavenumber denoised components |
| `{sample}_full_{line,scatter}.png` | Full-range normalised figures (always produced) |
| `{sample}_{min}_{max}_{line,scatter,fit}.png` | One set per selected window (`fit` only when χ² fit is on) |

In multi-folder mode every subfolder gets its own `processed/` with all of the above.

## 🧪 Try it on the bundled example

A tiny synthetic dataset ships under [`example_data/`](example_data):

```bash
python -c "from sfg_processor import process_experiment; process_experiment('example_data','quartz',x_ranges=[(3000,3800)])"
```

…or just run the app and point it at the `example_data` folder.

## 🗂 File-naming convention

Files are parsed automatically as `{sample}_{wavenumber}_{flags}.txt`:

| File | Sample | Wavenumber | Note |
|------|--------|------------|------|
| `quartz_3200_Purge.txt` | quartz | 3200 | reference signal |
| `quartz_3200_Purge_NoVis.txt` | quartz | 3200 | reference background |
| `Air-Water_3400_Purge.txt` | Air-Water | 3400 | test signal |
| `sample_water_3400_Purge_NoVis.txt` | sample_water | 3400 | test background |

- The **first purely-numeric token** is the wavenumber; everything before it is the sample name (underscores and hyphens allowed).
- A filename whose flag contains `NoVis`, `NoIR`, `BG`, `bkg` or `background` (case-insensitive, whole token) is treated as the background for that sample/wavenumber.
- One reference sample can normalise many test samples in the same folder.
- Accepted extensions: `.txt`, `.asc` (Andor Solis export), `.sif` (Andor camera original — the wavelength axis comes from the calibration stored in the file, so you can process the contents of the acquisition PC directly). Same stem in several formats → the highest priority one is kept (`.sif` > `.asc` > `.txt`); Solis `*_BGsub` exports are skipped when the raw measurement is present.

**Naming test samples — one hyphen marks the interface.** A test sample is named after the interface it measures, `medium1-medium2`, with the two media listed in the order the IR and visible beams enter them (the medium the beams come from comes first). The single hyphen marks the interface being measured — where the SFG signal is generated. Example: beams entering from air and reflecting at a water surface (the air–water interface) → `Air-Water`.

## 🏗 Build the executable yourself

```bash
build.bat
```

Produces `dist/SFG_Processor.exe` (PyInstaller, single-file, `--windowed`).

## 🧱 Project layout

```
sfg-processor/
├── sfg_processor.py     # core logic (pure, no GUI) — parsing, denoise, normalise, plotting, χ² fit
├── sfg_app.py           # Flask backend + native folder picker + job status
├── frontend/
│   └── index.html       # self-contained interface (HTML/CSS/JS)
├── test_sfg_processor.py# unit tests
├── example_data/        # tiny synthetic dataset to try the pipeline
├── build.bat            # PyInstaller build script
├── requirements.txt
└── docs/img/            # README screenshots
```

## 🔬 How it works

```
.sif/.asc/.txt  →  recursive scan + filename parse
            →  SFG wavelength  →  IR wavenumber (ν = 1e7·(1/λ_SFG − 1/λ_vis))
            →  subtract matching background
            →  sum denoised components per sample
            →  normalise:  sample_sum / reference_sum
            →  Excel workbook + publication figures (scatter + Savitzky–Golay fit)
```

## ✅ Tests

```bash
python -m pytest -q
```

## 📜 License

[MIT](LICENSE) © Li Jia

## 📖 Citing

If this tool helps your research, please cite it — see [CITATION.cff](CITATION.cff).

## 🤝 Contributing

Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
