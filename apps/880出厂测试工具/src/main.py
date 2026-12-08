from __future__ import annotations

from datetime import date, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Event
from uuid import uuid4
import json
import os
import sys
from time import monotonic

from PyQt5 import QtCore, QtGui, QtWidgets

from src.adb_client import AdbClient
from src.bench import Bench, PCB_ITEMS, SYSTEM_ITEMS, IRQ_RESET_ITEMS, CONFIG, LOCK
from src.measurements import StationMissing, TestFailure, frequency_mhz
from src.pcb_mqtt import pcb_mqtt_settings
from src.network_gateway import (DEFAULT_PCB_GATEWAY_ID, SshClient, discover_gateway, normalize_gateway_id,
                                 parse_shell_link)
from src.production import (DEFAULT_GATEWAY_ID_SUFFIX, MAC_RE, build_production_code_from_year_week,
                            increment_mac, normalize_gateway_id_suffix, normalize_mac)
from src.rf_charts import chart_files, write_rf_charts
from src.station_dialog import StationDialog
from src.xlsx_records import HEADERS, ProductionRecord, append_record, read_rows


LABELS = dict(firmware_info="固件版本", app_info="应用版本", cat1="CAT1", wifi="Wi-Fi", eth="网口",
              gps="GPS UART", rf_eeprom="8 路 1255", registers="TK8710 寄存器",
              tk8710_irq="TK8710 中断", tk8710_reset="TK8710 硬复位",
              tk8710_pps="TK8710 外部脉冲同步",
              desense="Desense 噪底", acm="三频点 ACM")
STATES = {"pass": "通过", "fail": "失败", "pending": "待判定", "missing": "工位缺项", "skipped": "未执行"}
GPS_ITEMS = ("gps", "tk8710_pps")


def measurement_lines(item, values):
    fields = {
        "firmware_info": ("firmware_version", "固件", "firmware_build_time", "构建"),
        "app_info": ("app_version", "应用版本"),
        "cat1": ("cat1_vendor", "厂商", "cat1_revision", "版本"),
        "wifi": ("wifi_mac", "MAC"),
    }
    keys = fields.get(item, ())
    summary = [f"{label} {values[key]}" for key, label in zip(keys[::2], keys[1::2]) if values.get(key)]
    if item == "cat1" and values.get("cat1_imei"):
        summary.append(f"IMEI 尾号 {values['cat1_imei'][-4:]}")
    if summary:
        return ["，".join(summary)]
    if item == "gps" and values.get("samples"):
        return [f"APP {values['version']}，采样 {len(values['samples'])}/10，"
                f"卫星数 {values['sats_min']}–{values['sats_max']}，"
                f"SNR {values['snr_min']}–{values['snr_max']}"]
    if item == "rf_eeprom":
        return ["校准字 " + "，".join(f"{address}={row.get('raw', row.get('reason', '读取失败'))}"
                                     for address, row in values.items())] if values else []
    if item == "registers" and values.get("register_errors"):
        return ["寄存器错误数 " + "，".join(f"{group}={count}"
                                          for group, count in values["register_errors"].items())]
    if item == "desense" and "worst_dbm_hz" in values:
        peak = f"最大 {values['worst_dbm_hz']:.2f} dBm/Hz（CH {values['antenna']}，{values['frequency_hz']/1e6:g} MHz）"
        band = f"最差均值 {values['worst_mean_dbm_hz']:.2f} dBm/Hz（CH {values['mean_antenna']}）"
        return [f"{peak}，{band}"]
    if item == "acm":
        lines = []
        for row in values.get("measurements", []):
            worst = max((max(iq.values()) for iq in row["iq_variance"]), default=None)
            detail = (f"最大 I/Q 方差 {worst:.4g}" if worst is not None else
                      f"完整因子 {len(row['iq_samples'])}/100 组，方差待判定")
            lines.append(f"{frequency_mhz(row['frequency_hz'])} MHz，采集 {row['valid']}/100 组，{detail}")
        return lines + [f"{frequency_mhz(row['frequency_hz'])} MHz，{row['reason']}"
                        for row in values.get("failures", [])]
    return []


def application_paths():
    source = Path(__file__).resolve().parent.parent
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS), Path(sys.executable).resolve().parent
    return source, source


