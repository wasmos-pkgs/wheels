#!/usr/bin/env python3
"""Plan parallel GitHub Actions build batches from `wheels.toml` across Python versions."""

from __future__ import annotations

import argparse
import json
import pathlib
import tomllib


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=pathlib.Path, default=pathlib.Path("wheels.toml"))
    parser.add_argument("--packages", default="all", help="Comma-separated wheel names or 'all'")
    parser.add_argument("--python-versions", default="3.12,3.13,3.14", help="Comma-separated Python minor versions")
    parser.add_argument("--batch-size", type=int, default=6)
    args = parser.parse_args()

    doc = tomllib.loads(args.manifest.read_text(encoding="utf-8"))
    all_wheels = [w["name"] for w in doc.get("wheel", [])]
    if args.packages.strip() in ("", "all"):
        selected = all_wheels
    else:
        wanted = [x.strip() for x in args.packages.split(",") if x.strip()]
        unknown = [x for x in wanted if x not in all_wheels]
        if unknown:
            raise SystemExit(f"Unknown wheel(s) in --packages: {unknown}")
        selected = wanted

    py_versions = [v.strip() for v in args.python_versions.split(",") if v.strip()]
    batches: list[dict[str, str]] = []
    for py_ver in py_versions:
        for i in range(0, len(selected), args.batch_size):
            chunk = selected[i : i + args.batch_size]
            batches.append(
                {
                    "python_version": py_ver,
                    "label": f"py{py_ver}-batch-{i // args.batch_size + 1} ({','.join(chunk)})",
                    "packages": ",".join(chunk),
                }
            )
    print(json.dumps(batches))


if __name__ == "__main__":
    main()
