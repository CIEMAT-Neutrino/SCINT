import sys, select

sys.path.insert(0, "../../")
from lib import *

default_dict = {
    "input_file": ["TUTORIAL"],
    "runs": ["CALIB_RUNS", "LIGHT_RUNS", "ALPHA_RUNS", "MUONS_RUNS", "NOISE_RUNS"],
    "channels": ["CHAN_TOTAL"],
}
user_input, info = initialize_macro(
    "0TCalQDC",
    ["input_file", "runs", "channels", "variables", "save", "debug"],
    default_dict=default_dict,
    debug=True,
)

### 0TCalQDC
QDC_DIVISOR = 128       # DPP-QDC rescaling of the gate integral for coarse gain X1
E_CHARGE = 1.602e-19    # C

# FIT selects the calibration model: "gaussian" (independent train, the gain is the
# median separation between centres) or "gaussian_spaced" (linked spacing, the gain
# is a fitted parameter and comes back through the info dict). Read straight from the
# yaml rather than through opt_selector, which prompts: this macro takes no other
# option from there, and an extra prompt would be noise.
FIT_MODEL = read_yaml_file("options", path=f"{root}/config/",
                           debug=user_input["debug"]).get("FIT", "gaussian")

my_runs = load_npy(
    np.asarray(user_input["runs"]).astype(str),
    np.asarray(user_input["channels"]).astype(str),
    preset="EVA",
    info=info,
    compressed=True,
    debug=user_input["debug"],
)

style_selector()
colors = get_prism_colors()
out_path = os.path.expandvars(f'{root}/{info["OUT_PATH"][0]}/images')
ana_cal_path = os.path.expandvars(f'{root}/{info["OUT_PATH"][0]}/analysis/calibration')
percentile = [0.1, 99.9]
# CHAN_AMPLI is the total transimpedance (V/A) of the XA + electronic chain
amplification = dict(zip(info["CHAN_TOTAL"], info["CHAN_AMPLI"]))
# Bias voltage of each calibration run (CALIB_VBIAS, same order as CALIB_RUNS),
# needed for the gain vs V fit of section 5
vbias = {}
if check_key(info, "CALIB_VBIAS"):
    vbias = dict(zip(info["CALIB_RUNS"], info["CALIB_VBIAS"]))
# Light source of each calibration run (CALIB_SOURCE, same order as CALIB_RUNS),
# to fit one calibration curve per source and channel
vsource = {}
if check_key(info, "CALIB_SOURCE"):
    vsource = dict(zip(info["CALIB_RUNS"], info["CALIB_SOURCE"]))
# Reference breakdown voltage (CALIB_VBD): calibration figures switch their x
# axis from V_XA to the overvoltage OV = V_XA - CALIB_VBD when it is provided
vbd_ref = info["CALIB_VBD"][0] if check_key(info, "CALIB_VBD") else None
# Deviant or degenerate points excluded from the gain vs V fits, given in the
# input as CALIB_EXCLUDE: run:channel:QDC/ADC
excluded = set()
if check_key(info, "CALIB_EXCLUDE"):
    excluded = {tuple(entry.split(":")) for entry in info["CALIB_EXCLUDE"]}
cal_points = {}  # {(ch, source, "QDC"/"ADC"): [(vbias, Ge, Ge_err), ...]}