def next_code(workbook, start, year, week, suffix=DEFAULT_GATEWAY_ID_SUFFIX, *, reserved=()):
    rows = read_rows(workbook) if workbook.exists() else []
    if rows and rows[0] not in (HEADERS, HEADERS[:-1]):
        raise TestFailure("Excel 表头与当前工具版本不一致")
    start = normalize_mac(start)
    records = [row for row in rows[1:] if len(row) >= 8]
    weekly = [int(row[5]) for row in records if row[3:5] == [str(year), str(week)]]
    used = {row[2].upper() for row in records if row[2]}
    if weekly:
        latest = max(row[2] for row in records if row[3:5] == [str(year), str(week)] and row[2])
        start = max(start, increment_mac(latest))
    used.update(entry["mac"].upper() for entry in reserved)
    weekly.extend(entry["sequence"] for entry in reserved if (entry["year"], entry["week"]) == (year, week))
    while start in used:
        start = increment_mac(start)
    sequence = max(weekly, default=0) + 1
    if sequence > 4095:
        raise TestFailure("本周产测序号已用完")
    if int(start[:2], 16) & 1 or start == "00:00:00:00:00:00":
        raise TestFailure("请输入工位获配的单播起始 MAC")
    return build_production_code_from_year_week(start, year, week, sequence, suffix)


def reserve(path, code, serial):
    data = dict(gateway_id=code.gateway_id, mac=code.mac, year=code.year, week=code.week,
                sequence=code.sequence, adb_serial=serial)
    temp = path.with_name(f".{uuid4().hex}.pending")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def store_record(workbook, record):
    temp = workbook.with_name(f".{uuid4().hex}.xlsx")
    try:
        if workbook.exists():
            import shutil
            shutil.copyfile(workbook, temp)
        append_record(temp, record)
        if read_rows(temp)[-1] != record.to_row():
            raise TestFailure("Excel 写入回读失败")
        os.replace(temp, workbook)
    finally:
        temp.unlink(missing_ok=True)


