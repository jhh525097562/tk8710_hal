from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess


def quote_shell_arg(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    status: str


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class AdbError(RuntimeError):
    pass


def parse_devices(output: str) -> list[AdbDevice]:
    devices: list[AdbDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices attached"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        devices.append(AdbDevice(serial=parts[0], status=parts[1]))
    return devices


class AdbClient:
    def __init__(self, adb_path: Path, vendor_keys_path: Path | None = None):
        self.adb_path = Path(adb_path)
        self.vendor_keys_path = Path(vendor_keys_path) if vendor_keys_path else self.adb_path.with_name("tlg510_adbkey")
        self._auth_server_restarted = False

    def ensure_available(self) -> None:
        if not self.adb_path.exists():
            raise AdbError(f"ADB文件不存在: {self.adb_path}")

    def _environment(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.vendor_keys_path and self.vendor_keys_path.exists():
            env["ADB_VENDOR_KEYS"] = str(self.vendor_keys_path)
        return env

    def run(self, args: list[str], timeout: int = 30) -> CommandResult:
        self.ensure_available()
        cmd = [str(self.adb_path), *args]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=creationflags,
                env=self._environment(),
            )
            return CommandResult(
                returncode=completed.returncode,
                stdout=completed.stdout.strip(),
                stderr=completed.stderr.strip(),
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            return CommandResult(
                returncode=-1,
                stdout=str(stdout).strip(),
                stderr=(str(stderr).strip() or f"ADB命令超时: {' '.join(cmd)}"),
            )
        except OSError as exc:
            raise AdbError(str(exc)) from exc

    def list_devices(self) -> list[AdbDevice]:
        result = self.run(["devices"], timeout=10)
        if not result.ok:
            message = result.stderr or result.stdout or "adb devices执行失败"
            raise AdbError(message)
        devices = parse_devices(result.stdout)
        if self._should_restart_server_for_auth(devices):
            self._auth_server_restarted = True
            self.run(["kill-server"], timeout=10)
            self.run(["start-server"], timeout=10)
            result = self.run(["devices"], timeout=10)
            if not result.ok:
                message = result.stderr or result.stdout or "adb devices执行失败"
                raise AdbError(message)
            devices = parse_devices(result.stdout)
        return devices

    def _should_restart_server_for_auth(self, devices: list[AdbDevice]) -> bool:
        if self._auth_server_restarted:
            return False
        if not self.vendor_keys_path or not self.vendor_keys_path.exists():
            return False
        return any(device.status == "unauthorized" for device in devices)

    def push(self, serial: str, local_path: Path, remote_path: str) -> CommandResult:
        return self.run(["-s", serial, "push", str(local_path), remote_path], timeout=30)

    def shell(self, serial: str, *args: str, timeout: int = 60) -> CommandResult:
        if len(args) == 3 and args[0] == "sh" and args[1] == "-c":
            return self.run(["-s", serial, "shell", f"sh -c {quote_shell_arg(args[2])}"], timeout=timeout)
        return self.run(["-s", serial, "shell", *args], timeout=timeout)
