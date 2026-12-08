from __future__ import annotations

import math
import re
from statistics import mean, variance


class TestFailure(RuntimeError):
    pass


class StationMissing(TestFailure):
    pass


FREQUENCIES = (470000000, 490000000, 509000000)
DESENSE_SPUR_HZ = 480000000
FACTOR_ROW = re.compile(r"通道\[(\d)\]: I_factor=0x([A-Fa-f0-9]{5}), Q_factor=0x([A-Fa-f0-9]{5})")


def validate_acm_frequencies(values):
    if (not isinstance(values, (list, tuple)) or len(values) != 3 or
            any(type(freq) is not int or not 470000000 <= freq <= 510000000 for freq in values) or
            len(set(values)) != 3):
        raise ValueError("须填写三个互不重复的整数频点，范围 470000000–510000000 Hz")
    return list(values)


def frequency_mhz(frequency):
    return f"{frequency / 1000000:.6f}".rstrip("0").rstrip(".")


def gps_summary(output):
    versions = re.findall(r"^GPS OK APP_VER=([^\s]+)[^\r\n]*", output, re.M)
    replies = re.findall(r"^GPS OK STATUS ([^\r\n]+)", output, re.M)
    if len(versions) != 1 or len(replies) != 10:
        raise TestFailure(f"GPS 版本应答 {len(versions)} 条，状态应答 {len(replies)}/10 条")
    samples = []
    for reply in replies:
        fields = dict(re.findall(r"\b(SATS|SNR)=([0-9]+)(?=\s|$)", reply))
        if fields.keys() != {"SATS", "SNR"} or any(int(value) > 255 for value in fields.values()):
            raise TestFailure("GPS SATS 或 SNR 字段无效")
        samples.append({key: int(value) for key, value in fields.items()})
    return {
        "version": versions[0], "samples": samples,
        **{f"{field.lower()}_{label}": fn(row[field] for row in samples)
           for field in ("SATS", "SNR") for label, fn in (("min", min), ("max", max), ("mean", mean))}
    }


def sweep_points(output, start, stop, step):
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    frequencies = list(range(start, stop + 1, step))
    if len(lines) != len(frequencies) * 9:
        raise TestFailure("Desense 频点或八路数据不完整")
    points = []
    for index, expected in enumerate(frequencies):
        position = index * 9
        try:
            freq = int(lines[position])
            channels = [float(line) for line in lines[position + 1:position + 9]]
        except ValueError as exc:
            raise TestFailure("Desense 文件格式无效") from exc
        if freq != expected or not all(math.isfinite(value) for value in channels):
            raise TestFailure("Desense 频率顺序或噪底数据无效")
        points.append(channels)
    return points


def sweep_summary(sweeps, start, step):
    averages = [[mean(run[point][ant] for run in sweeps) for ant in range(8)]
                for point in range(len(sweeps[0]))]
    frequencies = [start + step * point for point in range(len(averages))]
    excluded = []
    if frequencies[0] <= DESENSE_SPUR_HZ <= frequencies[-1]:
        if len(frequencies) <= 3:
            raise StationMissing("Desense 扫频范围在排除 480 MHz 附近 3 点后无有效频点")
        excluded = sorted(sorted(frequencies, key=lambda freq: abs(freq - DESENSE_SPUR_HZ))[:3])
    valid = [(freq, row) for freq, row in zip(frequencies, averages) if freq not in excluded]
    worst, frequency, antenna = max((value, freq, ant) for freq, row in valid
                                    for ant, value in enumerate(row))
    antenna_means = [mean(row[ant] for _, row in valid) for ant in range(8)]
    mean_antenna = max(range(8), key=antenna_means.__getitem__)
    return {"worst_dbm_hz": worst, "frequency_hz": frequency, "antenna": antenna + 1,
            "worst_mean_dbm_hz": antenna_means[mean_antenna], "mean_antenna": mean_antenna + 1,
            "antenna_means": antenna_means, "excluded_hz": excluded, "sweeps": len(sweeps),
            "frequencies_hz": frequencies, "points": averages}


def desense_verdict(summary, config):
    metrics = {"max_dbm_hz": "worst_dbm_hz", "max_mean_dbm_hz": "worst_mean_dbm_hz"}
    limits = {key: config.get(key) for key in metrics}
    summary["limits"] = limits
    if any(limit is not None and not math.isfinite(limit) for limit in limits.values()):
        raise StationMissing("Desense 噪底门限须为有限数值")
    if any(limit is not None and summary[metrics[key]] > limit for key, limit in limits.items()):
        return "fail"
    return "pending" if None in limits.values() else "pass"


def acm_summary(output, stdout, frequency):
    rf = re.findall(r"^ACM_RF channel=(\d) requested_hz=(\d+) applied_hz=(\d+\.\d+) word=[0-9a-f]{6}$",
                    stdout, re.M)
    applied_hz = [float(row[2]) for row in rf if int(row[1]) == frequency]
    progress = re.findall(rf"^ACM_PERIODIC freq_hz={frequency} valid=(\d+) s2=\d+$", stdout, re.M)
    completion = re.findall(rf"^ACM_END freq_hz={frequency} valid=(\d+) status=\d+$", stdout, re.M)
    reported_count = max((int(count) for count in progress + completion), default=0)
    groups = []
    for block in re.split(r"(?m)(?=^=== )", output):
        if "| PERIODIC ===" not in block:
            continue
        rows = FACTOR_ROW.findall(block)
        if sorted(channel for channel, _, _ in rows) != list("01234567"):
            continue
        values = [[int(i, 16), int(q, 16)] for _, i, q in sorted(rows)]
        if any(value > 0x3FFFF for row in values for value in row):
            continue
        groups.append(values)
    valid = min(100, max(reported_count, len(groups)))
    if valid < 100:
        raise TestFailure(f"{frequency} Hz 周期校准只采集到 {valid}/100 组")

    def signed(raw):
        return (raw - 0x40000 if raw >= 0x20000 else raw) / 32768

    iq_samples = [[[signed(i), signed(q)] for i, q in group] for group in groups[:100]]
    iq_variance = []
    if len(iq_samples) == 100:
        iq_variance = [{"i": variance(group[ant][0] for group in iq_samples),
                        "q": variance(group[ant][1] for group in iq_samples)} for ant in range(8)]
    return {"frequency_hz": frequency, "applied_hz": applied_hz, "valid": valid,
            "iq_variance": iq_variance, "iq_samples": iq_samples}
