from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4
import ipaddress
import json
import re
import shlex
import time

from src.factory_results import parse_factory_output
from src.measurements import (FREQUENCIES, StationMissing, TestFailure, acm_summary, desense_verdict,
                              frequency_mhz, gps_summary, sweep_points, sweep_summary, validate_acm_frequencies)


LOCK = "/userdata/tkg880-factory.active"
SERVICE = "/etc/init.d/S99tdaemon_job"
CONFIG = "/etc/config.json"
IDENTITY_FILES = (CONFIG, "/oem/config.json", "/etc/network/interfaces", "/oem/interfaces")
BOARD_REGISTER_TOOL = "/userdata/Test8710W_R_Reg"
BOARD_REGISTER_SHA256 = "cabb56e37db7a3717f8f62e3bfb7dafe1ea5483234570800c6a9d43c79418f21"
REGISTER_GROUPS = ("RX FE", "MAC", "TX FE", "RX BCN", "TX MOD", "RX MUP", "ACM", "RF频率")
PCB_ITEMS = ("firmware_info", "app_info", "cat1", "wifi", "eth", "gps", "rf_eeprom", "registers",
             "tk8710_irq", "tk8710_reset", "tk8710_pps")
SYSTEM_ITEMS = ("desense", "acm")
IRQ_RESET_ITEMS = ("tk8710_irq", "tk8710_reset")


def shell_words(*args):
    return " ".join(shlex.quote(str(arg)) for arg in args)


def register_result(output):
    rows = re.findall(
        r"\[CONFIG\]\s+(.+?)寄存器测试完成[，,]\s*错误计数\s*[:：]\s*(\d+)\s*$", output, re.M)
    counts = {group.strip(): int(count) for group, count in rows}
    efuse_errors = 0
    other_errors = []
    for line in output.splitlines():
        if not re.search(r"\[ERROR\]|\b(?:fail(?:ed|ure)?|mismatch|error)\b|失败|不匹配", line, re.I):
            continue
        if re.search(r"\[(?:CONFIG|CORE)\]\s+eFuse\b", line, re.I):
            efuse_errors += 1
        else:
            other_errors.append(line)
    missing = [group for group in REGISTER_GROUPS if group not in counts]
    failed = [f"{group}={counts[group]}" for group in REGISTER_GROUPS if counts.get(group, 0)]
    details = []
    if missing:
        details.append("缺少 " + "、".join(missing))
    if failed:
        details.append("错误计数 " + "、".join(failed))
    if len(rows) != len(counts):
        details.append("寄存器组结果重复")
    if "Test completed, exiting." not in output.splitlines():
        details.append("缺少正常结束标记")
    if other_errors:
        details.append("存在寄存器或运行异常，见日志")
    passed = not details
    if passed:
        details.append("8 组寄存器错误计数为 0")
    if efuse_errors:
        details.append(f"eFuse 异常 {efuse_errors} 项单列")
    return passed, "；".join(details), {"register_errors": counts, "efuse_errors": efuse_errors,
                                       "other_errors": other_errors}


def irq_reset_result(output, returncode, checks=IRQ_RESET_ITEMS):
    phases = {}
    for row in re.findall(r"^IRQ_RESULT phase=(before|after) gpio=(\d+) s0=(\d+) s2=(\d+) "
                          r"window_ms=(\d+) passed=([01])\r?$", output, re.M):
        phase, gpio, s0, s2, window, passed = row
        if phase in phases:
            raise TestFailure("中断阶段重复，见 irq-reset.log")
        counts = {"gpio": int(gpio), "s0": int(s0), "s2": int(s2)}
        phases[phase] = {**counts, "window_ms": int(window),
                         "passed": passed == "1" and int(window) == 1500 and min(counts.values()) >= 3}
    resets = re.findall(r"^RESET_RESULT address=(0x[0-9a-fA-F]{4}) baseline=([0-9a-fA-F]{8}) "
                        r"marker=([0-9a-fA-F]{8}) readback=([0-9a-fA-F]{8}) passed=([01])\r?$",
                        output, re.M)
    reset = {}
    if len(resets) == 1:
        address, baseline, marker, readback, passed = resets[0]
        reset = {"address": address, "baseline": baseline, "marker": marker, "readback": readback}
        reset["passed"] = (passed == "1" and int(address, 16) == 0xc020
                           and int(marker, 16) == (int(baseline, 16) ^ 0xa5)
                           and readback.lower() == baseline.lower())
    irq_phases = (("before", "复位前"), ("after", "复位后")) if "tk8710_reset" in checks else (("before", "中断"),)
    irq_pass = all(phases.get(phase, {}).get("passed") for phase, _ in irq_phases)
    reset_pass = bool(reset.get("passed"))
    end = re.findall(r"^SELFTEST_END status=([01])\r?$", output, re.M)
    expected_pass = {"tk8710_irq": irq_pass, "tk8710_reset": reset_pass}
    if ("Cleanup hard reset failed" in output or end != [str(returncode)]
            or returncode != int(not all(expected_pass[item] for item in checks))):
        detail = f"自检未完整结束（退出码 {returncode}），见 irq-reset.log"
        return {"tk8710_irq": ("fail", phases, detail), "tk8710_reset": ("fail", reset, detail)}
    irq_detail = "；".join(
        f"{label} GPIO={phases[phase]['gpio']}，S0={phases[phase]['s0']}，S2={phases[phase]['s2']}"
        if phase in phases else f"{label}未取得 IRQ 记录"
        for phase, label in irq_phases)
    reset_detail = (f"{reset['address']} 基线 {reset['baseline']}，写入 {reset['marker']}，回读 {reset['readback']}"
                    if reset else "硬复位或寄存器回读失败，见 irq-reset.log")
    return {"tk8710_irq": ("pass" if irq_pass else "fail", phases, irq_detail),
            "tk8710_reset": ("pass" if reset_pass else "fail", reset, reset_detail)}


