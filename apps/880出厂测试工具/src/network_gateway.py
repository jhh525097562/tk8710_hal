from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time

import paramiko

from src.adb_client import CommandResult
from src.measurements import StationMissing, TestFailure

DEFAULT_PCB_GATEWAY_ID = "9999999999999991"


def normalize_gateway_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Fa-f]{16}", value.strip()):
        raise ValueError("GWID 须为 16 位十六进制字符")
    return value.strip().upper()


def parse_shell_link(value):
    address, separator, port_text = value.strip().rpartition(":")
    if (not separator or address.lower() not in ("localhost", "127.0.0.1")
            or not re.fullmatch(r"[0-9]{1,5}", port_text) or not 1 <= int(port_text) <= 65535):
        raise ValueError("请输入穿透工具的 Shell Link，例如 127.0.0.1:10022")
    return "127.0.0.1", int(port_text)


def discovery_subnets(values):
    networks = [ipaddress.IPv4Network(value.strip(), strict=False) for value in values if value.strip()]
    if sum(network.num_addresses for network in networks) > 4096:
        raise ValueError("发现网段总计最多 4096 个 IPv4 地址")
    return list(dict.fromkeys(str(network) for network in networks))


def match_gateway(entries, gateway_id):
    matches = {}
    for entry in entries:
        if str(entry.get("GatewayId", "")).strip().upper() != gateway_id:
            continue
        try:
            address = ipaddress.IPv4Address(entry["SourceIP"])
        except (KeyError, ValueError):
            continue
        if address.is_unspecified or address.is_multicast or address.is_loopback:
            continue
        matches[str(address)] = entry
    if not matches:
        raise TestFailure(f"发现服务未返回 GWID {gateway_id}，请检查 LAN 和 UDP 发现配置")
    if len(matches) != 1:
        raise TestFailure(f"GWID {gateway_id} 对应多个 IP：{', '.join(sorted(matches))}")
    return next(iter(matches))


def discover_gateway(script, gateway_id, profile, cancel):
    networks = discovery_subnets(profile.get("discovery_subnets", ["192.168.100.0/24", "192.168.200.0/24"]))
    command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(script), "-AsJson", "-ListenPort", str(profile.get("discovery_port", 20165)),
               "-TimeoutSeconds", "2", "-ScanSubnetList", ";".join(networks) or ";"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.monotonic() + 60
    try:
        while True:
            if cancel.is_set():
                raise TestFailure("网关发现已取消")
            if time.monotonic() >= deadline:
                raise TestFailure("网关发现脚本超时")
            try:
                stdout, stderr = process.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        if process.returncode == 0 and line.startswith("TKG880_DISCOVERY="):
            return match_gateway(json.loads(line.split("=", 1)[1]), gateway_id)
    error = stderr.decode("utf-8", errors="replace").strip()
    raise TestFailure(f"网关发现脚本失败（{process.returncode}）" + (f"，{error}" if error else ""))


class SshClient:
    def __init__(self, known_hosts):
        self.client = paramiko.SSHClient()
        self.client.load_system_host_keys()
        known_hosts.touch(exist_ok=True)
        self.client.load_host_keys(str(known_hosts))
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    def connect(self, address, profile):
        variable = profile.get("ssh_password_env", "").strip()
        password = os.environ.get(variable) if variable else None
        if variable and password is None:
            raise StationMissing(f"未设置 SSH 密码环境变量 {variable}")
        key = profile.get("ssh_key_file", "").strip()
        if key:
            key = str(Path(key).expanduser())
            if not Path(key).is_file():
                raise StationMissing("SSH 私钥文件不存在")
        user = profile.get("ssh_username", "root")
        port = int(profile.get("ssh_port", 22))
        try:
            self.client.connect(address, port=port, username=user, password=password,
                                key_filename=key or None, look_for_keys=not bool(password),
                                allow_agent=not bool(password), timeout=8, auth_timeout=8, banner_timeout=8)
        except (OSError, paramiko.SSHException) as exc:
            raise TestFailure(f"SSH {user}@{address}:{port} 连接失败，{exc}") from exc

    def close(self):
        self.client.close()

    def execute(self, command, timeout, data=None):
        output, errors = bytearray(), bytearray()
        try:
            channel = self.client.get_transport().open_session(timeout=min(timeout, 8))
            with channel:
                channel.settimeout(min(timeout, 15))
                deadline = time.monotonic() + timeout
                channel.exec_command(command)
                if data is not None:
                    channel.sendall(data)
                channel.shutdown_write()
                while True:
                    if channel.recv_ready():
                        output.extend(channel.recv(65536))
                    if channel.recv_stderr_ready():
                        errors.extend(channel.recv_stderr(65536))
                    # Exit status and the final output can arrive in separate SSH messages.
                    if ((channel.eof_received or channel.closed) and channel.exit_status_ready()
                            and not (channel.recv_ready() or channel.recv_stderr_ready())):
                        code = channel.recv_exit_status()
                        break
                    if time.monotonic() >= deadline:
                        code = -1
                        errors.extend(b"\nSSH command timed out")
                        break
                    if not (channel.recv_ready() or channel.recv_stderr_ready()):
                        time.sleep(0.02)
        except (OSError, paramiko.SSHException) as exc:
            code = -1
            errors.extend(str(exc).encode("utf-8"))
        return CommandResult(code, output.decode("utf-8", errors="replace").strip(),
                             errors.decode("utf-8", errors="replace").strip())

    def shell(self, _target, *args, timeout=60):
        return self.execute(" ".join(shlex.quote(arg) for arg in args), timeout)

    def push(self, _target, local_path, remote_path):
        return self.execute(f"umask 077; cat > {shlex.quote(remote_path)}", 30, local_path.read_bytes())
