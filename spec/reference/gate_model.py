"""Reference rules for gate reports (spec/schemas/gate_report.v0).

The JSON schema checks the shape of a report. These rules check what the
schema cannot express. The Rust gate checker must give the same results.
"""


def gate_passed(report):
    """Return True only if the gate has at least one check and all checks pass."""
    checks = report.get("checks", [])
    return bool(checks) and all(check["passed"] for check in checks)


def consistency_errors(report):
    """Return a list of rule violations. An empty list means the report is consistent."""
    out = []
    if report["passed"] != gate_passed(report):
        out.append("passed does not agree with the checks")
    if report["base_sha"] == report["head_sha"] and report["gate"] in ("G4", "G5", "G6"):
        out.append(f"{report['gate']} needs a head commit that is not the base commit")
    names = [check["name"] for check in report.get("checks", [])]
    if len(names) != len(set(names)):
        out.append("check names are not unique")
    return out
