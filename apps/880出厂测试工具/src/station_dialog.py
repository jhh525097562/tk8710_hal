from __future__ import annotations

from copy import deepcopy
import ipaddress
import json
import math
import os
from tempfile import NamedTemporaryFile

from PyQt5 import QtWidgets

from src.network_gateway import discovery_subnets, normalize_gateway_id
from src.measurements import FREQUENCIES, validate_acm_frequencies
from src.pcb_mqtt import pcb_mqtt_settings
from src.production import normalize_gateway_id_suffix


PAGES = {
    "发现与 SSH": {
        "network.gateway_id": "默认测试网关 GWID",
        "network.discovery_port": "UDP 发现端口",
        "network.discovery_subnets": "单播发现网段（每行一个）",
        "network.ssh_port": "SSH 端口",
        "network.ssh_username": "SSH 用户名",
        "network.ssh_key_file": "SSH 私钥路径",
        "network.ssh_password_env": "SSH 密码环境变量",
        "gateway_timeout": "守护服务恢复等待（秒）",
    },
    "PCB": {
        "network.pcb_gateway_id": "PCB 默认发现 GWID",
        "pcb_mqtt.mqtt_host": "MQTT 地址",
        "pcb_mqtt.mqtt_port": "MQTT 端口",
        "pcb_mqtt.username": "MQTT 账号",
        "pcb_mqtt.password": "MQTT 密码",
        "profile_version": "工位配置版本",
        "gateway_id_suffix": "GWID 后缀",
        "i2c_bus": "1255 I²C 总线",
        "ethernet.peer": "网口测试对端 IPv4",
        "gps.interval_ms": "GPS 采样间隔（ms）",
        "gps.timeout_s": "GPS 超时（秒）",
        "gps.min_satellites": "最低卫星数",
        "gps.min_snr": "最低 SNR",
        "gps.pps.enabled": "PPS 必测",
        "gps.pps.duration_s": "PPS 采样时长（秒）",
        "gps.pps.min_edges": "最少 PPS 边沿",
        "gps.pps.interval_s": "PPS 目标周期（秒）",
        "gps.pps.tolerance_s": "PPS 周期容差（秒）",
        "registers.path": "自定义寄存器程序路径",
        "registers.sha256": "自定义程序 SHA-256",
        "registers.args": "寄存器程序参数（每行一个）",
        "registers.success_patterns": "成功匹配规则（每行一个）",
    },
    "射频": {
        "desense.start_hz": "Desense 起始频率（Hz）",
        "desense.stop_hz": "Desense 结束频率（Hz）",
        "desense.mode": "Desense 步进",
        "desense.rounds": "Desense 轮数",
        "desense.timeout_s": "Desense 单轮超时（秒）",
        "desense.max_dbm_hz": "Desense 最大噪底（dBm/Hz）",
        "desense.max_mean_dbm_hz": "Desense 最差通道频带均值（dBm/Hz）",
        "acm.frequencies_hz": "ACM 测试频点（Hz，每行一个）",
        "acm.interval_ms": "ACM 间隔（ms）",
        "acm.timeout_s": "ACM 每频点超时（秒）",
        "acm.max_iq_variance": "最大 I/Q 方差",
    },
}

RANGES = {
    "pcb_mqtt.mqtt_port": (1, 65535),
    "network.discovery_port": (1, 65535),
    "network.ssh_port": (1, 65535),
    "desense.timeout_s": (1, 3600),
    "i2c_bus": (0, 255),
    "gps.interval_ms": (100, 10000),
    "gps.timeout_s": (3, 300),
    "gps.pps.duration_s": (3, 120),
    "acm.interval_ms": (100, 60000),
    "acm.timeout_s": (10, 7200),
}

CHOICES = {"desense.mode": ("62.5k", "125k", "250k", "500k")}
OPTIONAL_COUNTS = {"gps.min_satellites", "gps.min_snr"}


def values_at(profile, path):
    for part in path.split("."):
        profile = profile.get(part)
        if profile is None:
            return None
    return profile


def set_at(profile, path, value):
    parts = path.split(".")
    for part in parts[:-1]:
        profile = profile.setdefault(part, {})
    profile[parts[-1]] = value