def pps_sync_result(output, returncode):
    config = re.findall(r"^PPS_CONFIG frame_us=(\d+) frames=(\d+) period_s=(\d+) "
                        r"calculated_s0_us=(\d+) measured_s0_us=(\d+) measured_frame_us=(\d+)$", output, re.M)
    samples = [tuple(map(int, row)) for row in re.findall(
        r"^PPS_SAMPLE edge=(\d+) edge_us=(\d+) start_us=(\d+) phase_us=(\d+) period_error_us=(\d+)$",
        output, re.M)]
    results = re.findall(r"^PPS_RESULT edges=(\d+) max_phase_us=(\d+) max_period_error_us=(\d+) "
                         r"tolerance_us=(\d+)$", output, re.M)
    restore = re.findall(r"^PPS_RESTORED period_s=(\d+) output=([01])$", output, re.M)
    if len(config) != 1 or len(results) != 1 or len(restore) != 1:
        return "fail", {}, f"脉冲同步采集或恢复未完成（退出码 {returncode}），见 pps-sync.log"
    frame, frames, period, _, s0, hardware_frame = map(int, config[0])
    edges, phase, period_error, tolerance = map(int, results[0])
    values = {"period_s": period, "frame_us": frame, "frames_per_period": frames,
              "hardware_s0_us": s0, "hardware_frame_us": hardware_frame, "edges": edges,
              "max_phase_us": phase, "max_period_error_us": period_error, "tolerance_us": tolerance,
              "restored_period_s": int(restore[0][0]), "restored_output": int(restore[0][1])}
    end = re.findall(r"^PPS_SELFTEST_END status=([01])$", output, re.M)
    passed = (returncode == 0 and end == ["0"] and "PPS_QUIET gpio=0 s0=0" in output.splitlines()
              and edges == 6 and [row[0] for row in samples] == list(range(1, 7))
              and period > 0 and frame * frames == period * 1_000_000
              and 0 < s0 < hardware_frame and abs(hardware_frame - frame) <= tolerance
              and 0 < tolerance == min(frame // 4, 5000)
              and all(abs(edge - start) == delta for _, edge, start, delta, _ in samples)
              and samples[0][4] == 0
              and all(current[1] > previous[1] and current[2] > previous[2]
                      and abs(current[1] - previous[1] - period * 1_000_000) == current[4]
                      for previous, current in zip(samples, samples[1:]))
              and phase == max(row[3] for row in samples) <= tolerance
              and period_error == max(row[4] for row in samples) <= tolerance)
    detail = f"{period} 秒，{edges} 个边沿，最大相位偏差 {phase} µs，周期最大误差 {period_error} µs"
    if not passed:
        detail += "，判定失败，见 pps-sync.log"
    return ("pass" if passed else "fail"), values, detail


class Bench:
    def __init__(self, adb, serial, resources, archive, profile, emit, cancel: Event):
        self.adb, self.serial = adb, serial
        self.resources, self.archive, self.profile = resources, archive, profile
        self.emit, self.cancel = emit, cancel
        self.token = uuid4().hex
        self.stage = f"/userdata/tkg880-factory-{self.token}"
        self.owned = False

    def check_cancel(self):
        if self.cancel.is_set():
            raise TestFailure("操作员取消")

    def raw(self, command, timeout=25):
        return self.adb.shell(self.serial, "sh", "-c", command, timeout=timeout)

    def shell(self, command, timeout=25, evidence=None):
        reply = self.raw(command, timeout)
        if evidence:
            self.save(evidence, reply.stdout + "\n" + reply.stderr)
        if not reply.ok:
            raise TestFailure(f"{evidence or '板端命令'}执行失败（{reply.returncode}）")
        return reply.stdout

    def save(self, filename, data):
        self.archive.mkdir(parents=True, exist_ok=True)
        (self.archive / filename).write_text(
            json.dumps(data, ensure_ascii=False, indent=2) if not isinstance(data, str) else data,
            encoding="utf-8")

    def push(self, local, remote):
        if not Path(local).is_file():
            raise StationMissing(f"工位文件缺失：{Path(local).name}")
        if not self.adb.push(self.serial, local, remote).ok:
            raise TestFailure(f"ADB 上传失败：{Path(local).name}")

    @contextmanager
    def session(self):
        self.shell(f"umask 077; mkdir {LOCK} && printf %s {self.token} > {LOCK}/owner")
        self.owned = True
        try:
            self.shell(f"umask 077; mkdir {self.stage} && "
                       f"cp -p {CONFIG} {LOCK}/config.before && "
                       f"{{ if {SERVICE} status >/dev/null; then touch {LOCK}/was-running; fi; }}")
            yield
        finally:
            self.recover(self.token)

    def recover(self, owner):
        # A saved MQTT configuration is restored before services are restarted.
        if not re.fullmatch(r"[0-9a-f]{32}", owner):
            raise TestFailure("板端恢复标识无效")
        stage = f"/userdata/tkg880-factory-{owner}"
        self.shell(f"test \"$(cat {LOCK}/owner)\" = {owner}")
        self.shell(f"touch {stage}/cancel 2>/dev/null || test ! -d {stage}")
        for _ in range(12):
            if self.raw("! pidof factory_acm factory_desense factory_io pps_counter tk8710_pcb tk8710_pps >/dev/null").ok:
                break
            time.sleep(1)
        else:
            raise TestFailure("板端产测程序仍在运行，保留恢复记录")
        if self.raw(f"test -f {stage}/pps-original").ok:
            self.emit("恢复 AG32 脉冲周期和输出状态")
            self.shell(f"cd {stage} && timeout -k 5 70 ./tk8710_pps --restore", timeout=80)
            self.shell(f"test ! -e {stage}/pps-original")
        if self.raw(f"test -f {LOCK}/identity-dirty").ok:
            self.shell(f"mount -o remount,rw / >/dev/null 2>&1 || true; "
                       f"mount -o remount,rw /oem >/dev/null 2>&1 || true; "
                       + " && ".join(f"cp -p {stage}/identity-{i} {path} && "
                                     f"cmp -s {stage}/identity-{i} {path}"
                                     for i, path in enumerate(IDENTITY_FILES)))
            mac = self.shell(f"cat {stage}/mac.before").strip()
            if self.shell("cat /sys/class/net/eth0/address").strip().upper() != mac.upper():
                self.apply_mac(mac)
            self.shell(f"rm -f {LOCK}/identity-dirty")
        restart = self.raw(f"test -f {LOCK}/services-touched").ok
        if restart:
            if self.raw(f"test -f {LOCK}/keep-tunnel").ok:
                self.stop_tunnel_services(stage)
            else:
                self.stop()
        if self.raw(f"test -f {LOCK}/mqtt-dirty").ok:
            self.shell(f"cp -p {LOCK}/config.before {CONFIG} && cmp -s {LOCK}/config.before {CONFIG}")
        if restart and self.raw(f"test -f {LOCK}/was-running").ok:
            self.start()
            self.wait_supervisor()
            if not self.gateway_ready():
                self.emit("守护服务已恢复，业务联网尚未就绪")
        self.shell(f"rm -rf {stage} && rm -rf {LOCK}")
        self.owned = False
        self.emit("板端配置与服务恢复完成")

    def stop(self):
        self.shell(f"touch {LOCK}/services-touched && {SERVICE} stop >/dev/null && "
                   "! pidof tk8710_gw mqtt_bridge tdaemon.sh >/dev/null", timeout=40)

    def stop_tunnel_services(self, stage):
        remote = f"{stage}/stop_tunnel_services.sh"
        self.push(self.resources / "scripts/stop_tunnel_services.sh", remote)
        self.emit("暂停网关业务进程，保留 4G 和 FRP 连接")
        self.shell(f"touch {LOCK}/keep-tunnel && touch {LOCK}/services-touched && sh {remote}", timeout=40)

    def schedule_frp_reload(self, gateway_id):
        script = (self.resources / "scripts/switch_frp_gwid.sh").read_text(encoding="utf-8")
        reply = self.raw(shell_words("sh", "-c", script, "switch-frp", gateway_id))
        states = {"FRP_SWITCH=queued": "queued", "FRP_SWITCH=already_configured": "already_configured"}
        if not reply.ok or reply.stdout not in states:
            raise TestFailure(reply.stderr or "板端未确认收到 FRP 切换请求")
        return states[reply.stdout]

    def start(self):
        self.shell(f"{SERVICE} start >/dev/null")

    def wait_supervisor(self):
        deadline = time.monotonic() + self.profile.get("gateway_timeout", 120)
        while time.monotonic() < deadline:
            if self.raw(f"{SERVICE} status >/dev/null").ok:
                return
            time.sleep(1)
        raise TestFailure("守护服务未恢复，保留板端恢复记录")

    def gateway_ready(self):
        result = self.raw("pidof mqtt_bridge; pidof tk8710_gw; "
                          "cat /run/led/mqtt_status.json; printf '\\n'; "
                          "cat /var/run/tk8710_gw/status.json")
        try:
            mqtt_pid, gateway_pid, mqtt, gateway = (line for line in result.stdout.splitlines() if line.strip())
            mqtt, gateway = json.loads(mqtt), json.loads(gateway)
            return (mqtt["pid"] == int(mqtt_pid) and mqtt["ready"] is True
                    and gateway["pid"] == int(gateway_pid) and gateway["business_ready"] is True)
        except (KeyError, ValueError):
            return False

    def install_io(self):
        self.push(self.resources / "bin/factory_io", self.stage + "/factory_io")
        self.shell(f"chmod 700 {self.stage}/factory_io")

    def apply_mac(self, value):
        if not re.fullmatch(r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}", value):
            raise TestFailure("网口 MAC 格式无效")
        self.shell("ip link set dev eth0 down && "
                   f"{{ ip link set dev eth0 address {value}; rc=$?; "
                   "ip link set dev eth0 up && [ \"$rc\" = 0 ]; }")
        actual = self.shell("cat /sys/class/net/eth0/address").strip()
        if actual.upper() != value.upper():
            raise TestFailure("实际网口 MAC 回读不一致")

    def identity(self, code, mqtt, apply_live_mac=True):
        self.push(self.resources / "scripts/tlg_config.sh", self.stage + "/identity.sh")
        self.shell(" && ".join([*(f"cp -p {path} {self.stage}/identity-{i}"
                                 for i, path in enumerate(IDENTITY_FILES)),
                               f"cat /sys/class/net/eth0/address > {self.stage}/mac.before",
                               f"touch {LOCK}/identity-dirty"]))
        self.shell(shell_words("sh", self.stage + "/identity.sh", code.gateway_id, code.mac),
                   evidence="identity.log")
        self.write_pcb_mqtt(mqtt)
        if apply_live_mac:
            self.apply_mac(code.mac)
        self.shell(f"rm -f {LOCK}/identity-dirty")

    def write_pcb_mqtt(self, mqtt):
        config = json.loads(self.shell(f"cat {CONFIG}"))
        config.update(mqtt)
        remote = self.stage + "/mqtt-config.json"
        with TemporaryDirectory() as directory:
            local = Path(directory) / "mqtt-config.json"
            local.write_text(json.dumps(config, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
            self.push(local, remote)
        command = (f"umask 077; target=$(mktemp /etc/.tkg880-mqtt-XXXXXX) && "
                   f"cp -p {CONFIG} \"$target\" && cat {remote} > \"$target\" && "
                   f"cmp -s {remote} \"$target\" && mv -f \"$target\" {CONFIG}; "
                   "rc=$?; if [ -n \"$target\" ]; then rm -f \"$target\"; fi; exit \"$rc\"")
        self.shell(command)
        readback = json.loads(self.shell(f"cat {CONFIG}"))
        if readback != config:
            raise TestFailure("PCB MQTT 配置回读不一致")
        self.shell(f"rm -f {remote}")
        self.emit(f"MQTT 配置已写入并回读：{mqtt['mqtt_host']}:{mqtt['mqtt_port']}，账号 {mqtt['username']}")

    def common(self, item):
        self.push(self.resources / "scripts/tlg_factory_test.sh", self.stage + "/common.sh")
        reply = self.raw(shell_words("sh", f"{self.stage}/common.sh", item), timeout=130)
        self.save(f"{item}.log", reply.stdout + "\n" + reply.stderr)
        report = parse_factory_output(reply.stdout)
        state = report.module_results.get(item, "fail")
        detail = report.fail_reasons.get(item, "")
        if not reply.ok and state != "fail":
            state, detail = "fail", f"脚本退出码 {reply.returncode}，见 {item}.log"
        elif state == "fail" and not detail:
            detail = f"无有效测试结果，见 {item}.log"
        return state, report.data, detail

    def firmware(self):
        version = json.loads(self.shell("cat /etc/device_version.json", evidence="device-version.log"))
        firmware, build = version.get("firmware_version"), version.get("build_time")
        if not firmware:
            release = self.shell("cat /etc/os-release", evidence="os-release.log")
            fields = dict(line.split("=", 1) for line in release.splitlines()
                          if line.startswith(("VERSION=", "RK_BUILD_INFO=")))
            firmware = fields.get("VERSION", "").strip('"')
            build = fields.get("RK_BUILD_INFO", "").strip('"')
        if not firmware or not build:
            raise TestFailure("固件版本或构建信息缺失")
        return "pass", {"firmware_version": firmware, "firmware_build_time": build}

    def app(self):
        version = self.shell(
            "for app in /userdata/mqtt_bridge /userdata/app/mqtt_bridge; do "
            "if test -x \"$app\"; then exec \"$app\" ver; fi; done; exit 127",
            evidence="app.log").strip()
        if not re.fullmatch(r"V?\d+(?:\.\d+)+(?:[-+._a-zA-Z0-9]*)", version):
            raise TestFailure("MQTT 应用版本输出无效")
        return "pass", {"app_version": version}

    def ethernet(self, *, require_peer=True):
        interface = self.raw("cat /sys/class/net/eth0/operstate /sys/class/net/eth0/address") if not require_peer else None
        link = self.raw("cat /sys/class/net/eth0/carrier /sys/class/net/eth0/speed /sys/class/net/eth0/duplex")
        address = self.raw("ip -4 -o addr show dev eth0")
        routes = self.raw("ip -4 route show dev eth0")
        probes = [("carrier / speed / duplex", link), ("IPv4", address), ("routes", routes)]
        if interface is not None:
            probes.insert(0, ("operstate / MAC", interface))
        self.save("ethernet.log", "\n".join(
            f"{label} (exit {reply.returncode})\n{reply.stdout}\n{reply.stderr}" for label, reply in probes))
        lines = link.stdout.splitlines()
        values = {"link": lines, "addresses": address.stdout, "routes": routes.stdout}
        if interface is not None:
            fields = interface.stdout.splitlines()
            if (not interface.ok or len(fields) != 2 or
                    fields[0] not in ("unknown", "notpresent", "down", "lowerlayerdown", "testing", "dormant", "up") or
                    not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", fields[1])):
                return "fail", values, "eth0 状态或 MAC 读取失败，见 ethernet.log"
            operstate, mac = fields
            values.update(operstate=operstate, mac=mac, check="interface")
            carrier = {"1": "有链路", "0": "无链路"}.get(lines[0] if lines else "", "链路状态未知")
            return "pass", values, f"eth0 参数读取正常，{carrier}（{operstate}），MAC {mac}"
        if not lines or lines[0] != "1":
            return "fail", values, "eth0 未建立物理链路"
        speed = f"{lines[1]} Mb/s {lines[2]}" if len(lines) == 3 else "链路已建立"
        addresses = [ipaddress.IPv4Interface(match) for match in re.findall(r"\binet ([\d.]+/\d+)", address.stdout)]
        if not addresses:
            return "fail", values, f"{speed}，eth0 无 IPv4 地址"
        peer = self.profile.get("ethernet", {}).get("peer") or next(
            iter(re.findall(r"^default via ([\d.]+)", routes.stdout, re.M)), "")
        if not peer:
            return "pending", values, f"{speed}，待配置同网段测试对端"
        try:
            target = ipaddress.IPv4Address(peer)
        except ValueError:
            return "missing", values, "工位网口测试对端须为 IPv4 地址"
        values["peer"] = str(target)
        if target.is_multicast or target in {item.ip for item in addresses} or not any(
                target in item.network and target not in (item.network.network_address, item.network.broadcast_address)
                for item in addresses):
            return "missing", values, f"{target} 须为 eth0 同网段的另一台设备"
        probe = self.raw(shell_words("ping", "-I", "eth0", "-c", 3, "-W", 2, target), timeout=15)
        self.save("ethernet-ping.log", probe.stdout + "\n" + probe.stderr)
        received = re.search(r"(\d+) (?:packets )?received", probe.stdout)
        count = int(received[1]) if received else 0
        values["received"] = count
        return ("pass" if probe.ok and count else "fail"), values, f"{speed}，{target} Ping {count}/3"

    def gps(self):
        interval = int(self.profile["gps"]["interval_ms"])
        timeout = int(self.profile["gps"]["timeout_s"])
        self.emit(f"GPS UART /dev/ttyS4，115200，最多查询版本 3 次，通过后每 {interval} ms 采样，目标 10 次")
        reply = self.raw(shell_words(self.stage + "/factory_io", "gps", "/dev/ttyS4",
                                    interval, timeout * 1000), timeout=timeout + 10)
        self.save("gps.log", reply.stdout + "\n" + reply.stderr)
        if not reply.ok:
            if not reply.stdout and reply.stderr:
                raise TestFailure(f"GPS 程序退出码 {reply.returncode}，见 gps.log")
            version = re.search(r"^GPS OK APP_VER=(\S+)", reply.stdout, re.M)
            if not version:
                if "GPS_VERSION_FAILED attempts=3" in reply.stdout.splitlines():
                    raise TestFailure("GET VERSION 3 次均无有效应答，未检测到 GPS 模块，见 gps.log")
                raise TestFailure("GET VERSION 未收到有效版本应答，见 gps.log")
            count = len(re.findall(r"^GPS OK STATUS ", reply.stdout, re.M))
            raise TestFailure(f"APP {version[1]}，GET STATUS 有效采样 {count}/10，"
                              f"程序退出码 {reply.returncode}，见 gps.log")
        summary = gps_summary(reply.stdout)
        limits = self.profile["gps"]
        pps = limits.get("pps", {})
        pps_pass = True
        if pps.get("enabled"):
            remote = self.stage + "/pps_counter"
            self.push(self.resources / "bin/pps_counter", remote)
            self.shell(f"chmod 700 {remote}")
            duration = int(pps["duration_s"])
            if not 3 <= duration <= 120:
                raise StationMissing("PPS 采集窗口须为 3–120 秒")
            raw = self.shell(shell_words(remote, duration), timeout=duration + 5, evidence="pps.log")
            edges = re.findall(r"^RISING count=(\d+) .* interval_s=([0-9.]+)$", raw, re.M)
            intervals = [float(value) for _, value in edges[1:]]
            summary["pps"] = {"edges": len(edges), "intervals_s": intervals}
            if pps.get("interval_s") is None or pps.get("tolerance_s") is None:
                return "pending", summary, "PPS 判定阈值未配置"
            pps_pass = (len(edges) >= max(2, pps["min_edges"]) and
                        all(abs(value - pps["interval_s"]) <= pps["tolerance_s"] for value in intervals))
        if limits.get("min_satellites") is None or limits.get("min_snr") is None:
            return "pending", summary, "最低卫星数或 SNR 阈值未配置"
        passed = (pps_pass and summary["sats_min"] >= limits["min_satellites"] and
                  summary["snr_min"] >= limits["min_snr"])
        detail = f"最低要求 卫星数 {limits['min_satellites']}，SNR {limits['min_snr']}"
        if not pps_pass:
            detail += "，PPS 未通过"
        return ("pass" if passed else "fail"), summary, detail

    def eeprom(self):
        bus = self.profile.get("i2c_bus", 0)
        rows = {}
        failures = {}
        log = [f"I2C bus {bus}, EEPROM addresses 0x50-0x57, offset 0x00"]
        for address in range(0x50, 0x58):
            self.check_cancel()
            label = f"0x{address:02X}"
            reply = self.raw(shell_words("i2ctransfer", "-y", bus, f"w1@{label}", "0x00", "r5"))
            log.append(f"{label} (exit {reply.returncode})\n  RX {reply.stdout or '-'}")
            if reply.stderr:
                log.append(f"  STDERR {reply.stderr}")
            cells = reply.stdout.split()
            data = bytes(int(cell, 16) for cell in cells) if reply.ok and len(cells) == 5 and all(
                re.fullmatch(r"0x[0-9a-fA-F]{2}", cell) for cell in cells) else None
            if data is None:
                reason = "读取失败" if not reply.ok else "回包格式错误"
                rows[label] = {"valid": False, "reason": reason, "error": reply.stderr or reply.stdout}
                failures.setdefault(reason, []).append(label)
                log.append(f"  FAIL {reason}")
                continue
            word = int.from_bytes(data[1:], "little")
            i, q = word >> 16, word & 0xffff
            reason = ""
            if word in (0, 0xffffffff):
                reason = f"校准字 {word:08X}"
            elif 0xffff in (i, q):
                reason = "I/Q 含 FFFF"
            rows[label] = {"raw": f"{word:08X}", "i": i, "q": q, "valid": not reason, "reason": reason}
            verdict = f"FAIL {reason}" if reason else "PASS"
            log.append(f"  word=0x{word:08X} I=0x{i:04X} Q=0x{q:04X} {verdict}")
            if reason:
                failures.setdefault(reason, []).append(label)
        detail = "，".join(f"{'、'.join(addresses)} {reason}" for reason, addresses in failures.items())
        self.save("rf-eeprom.log", "\n".join([*log, detail or "8 路校准字检查通过"]) + "\n")
        return ("fail" if failures else "pass"), rows, detail or "8 路校准字检查通过"

    def registers(self):
        config = self.profile.get("registers", {})
        path = config.get("path") or BOARD_REGISTER_TOOL
        expected = config.get("sha256") or (BOARD_REGISTER_SHA256 if path == BOARD_REGISTER_TOOL else "")
        expected = expected.lower()
        builtin = path == BOARD_REGISTER_TOOL and expected == BOARD_REGISTER_SHA256
        markers = config.get("success_patterns", [])
        if not path.startswith("/userdata/") or not re.fullmatch(r"[a-f0-9]{64}", expected) or (not builtin and not markers):
            raise StationMissing("自定义寄存器程序须配置路径、SHA-256 和成功日志规则")
        value = self.raw(shell_words("sha256sum", path))
        if not value.ok or not value.stdout or value.stdout.split()[0].lower() != expected:
            raise StationMissing("板端寄存器程序缺失或 SHA-256 不匹配")
        args = ["--testreg"] if builtin else config.get("args", [])
        command = shell_words("timeout", "-k", 5, 60, path, *args)
        reply = self.raw(f"cd {self.stage} && {command}", timeout=70)
        output = reply.stdout + "\n" + reply.stderr
        self.save("registers.log", output)
        values = {"sha256": expected, "path": path, "args": args, "returncode": reply.returncode}
        if builtin:
            passed, detail, parsed = register_result(output)
            values.update(parsed)
        else:
            bad = re.search(r"\b(?:fail(?:ed|ure)?|mismatch|error)\b|失败|不匹配", output, re.I)
            passed = not bad and all(re.search(marker, output, re.M) for marker in markers)
            detail = "固件成功标记核对通过" if passed else "固件日志校验失败，见日志"
        if not reply.ok:
            detail = f"退出码 {reply.returncode}，{detail}"
        return ("pass" if reply.ok and passed else "fail"), values, detail

    def irq_reset(self, checks=IRQ_RESET_ITEMS):
        self.check_cancel()
        args = {
            IRQ_RESET_ITEMS: (),
            ("tk8710_irq",): ("--irq-only",),
            ("tk8710_reset",): ("--reset-only",),
        }[checks]
        self.emit("TK8710 自检 " + (" ".join(args) if args else "复位前 IRQ、硬复位回读、复位后 IRQ"))
        remote = self.stage + "/tk8710_pcb"
        self.push(self.resources / "bin/factory_irq_reset", remote)
        self.shell(f"chmod 700 {remote}")
        command = shell_words("timeout", "-k", 5, 20, remote, *args)
        reply = self.raw(f"cd {self.stage} && {command}", timeout=30)
        output = reply.stdout + "\n" + reply.stderr
        self.save("irq-reset.log", output)
        return irq_reset_result(output, reply.returncode, checks)

    def pps_sync(self):
        self.check_cancel()
        self.emit("TK8710 外部脉冲同步：使用时隙计算器配置 AG32，验证无脉冲等待及 5 个实测周期")
        remote = self.stage + "/tk8710_pps"
        self.push(self.resources / "bin/factory_pps_sync", remote)
        self.shell(f"chmod 700 {remote}")
        reply = self.raw(f"cd {self.stage} && timeout -k 70 130 {remote}", timeout=205)
        output = reply.stdout + "\n" + reply.stderr
        self.save("pps-sync.log", output)
        state, values, detail = pps_sync_result(output, reply.returncode)
        if state == "fail" and reply.stderr.strip():
            detail = reply.stderr.strip().splitlines()[-1] + "，见 pps-sync.log"
        return state, values, detail

    def desense(self):
        config = self.profile["desense"]
        start, stop, mode = (config[key] for key in ("start_hz", "stop_hz", "mode"))
        step = {"62.5k": 62500, "125k": 125000, "250k": 250000, "500k": 500000}[mode]
        if not (470000000 <= start <= stop <= 510000000) or (stop - start) % step:
            raise StationMissing("Desense 频率范围或步进无效")
        timeout = int(config["timeout_s"])
        if not 1 <= timeout <= 3600 or config["rounds"] < 1:
            raise StationMissing("Desense 超时或轮数无效")
        self.emit(f"Desense {start/1e6:g}–{stop/1e6:g} MHz，步进 {step/1000:g} kHz，共 {config['rounds']} 轮")
        remote = self.stage + "/factory_desense"
        self.push(self.resources / "bin/factory_desense", remote)
        self.shell(f"chmod 700 {remote}")
        sweeps = []
        for index in range(1, config["rounds"] + 1):
            self.check_cancel()
            directory = f"{self.stage}/desense-{index}"
            self.shell(f"mkdir {directory}")
            code, log = self.run_rf_program(directory, remote, (start, stop, (62500, 125000, 250000, 500000).index(step), timeout), timeout)
            self.save(f"desense-{index}.log", log)
            self.check_cancel()
            if code != 0 or "DESENSE_END status=0" not in log.splitlines():
                raise TestFailure(f"独立扫频第 {index} 轮失败（退出码 {code}），见 desense-{index}.log")
            output = self.shell(f"cat {directory}/SweepFreqResult/Result.txt", evidence=f"desense-{index}.txt")
            sweeps.append(sweep_points(output, start, stop, step))
            self.emit(f"Desense 第 {index}/{config['rounds']} 轮完成，{len(sweeps[-1])} 个频点")
        summary = sweep_summary(sweeps, start, step)
        state = desense_verdict(summary, config)
        excluded = ", ".join(f"{freq / 1e6:g}" for freq in summary["excluded_hz"])
        if excluded:
            self.emit(f"Desense 判定排除 {excluded} MHz")
        peak_limit, mean_limit = (summary["limits"][key] for key in ("max_dbm_hz", "max_mean_dbm_hz"))
        detail = (f"最大 {summary['worst_dbm_hz']:.2f} / {peak_limit if peak_limit is not None else '未设'}，"
                  f"最差均值 {summary['worst_mean_dbm_hz']:.2f} / {mean_limit if mean_limit is not None else '未设'} dBm/Hz")
        return state, summary, detail

    def acm(self):
        config = self.profile["acm"]
        try:
            frequencies = validate_acm_frequencies(config.get("frequencies_hz", FREQUENCIES))
        except ValueError as exc:
            raise StationMissing(f"ACM 测试频点无效，{exc}") from exc
        timeout = int(config["timeout_s"])
        self.push(self.resources / "bin/factory_acm", self.stage + "/factory_acm")
        self.shell(f"chmod 700 {self.stage}/factory_acm")
        measurements, failures = [], []
        for frequency in frequencies:
            mhz = frequency_mhz(frequency)
            self.check_cancel()
            self.emit(f"ACM {mhz} MHz 开始，目标 100 组")
            directory = f"{self.stage}/{frequency}"
            self.shell(f"mkdir {directory} && ln -s /userdata/TxDC {directory}/TxDC")
            exit_code, output = self.run_rf_program(
                directory, self.stage + "/factory_acm", (frequency, int(config["interval_ms"]), timeout), timeout)
            self.save(f"acm-{frequency}.log", output)
            factors = self.raw(f"cat {directory}/CaliFactor/CaliFactor0.txt")
            collected = False
            try:
                self.check_cancel()
                measurement = acm_summary(factors.stdout, output, frequency)
                if len(measurement["iq_samples"]) < 100:
                    self.emit(f"ACM {mhz} MHz 因子回传不足 100 组，重新读取")
                    retry = self.raw(f"cat {directory}/CaliFactor/CaliFactor0.txt")
                    self.check_cancel()
                    retry_measurement = acm_summary(retry.stdout, output, frequency)
                    if len(retry_measurement["iq_samples"]) > len(measurement["iq_samples"]):
                        measurement, factors = retry_measurement, retry
                source = re.search(r"^ACM_TXDC source=(\w+)$", output, re.M)
                measurement["txdc_source"] = source[1] if source else "unknown"
                measurements.append(measurement)
                collected = True
                self.emit(f"ACM {mhz} MHz 采集完成，100/100 组，"
                          f"完整因子回传 {len(measurement['iq_samples'])}/100 组")
            except TestFailure as exc:
                failures.append({"frequency_hz": frequency, "reason": str(exc)})
            finally:
                self.save(f"acm-{frequency}-factors.txt", factors.stdout)
            if exit_code != 0 or not collected:
                self.check_cancel()
                self.emit(f"ACM {mhz} MHz 结束状态 {exit_code}，复位 TK8710")
                self.shell("! pidof factory_acm >/dev/null && /usr/bin/tk8710_reset", timeout=20)
        limit = config.get("max_iq_variance")
        details = {"frequencies_hz": frequencies, "measurements": measurements,
                   "failures": failures, "max_iq_variance": limit}
        if failures:
            mhz = "、".join(frequency_mhz(row["frequency_hz"]) for row in failures)
            return "fail", details, f"{mhz} MHz 采集失败，见 ACM 日志"
        worst = max((max(iq.values()) for row in measurements for iq in row["iq_variance"]), default=None)
        if limit is not None and worst is not None and worst > limit:
            return "fail", details, f"最大 I/Q 方差 {worst:.4g} / {limit:g}"
        missing = "、".join(frequency_mhz(row["frequency_hz"]) for row in measurements if not row["iq_variance"])
        if missing:
            return "pending", details, f"{missing} MHz 已采满 100 组，回传因子不足，方差待判定"
        if limit is None:
            return "pending", details, f"最大 I/Q 方差 {worst:.4g}，门限未设"
        return "pass", details, f"最大 I/Q 方差 {worst:.4g} / {limit:g}"

    def run_rf_program(self, directory, executable, args, timeout):
        self.check_cancel()
        self.shell("! pidof factory_acm factory_desense tk8710_gw >/dev/null")
        command = shell_words("timeout", "-k", 5, timeout + 30, executable, *args)
        script = f"{command} > run.log 2>&1; echo $? > exit-code.tmp; mv exit-code.tmp exit-code"
        self.shell(f"cd {directory} && {{ nohup sh -c {shlex.quote(script)} </dev/null >/dev/null 2>&1 & }}")
        deadline = time.monotonic() + timeout + 45
        exit_code = None
        while time.monotonic() < deadline:
            if self.cancel.is_set():
                self.shell(f"touch {self.stage}/cancel")
            result = self.raw(f"cat {directory}/exit-code", timeout=5)
            if result.ok and result.stdout.isdigit():
                exit_code = int(result.stdout)
                break
            time.sleep(0.5)
        return exit_code, self.raw(f"cat {directory}/run.log").stdout
