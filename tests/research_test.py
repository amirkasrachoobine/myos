#!/usr/bin/env python3
"""Boot a disposable MyOS VM and save a research verification report."""

import base64
import json
import os
from pathlib import Path

from boot_test import ROOT, boot, login, power_off


def main():
    out = Path(os.environ.get("O", ROOT / "output")).resolve()
    out.mkdir(parents=True, exist_ok=True)
    serial = out / "research-test-console.log"
    result = {"passed": False, "checks": []}

    def body(console, proc, failures):
        nonlocal result
        login(console, 180)
        console.send("myos-research verify --serial")
        console.expect("MYOS_RESEARCH_REPORT_BEGIN", 240)
        encoded = console.expect("MYOS_RESEARCH_REPORT_END", 10).strip()
        try:
            result = json.loads(base64.b64decode(encoded, validate=True))
        except (ValueError, TypeError) as error:
            raise RuntimeError(f"Invalid research verification report: {error}") from error
        console.expect("# ", 15)
        power_off(console, proc, failures)

    failures = boot({"O": str(out), "GUI": "0", "DISK": "", "EXTRA_DISK": "", "SMP": "2"},
                    serial, body, qemu_args=("-snapshot",))
    result["passed"] = result["passed"] and not failures
    result["vm_errors"] = failures
    (out / "research-report.json").write_text(json.dumps(result, indent=2) + "\n")
    rows = ["# MyOS research verification", "", f"Overall **{'PASS' if result['passed'] else 'FAIL'}**",
            "", "CPU and memory tests use a 0% threshold to exercise policy activation.", ""]
    for check in result["checks"]:
        status = "PASS" if check["passed"] else "FAIL"
        rows.extend([f"## {check['check']} ({status})", "", "```json",
                     json.dumps(check.get("evidence", {"error": check.get("error")}), indent=2),
                     "```", ""])
    rows.extend(f"- VM error: {error}" for error in failures)
    report = out / "research-report.md"
    report.write_text("\n".join(rows) + "\n")
    print(f"Research report: {report}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
