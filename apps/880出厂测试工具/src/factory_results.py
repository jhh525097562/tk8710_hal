from __future__ import annotations

from dataclasses import dataclass, field
import re


PASS_RE = re.compile(r"^\[PASS\]\s+(?P<module>\S+)")
FAIL_RE = re.compile(r"^\[FAIL\]\s+(?P<module>\S+)(?:\s+(?P<reason>.*))?$")
DATA_RE = re.compile(r"^\[DATA\]\s+(?P<key>[A-Za-z0-9_]+)=(?P<value>.*)$")


@dataclass(frozen=True)
class FactoryTestResult:
    module_results: dict[str, str] = field(default_factory=dict)
    fail_reasons: dict[str, str] = field(default_factory=dict)
    data: dict[str, str] = field(default_factory=dict)

    @property
    def saw_factory_result(self) -> bool:
        return "factory_test" in self.module_results

    @property
    def overall_pass(self) -> bool:
        return self.module_results.get("factory_test") == "pass"


def parse_factory_output(output: str) -> FactoryTestResult:
    module_results: dict[str, str] = {}
    fail_reasons: dict[str, str] = {}
    data: dict[str, str] = {}

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        data_match = DATA_RE.match(line)
        if data_match:
            data[data_match.group("key")] = data_match.group("value").strip()
            continue

        pass_match = PASS_RE.match(line)
        if pass_match:
            module_results[pass_match.group("module")] = "pass"
            continue

        fail_match = FAIL_RE.match(line)
        if fail_match:
            module = fail_match.group("module")
            module_results[module] = "fail"
            fail_reasons[module] = (fail_match.group("reason") or "").strip()

    return FactoryTestResult(
        module_results=module_results,
        fail_reasons=fail_reasons,
        data=data,
    )
