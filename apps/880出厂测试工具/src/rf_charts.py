from pathlib import Path
import re

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator

from src.measurements import frequency_mhz


def chart_files(directory):
    if (directory / "desense.png").is_file():
        yield directory / "desense.png", "Desense"
    acm_files = []
    for path in directory.glob("acm-*.png"):
        match = re.fullmatch(r"acm-(\d+(?:\.\d{1,6})?)-(scatter|variance)\.png", path.name)
        if match and path.is_file():
            mhz, kind = match.groups()
            acm_files.append((float(mhz), kind, path, mhz))
    for _, kind, path, mhz in sorted(acm_files):
        label = "散点" if kind == "scatter" else "方差"
        yield path, f"{mhz} MHz {label}"


def save_chart(figure, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    FigureCanvasAgg(figure).print_png(path)


def plot_desense(data, path):
    fig = Figure(figsize=(11, 5), dpi=140, layout="constrained")
    ax = fig.subplots()
    frequencies = [freq / 1e6 for freq in data["frequencies_hz"]]
    for channel, values in enumerate(zip(*data["points"]), 1):
        ax.plot(frequencies, values, label=f"CH {channel}", linewidth=1.15)
    if data["excluded_hz"]:
        lo, _, hi = data["excluded_hz"]
        ax.axvspan(lo / 1e6, hi / 1e6, color="#d68b25", alpha=0.18, label="Excluded bins")
    ax.scatter(data["frequency_hz"] / 1e6, data["worst_dbm_hz"], s=28, color="black",
               zorder=4, label=f"Max {data['worst_dbm_hz']:.2f}")
    limit = data["limits"]["max_dbm_hz"]
    if limit is not None:
        ax.axhline(limit, color="#aa2828", linestyle="--", label=f"Max limit {limit:g}")
    mean_limit = data["limits"]["max_mean_dbm_hz"]
    mean_text = f"   |   Mean limit {mean_limit:g} dBm/Hz" if mean_limit is not None else ""
    ax.set(title=f"Desense noise floor · mean of {data['sweeps']} sweeps\n"
                 f"Worst band mean CH {data['mean_antenna']}: {data['worst_mean_dbm_hz']:.2f} dBm/Hz"
                 + mean_text, xlabel="Frequency (MHz)", ylabel="Noise floor (dBm/Hz)")
    ax.xaxis.set_major_locator(MaxNLocator(nbins=10))
    ax.grid(alpha=0.25)
    ax.legend(ncols=2, fontsize=8, loc="upper left", bbox_to_anchor=(1, 1))
    save_chart(fig, path)


def plot_acm(data, limit, directory):
    mhz = frequency_mhz(data["frequency_hz"])
    samples = data["iq_samples"]
    if samples:
        fig = Figure(figsize=(8.4, 6), dpi=140, layout="constrained")
        ax = fig.subplots()
        markers = ("o", "s", "^", "D", "v", "<", ">", "*")
        for channel, marker in enumerate(markers):
            i_values, q_values = zip(*(group[channel] for group in samples))
            ax.scatter(i_values, q_values, marker=marker, s=22, alpha=0.72, label=f"CH {channel + 1}")
        ticks = [step / 2 for step in range(-4, 5)]
        ax.set(title=f"ACM {mhz} MHz · {len(samples)}/100 periodic I/Q pairs per channel",
               xlabel="I factor", ylabel="Q factor", xlim=(-2, 2), ylim=(-2, 2),
               xticks=ticks, yticks=ticks, aspect="equal")
        ax.axhline(0, color="#696969", linewidth=0.85, zorder=1)
        ax.axvline(0, color="#696969", linewidth=0.85, zorder=1)
        ax.grid(alpha=0.25)
        ax.legend(loc="upper left", bbox_to_anchor=(1.02, 1))
        save_chart(fig, directory / f"acm-{mhz}-scatter.png")

    if not data["iq_variance"]:
        return
    fig = Figure(figsize=(11, 4.7), dpi=140, layout="constrained")
    ax = fig.subplots()
    for factor, offset, color in (("i", -0.2, "#286da8"), ("q", 0.2, "#16846d")):
        bars = ax.bar([channel + offset for channel in range(1, 9)],
                      [row[factor] for row in data["iq_variance"]], width=0.38,
                      label=factor.upper(), color=color)
        ax.bar_label(bars, fmt="%.2g", fontsize=8, padding=2)
    if limit is not None:
        ax.axhline(limit, color="#aa2828", linestyle="--", label=f"Limit {limit:g}")
    ax.set(title=f"ACM {mhz} MHz · sample variance of {data['valid']} periodic factors",
           xlabel="Channel", ylabel="Factor variance", xticks=range(1, 9))
    ax.set_ylim(bottom=0, top=max(limit or 0, *(max(row.values()) for row in data["iq_variance"]),
                                  1e-12) * 1.24)
    ax.grid(axis="y", alpha=0.25)
    ax.legend()
    save_chart(fig, directory / f"acm-{mhz}-variance.png")


def write_rf_charts(archive: Path, records, log):
    directory = archive / "charts"
    desense = records.get("desense", {}).get("values", {})
    if desense.get("points"):
        try:
            plot_desense(desense, directory / "desense.png")
        except Exception as exc:
            log(f"Desense 图表生成失败 {exc}")
    acm = records.get("acm", {}).get("values", {})
    for row in acm.get("measurements", []):
        try:
            plot_acm(row, acm.get("max_iq_variance"), directory)
        except Exception as exc:
            log(f"ACM {frequency_mhz(row['frequency_hz'])} MHz 图表生成失败 {exc}")
    if directory.is_dir():
        log(f"射频图表 {directory}")
