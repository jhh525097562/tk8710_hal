from pathlib import Path

root = Path(SPECPATH)
icon = root / "assets" / "tkg880.ico"
resources = [
    (str(root / "station.example.json"), "."),
    (str(icon), "assets"),
    (str(root / "scripts" / "tlg_config.sh"), "scripts"),
    (str(root / "scripts" / "tlg_factory_test.sh"), "scripts"),
    (str(root / "scripts" / "discover_gateway.ps1"), "scripts"),
    (str(root / "scripts" / "stop_tunnel_services.sh"), "scripts"),
    (str(root / "scripts" / "switch_frp_gwid.sh"), "scripts"),
    (str(root / "bin" / "factory_io"), "bin"),
    (str(root / "bin" / "factory_acm"), "bin"),
    (str(root / "bin" / "factory_desense"), "bin"),
    (str(root / "bin" / "factory_irq_reset"), "bin"),
    (str(root / "bin" / "factory_pps_sync"), "bin"),
    (str(root / "bin" / "pps_counter"), "bin"),
]
adb = [(str(root / "adb" / filename), "adb")
       for filename in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll")]

analysis = Analysis([str(root / "main.py")], pathex=[str(root)], binaries=adb, datas=resources)
pyz = PYZ(analysis.pure)
exe = EXE(pyz, analysis.scripts, analysis.binaries, analysis.datas, [],
          name="TKG880_FactoryTool", icon=str(icon), console=False, upx=False)
