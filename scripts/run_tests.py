"""Single entry point to run Bullward backend tests with branch coverage and target checks.

Usage:
    python3 -m scripts.run_tests [runner flags] [-- pytest args...]

Reads per-module branch-coverage thresholds from ``.coveragerc`` (``[bullward:targets]``),
writes ``.coverage``, HTML, XML, and JSON reports outside the repository tree in a temp
directory, prints a concise target coverage table, and fails if any target module falls
below its configured threshold.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


REPO_ROOT = Path(__file__).resolve().parents[1]
COVERAGERC = REPO_ROOT / ".coveragerc"
DEFAULT_REPORT_DIR = Path(tempfile.gettempdir()) / "bullward-coverage"


def load_targets(config_path: Path = COVERAGERC) -> dict[str, float]:
    """Read target module -> minimum branch-coverage percentage from .coveragerc."""
    parser = configparser.ConfigParser()
    parser.optionxform = str  # preserve case in file paths
    parser.read(config_path, encoding="utf-8")
    if not parser.has_section("bullward:targets"):
        raise RuntimeError(f"Missing [bullward:targets] section in {config_path}")
    return {
        module.strip(): float(threshold)
        for module, threshold in parser.items("bullward:targets")
    }


def build_env(report_dir: Path) -> dict[str, str]:
    """Build subprocess environment with repo root on PYTHONPATH and out-of-tree COVERAGE_FILE."""
    env = os.environ.copy()
    entries: list[str] = [str(REPO_ROOT)]
    local_python = REPO_ROOT / ".bullward-local" / "python"
    if local_python.is_dir():
        entries.append(str(local_python))
    existing = env.get("PYTHONPATH", "")
    if existing:
        entries.extend(part for part in existing.split(os.pathsep) if part)
    # Deduplicate while preserving order.
    deduped = list(dict.fromkeys(entries))
    env["PYTHONPATH"] = os.pathsep.join(deduped)
    env["COVERAGE_FILE"] = str(report_dir / ".coverage")
    return env


def format_target_table(
    coverage_data: dict,
    targets: dict[str, float],
) -> tuple[str, list[str]]:
    """Format the per-module coverage table and return (table_text, failing_modules)."""
    files = coverage_data.get("files", {})
    normalized_files: dict[str, dict] = {}
    for raw_path, payload in files.items():
        key = Path(raw_path).as_posix()
        normalized_files[key] = payload

    lines = [
        "",
        "Target Module Branch Coverage",
        f"{'Module':<30} {'Stmts':>6} {'Miss':>6} {'Branch':>7} {'BrPart':>7} {'Cover':>7} {'Min':>6}  Status",
        "-" * 82,
    ]
    failures: list[str] = []

    for module, minimum in targets.items():
        entry = normalized_files.get(module)
        if entry is None:
            # Match by suffix in case coverage recorded an absolute path.
            for key, payload in normalized_files.items():
                if key.endswith("/" + module) or key == module:
                    entry = payload
                    break
        if entry is None:
            lines.append(f"{module:<30} {'-':>6} {'-':>6} {'-':>7} {'-':>7} {'0.0%':>7} {minimum:>5.1f}%  MISSING")
            failures.append(f"{module}: missing from coverage data (required >= {minimum:.1f}%)")
            continue

        summary = entry.get("summary", {})
        stmts = int(summary.get("num_statements", 0))
        miss = int(summary.get("missing_lines", 0))
        branches = int(summary.get("num_branches", 0))
        br_part = int(summary.get("num_partial_branches", 0))
        pct = float(summary.get("percent_covered", 0.0))
        passed = pct + 1e-9 >= minimum
        status = "PASS" if passed else "FAIL"
        if not passed:
            failures.append(f"{module}: {pct:.1f}% < {minimum:.1f}%")
        lines.append(
            f"{module:<30} {stmts:>6} {miss:>6} {branches:>7} {br_part:>7} {pct:>6.1f}% {minimum:>5.1f}%  {status}"
        )

    totals = coverage_data.get("totals", {})
    t_stmts = int(totals.get("num_statements", 0))
    t_miss = int(totals.get("missing_lines", 0))
    t_branches = int(totals.get("num_branches", 0))
    t_br_part = int(totals.get("num_partial_branches", 0))
    t_pct = float(totals.get("percent_covered", 0.0))
    lines.append("-" * 82)
    lines.append(
        f"{'Backend total':<30} {t_stmts:>6} {t_miss:>6} {t_branches:>7} {t_br_part:>7} {t_pct:>6.1f}%"
    )
    return "\n".join(lines), failures


def parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        prog="python3 -m scripts.run_tests",
        description="Run Bullward backend pytest suite with branch coverage and target enforcement.",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=Path(os.environ.get("BULLWARD_COVERAGE_DIR", str(DEFAULT_REPORT_DIR))),
        help="Directory outside the repo for .coverage, HTML, XML, and JSON reports.",
    )
    parser.add_argument(
        "--no-enforce",
        action="store_true",
        default=False,
        help="Print the coverage table without failing on target thresholds (useful with -k/-m).",
    )
    parser.add_argument(
        "--no-html",
        action="store_true",
        default=False,
        help="Skip HTML report generation for slightly faster runs.",
    )
    parser.add_argument(
        "--no-xml",
        action="store_true",
        default=False,
        help="Skip XML report generation.",
    )
    return parser.parse_known_args(argv)


def main(argv: list[str] | None = None) -> int:
    args, pytest_args = parse_args(sys.argv[1:] if argv is None else argv)
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]

    report_dir = args.report_dir.resolve()
    try:
        if report_dir.is_relative_to(REPO_ROOT.resolve()):
            print(
                f"Warning: --report-dir {report_dir} is inside the repository tree; "
                "prefer a temp directory so coverage artifacts are never committed.",
                file=sys.stderr,
            )
    except ValueError:
        pass
    report_dir.mkdir(parents=True, exist_ok=True)

    json_path = report_dir / "coverage.json"
    html_dir = report_dir / "html"
    xml_path = report_dir / "coverage.xml"

    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "--cov=backend",
        f"--cov-config={COVERAGERC}",
        "--cov-branch",
        f"--cov-report=json:{json_path}",
    ]
    if not args.no_html:
        cmd.append(f"--cov-report=html:{html_dir}")
    if not args.no_xml:
        cmd.append(f"--cov-report=xml:{xml_path}")
    if not pytest_args:
        cmd.append("-q")
    else:
        cmd.extend(pytest_args)

    completed = subprocess.run(cmd, cwd=REPO_ROOT, env=build_env(report_dir))
    if completed.returncode != 0:
        return completed.returncode

    if not json_path.exists():
        print(f"Coverage JSON report was not created at {json_path}.", file=sys.stderr)
        return 2

    targets = load_targets(COVERAGERC)
    coverage_data = json.loads(json_path.read_text(encoding="utf-8"))
    table, failures = format_target_table(coverage_data, targets)
    print(table)
    print("\nCoverage reports (outside repo):")
    if not args.no_html:
        print(f"  HTML: {html_dir / 'index.html'}")
    if not args.no_xml:
        print(f"  XML:  {xml_path}")
    print(f"  JSON: {json_path}")

    if failures and not args.no_enforce:
        print("\nCoverage target check FAILED:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