for run, ch in product(my_runs["NRun"], my_runs["NChannel"]):
    if check_key(my_runs[run][ch], "Energy") == False:
        rprint(
            f"[yellow]Run {run} ch {ch} has no QDC branches (Energy). Run 00Raw2Np with RAW_DATA: COMPASS_BIN. Skipping.[/yellow]"
        )
        continue

    energy = np.asarray(my_runs[run][ch]["Energy"], dtype=float)
    title = f'Run_{run} - {my_runs[run][ch]["Label"]}'.replace("#", " ") + f" (Ch {ch})"
    # ADC counts x ticks -> Coulombs delivered by the SiPM (undo digitization and
    # sampling, then the transimpedance of the full chain)
    adc2C = (
        info["DYNAMIC_RANGE"][0] / info["BITS"][0]
    ) * info["SAMPLING"][0] / amplification[ch]
    figures = {}

    # 1) QDC calibration: fit the same gaussian train used by 04Calibration to the
    # QDC Energy spectrum. The gain is taken as the median separation between
    # consecutive peak centers, which is robust against the pedestal peak being
    # clipped at E=0 (channels where the baseline pushes the pedestal below zero)
    data = energy[energy != 0xFFFF]  # 0xFFFF marks under/overflow of the QDC gate
    qdc_ok = not (data.size == 0 or np.count_nonzero(data) < 0.01 * len(data))
    run_group = vsource.get(get_run_name(run), "ALL")
    gain_qdc, gain_qdc_err, snr_qdc, ge_qdc, ge_qdc_err = None, None, None, None, None
    if not qdc_ok:
        rprint(
            f"[yellow]Run {run} ch {ch}: QDC Energy is ~all zeros or overflow. Skipping QDC calibration (the ADC gain is still collected).[/yellow]"
        )
        # Still save the raw spectrum (a spike at E=0) so the dead channel is
        # documented with the same figure name as a proper calibration
        if data.size:
            fig_gain, ax = plt.subplots(1, 1, figsize=(8, 6))
            add_grid(ax)
            vmax = max(1.0, float(np.max(data)))
            ax.hist(
                data,
                bins=100,
                range=(-0.5, vmax + 0.5),
                histtype="step",
                lw=2,
                color=colors[0],
            )
            ax.semilogy()
            fig_gain.suptitle(title + " - QDC calibration (channel not measuring)")
            fig_gain.supxlabel("QDC Energy (ADC ch)")
            fig_gain.supylabel("Counts")
            figures["QDC_Calibration"] = fig_gain
    else:
        ypbot, yptop = np.percentile(data, percentile)
        ypad = 0.2 * (yptop - ypbot)
        data = data[(data >= ypbot - ypad) * (data <= yptop + ypad)]
        # Integer-valued spectrum: align the binning with the channel grid
        width = max(1, int(np.ceil((data.max() - data.min()) / 400)))
        bins = np.arange(data.min() - 0.5, data.max() + width + 0.5, width)
        counts, bins = np.histogram(data, bins=bins)

        fig_gain, ax = plt.subplots(1, 1, figsize=(8, 6))
        add_grid(ax)
        center_bins = (bins[:-1] + bins[1:]) / 2
        ax.hist(
            center_bins,
            bins,
            weights=counts,
            histtype="step",
            lw=2,
            color=colors[0],
            align="mid",
            zorder=1,
        )
        fit_info = {}
        try:
            popt, pcov = calibration_fit_plot(
                ax, counts, bins,
                # Only FIT is taken from the options: 0TCalQDC has always run the
                # peak finder on its built-in defaults, and forwarding the rest of
                # options.yml here would silently move every published gain.
                OPT={"SHOW_THRESHOLD": False, "FIT": FIT_MODEL},
                debug=user_input["debug"], info=fit_info,
            )
        except (RuntimeError, ValueError, IndexError, TypeError) as e:
            popt = []
            rprint(f"[yellow]Run {run} ch {ch}: QDC gain fit failed ({e}).[/yellow]")
        centers = np.sort(np.asarray(popt[0::3], dtype=float))
        if len(centers) >= 2:
            seps = np.diff(centers)
            # Discard separations from duplicated/spurious gaussians (e.g. a broad
            # background fitted on top of a real peak) before taking the error:
            # keep only those compatible with the median within +-50%
            good = (seps > 0.5 * np.median(seps)) & (seps < 1.5 * np.median(seps))
            if good.any():
                seps = seps[good]
            if fit_info.get("fit") == "gaussian_spaced":
                # The spaced train fits the gain directly; its centres are equally
                # spaced by construction, so np.std(seps) would be exactly zero.
                gain_qdc = fit_info["gain"]
                gain_qdc_err = fit_info["gain_err"]
            else:
                gain_qdc = np.median(seps)
                gain_qdc_err = np.std(seps) / np.sqrt(len(seps))
            snr_qdc = spe_snr(popt)
            ge_qdc = gain_qdc * QDC_DIVISOR * adc2C / E_CHARGE
            ge_qdc_err = gain_qdc_err * QDC_DIVISOR * adc2C / E_CHARGE
            fig_gain.suptitle(
                title + " - QDC calibration (gain {:.1f} ch/PE)".format(gain_qdc)
            )
            # Persist the QDC calibration next to the 04Calibration output
            update_yaml_file(
                f"{ana_cal_path}/run{get_run_name(run)}/ch{ch}/qdc_calibration_run{get_run_name(run)}_ch{ch}.yml",
                {
                    "popt": np.asarray(popt, dtype=float).tolist(),
                    "pcov": np.asarray(pcov, dtype=float).tolist(),
                    "gain": float(gain_qdc),
                    "gain_err": float(gain_qdc_err),
                    "snr": None if snr_qdc is None else float(snr_qdc),
                    "gain_electrons": float(ge_qdc),
                    "gain_electrons_err": float(ge_qdc_err),
                },
                debug=user_input["debug"],
            )
            if (
                get_run_name(run) in vbias
                and (get_run_name(run), str(ch), "QDC") not in excluded
            ):
                cal_points.setdefault((ch, run_group, "QDC"), []).append(
                    (vbias[get_run_name(run)], ge_qdc, ge_qdc_err)
                )
        else:
            rprint(
                f"[yellow]Run {run} ch {ch}: not enough QDC peaks fitted to compute a gain.[/yellow]"
            )
            fig_gain.suptitle(title + " - QDC calibration")
        fig_gain.supxlabel("QDC Energy (ADC ch)")
        fig_gain.supylabel("Counts")
        figures["QDC_Calibration"] = fig_gain

    # 2) Comparison with the ADC waveform analysis (charges computed by 03Integration)
    charge_keys = []
    for charge_key in user_input["variables"]:
        if (
            check_key(my_runs[run][ch], charge_key)
            and np.asarray(my_runs[run][ch][charge_key]).shape == energy.shape
        ):
            charge_keys.append(charge_key)
    for charge_key in charge_keys:
        charge = np.asarray(my_runs[run][ch][charge_key], dtype=float)
        if qdc_ok:
            fig_cmp, ax = plt.subplots(1, 1, figsize=(8, 6))
            add_grid(ax)
            xpbot, xptop = np.percentile(energy, percentile)
            ypbot, yptop = np.percentile(charge, percentile)
            width = max(1, int(np.ceil((xptop - xpbot) / 300)))
            xbins = np.arange(xpbot - 0.5, xptop + width + 0.5, width)
            hist = ax.hist2d(
                energy,
                charge,
                bins=[xbins, np.linspace(ypbot, yptop, 301)],
                norm=matplotlib.colors.LogNorm(),
            )
            fig_cmp.colorbar(hist[3], ax=ax, label="Counts")
            corr = np.corrcoef(energy, charge)[0, 1]
            fig_cmp.supxlabel("QDC Energy (ADC ch)")
            fig_cmp.supylabel(charge_key)
            fig_cmp.suptitle(
                title + " - QDC vs {} (corr {:.3f})".format(charge_key, corr), fontsize=14
            )
            figures[f"QDC_vs_{charge_key}"] = fig_cmp

            # 3) Overlay of both spectra on the same scale: QDC Energy rescaled with an
            # event-by-event linear fit. Iterative sigma-clipping so that off-diagonal
            # populations (e.g. delayed light inside the QDC gate but outside the ADC
            # integration window) do not bias the slope.
            clip = np.ones(len(energy), dtype=bool)
            a, b = 0.0, 0.0
            for _ in range(5):
                if np.count_nonzero(clip) < 2:
                    break
                a, b = np.polyfit(energy[clip], charge[clip], 1)
                if not np.isfinite(a):
                    break
                res = charge - (a * energy + b)
                clip = np.abs(res - np.median(res[clip])) < 2.5 * np.std(res[clip])
            if not np.isfinite(a) or a <= 0:
                rprint(
                    f"[yellow]Run {run} ch {ch}: degenerate QDC vs {charge_key} fit (a={a:.2f}). Skipping overlay figure.[/yellow]"
                )
            else:
                fig_ovl, ax = plt.subplots(1, 1, figsize=(8, 6))
                add_grid(ax)
                ypbot, yptop = np.percentile(charge, percentile)
                ypad = 0.2 * (yptop - ypbot)
                # Bin both spectra on the rescaled QDC lattice (bin width = a, edges
                # halfway between the allowed values a*n + b) so the discrete QDC
                # values produce no moire pattern against the binning
                n_lo = np.floor((ypbot - ypad - b) / a)
                n_hi = np.ceil((yptop + ypad - b) / a)
                bins = a * (np.arange(n_lo, n_hi + 2) - 0.5) + b
                for data, label, color in [
                    (charge, charge_key + " (ADC)", colors[0]),
                    (a * energy + b, "QDC Energy x {:.1f} + {:.0f}".format(a, b), colors[5]),
                ]:
                    counts, _ = np.histogram(data, bins=bins)
                    ax.plot(
                        bins[:-1],
                        counts,
                        drawstyle="steps",
                        label=label,
                        alpha=0.95,
                        linewidth=1.2,
                        c=color,
                    )
                ax.semilogy()
                ax.legend()
                fig_ovl.supxlabel(charge_key + " (ADC x ticks)")
                fig_ovl.supylabel("Counts")
                fig_ovl.suptitle(title + " - QDC rescaled vs " + charge_key, fontsize=14)
                figures[f"QDC_Overlay_{charge_key}"] = fig_ovl

        # 4) Gain summary: ADC waveform calibration (04Calibration yml) vs the QDC
        # gain fitted above, both as the median separation between consecutive peak
        # centers. Gains are also converted to SiPM electrons (Ge) through the DAQ
        # constants and the transimpedance of the chain, with the uncertainty
        # propagated linearly from the gain error. Collected even when the QDC did
        # not measure (dead channel), so the ADC calibration curve keeps its points.
        yml_path = f"{ana_cal_path}/run{get_run_name(run)}/ch{ch}/calibration_run{get_run_name(run)}_ch{ch}_{charge_key}.yml"
        if os.path.exists(yml_path):
            with open(yml_path, encoding="latin1") as f:
                try:
                    cal = yaml.safe_load(f)
                except yaml.constructor.ConstructorError:
                    # Some 04Calibration ymls embed numpy objects with python tags
                    f.seek(0)
                    cal = yaml.unsafe_load(f)
            adc_centers = np.sort(np.asarray(cal["popt"][0::3], dtype=float))
            if len(adc_centers) < 2:
                rprint(
                    f"[yellow]Run {run} ch {ch}: 04Calibration fit for {charge_key} has <2 gaussians. Re-run 04Calibration.[/yellow]"
                )
                continue
            adc_seps = np.diff(adc_centers)
            good = (adc_seps > 0.5 * np.median(adc_seps)) & (
                adc_seps < 1.5 * np.median(adc_seps)
            )
            if good.any():
                adc_seps = adc_seps[good]
            gain_adc = np.median(adc_seps)
            gain_adc_err = np.std(adc_seps) / np.sqrt(len(adc_seps))
            snr_adc = spe_snr(cal["popt"])
            ge_adc = gain_adc * adc2C / E_CHARGE
            ge_adc_err = gain_adc_err * adc2C / E_CHARGE
            fmt_snr = lambda s: "-" if s is None else "{:.2f}".format(s)
            gain_table = Table(title=f"Gain - run {run} ch {ch} ({charge_key})")
            gain_table.add_column("gain QDC (ch/PE)", justify="center")
            gain_table.add_column("gain ADC (ADC x ticks/PE)", justify="center")
            gain_table.add_column("Ge QDC (e-)", justify="center")
            gain_table.add_column("Ge ADC (e-)", justify="center")
            gain_table.add_row(
                "-" if gain_qdc is None else "{:.2f} +/- {:.2f}".format(gain_qdc, gain_qdc_err),
                "{:.1f} +/- {:.1f}".format(gain_adc, gain_adc_err),
                "-" if ge_qdc is None else "{:.3e} +/- {:.1e}".format(ge_qdc, ge_qdc_err),
                "{:.3e} +/- {:.1e}".format(ge_adc, ge_adc_err),
            )
            rprint(gain_table)
            snr_table = Table(title=f"SPE SNR - run {run} ch {ch} ({charge_key})")
            snr_table.add_column("SNR QDC", justify="center")
            snr_table.add_column("SNR ADC", justify="center")
            snr_table.add_row(fmt_snr(snr_qdc), fmt_snr(snr_adc))
            rprint(snr_table)
            # Persist the comparison next to the QDC calibration results
            update_yaml_file(
                f"{ana_cal_path}/run{get_run_name(run)}/ch{ch}/qdc_calibration_run{get_run_name(run)}_ch{ch}.yml",
                {
                    charge_key: {
                        "gain_adc": float(gain_adc),
                        "gain_adc_err": float(gain_adc_err),
                        "snr_adc": None if snr_adc is None else float(snr_adc),
                        "gain_adc_electrons": float(ge_adc),
                        "gain_adc_electrons_err": float(ge_adc_err),
                    }
                },
                debug=user_input["debug"],
            )
            if (
                charge_key == charge_keys[0]
                and get_run_name(run) in vbias
                and (get_run_name(run), str(ch), "ADC") not in excluded
            ):
                cal_points.setdefault((ch, run_group, "ADC"), []).append(
                    (vbias[get_run_name(run)], ge_adc, ge_adc_err)
                )
        else:
            rprint(
                f"[yellow]Run {run} ch {ch}: no calibration yml for {charge_key} (run 04Calibration).[/yellow]"
            )
    if not charge_keys:
        rprint(
            f"[yellow]Run {run} ch {ch}: no {user_input['variables']} branches found. Run 03Integration to compare the ADC charges with the QDC output.[/yellow]"
        )

    if user_input["save"]:
        for label, fig in figures.items():
            save_figure(fig, out_path, run, ch, label, debug=user_input["debug"])

    if plt.get_backend().lower() != "agg":
        plt.ion()
        plt.show()
        rprint("[cyan]Figures open. Press ENTER in the terminal to continue...[/cyan]")
        # Keep the GUI event loop alive while waiting for the terminal so the
        # figure windows stay responsive (zoom, pan, etc.). Unlike plt.pause,
        # start_event_loop does not re-show/raise the windows on every cycle.
        while not select.select([sys.stdin], [], [], 0)[0]:
            plt.gcf().canvas.start_event_loop(0.2)
        sys.stdin.readline()
    plt.close("all")