class StationDialog(QtWidgets.QDialog):
    def __init__(self, path, profile, template, parent=None):
        super().__init__(parent)
        self.path, self.profile, self.template = path, deepcopy(profile), template
        self.widgets = {}
        self.setWindowTitle("工位配置")
        self.resize(690, 560)
        layout = QtWidgets.QVBoxLayout(self)
        tabs = QtWidgets.QTabWidget()
        layout.addWidget(tabs)
        for title, fields in PAGES.items():
            scroll = QtWidgets.QScrollArea()
            scroll.setWidgetResizable(True)
            page = QtWidgets.QWidget()
            form = QtWidgets.QFormLayout(page)
            form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
            for field, label in fields.items():
                default = values_at(template, field)
                if field == "acm.frequencies_hz" and default is None:
                    default = list(FREQUENCIES)
                value = values_at(profile, field)
                widget = self.editor(field, default, default if value is None else value)
                self.widgets[field] = (widget, default, label)
                form.addRow(label, widget)
            scroll.setWidget(page)
            tabs.addTab(scroll, title)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Save | QtWidgets.QDialogButtonBox.Cancel)
        buttons.button(QtWidgets.QDialogButtonBox.Save).setText("保存")
        buttons.button(QtWidgets.QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def editor(self, field, default, value):
        if field in CHOICES:
            widget = QtWidgets.QComboBox()
            for option in CHOICES[field]:
                widget.addItem(str(option), option)
            widget.setCurrentIndex(widget.findData(value))
        elif isinstance(default, bool):
            widget = QtWidgets.QCheckBox()
            widget.setChecked(bool(value))
        elif isinstance(default, (list, dict)):
            text = "\n".join(map(str, value)) if isinstance(default, list) else json.dumps(value, ensure_ascii=False)
            widget = QtWidgets.QPlainTextEdit(text)
            widget.setMaximumHeight(80)
        else:
            widget = QtWidgets.QLineEdit("" if value is None else str(value))
            if field == "pcb_mqtt.password":
                widget.setEchoMode(QtWidgets.QLineEdit.Password)
        return widget

    def field_value(self, field, widget, default):
        if isinstance(widget, QtWidgets.QComboBox):
            if widget.currentIndex() < 0:
                raise ValueError("请选择一个有效值")
            return widget.currentData()
        if isinstance(widget, QtWidgets.QCheckBox):
            return widget.isChecked()
        if isinstance(widget, QtWidgets.QPlainTextEdit):
            if isinstance(default, dict):
                value = json.loads(widget.toPlainText())
                if not isinstance(value, dict):
                    raise ValueError("须为 JSON 对象")
                return value
            lines = [line for line in widget.toPlainText().splitlines() if line.strip()]
            if field == "acm.frequencies_hz":
                return validate_acm_frequencies([int(line) for line in lines])
            return discovery_subnets(lines) if field == "network.discovery_subnets" else lines
        if field == "pcb_mqtt.password":
            return widget.text()
        value = widget.text().strip()
        if field == "gateway_id_suffix":
            return normalize_gateway_id_suffix(value)
        if field in ("network.gateway_id", "network.pcb_gateway_id") and value:
            return normalize_gateway_id(value)
        if field == "ethernet.peer" and value:
            return str(ipaddress.IPv4Address(value))
        if isinstance(default, int) or field in OPTIONAL_COUNTS:
            if not value and field in OPTIONAL_COUNTS:
                return None
            number = int(value)
            low, high = RANGES.get(field, (0 if field in OPTIONAL_COUNTS else 1, 2147483647))
            if not low <= number <= high:
                raise ValueError(f"须在 {low} 至 {high} 之间")
            return number
        if default is None:
            if not value:
                return None
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("须为有限数值")
            return number
        return value

    def accept(self):
        profile = deepcopy(self.profile)
        label = ""
        try:
            for field, (widget, default, label) in self.widgets.items():
                set_at(profile, field, self.field_value(field, widget, default))
            label = "PCB MQTT"
            # A new workstation may save unrelated settings before entering its password.
            if profile["pcb_mqtt"]["password"]:
                pcb_mqtt_settings(profile)
        except (TypeError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, "参数无效", f"{label}：{exc}")
            return
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as stream:
                temporary = stream.name
                json.dump(profile, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            os.replace(temporary, self.path)
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, "保存失败", str(exc))
            return
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
        self.profile = profile
        super().accept()
