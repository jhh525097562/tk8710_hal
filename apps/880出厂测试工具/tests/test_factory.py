import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from src.adb_client import CommandResult
from src.bench import Bench, irq_reset_result, pps_sync_result
from src.main import Job, next_code, reserve, store_record
from src.measurements import TestFailure, acm_summary, desense_verdict, gps_summary, sweep_points, sweep_summary
from src.pcb_mqtt import pcb_mqtt_settings
from src.xlsx_records import HEADERS, ProductionRecord, _write_workbook, read_rows


class FactoryTests(unittest.TestCase):
    def test_ethernet_interface_check_accepts_unplugged_port(self):
        bench = Mock()
        empty = CommandResult(0, "", "")
        bench.raw.side_effect = [
            CommandResult(0, "down\n10:99:99:99:99:99", ""),
            CommandResult(1, "0", "speed not available"), empty, empty,
        ]
        state, values, _ = Bench.ethernet(bench, require_peer=False)
        self.assertEqual(state, "pass")
        self.assertEqual(values["operstate"], "down")
        self.assertEqual(bench.raw.call_count, 4)
        bench.raw.side_effect = [CommandResult(0, "0\n10\nhalf", ""), empty, empty]
        self.assertEqual(Bench.ethernet(bench)[0], "fail")
        bench.raw.side_effect = [CommandResult(1, "", "No such device"), empty, empty, empty]
        self.assertEqual(Bench.ethernet(bench, require_peer=False)[0], "fail")

    def test_rf_eeprom_records_bytes_and_per_channel_result(self):
        bench = Mock(profile={"i2c_bus": 2})
        valid = CommandResult(0, "0x00 0xe0 0x06 0x28 0x05", "")
        bench.raw.side_effect = [valid] * 7 + [CommandResult(1, "", "I2C read failed")]
        state, rows, _ = Bench.eeprom(bench)
        self.assertEqual(state, "fail")
        self.assertEqual(rows["0x50"]["raw"], "052806E0")
        filename, log = bench.save.call_args.args
        self.assertEqual(filename, "rf-eeprom.log")
        self.assertIn("word=0x052806E0 I=0x0528 Q=0x06E0 PASS", log)
        self.assertIn("0x57 (exit 1)", log)
        self.assertIn("I2C read failed", log)

    def test_pcb_mqtt_updates_runtime_json_and_keeps_identity(self):
        import json
        original = {"gateway_id": "0011223344550880", "pub_topic": "tkg0011223344550880/msg/up",
                    "sub_topic": "tkg0011223344550880/msg/down", "qos": 1, "mqtt_port": 1883}
        mqtt = pcb_mqtt_settings({"pcb_mqtt": {"password": 'fixture"\\secret'}})
        updated = dict(original, **mqtt)
        bench = Mock(stage="/fixture")
        bench.shell.side_effect = [json.dumps(original), "", json.dumps(updated), ""]
        def examine_upload(local, remote):
            self.assertEqual(remote, "/fixture/mqtt-config.json")
            self.assertEqual(json.loads(local.read_text(encoding="utf-8")), updated)
        bench.push.side_effect = examine_upload
        Bench.write_pcb_mqtt(bench, mqtt)
        self.assertIn("/etc/config.json", bench.shell.call_args_list[1].args[0])
        self.assertNotIn("/oem/config.json", str(bench.shell.call_args_list))
        self.assertNotIn("secret", str(bench.mock_calls))
        bench.shell.side_effect = [json.dumps(original), "", json.dumps(original)]
        with self.assertRaisesRegex(TestFailure, "回读不一致"):
            Bench.write_pcb_mqtt(bench, mqtt)

    def test_pcb_mqtt_rejects_blank_password_and_invalid_port(self):
        with self.assertRaisesRegex(ValueError, "MQTT 密码"):
            pcb_mqtt_settings({})
        with self.assertRaisesRegex(ValueError, "MQTT 端口"):
            pcb_mqtt_settings({"pcb_mqtt": {"password": "fixture", "mqtt_port": 65536}})

    def test_pps_sync_requires_calculated_period_and_verified_restore(self):
        config = "PPS_CONFIG frame_us=500000 frames=2 period_s=1 calculated_s0_us=36340 measured_s0_us=36340 measured_frame_us=500000"
        samples = [f"PPS_SAMPLE edge={i} edge_us={i * 1000000} start_us={i * 1000000 - 200} "
                   "phase_us=200 period_error_us=0" for i in range(1, 7)]
        summary = "PPS_RESULT edges=6 max_phase_us=200 max_period_error_us=0 tolerance_us=5000"
        restored = "PPS_RESTORED period_s=1 output=0"
        output = "\n".join((config, "PPS_QUIET gpio=0 s0=0", *samples, summary, restored, "PPS_SELFTEST_END status=0"))
        self.assertEqual(pps_sync_result(output, 0)[0], "pass")
        self.assertEqual(pps_sync_result(output.replace("frames=2", "frames=3"), 0)[0], "fail")
        self.assertEqual(pps_sync_result(output.replace("phase_us=200", "phase_us=5100"), 0)[0], "fail")
        self.assertEqual(pps_sync_result(output.replace(restored, ""), 0)[0], "fail")
        self.assertEqual(pps_sync_result(output, 124)[0], "fail")

    def test_irq_reset_requires_real_counts_and_reset_readback(self):
        before = "IRQ_RESULT phase=before gpio=12 s0=6 s2=6 window_ms=1500 passed=1"
        after = "IRQ_RESULT phase=after gpio=12 s0=6 s2=6 window_ms=1500 passed=1"
        reset = "RESET_RESULT address=0xc020 baseline=f6097e0f marker=f6097eaa readback=f6097e0f passed=1"
        output = "\n".join((before, reset, after, "SELFTEST_END status=0"))
        self.assertEqual(irq_reset_result(output, 0)["tk8710_irq"][0], "pass")
        self.assertEqual(irq_reset_result(output, 0)["tk8710_reset"][0], "pass")
        failed_irq = output.replace(after, after.replace("s2=6", "s2=0")).replace("status=0", "status=1")
        results = irq_reset_result(failed_irq, 1)
        self.assertEqual(results["tk8710_irq"][0], "fail")
        self.assertEqual(results["tk8710_reset"][0], "pass")
        failed_reset = output.replace(reset, reset.replace("readback=f6097e0f", "readback=f6097eaa"))
        self.assertEqual(irq_reset_result(failed_reset, 0)["tk8710_reset"][0], "fail")
        self.assertTrue(all(result[0] == "fail" for result in irq_reset_result(output, 124).values()))
        self.assertEqual(irq_reset_result(before + "\nSELFTEST_END status=0", 0,
                                          ("tk8710_irq",))["tk8710_irq"][0], "pass")
        self.assertEqual(irq_reset_result(reset + "\nSELFTEST_END status=0", 0,
                                          ("tk8710_reset",))["tk8710_reset"][0], "pass")

    def test_pcb_selected_items_run_independently(self):
        for item in ("gps", "tk8710_pps", "tk8710_irq", "tk8710_reset"):
            with self.subTest(item=item):
                job = Job(Path("."), Path("."), None, {}, "pcb", selected_items=(item,))
                bench = Mock()
                records = {}
                bench.gps.return_value = ("pass", {})
                bench.pps_sync.return_value = ("pass", {})
                bench.irq_reset.return_value = {item: ("pass", {}, "")}
                job.capture_pcb(bench, records)
                self.assertEqual([key for key, result in records.items() if result["state"] == "pass"], [item])
                self.assertEqual(len(bench.method_calls), 2 if item == "gps" else 1)
                if item in ("tk8710_irq", "tk8710_reset"):
                    bench.irq_reset.assert_called_once_with((item,))

        job = Job(Path("."), Path("."), None, {}, "pcb", selected_items=("gps", "tk8710_pps"))
        bench.gps.return_value = ("fail", {})
        job.capture_pcb(bench, records)
        bench.pps_sync.assert_not_called()
        self.assertEqual(records["tk8710_pps"]["state"], "skipped")

    def test_gps_requires_ten_valid_samples(self):
        version = "GPS OK APP_VER=V1.1 BOOT_VER=V1.0\n"
        reply = "GPS OK STATUS SATS=8 SNR=32\n"
        self.assertEqual(gps_summary(version + reply * 10)["snr_mean"], 32)
        with self.assertRaises(TestFailure):
            gps_summary(version + reply * 9)
        with self.assertRaises(TestFailure):
            gps_summary(version + reply * 9 + "GPS OK STATUS SATS=8 SNR=?\n")

    def test_sweep_worst_point_and_missing_channel(self):
        lines = ["470000000", *["-167.00"] * 8, "470500000", *["-165.50"] * 8]
        sweeps = sweep_points("\n".join(lines), 470000000, 470500000, 500000)
        self.assertEqual(sweep_summary([sweeps, sweeps], 470000000, 500000)["frequency_hz"], 470500000)
        with self.assertRaises(TestFailure):
            sweep_points("\n".join(lines[:-1]), 470000000, 470500000, 500000)

    def test_desense_masks_three_bins_and_checks_worst_channel_mean(self):
        first = [[-170] * 8, [-130] * 8, [-120] * 8, [-130] * 8, [-170] * 8]
        second = [row.copy() for row in first]
        second[0][2] = -150
        summary = sweep_summary([first, second], 479000000, 500000)
        self.assertEqual(summary["excluded_hz"], [479500000, 480000000, 480500000])
        self.assertEqual(summary["points"][2][0], -120)
        self.assertEqual(summary["worst_dbm_hz"], -160)
        self.assertEqual(summary["worst_mean_dbm_hz"], -165)
        self.assertEqual(summary["mean_antenna"], 3)
        self.assertEqual(desense_verdict(summary, {"max_dbm_hz": -160}), "pending")
        self.assertEqual(desense_verdict(summary, {"max_mean_dbm_hz": -166}), "fail")
        self.assertEqual(desense_verdict(summary, {"max_dbm_hz": -160, "max_mean_dbm_hz": -165}), "pass")
        self.assertEqual(desense_verdict(summary, {"max_dbm_hz": -161, "max_mean_dbm_hz": -165}), "fail")

    def test_acm_collection_and_variance_are_independent(self):
        freq = 490000000
        header = f"ACM_INIT freq_hz={freq} status=ok"
        end = f"ACM_END freq_hz={freq} valid=100 status=0"
        reads = [f"ACM_RF channel={i} requested_hz={freq} applied_hz={freq}.000 word=f50000"
                 for i in range(8)]
        steps = [f"ACM_PERIODIC freq_hz={freq} valid={i} s2={i * 10}" for i in range(1, 101)]
        stdout = "\n".join([header, *reads, *steps, end])
        factor = "=== 2026-12-02 12:00:00 | PERIODIC ===\n" + "".join(
            f"通道[{i}]: I_factor=0x08000, Q_factor=0x00000\n" for i in range(8))
        init_factors = factor.replace("| PERIODIC ===", "| INIT seq=1 retry=1/3 sample=1 count=20 snr=24 ===")
        init_factors = init_factors.replace("0x08000", "0x1ffff")
        measurement = acm_summary(init_factors + factor * 100, stdout, freq)
        self.assertEqual(measurement["valid"], 100)
        self.assertEqual(measurement["iq_samples"][0][0], [1, 0])
        self.assertEqual(measurement["iq_variance"][0], {"i": 0, "q": 0})
        truncated = factor * 33 + factor[:220]
        measurement = acm_summary(truncated, "\n".join([steps[-1], end]), freq)
        self.assertEqual(measurement["valid"], 100)
        self.assertEqual(len(measurement["iq_samples"]), 33)
        self.assertEqual(measurement["iq_variance"], [])
        measurement = acm_summary(factor * 100, steps[-1], freq)
        self.assertEqual(measurement["iq_variance"][0], {"i": 0, "q": 0})
        self.assertEqual(acm_summary(factor * 100, "", freq)["valid"], 100)
        with self.assertRaises(TestFailure):
            acm_summary(factor * 99, steps[-2], freq)

    def test_record_commit_and_reservation(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbook = Path(temporary) / "records.xlsx"
            reservation = workbook.with_suffix(".pending.json")
            code = next_code(workbook, "00:01:02:03:04:05", 2026, 49)
            reserve(reservation, code, "adb-1")
            reserve(reservation, code, "adb-1")
            store_record(workbook, ProductionRecord("now", code.gateway_id, code.mac,
                                                    2026, 49, code.sequence, "adb-1"))
            _write_workbook(workbook, [row[:-1] for row in read_rows(workbook)])
            next_device = next_code(workbook, "00:01:02:03:04:05", 2026, 49)
            self.assertEqual(next_device.gateway_id, "0001020304060880")
            self.assertEqual(next_device.sequence, 2)
            store_record(workbook, ProductionRecord("now", next_device.gateway_id, next_device.mac,
                                                    2026, 49, 2, "adb-2", production_date="2026-12-03"))
            headers, old_row, new_row = read_rows(workbook)
            self.assertEqual(headers, HEADERS)
            self.assertEqual(old_row[-1], "")
            self.assertEqual(new_row[-1], "2026-12-03")

    def test_gateway_id_suffix_and_pending_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbook = Path(temporary) / "records.xlsx"
            reservation = workbook.with_suffix(".pending.json")
            parameters = (workbook, "00:11:22:33:44:55", 2026, 49)
            old_code = next_code(*parameters, suffix="4000")
            reserve(reservation, old_code, "original-board")
            default_code = next_code(*parameters)
            self.assertEqual(default_code.gateway_id, "0011223344550880")
            reserve(reservation, default_code, "original-board")
            self.assertEqual(json.loads(reservation.read_text(encoding="utf-8"))["gateway_id"],
                             default_code.gateway_id)
            self.assertEqual(next_code(*parameters, suffix="a0b1").gateway_id, "001122334455A0B1")
            for invalid in ("880", "0088x", "08G0", 880):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    next_code(*parameters, suffix=invalid)
