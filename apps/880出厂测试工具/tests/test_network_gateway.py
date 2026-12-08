from pathlib import Path
from datetime import date
from hashlib import sha256
from contextlib import nullcontext
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, Mock, call, patch
import json
import os

from PyQt5.QtWidgets import QApplication

from src.main import Job
from src.bench import Bench, LOCK, SERVICE, SYSTEM_ITEMS
from src.measurements import TestFailure
from src.network_gateway import SshClient, discovery_subnets, match_gateway, normalize_gateway_id, parse_shell_link
from src.station_dialog import StationDialog


class NetworkTests(TestCase):
    gateway_id = "0011223344550880"

    def test_ssh_drains_output_after_exit_status(self):
        with TemporaryDirectory() as directory:
            client = SshClient(Path(directory) / "known_hosts")
            client.client = Mock()
            channel = MagicMock(eof_received=False, closed=False)
            client.client.get_transport.return_value.open_session.return_value = channel
            channel.exit_status_ready.return_value = True
            channel.recv_exit_status.return_value = 0
            channel.recv_ready.side_effect = [False, False, True, False]
            channel.recv_stderr_ready.return_value = False

            def final_chunk(_):
                channel.eof_received = True
                return b"final data"

            channel.recv.side_effect = final_chunk
            result = client.execute("cat factors.txt", timeout=1)
            self.assertTrue(result.ok)
            self.assertEqual(result.stdout, "final data")

    def test_pcb_lan_discovers_board_and_writes_without_cycling_ethernet(self):
        serial, original = "f8b56de228bbee16", "9999999999999991"
        with TemporaryDirectory() as directory, patch(
                "src.main.discover_gateway", return_value="192.168.100.150") as discovery, patch(
                "src.main.AdbClient") as adb, patch("src.main.SshClient"), patch("src.main.Bench") as factory:
            root = Path(directory)
            bench = factory.return_value
            bench.token = "a" * 32
            bench.shell.side_effect = [json.dumps({"gateway_id": original}), serial]
            bench.session.return_value = nullcontext()
            profile = {"pcb_mqtt": {"password": "fixture-only"}}
            job = Job(root, root, None, profile, "pcb", ("00:11:22:33:44:55", date(2026, 12, 3)),
                      pcb_gateway_id=original)
            with patch.object(Job, "capture_pcb") as capture:
                job.run()
            discovery.assert_called_once()
            self.assertEqual(discovery.call_args.args[1], original)
            adb.assert_not_called()
            capture.assert_called_once()
            code = bench.identity.call_args.args[0]
            self.assertEqual(code.gateway_id, self.gateway_id)
            self.assertEqual(bench.identity.call_args.args[1]["mqtt_port"], 41986)
            self.assertEqual(bench.identity.call_args.kwargs, {"apply_live_mac": False})
            pending, = (root / "records").glob("TKG880_产测记录.pending-*.json")
            reservation = json.loads(pending.read_text(encoding="utf-8"))
            self.assertEqual(reservation["adb_serial"], serial)
            self.assertEqual((reservation["year"], reservation["week"]), (2026, 49))
            archives = list((root / "records" / self.gateway_id / "PCB").glob("*/summary.json"))
            self.assertEqual(len(archives), 1)
            self.assertTrue((archives[0].parent / "run.log").is_file())
            self.assertEqual(json.loads(archives[0].read_text(encoding="utf-8"))["production_date"], "2026-12-03")

    def test_new_pcb_runs_despite_old_recovery_and_reserved_mac(self):
        original = "1099999999999999"
        with TemporaryDirectory() as directory, patch(
                "src.main.SshClient") as ssh, patch("src.main.Bench") as factory:
            root = Path(directory)
            records = root / "records"
            records.mkdir()
            key = sha256(original.encode("utf-8")).hexdigest()
            (records / f"recovery-pcb-ssh-{key}.json").write_text(
                '{"adb_serial":"old-board"}', encoding="utf-8")
            (records / "TKG880_产测记录.pending.json").write_text(json.dumps({
                "adb_serial": "old-board", "gateway_id": self.gateway_id, "mac": "00:11:22:33:44:55",
                "year": 2026, "week": 49, "sequence": 1
            }), encoding="utf-8")
            bench = factory.return_value
            bench.owned = False
            bench.shell.side_effect = [json.dumps({"gateway_id": original}), "new-board"]
            bench.session.return_value = nullcontext()
            bench.ethernet.return_value = ("pass", {}, "")
            bench.schedule_frp_reload.return_value = "queued"
            profile = {"pcb_mqtt": {"password": "fixture"}}
            job = Job(root, root, None, profile, "pcb", ("00:11:22:33:44:55", date(2026, 12, 3)),
                      pcb_gateway_id=original, shell_endpoint=("127.0.0.1", 10022), selected_items=("eth",))
            job.run()
            new = bench.identity.call_args.args[0]
            self.assertEqual((new.mac, new.sequence), ("00:11:22:33:44:56", 2))
            result, = (records / new.gateway_id / "PCB").glob("*/summary.json")
            summary = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "所选项通过")
            self.assertEqual(summary["frp_switch"], "queued")
            self.assertLess(bench.method_calls.index(call.ethernet(require_peer=False)),
                            bench.method_calls.index(call.schedule_frp_reload(new.gateway_id)))
            ssh.return_value.connect.assert_called_once()
            self.assertEqual(job.prepare_identity("0880", "new-board")[0], new)
            self.assertEqual(job.prepare_identity("0880", "old-board")[0].gateway_id, self.gateway_id)

    def test_pcb_tunnel_uses_shell_link_and_keeps_connection_during_test(self):
        serial, original = "pcb-4g", "1099999999999999"
        with TemporaryDirectory() as directory, patch("src.main.discover_gateway") as discovery, patch(
                "src.main.SshClient") as ssh, patch("src.main.Bench") as factory:
            root = Path(directory)
            bench = factory.return_value
            bench.stage = "/fixture"
            bench.token = "a" * 32
            bench.shell.side_effect = [json.dumps({"gateway_id": original}), serial]
            class Session:
                def __enter__(self):
                    return None

                def __exit__(self, *_):
                    bench.cleanup_complete()

            bench.session.return_value = Session()
            bench.schedule_frp_reload.return_value = "queued"
            profile = {"network": {"ssh_port": 22}, "pcb_mqtt": {"password": "fixture"}}
            job = Job(root, root, None, profile, "pcb", ("00:11:22:33:44:55", date(2026, 12, 3)),
                      pcb_gateway_id=original, shell_endpoint=parse_shell_link("127.0.0.1:10027"))
            with patch.object(Job, "capture_pcb") as capture:
                job.run()
            discovery.assert_not_called()
            ssh.return_value.connect.assert_called_once_with("127.0.0.1", {"ssh_port": 10027})
            capture.assert_called_once()
            bench.stop.assert_not_called()
            bench.stop_tunnel_services.assert_called_once_with("/fixture")
            self.assertLess(bench.method_calls.index(call.cleanup_complete()),
                            bench.method_calls.index(call.schedule_frp_reload(self.gateway_id)))
            self.assertFalse(bench.identity.call_args.kwargs["apply_live_mac"])
            self.assertEqual(profile["network"]["ssh_port"], 22)
            archives = list((root / "records" / self.gateway_id / "PCB").glob("*/summary.json"))
            self.assertEqual(json.loads(archives[0].read_text(encoding="utf-8"))["gateway_port"], 10027)
        for invalid in ("127.0.0.1", "127.0.0.1:0", "127.0.0.1:65536", "http://127.0.0.1:18090/login"):
            with self.subTest(link=invalid), self.assertRaises(ValueError):
                parse_shell_link(invalid)

    def test_tunnel_recovery_uses_tunnel_aware_stop(self):
        bench = Mock()
        owner = "a" * 32
        bench.raw.side_effect = lambda command: Mock(ok=command in (
            f"test -f {LOCK}/services-touched", f"test -f {LOCK}/keep-tunnel", f"test -f {LOCK}/was-running"
        ) or command.startswith("! pidof "))
        Bench.recover(bench, owner)
        bench.stop.assert_not_called()
        bench.stop_tunnel_services.assert_called_once_with(f"/userdata/tkg880-factory-{owner}")
        bench.start.assert_called_once()

    def test_system_tests_use_stopped_gateway_and_local_programs(self):
        bench = Mock()
        bench.desense.return_value = ("pending", {})
        bench.acm.return_value = ("pending", {})
        job = Job(Path("."), Path("."), None, {}, "system", self.gateway_id)
        records = {}
        job.capture_system(bench, records)
        self.assertEqual(tuple(records), SYSTEM_ITEMS)
        self.assertEqual(bench.method_calls, [call.stop(), call.desense(), call.acm()])

    def test_system_runs_only_selected_item(self):
        for selected, unchecked in (("desense", "acm"), ("acm", "desense")):
            with self.subTest(selected=selected):
                bench = Mock()
                getattr(bench, selected).return_value = ("pass", {})
                job = Job(Path("."), Path("."), None, {}, "system", self.gateway_id,
                          selected_items=(selected,))
                records = {}
                job.capture_system(bench, records)
                self.assertEqual(records[selected]["state"], "pass")
                self.assertEqual(records[unchecked]["state"], "skipped")
                self.assertEqual(bench.method_calls, [call.stop(), getattr(call, selected)()])

    def test_assembled_gateway_test_uses_shell_link_and_preserves_frp(self):
        with TemporaryDirectory() as directory, patch("src.main.discover_gateway") as discovery, patch(
                "src.main.SshClient") as ssh, patch("src.main.Bench") as factory:
            root = Path(directory)
            bench = factory.return_value
            bench.stage = "/fixture"
            bench.owned = False
            bench.shell.return_value = json.dumps({"gateway_id": self.gateway_id})
            bench.session.return_value = nullcontext()
            bench.desense.return_value = ("pass", {})
            bench.acm.return_value = ("pass", {})
            profile = {"network": {"ssh_port": 22, "ssh_username": "root"}}
            Job(root, root, None, profile, "system", self.gateway_id, shell_endpoint=("127.0.0.1", 10024)).run()
            discovery.assert_not_called()
            ssh.return_value.connect.assert_called_once_with("127.0.0.1", {"ssh_port": 10024, "ssh_username": "root"})
            bench.stop.assert_not_called()
            bench.identity.assert_not_called()
            bench.schedule_frp_reload.assert_not_called()
            stop_index = bench.method_calls.index(call.stop_tunnel_services("/fixture"))
            self.assertEqual(bench.method_calls[stop_index + 1:stop_index + 3], [call.desense(), call.acm()])
            results = list((root / "records" / self.gateway_id).glob("*/**/summary.json"))
            self.assertEqual(len(results), 1)
            summary = json.loads(results[0].read_text(encoding="utf-8"))
            self.assertEqual((summary["status"], summary["gateway_port"]), ("PASS", 10024))

    def test_discovery_matches_gwid_and_uses_reply_source(self):
        actual = {"GatewayId": self.gateway_id, "SourceIP": "192.168.100.119",
                  "ReportedIP": "12.13.14.16"}
        other = {"GatewayId": "0011223344560880", "SourceIP": "192.168.100.120"}
        self.assertEqual(match_gateway([other, actual, actual], self.gateway_id), "192.168.100.119")
        with self.assertRaises(TestFailure):
            match_gateway([other], self.gateway_id)
        with self.assertRaises(TestFailure):
            match_gateway([actual, dict(actual, SourceIP="192.168.100.121")], self.gateway_id)
        self.assertEqual(normalize_gateway_id(" 00112233445a0880 "), "00112233445A0880")
        with self.assertRaises(ValueError):
            discovery_subnets(["192.168.0.0/16"])

    def test_system_rejects_wrong_ssh_identity_before_session(self):
        with TemporaryDirectory() as directory, patch(
                "src.main.discover_gateway", return_value="192.168.100.119"), patch(
                "src.main.AdbClient") as adb, patch("src.main.SshClient") as ssh, patch("src.main.Bench") as bench:
            root = Path(directory)
            outputs = []
            job = Job(root, root, None, {}, "system", self.gateway_id)
            job.update.connect(outputs.append)
            bench.return_value.shell.return_value = '{"gateway_id":"0011223344560880"}'
            job.run()
            adb.assert_not_called()
            bench.return_value.session.assert_not_called()
            ssh.return_value.close.assert_called_once()
            self.assertIn("GWID 回读不匹配", "\n".join(outputs))
            self.assertFalse((root / "records/recovery.json").exists())
            self.assertEqual(len(list((root / "records" / self.gateway_id / "整机").glob("*/run.log"))), 1)

    def test_offline_recovery_requires_supervisor_and_releases_lock(self):
        bench = Mock()
        bench.stage = "/unused"
        bench.gateway_ready.return_value = False
        bench.raw.side_effect = lambda command: Mock(
            ok=command.startswith("! pidof") or command in (
                f"test -f {LOCK}/services-touched", f"test -f {LOCK}/was-running",
                f"{SERVICE} status >/dev/null"))
        bench.wait_supervisor.side_effect = lambda: Bench.wait_supervisor(bench)
        bench.profile = {}
        Bench.recover(bench, "a" * 32)
        bench.start.assert_called_once()
        bench.emit.assert_any_call("守护服务已恢复，业务联网尚未就绪")
        self.assertTrue(any(f"rm -rf {LOCK}" in args[0]
                            for args, _ in bench.shell.call_args_list))

    def test_station_dialog_preserves_existing_profile_fields(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        template = json.loads((Path(__file__).resolve().parents[1] / "station.example.json")
                              .read_text(encoding="utf-8"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "station.json"
            dialog = StationDialog(path, {"operator_note": "legacy", "gateway_mqtt": {"mqtt_host": "broker"}},
                                   template)
            dialog.widgets["network.gateway_id"][0].setText(self.gateway_id)
            password = dialog.widgets["pcb_mqtt.password"][0]
            self.assertEqual(password.echoMode(), password.Password)
            password.setText(" fixture-only ")
            dialog.accept()
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["network"]["gateway_id"], self.gateway_id)
            self.assertEqual(saved["gateway_mqtt"]["mqtt_host"], "broker")
            self.assertEqual(saved["operator_note"], "legacy")
            self.assertEqual(saved["pcb_mqtt"]["password"], " fixture-only ")
            dialog.close()
            app.processEvents()