class Job(QtCore.QThread):
    update = QtCore.pyqtSignal(str)
    result = QtCore.pyqtSignal(str, str, str)
    done = QtCore.pyqtSignal(str)

    def __init__(self, resources, documents, serial, profile, mode, parameters=None, pcb_gateway_id=None,
                 selected_items=None, shell_endpoint=None):
        super().__init__()
        self.resources, self.documents = resources, documents
        self.serial, self.profile, self.mode = serial, profile, mode
        self.parameters = parameters
        self.pcb_gateway_id = pcb_gateway_id
        self.items = PCB_ITEMS if mode == "pcb" else SYSTEM_ITEMS
        self.selected_items = self.items if selected_items is None else tuple(selected_items)
        self.shell_endpoint = shell_endpoint
        self.cancel = Event()
        self.log_lines = []

    def log(self, message):
        for line in message.splitlines():
            entry = f"[{datetime.now():%H:%M:%S}] {line}"
            self.log_lines.append(entry)
            self.update.emit(entry)

    def finish(self, archive, status, summary):
        self.log(f"本轮结果 {status}")
        self.log(f"记录目录 {archive}")
        try:
            archive.mkdir(parents=True, exist_ok=True)
            (archive / "summary.json").write_text(
                json.dumps(dict(summary, status=status), ensure_ascii=False, indent=2), encoding="utf-8")
            (archive / "run.log").write_text("\n".join(self.log_lines) + "\n", encoding="utf-8")
        except OSError as exc:
            self.log(f"运行日志保存失败 {exc}")
            status = "归档失败"
        self.done.emit(status)

    def run(self):
        records_root = self.documents / "records"
        session_name = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:10]}"
        category = {"pcb": "PCB", "system": "整机"}[self.mode]
        archive = records_root / "_未识别" / category / session_name
        bench = None
        selected = self.selected_items
        records = {}
        gateway_id = None
        gateway_ip = None
        gateway_port = None
        frp_switch = None
        board_serial = self.serial
        ssh = None
        error = ""
        production_date: date | None = self.parameters[1] if self.mode == "pcb" else None
        mode_name = {"pcb": "PCB 测试", "system": "整机测试"}[self.mode]
        self.log(f"{mode_name}开始")
        if production_date:
            self.log(f"产测日期 {production_date.isoformat()}")
        try:
            if not selected:
                raise TestFailure("请至少选择一个测试项")
            pcb_ssh = self.pcb_gateway_id is not None
            via_network = pcb_ssh or self.mode == "system"
            if via_network:
                target = normalize_gateway_id(self.pcb_gateway_id if pcb_ssh else self.parameters)
                if not pcb_ssh:
                    gateway_id = target
                    archive = records_root / gateway_id / category / session_name
            elif not self.serial:
                raise TestFailure("请选择 ADB 设备")
            if via_network:
                network = self.profile.get("network", {})
                if self.shell_endpoint:
                    gateway_ip, gateway_port = self.shell_endpoint
                    hosts = self.documents / "tunnel_known_hosts"
                    hosts.mkdir(exist_ok=True)
                    ssh = SshClient(hosts / target)
                    self.log(f"通过 4G 穿透 Shell Link {gateway_ip}:{gateway_port} 连接 GWID {target}")
                    ssh.connect(gateway_ip, dict(network, ssh_port=gateway_port))
                else:
                    ssh = SshClient(self.documents / "gateway_known_hosts")
                    gateway_ip = self.connect_gateway(ssh, target, network)
                bench = Bench(ssh, target, self.resources, archive, self.profile, self.log, self.cancel)
                current = normalize_gateway_id(json.loads(bench.shell(f"cat {CONFIG}"))["gateway_id"])
                if current != target:
                    raise TestFailure(f"SSH 目标 {gateway_ip} 的 GWID 回读不匹配")
                if pcb_ssh:
                    board_serial = bench.shell("tr -d '\\000' </proc/device-tree/serial-number").strip()
                    if not board_serial:
                        raise TestFailure("PCB 板卡序列号读取失败")
                    self.log(f"PCB 板卡序列号 {board_serial}")
            else:
                adb = AdbClient(self.resources / "adb/adb.exe", self.documents / "adb_vendor_key")
                devices = [device for device in adb.list_devices() if device.serial == self.serial]
                if len(devices) != 1 or devices[0].status != "device":
                    raise TestFailure("ADB 设备离线或序列号重复")
                self.log(f"ADB 设备 {self.serial}")
                bench = Bench(adb, self.serial, self.resources, archive, self.profile, self.log, self.cancel)
            if self.mode == "pcb":
                suffix = normalize_gateway_id_suffix(
                    self.profile.get("gateway_id_suffix", DEFAULT_GATEWAY_ID_SUFFIX))
                mqtt = pcb_mqtt_settings(self.profile)
            # The same physical board can be reached by ADB and SSH.
            lock = bench.raw(f"test ! -e {LOCK}")
            if not lock.ok:
                raise TestFailure("无法确认当前板卡空闲，请检查连接和板端产测状态")
            records_root.mkdir(parents=True, exist_ok=True)
            with bench.session():
                if self.mode == "pcb":
                    code, workbook, reservation = self.prepare_identity(suffix, board_serial)
                    gateway_id = code.gateway_id
                    archive = records_root / gateway_id / category / session_name
                    bench.archive = archive
                    self.stop_for_test(bench)
                    if pcb_ssh:
                        bench.identity(code, mqtt, apply_live_mac=False)
                        self.log("网关 ID 与持久化 MAC 已写入并回读，eth0 MAC 将在重启后生效")
                    else:
                        bench.identity(code, mqtt)
                        self.log("网关 ID 和 eth0 MAC 写入及回读完成")
                    self.capture_pcb(bench, records)
                else:
                    self.capture_system(bench, records)
            passed = all(records.get(item, {}).get("state") == "pass" for item in selected)
            partial_run = len(selected) < len(self.items)
            if self.mode == "pcb" and passed and not partial_run:
                version = records["app_info"]["values"]["app_version"]
                firmware = records["firmware_info"]["values"]
                cat1 = records["cat1"]["values"]
                record = ProductionRecord(
                    timestamp=datetime.now().isoformat(timespec="seconds"), gateway_id=code.gateway_id,
                    mac=code.mac, year=code.year, week=code.week, sequence=code.sequence,
                    adb_serial=board_serial, firmware_version=firmware.get("firmware_version", ""),
                    firmware_build_time=firmware.get("firmware_build_time", ""), app_version=version,
                    cat1_vendor=cat1.get("cat1_vendor", ""),
                    cat1_revision=cat1.get("cat1_revision", ""), cat1_imei=cat1.get("cat1_imei", ""),
                    wifi_mac=records["wifi"]["values"].get("wifi_mac", ""),
                    gps_version=records["gps"]["values"]["version"],
                    evidence_directory=str(archive), production_date=production_date.isoformat())
                bench.save("summary.json", {"gateway_id": gateway_id, "adb_serial": board_serial,
                                            "station_profile": self.profile.get("profile_version"),
                                            "mode": self.mode, "status": "PASS", "items": records})
                store_record(workbook, record)
                reservation.unlink()
            if passed:
                status = "所选项通过" if partial_run else "PASS"
            else:
                status = "FAIL" if any(row["state"] == "fail" for row in records.values()) else "待判定"
            if self.mode == "pcb" and self.shell_endpoint:
                try:
                    frp_switch = bench.schedule_frp_reload(gateway_id)
                    if frp_switch == "queued":
                        self.log(f"已下发 FRP 切换，旧连接即将断开，请用新 GWID {gateway_id} 重新穿透")
                    else:
                        self.log(f"板端 FRP 已使用 GWID {gateway_id} 的配置")
                except Exception as exc:
                    frp_switch = "request_failed"
                    self.log(f"FRP 切换未下发，请检查板端 FRP 进程。{exc}")
        except Exception as exc:
            error = str(exc)
            status = "板端清理失败" if bench is not None and bench.owned else "FAIL"
            self.log(error)
        finally:
            if ssh is not None:
                ssh.close()
        if self.mode == "system":
            write_rf_charts(archive, records, self.log)
        self.finish(archive, status, {"timestamp": datetime.now().isoformat(timespec="seconds"),
                                      "production_date": production_date.isoformat() if production_date else None,
                                      "gateway_id": gateway_id, "gateway_ip": gateway_ip, "gateway_port": gateway_port,
                                      "adb_serial": board_serial, "station_profile": self.profile.get("profile_version"),
                                      "mode": self.mode, "selected_items": selected, "items": records, "error": error,
                                      "frp_switch": frp_switch,
                                      "board_cleanup_pending": bool(bench is not None and bench.owned)})

    def connect_gateway(self, ssh, gateway_id, network):
        self.log(f"正在通过 UDP 发现网关 {gateway_id}")
        address = discover_gateway(self.resources / "scripts/discover_gateway.ps1",
                                   gateway_id, network, self.cancel)
        self.log(f"发现网关 {gateway_id}，连接 SSH {address}")
        ssh.connect(address, network)
        return address

    def prepare_identity(self, suffix, board_serial):
        workbook = self.documents / "records" / "TKG880_产测记录.xlsx"
        key = sha256(board_serial.encode("utf-8")).hexdigest()
        reservation = workbook.with_suffix(f".pending-{key}.json")
        legacy = workbook.with_suffix(".pending.json")
        used = {row[2].upper() for row in read_rows(workbook)[1:] if len(row) > 2}
        paths = sorted(workbook.parent.glob(f"{workbook.stem}.pending-*.json"))
        pending = [json.loads(path.read_text(encoding="utf-8"))
                   for path in (*paths, legacy) if path.is_file()]
        pending = [entry for entry in pending if entry["mac"].upper() not in used]
        previous = next((entry for entry in pending if entry["adb_serial"] == board_serial), None)
        mac, production_date = self.parameters
        year, week, _ = production_date.isocalendar()
        if previous:
            code = build_production_code_from_year_week(
                previous["mac"], previous["year"], previous["week"], previous["sequence"], suffix)
            self.log(f"沿用此板已分配的 MAC {code.mac}")
        else:
            code = next_code(workbook, mac, year, week, suffix=suffix, reserved=pending)
        reserve(reservation, code, board_serial)
        self.log(f"网关 {code.gateway_id}，MAC {code.mac}")
        return code, workbook, reservation

    def item(self, records, item, action):
        label = LABELS[item]
        self.log(f"{label} 开始")
        started = monotonic()
        try:
            if self.cancel.is_set():
                raise TestFailure("操作员取消")
            state, values, *details = action()
            detail = details[0] if details else ""
        except StationMissing as exc:
            state, values, detail = "missing", {}, str(exc)
        except Exception as exc:
            state, values, detail = "fail", {}, str(exc)
        self.record_item(records, item, state, values, detail, started)

    def record_item(self, records, item, state, values, detail, started):
        label = LABELS[item]
        records[item] = dict(state=state, values=values, detail=detail)
        for line in measurement_lines(item, values):
            self.log(f"{label} {line}")
        self.log(f"{label} {STATES[state]}，耗时 {monotonic() - started:.1f} 秒" + (f"，{detail}" if detail else ""))
        self.result.emit(item, state, detail)

    def capture_pcb(self, bench, records):
        def gps():
            bench.install_io()
            return bench.gps()

        for item in PCB_ITEMS:
            if item not in self.selected_items:
                self.record_item(records, item, "skipped", {}, "未勾选", monotonic())
        actions = (
            ("firmware_info", bench.firmware), ("app_info", bench.app),
            ("cat1", partial(bench.common, "cat1")), ("wifi", partial(bench.common, "wifi")),
            ("eth", partial(bench.ethernet, require_peer=self.pcb_gateway_id is not None and
                            self.shell_endpoint is None)),
            ("gps", gps), ("rf_eeprom", bench.eeprom),
            ("registers", bench.registers),
        )
        for item, action in actions:
            if item in self.selected_items:
                self.item(records, item, action)
        checks = tuple(item for item in IRQ_RESET_ITEMS if item in self.selected_items)
        if checks:
            self.capture_irq_reset(bench, records, checks)
        if "tk8710_pps" in self.selected_items:
            if "gps" in self.selected_items and records["gps"]["state"] != "pass":
                self.record_item(records, "tk8710_pps", "skipped", {}, "GPS 未通过，未执行同步自检", monotonic())
            else:
                self.item(records, "tk8710_pps", bench.pps_sync)

    def capture_irq_reset(self, bench, records, items):
        started = monotonic()
        for item in items:
            self.log(f"{LABELS[item]} 开始")
        try:
            results = bench.irq_reset(items)
        except StationMissing as exc:
            results = dict.fromkeys(items, ("missing", {}, str(exc)))
        except Exception as exc:
            results = dict.fromkeys(items, ("fail", {}, str(exc)))
        for item in items:
            self.record_item(records, item, *results[item], started)

    def stop_for_test(self, bench):
        if self.shell_endpoint:
            bench.stop_tunnel_services(bench.stage)
        else:
            bench.stop()

    def capture_system(self, bench, records):
        self.log("暂停业务守护，使用本地射频测试参数")
        self.stop_for_test(bench)
        for item, action in (("desense", bench.desense), ("acm", bench.acm)):
            if item in self.selected_items:
                self.item(records, item, action)
            else:
                self.record_item(records, item, "skipped", {}, "未勾选", monotonic())