# 5) Calibration curves: absolute gain Ge vs bias voltage, one figure per light
# source (CALIB_SOURCE) and channel with the QDC and ADC series. A weighted
# linear fit Ge = m*(V - V_bd) gives the breakdown voltage as the x-intercept,
# with its uncertainty propagated from the fit covariance.
from scipy.optimize import curve_fit

groups = sorted({key[1] for key in cal_points})
# x axis of the calibration figures: overvoltage when CALIB_VBD is given
x_of = (lambda v: v - vbd_ref) if vbd_ref is not None else (lambda v: v)
x_label = r"OV = $V_{XA} - V_{bd}$ (V)" if vbd_ref is not None else r"$V_{XA}$ (V)"
for ch, grp in product(my_runs["NChannel"], groups):
    series = {
        src: cal_points[(ch, grp, src)]
        for src in ("ADC", "QDC")
        if (ch, grp, src) in cal_points
    }
    if not series:
        rprint(
            f"[yellow]ch {ch} {grp}: no calibrated runs for a gain vs V figure.[/yellow]"
        )
        continue
    fig_vbd, ax = plt.subplots(1, 1, figsize=(8, 6))
    add_grid(ax)
    fit_table = Table(title=f"Gain vs V_XA - {grp} - ch {ch}")
    for col in ["source", "slope (e-/V)", "V_bd (V)"]:
        fit_table.add_column(col, justify="center")
    yml_out = {}
    for src, color in [("ADC", colors[0]), ("QDC", colors[5])]:
        if src not in series:
            continue
        pts = sorted(series[src])
        v = np.asarray([p[0] for p in pts], dtype=float)
        ge = np.asarray([p[1] for p in pts], dtype=float)
        err = np.asarray([p[2] for p in pts], dtype=float)
        yml_out[src] = {
            "points_v_ge_err": [[float(a_) for a_ in p] for p in pts],
        }
        if len(pts) < 3:
            # Not enough points for a meaningful weighted fit: show them anyway
            ax.errorbar(
                x_of(v), ge, yerr=err, fmt="o", ms=5, capsize=3, color=color,
                label=f"Ge {src} (no fit)",
            )
            rprint(
                f"[yellow]ch {ch} {grp} {src}: only {len(pts)} points, no gain vs V fit.[/yellow]"
            )
            continue
        # Fits with only 2 resolved peaks give a null gain error: fall back to the
        # median error of the series so the weighted fit stays finite
        good = np.isfinite(err) & (err > 0)
        if not good.any():
            err = 0.05 * np.abs(ge)
        elif not good.all():
            err[~good] = np.median(err[good])
        try:
            # absolute_sigma=False: the run-to-run scatter at fixed V dominates over
            # the statistical errors, so the covariance is rescaled by the reduced
            # chi2 to reflect the real dispersion of the points
            (m, b), cov = curve_fit(
                lambda x, m, b: m * x + b, v, ge, sigma=err, absolute_sigma=False
            )
        except (RuntimeError, ValueError) as e:
            rprint(f"[yellow]ch {ch} {src}: gain vs V fit failed ({e}).[/yellow]")
            continue
        m_err, b_err = np.sqrt(np.diag(cov))
        v_bd = -b / m
        v_bd_err = np.sqrt(
            max(
                (b_err / m) ** 2 + (b * m_err / m**2) ** 2 - 2 * b * cov[0][1] / m**3,
                0.0,
            )
        )
        ax.errorbar(
            x_of(v), ge, yerr=err, fmt="o", ms=5, capsize=3, color=color,
            label=f"Ge {src}",
        )
        vv = np.linspace(min(v_bd, v.min()) - 0.2, v.max() + 0.2, 100)
        ax.plot(
            x_of(vv),
            m * vv + b,
            "--",
            lw=1.2,
            color=color,
            label=r"{} fit: $V_{{bd}}$ = {:.2f} $\pm$ {:.2f} V".format(src, v_bd, v_bd_err),
        )
        fit_table.add_row(
            src,
            "{:.2e} +/- {:.1e}".format(m, m_err),
            "{:.2f} +/- {:.2f}".format(v_bd, v_bd_err),
        )
        yml_out[src].update({
            "slope": float(m),
            "slope_err": float(m_err),
            "intercept": float(b),
            "intercept_err": float(b_err),
            "v_bd": float(v_bd),
            "v_bd_err": float(v_bd_err),
        })
    rprint(fit_table)
    ax.axhline(0, c="k", lw=0.8, alpha=0.5)
    ax.legend()
    fig_vbd.supxlabel(x_label)
    fig_vbd.supylabel("Absolute gain (electrons)")
    fig_vbd.suptitle(f"Gain vs bias voltage - {grp} - Ch {ch}")
    update_yaml_file(
        f"{ana_cal_path}/gain_vs_vbias_{grp}_ch{ch}.yml",
        yml_out,
        debug=user_input["debug"],
    )
    if user_input["save"]:
        os.makedirs(f"{out_path}/calibration/ch{ch}", mode=0o770, exist_ok=True)
        fig_vbd.savefig(
            f"{out_path}/calibration/ch{ch}/gain_vs_vbias_{grp}_ch{ch}.png", dpi=300
        )

