"""Rewrite the flow-control variables of a kaapana-build ``.env`` file to the current names.

Usage: python -m build_cli.migrate_env [ENV_FILE] [--write]
"""

import argparse
import difflib
import re
import shutil
import sys
from pathlib import Path

TRUE_VALUES = {"1", "true", "t", "yes", "y", "on"}
FALSE_VALUES = {"0", "false", "f", "no", "n", "off"}

LINE = re.compile(r"^(?P<indent>\s*)(?P<export>export\s+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<value>.*?)\s*$")

# Take precedence over RENAMES when both set the same variable.
MODES = {
    "BUILD_ONLY": {True: [("PUSH", "false")], False: []},
    "ONLY_CHARTS": {True: [("BUILD_CONTAINERS", "false")], False: []},
    "LINT_ONLY": {
        True: [
            ("LINT_CHARTS_STRICT", "true"),
            ("PACKAGE_CHARTS", "false"),
            ("BUILD_CONTAINERS", "false"),
            ("PUSH", "false"),
        ],
        False: [],
    },
    "SCAN_ONLY": {
        True: [
            ("LINT_CHARTS", "false"),
            ("PACKAGE_CHARTS", "false"),
            ("BUILD_CONTAINERS", "false"),
            ("PUSH", "false"),
        ],
        False: [],
    },
}
RENAMES = {
    "ENABLE_LINTING": {True: [("LINT_CHARTS", "true")], False: [("LINT_CHARTS", "false")]},
    "NO_LOGIN": {True: [("REGISTRY_LOGIN", "false")], False: [("REGISTRY_LOGIN", "true")]},
    "SKIP_PLATFORM_IMAGES_TARBALL": {
        True: [("EXPORT_PLATFORM_IMAGES_TARBALL", "false")],
        False: [("EXPORT_PLATFORM_IMAGES_TARBALL", "true")],
    },
}
OLD_NAMES = {*MODES, *RENAMES}


def parse_bool(value: str) -> bool | None:
    text = re.sub(r"\s+#.*$", "", value).strip().strip("\"'").lower()
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    return None


def migrate(text: str) -> tuple[str, list[str]]:
    """Return the rewritten text and a report line for everything that needs a look."""
    lines = text.splitlines()
    matches = [LINE.match(line) for line in lines]
    report: list[str] = []
    contributions: dict[int, list[tuple[str, str]]] = {}
    settings: dict[str, str] = {}
    origin: dict[str, str] = {}

    for table in (MODES, RENAMES):
        for index, match in enumerate(matches):
            if not match or match["key"] not in table:
                continue
            flag = parse_bool(match["value"])
            if flag is None:
                report.append(f"line {index + 1}: {match['key']} has the value {match['value']!r}, not migrated")
                continue
            for key, value in table[match["key"]][flag]:
                if key in settings and settings[key] != value:
                    report.append(
                        f"line {index + 1}: {match['key']} would set {key}={value}, "
                        f"but {origin[key]} already sets {key}={settings[key]}"
                    )
                    continue
                settings[key] = value
                origin.setdefault(key, match["key"])
                contributions.setdefault(index, []).append((key, value))

    existing_lint_charts = next((parse_bool(m["value"]) for m in matches if m and m["key"] == "LINT_CHARTS"), None)
    if settings.get("LINT_CHARTS") == "false" or existing_lint_charts is False:
        if settings.pop("LINT_CHARTS_STRICT", None) and existing_lint_charts is False:
            report.append(
                f"{origin['LINT_CHARTS_STRICT']} would set LINT_CHARTS_STRICT=true, "
                "but LINT_CHARTS=false is already set, not migrated"
            )

    present = {match["key"] for match in matches if match}
    emitted: set[str] = set()
    out: list[str] = []
    for index, line in enumerate(lines):
        match = matches[index]
        if not match or match["key"] not in OLD_NAMES or parse_bool(match["value"]) is None:
            out.append(line)
            continue
        for key, value in contributions.get(index, []):
            if settings.get(key) != value or key in emitted:
                continue
            emitted.add(key)
            if key in present:
                report.append(f"line {index + 1}: {key} is already set in the file, not overwritten")
                continue
            out.append(f"{match['indent']}{match['export'] or ''}{key}={value}")
    eol = "\r\n" if "\r\n" in text else "\n"
    return "".join(f"{line}{eol}" for line in out) if text.endswith("\n") else eol.join(out), report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m build_cli.migrate_env",
        description="Rewrite the removed flow-control variables of a kaapana-build .env file to the new names.",
    )
    parser.add_argument("env_file", nargs="?", type=Path, default=Path(".env"), help="file to migrate, default: ./.env")
    parser.add_argument("--write", action="store_true", help="write the file and keep the old one as <file>.bak")
    args = parser.parse_args(argv)

    if not args.env_file.is_file():
        print(f"{args.env_file} does not exist.", file=sys.stderr)
        return 1

    old = args.env_file.read_text()
    new, report = migrate(old)
    for line in report:
        print(f"note: {line}")

    if new == old:
        print(f"{args.env_file}: nothing to migrate.")
        return 0

    sys.stdout.writelines(
        difflib.unified_diff(
            old.splitlines(keepends=True), new.splitlines(keepends=True), str(args.env_file), "migrated"
        )
    )
    if not args.write:
        print("\nDry run, nothing written. Run again with --write to apply.")
        return 0

    backup = args.env_file.with_name(args.env_file.name + ".bak")
    if backup.exists():
        print(f"{backup} already exists, move it away first.", file=sys.stderr)
        return 1
    shutil.copy2(args.env_file, backup)
    args.env_file.write_text(new)
    print(f"\nWritten. The old file is {backup}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