class ChartImage(QtWidgets.QLabel):
    def __init__(self, path):
        super().__init__()
        self.image = QtGui.QPixmap(str(path))
        self.setAlignment(QtCore.Qt.AlignCenter)
        self.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Ignored)
        if self.image.isNull():
            self.setText("图表文件无法读取")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.image.isNull():
            self.setPixmap(self.image.scaled(event.size(), QtCore.Qt.KeepAspectRatio,
                                            QtCore.Qt.SmoothTransformation))


class Window(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.resources, self.documents = application_paths()
        self.profile_path = self.documents / "station.json"
        self.template_path = self.resources / "station.example.json"
        self.job = None
        self.setWindowTitle("TKG880 出厂测试")
        self.resize(820, 600)
        self.setMinimumSize(650, 500)
        root = QtWidgets.QVBoxLayout(self)
        controls = QtWidgets.QHBoxLayout()
        root.addLayout(controls)
        self.devices = QtWidgets.QComboBox()
        self.refresh = QtWidgets.QPushButton("刷新 ADB")
        self.refresh.clicked.connect(self.refresh_devices)
        self.profile_button = QtWidgets.QPushButton("工位配置")
        self.profile_button.clicked.connect(self.open_profile)
        self.cancel = QtWidgets.QPushButton("取消测试")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self.request_stop)
        for widget in (QtWidgets.QLabel("ADB 设备"), self.devices, self.refresh, self.profile_button,
                       self.cancel):
            controls.addWidget(widget)
        controls.setStretch(1, 1)
        self.tabs = QtWidgets.QTabWidget()
        root.addWidget(self.tabs, 3)
        self.tables = {}
        self.start_buttons = []
        for mode, title, items in (("pcb", "PCB 测试", PCB_ITEMS), ("system", "整机测试", SYSTEM_ITEMS)):
            page = QtWidgets.QWidget()
            layout = QtWidgets.QVBoxLayout(page)
            if mode == "pcb":
                production = QtWidgets.QFormLayout()
                self.pcb_transport = QtWidgets.QComboBox()
                self.pcb_transport.addItem("USB ADB", "adb")
                self.pcb_transport.addItem("网线 SSH", "ssh")
                self.pcb_transport.addItem("4G 穿透 SSH", "tunnel")
                self.pcb_gateway = QtWidgets.QLineEdit(DEFAULT_PCB_GATEWAY_ID)
                self.pcb_gateway.setMaxLength(16)
                self.pcb_shell_link = QtWidgets.QLineEdit()
                self.pcb_shell_link.setPlaceholderText("127.0.0.1:10022")
                self.pcb_shell_link.setToolTip("在穿透工具中启动当前网关后，填入 Shell Link")
                production.addRow("PCB 连接", self.pcb_transport)
                production.addRow("发现 GWID", self.pcb_gateway)
                production.addRow("Shell Link", self.pcb_shell_link)
                self.pcb_gateway_label = production.labelForField(self.pcb_gateway)
                self.pcb_shell_link_label = production.labelForField(self.pcb_shell_link)
                self.pcb_transport.currentIndexChanged.connect(self.update_pcb_connection)
                self.update_pcb_connection()
                self.mac = QtWidgets.QLineEdit()
                self.mac.setPlaceholderText("00:11:22:33:44:55")
                self.mac.setValidator(QtGui.QRegularExpressionValidator(
                    QtCore.QRegularExpression(MAC_RE.pattern), self.mac))
                self.production_date = QtWidgets.QDateEdit(QtCore.QDate.currentDate())
                self.production_date.setDateRange(QtCore.QDate(2000, 1, 3), QtCore.QDate(2099, 12, 31))
                self.production_date.setDisplayFormat("yyyy-MM-dd")
                self.production_date.setCalendarPopup(True)
                production.addRow("起始 MAC", self.mac)
                production.addRow("产测日期", self.production_date)
                layout.addLayout(production)
            else:
                target = QtWidgets.QFormLayout()
                self.system_transport = QtWidgets.QComboBox()
                self.system_transport.addItem("网线 SSH", "ssh")
                self.system_transport.addItem("4G 穿透 SSH", "tunnel")
                self.gateway = QtWidgets.QLineEdit()
                self.gateway.setMaxLength(16)
                self.gateway.setPlaceholderText("0011223344550880")
                self.system_shell_link = QtWidgets.QLineEdit()
                self.system_shell_link.setPlaceholderText("127.0.0.1:10022")
                self.system_shell_link.setToolTip("在穿透工具中启动当前网关后，填入 Shell Link")
                target.addRow("整机连接", self.system_transport)
                target.addRow("测试网关 GWID", self.gateway)
                target.addRow("Shell Link", self.system_shell_link)
                self.system_shell_link_label = target.labelForField(self.system_shell_link)
                self.system_transport.currentIndexChanged.connect(self.update_system_connection)
                self.update_system_connection()
                layout.addLayout(target)
            table = QtWidgets.QTableWidget(len(items), 3)
            table.setHorizontalHeaderLabels(["测试项目", "状态", "说明"])
            table.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.Stretch)
            table.setColumnWidth(0, 170)
            table.setColumnWidth(1, 100)
            table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
            table.verticalHeader().hide()
            for index, key in enumerate(items):
                label = QtWidgets.QTableWidgetItem(LABELS[key])
                label.setCheckState(QtCore.Qt.Checked)
                table.setItem(index, 0, label)
                table.setItem(index, 1, QtWidgets.QTableWidgetItem("待测"))
                self.tables[key] = table, index
            layout.addWidget(table)
            actions = QtWidgets.QHBoxLayout()
            button = QtWidgets.QPushButton("烧录并测试" if mode == "pcb" else "开始整机测试")
            button.clicked.connect(partial(self.start, mode))
            self.start_buttons.append(button)
            actions.addWidget(button)
            if mode == "system":
                self.charts_button = QtWidgets.QPushButton("查看图表")
                self.charts_button.clicked.connect(self.open_charts)
                actions.addWidget(self.charts_button)
            actions.addStretch()
            layout.addLayout(actions)
            self.tabs.addTab(page, title)
        self.status = QtWidgets.QLabel("待连接")
        root.addWidget(self.status)
        self.log = QtWidgets.QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(1000)
        root.addWidget(self.log, 1)
        try:
            network = self.load_profile().get("network", {})
            self.gateway.setText(network.get("gateway_id", ""))
            self.pcb_gateway.setText(network.get("pcb_gateway_id") or DEFAULT_PCB_GATEWAY_ID)
        except (ValueError, OSError):
            pass

    def refresh_devices(self):
        self.devices.clear()
        adb = AdbClient(self.resources / "adb/adb.exe", self.documents / "adb_vendor_key")
        try:
            devices = adb.list_devices()
            for device in devices:
                self.devices.addItem(f"{device.serial} ({device.status})", device.serial)
            self.status.setText("ADB 列表已刷新" if devices else "未连接 ADB 设备")
        except Exception as exc:
            self.log.appendPlainText(str(exc))

    def open_charts(self):
        records = self.documents / "records"
        directories = sorted((*records.glob("*/整机/*/charts"), *records.glob("*/charts")),
                             key=lambda folder: folder.parent.name, reverse=True)
        for directory in directories:
            charts = list(chart_files(directory))
            if charts:
                break
        else:
            QtWidgets.QMessageBox.information(self, "整机测试图表", "暂无整机测试图表")
            return
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle(f"整机测试图表 · {directory.parent.name}")
        dialog.resize(1120, 670)
        layout = QtWidgets.QVBoxLayout(dialog)
        tabs = QtWidgets.QTabWidget()
        for path, label in charts:
            tabs.addTab(ChartImage(path), label)
        layout.addWidget(tabs)
        actions = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close)
        actions.rejected.connect(dialog.reject)
        folder = actions.addButton("打开记录目录", QtWidgets.QDialogButtonBox.ActionRole)
        folder.clicked.connect(
            lambda: QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(directory.parent))))
        layout.addWidget(actions)
        dialog.exec_()

    def load_profile(self):
        path = self.profile_path if self.profile_path.is_file() else self.template_path
        return json.loads(path.read_text(encoding="utf-8-sig"))

    def open_profile(self):
        try:
            profile = self.load_profile()
            template = json.loads(self.template_path.read_text(encoding="utf-8-sig"))
            dialog = StationDialog(self.profile_path, profile, template, self)
            if dialog.exec_() == QtWidgets.QDialog.Accepted:
                self.gateway.setText(dialog.profile["network"]["gateway_id"])
                self.pcb_gateway.setText(dialog.profile["network"]["pcb_gateway_id"] or DEFAULT_PCB_GATEWAY_ID)
                self.status.setText("工位配置已保存")
        except (ValueError, OSError) as exc:
            QtWidgets.QMessageBox.warning(self, "工位配置", str(exc))

    def update_pcb_connection(self):
        transport = self.pcb_transport.currentData()
        self.pcb_gateway.setEnabled(self.job is None and transport != "adb")
        self.pcb_gateway_label.setText("网关 GWID" if transport == "tunnel" else "发现 GWID")
        self.pcb_shell_link.setEnabled(self.job is None)
        self.pcb_shell_link.setVisible(transport == "tunnel")
        self.pcb_shell_link_label.setVisible(transport == "tunnel")

    def update_system_connection(self):
        use_tunnel = self.system_transport.currentData() == "tunnel"
        self.system_shell_link.setVisible(use_tunnel)
        self.system_shell_link_label.setVisible(use_tunnel)

    def start(self, mode):
        serial = self.devices.currentData()
        if self.job:
            return
        items = PCB_ITEMS if mode == "pcb" else SYSTEM_ITEMS
        table = self.tables[items[0]][0]
        selected = tuple(item for row, item in enumerate(items)
                         if table.item(row, 0).checkState() == QtCore.Qt.Checked)
        if not selected:
            self.status.setText("请至少选择一个测试项")
            return
        pcb_connection = self.pcb_transport.currentData() if mode == "pcb" else None
        if pcb_connection == "adb" and not serial:
            self.status.setText("请选择已连接的 ADB 设备")
            return
        try:
            profile = self.load_profile()
            pcb_gateway_id = normalize_gateway_id(self.pcb_gateway.text()) if pcb_connection in ("ssh", "tunnel") else None
            shell_endpoint = None
            if mode == "system":
                parameters = normalize_gateway_id(self.gateway.text())
                if self.system_transport.currentData() == "tunnel":
                    shell_endpoint = parse_shell_link(self.system_shell_link.text())
            else:
                parameters = (normalize_mac(self.mac.text()), self.production_date.date().toPyDate())
                if pcb_connection == "tunnel":
                    shell_endpoint = parse_shell_link(self.pcb_shell_link.text())
                if any(item in selected for item in GPS_ITEMS) and QtWidgets.QMessageBox.question(
                        self, "GPS 天线", "本轮包含 GPS 相关测试。请接好 GPS 天线后再开始烧录并测试。",
                        QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.Cancel,
                        QtWidgets.QMessageBox.Cancel) != QtWidgets.QMessageBox.Yes:
                    return
            if mode == "system" and QtWidgets.QMessageBox.question(
                    self, "整机工装",
                    "Desense 和 ACM 测试前，请确认以下条件均已满足。\n\n"
                    "1. 接好网关的所有天线，将网关放入屏蔽房。\n"
                    "2. 关闭屏蔽房内的灯、风扇和电源。\n"
                    "3. 网关由屏蔽房外的电源供电。\n\n"
                    "是否开始整机测试？",
                    QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No) != QtWidgets.QMessageBox.Yes:
                return
        except (ValueError, OSError) as exc:
            self.status.setText(str(exc))
            return
        for item in items:
            table, index = self.tables[item]
            if item not in selected:
                self.item_result(item, "skipped", "未勾选")
            else:
                table.setItem(index, 1, QtWidgets.QTableWidgetItem("待测"))
                table.setItem(index, 2, QtWidgets.QTableWidgetItem(""))
        self.job = Job(self.resources, self.documents, serial if pcb_connection == "adb" else None,
                       profile, mode, parameters, pcb_gateway_id=pcb_gateway_id, selected_items=selected,
                       shell_endpoint=shell_endpoint)
        self.job.update.connect(self.log.appendPlainText)
        self.job.result.connect(self.item_result)
        self.job.done.connect(self.status.setText)
        self.job.finished.connect(self.job_finished)
        self.set_busy(True)
        self.status.setText("执行中")
        self.job.start()

    def item_result(self, item, state, detail):
        table, index = self.tables[item]
        status = QtWidgets.QTableWidgetItem(STATES[state])
        status.setForeground(QtGui.QColor({"pass": "#17643c", "fail": "#a12221"}.get(state, "#805300")))
        table.setItem(index, 1, status)
        description = QtWidgets.QTableWidgetItem(detail)
        description.setToolTip(detail)
        table.setItem(index, 2, description)
        table.resizeRowToContents(index)

    def request_stop(self):
        if self.job:
            self.job.cancel.set()
            self.status.setText("正在取消并恢复")

    def job_finished(self):
        self.job.deleteLater()
        self.job = None
        self.set_busy(False)

    def set_busy(self, enabled):
        for widget in [self.devices, self.refresh, self.profile_button, self.gateway,
                       self.pcb_transport, self.system_transport, self.system_shell_link,
                       *self.start_buttons]:
            widget.setEnabled(not enabled)
        for item in (*PCB_ITEMS, *SYSTEM_ITEMS):
            table, row = self.tables[item]
            label = table.item(row, 0)
            flag = QtCore.Qt.ItemIsUserCheckable
            label.setFlags(label.flags() & ~flag if enabled else label.flags() | flag)
        self.update_pcb_connection()
        self.cancel.setEnabled(enabled)

    def closeEvent(self, event):
        if self.job:
            self.request_stop()
            event.ignore()
        else:
            event.accept()


def main():
    app = QtWidgets.QApplication(sys.argv)
    resources, documents = application_paths()
    app.setWindowIcon(QtGui.QIcon(str(resources / "assets" / "tkg880.ico")))
    lock = QtCore.QLockFile(str(documents / ".tkg880-factory.lock"))
    if not lock.tryLock():
        QtWidgets.QMessageBox.warning(None, "TKG880 出厂测试", "此目录下已有工位工具运行")
        return 1
    window = Window()
    window.show()
    if "--smoke" in sys.argv:
        QtCore.QTimer.singleShot(350, app.quit)
    return app.exec_()