# 6) Combined calibration per channel: every light source overlaid in a single
# figure. Series are read back from the saved gain_vs_vbias ymls instead of the
# in-memory fits, so calibrations made with different ADC variables (e.g. fixed
# window for the LEDs, adaptive window for the laser) share the summary figure.
# Source = color, electronics = line style (QDC solid, ADC dashed).
import glob

for ch in my_runs["NChannel"]:
    yml_files = sorted(glob.glob(f"{ana_cal_path}/gain_vs_vbias_*_ch{ch}.yml"))
    if not yml_files:
        continue
    all_series = {}  # {(source, "QDC"/"ADC"): dict from yml}
    for path in yml_files:
        grp = os.path.basename(path).split("gain_vs_vbias_")[1].rsplit(f"_ch{ch}.yml")[0]
        with open(path) as f:
            for src, res in (yaml.safe_load(f) or {}).items():
                all_series[(grp, src)] = res
    if not all_series:
        continue
    grps = sorted({grp for grp, _ in all_series})
    src_colors = {grp: colors[(2 * i) % len(colors)] for i, grp in enumerate(grps)}
    fig_all, ax = plt.subplots(1, 1, figsize=(9, 7))
    add_grid(ax)
    for (grp, src), res in sorted(all_series.items()):
        pts = sorted(res["points_v_ge_err"])
        v = np.asarray([p[0] for p in pts], dtype=float)
        ge = np.asarray([p[1] for p in pts], dtype=float)
        err = np.asarray([p[2] for p in pts], dtype=float)
        color = src_colors[grp]
        style = "-" if src == "QDC" else "--"
        marker = "o" if src == "QDC" else "s"
        if "slope" not in res:
            # Series without enough points for a fit: points only
            ax.errorbar(
                x_of(v), ge, yerr=err, fmt=marker, ms=5, capsize=3, color=color,
                label=f"{grp} {src} (no fit)",
            )
            continue
        ax.errorbar(x_of(v), ge, yerr=err, fmt=marker, ms=5, capsize=3, color=color)
        vv = np.linspace(res["v_bd"] - 0.2, v.max() + 0.2, 100)
        ax.plot(
            x_of(vv),
            res["slope"] * vv + res["intercept"],
            style,
            lw=1.2,
            color=color,
            label=r"{} {}: $V_{{bd}}$ = {:.2f} $\pm$ {:.2f} V".format(
                grp, src, res["v_bd"], res["v_bd_err"]
            ),
        )
    ax.axhline(0, c="k", lw=0.8, alpha=0.5)
    ax.legend(fontsize=9)
    fig_all.supxlabel(x_label)
    fig_all.supylabel("Absolute gain (electrons)")
    fig_all.suptitle(f"Gain vs bias voltage - all sources - Ch {ch}")
    if user_input["save"]:
        os.makedirs(f"{out_path}/calibration/ch{ch}", mode=0o770, exist_ok=True)
        fig_all.savefig(
            f"{out_path}/calibration/ch{ch}/gain_vs_vbias_ALL_ch{ch}.png", dpi=300
        )

if cal_points and plt.get_backend().lower() != "agg":
    plt.ion()
    plt.show()
    rprint("[cyan]Figures open. Press ENTER in the terminal to continue...[/cyan]")
    while not select.select([sys.stdin], [], [], 0)[0]:
        plt.gcf().canvas.start_event_loop(0.2)
    sys.stdin.readline()
plt.close("all")
