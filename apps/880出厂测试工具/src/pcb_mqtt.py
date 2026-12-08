DEFAULT_PCB_MQTT = {"mqtt_host": "1.13.182.70", "mqtt_port": 41986, "username": "gsgw01", "password": ""}


def pcb_mqtt_settings(profile):
    settings = profile.get("pcb_mqtt", {})
    if not isinstance(settings, dict):
        raise ValueError("PCB MQTT 配置须为对象")
    values = {key: settings.get(key, default) for key, default in DEFAULT_PCB_MQTT.items()}
    for key, label, max_bytes in (("mqtt_host", "MQTT 地址", 255), ("username", "MQTT 账号", 127),
                                  ("password", "MQTT 密码", 127)):
        value = values[key]
        if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
            raise ValueError(f"请填写有效的 {label}")
        if key != "password":
            value = value.strip()
        if len(value.encode("utf-8")) > max_bytes:
            raise ValueError(f"{label}长度超出板端限制")
        values[key] = value
    port = values["mqtt_port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("MQTT 端口须为 1 至 65535 的整数")
    return values
