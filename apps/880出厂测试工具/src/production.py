from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re


MAC_RE = re.compile(r"[0-9A-Fa-f]{12}|(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}")
MAX_SEQUENCE = 0xFFF
DEFAULT_GATEWAY_ID_SUFFIX = "0880"


@dataclass(frozen=True)
class ProductionCode:
    gateway_id: str
    mac: str
    year: int
    week: int
    sequence: int


def iso_week(production_date: date) -> int:
    iso_calendar = production_date.isocalendar()
    return iso_calendar.week if hasattr(iso_calendar, "week") else iso_calendar[1]


def format_sequence(sequence: int) -> str:
    if sequence < 1 or sequence > MAX_SEQUENCE:
        raise ValueError("生成序号必须在001到FFF之间")
    return f"{sequence:03X}"


def normalize_mac(mac: str) -> str:
    value = mac.strip().upper()
    if not MAC_RE.fullmatch(value):
        raise ValueError("MAC 地址须为 12 位十六进制数字，例如 00:11:22:33:44:55")
    digits = value.replace(":", "")
    return ":".join(digits[index:index + 2] for index in range(0, 12, 2))


def increment_mac(mac: str) -> str:
    raw = normalize_mac(mac).replace(":", "")
    value = int(raw, 16)
    if value >= 0xFFFFFFFFFFFF:
        raise ValueError("MAC地址已达到最大值")
    next_raw = f"{value + 1:012X}"
    return ":".join(next_raw[index:index + 2] for index in range(0, 12, 2))


def normalize_gateway_id_suffix(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Fa-f]{4}", value.strip()):
        raise ValueError("GWID 后缀必须为 4 位十六进制字符串，例如 0880")
    return value.strip().upper()


def generate_gateway_id(mac: str, production_date: date, sequence: int,
                        suffix: str = DEFAULT_GATEWAY_ID_SUFFIX) -> str:
    return generate_gateway_id_from_year_week(mac, production_date.year, iso_week(production_date), sequence, suffix)


def generate_gateway_id_from_year_week(mac: str, year: int, week: int, sequence: int,
                                      suffix: str = DEFAULT_GATEWAY_ID_SUFFIX) -> str:
    if year < 2000 or year > 2099:
        raise ValueError("年份必须为2000到2099")
    if week < 1 or week > 53:
        raise ValueError("周必须为1到53")
    normalized_mac = normalize_mac(mac)
    return normalized_mac.replace(":", "") + normalize_gateway_id_suffix(suffix)


def build_production_code(mac: str, production_date: date, sequence: int,
                          suffix: str = DEFAULT_GATEWAY_ID_SUFFIX) -> ProductionCode:
    return build_production_code_from_year_week(mac, production_date.year, iso_week(production_date), sequence, suffix)


def build_production_code_from_year_week(mac: str, year: int, week: int, sequence: int,
                                        suffix: str = DEFAULT_GATEWAY_ID_SUFFIX) -> ProductionCode:
    normalized_mac = normalize_mac(mac)
    return ProductionCode(
        gateway_id=generate_gateway_id_from_year_week(normalized_mac, year, week, sequence, suffix),
        mac=normalized_mac,
        year=year,
        week=week,
        sequence=sequence,
    )
