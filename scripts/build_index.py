#!/usr/bin/env python3
"""Generate a PEP 503 Simple Repository (`site/simple/`) from built `.whl` files
and/or existing assets on GitHub Release `wheels-v1`.
"""

from __future__ import annotations

import argparse
import datetime
import email
import hashlib
import html
import json
import pathlib
import re
import zipfile

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]


def pep503_normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def inspect_local_wheel(whl: pathlib.Path, release_base_url: str) -> dict[str, str]:
    raw = whl.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    dist_name = whl.name.split("-", 1)[0]
    version = whl.name.split("-")[1]
    requires_python = ""

    with zipfile.ZipFile(whl, "r") as zf:
        for member in zf.namelist():
            if member.endswith(".dist-info/METADATA"):
                msg = email.message_from_bytes(zf.read(member))
                if msg.get("Name"):
                    dist_name = msg["Name"].strip()
                if msg.get("Version"):
                    version = msg["Version"].strip()
                if msg.get("Requires-Python"):
                    requires_python = msg["Requires-Python"].strip()
                break

    return {
        "filename": whl.name,
        "name": dist_name,
        "normalized": pep503_normalize(dist_name),
        "version": version,
        "requires_python": requires_python,
        "sha256": sha256,
        "size": str(len(raw)),
        "url": f"{release_base_url}/{whl.name}",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheels-dir", type=pathlib.Path, required=True, help="Directory of .whl files")
    parser.add_argument("--existing-manifest", type=pathlib.Path, help="Optional previous wheels.json to merge")
    parser.add_argument("--out-dir", type=pathlib.Path, default=pathlib.Path("site"))
    parser.add_argument(
        "--release-base-url",
        default="https://github.com/wasmos-pkgs/wheels/releases/download/wheels-v1",
    )
    args = parser.parse_args()

    wheels_toml = pathlib.Path(__file__).resolve().parents[1] / "wheels.toml"
    allowed_norms: set[str] | None = None
    if wheels_toml.is_file() and tomllib is not None:
        doc = tomllib.loads(wheels_toml.read_text(encoding="utf-8"))
        allowed_norms = {
            pep503_normalize(w.get("pypi") or w["name"]) for w in doc.get("wheel", [])
        } | {pep503_normalize(w["name"]) for w in doc.get("wheel", [])}

    by_filename: dict[str, dict[str, str]] = {}
    if args.existing_manifest and args.existing_manifest.is_file():
        prev = json.loads(args.existing_manifest.read_text(encoding="utf-8"))
        for item in prev.get("wheels", []):
            if allowed_norms is not None and item.get("normalized") not in allowed_norms:
                continue
            by_filename[item["filename"]] = item

    for whl in sorted(args.wheels_dir.glob("*.whl")):
        info = inspect_local_wheel(whl, args.release_base_url.rstrip("/"))
        by_filename[whl.name] = info

    grouped: dict[str, list[dict[str, str]]] = {}
    for item in sorted(by_filename.values(), key=lambda x: x["filename"]):
        grouped.setdefault(item["normalized"], []).append(item)

    out_dir = args.out_dir
    simple_dir = out_dir / "simple"
    simple_dir.mkdir(parents=True, exist_ok=True)

    # 1. Per-package PEP 503 `simple/<pkg>/index.html`
    for norm_pkg, items in sorted(grouped.items()):
        pkg_dir = simple_dir / norm_pkg
        pkg_dir.mkdir(parents=True, exist_ok=True)
        links = []
        for it in items:
            href = f"{html.escape(it['url'])}#sha256={it['sha256']}"
            rp_attr = (
                f' data-requires-python="{html.escape(it["requires_python"])}"'
                if it.get("requires_python")
                else ""
            )
            links.append(f'    <a href="{href}"{rp_attr}>{html.escape(it["filename"])}</a><br/>')
        page = (
            "<!DOCTYPE html>\n<html>\n  <head>\n"
            '    <meta name="pypi:repository-version" content="1.1"/>\n'
            f"    <title>Links for {html.escape(norm_pkg)}</title>\n"
            "  </head>\n  <body>\n"
            f"    <h1>Links for {html.escape(norm_pkg)}</h1>\n"
            + "\n".join(links)
            + "\n  </body>\n</html>\n"
        )
        (pkg_dir / "index.html").write_text(page, encoding="utf-8")

    # 2. Root PEP 503 `simple/index.html`
    root_links = [
        f'    <a href="{html.escape(norm_pkg)}/">{html.escape(norm_pkg)}</a><br/>'
        for norm_pkg in sorted(grouped.keys())
    ]
    (simple_dir / "index.html").write_text(
        "<!DOCTYPE html>\n<html>\n  <head>\n"
        '    <meta name="pypi:repository-version" content="1.1"/>\n'
        "    <title>Simple Index — WasmOS linux_wasm64 Wheels</title>\n"
        "  </head>\n  <body>\n"
        "    <h1>Simple Index — WasmOS linux_wasm64 Wheels</h1>\n"
        + "\n".join(root_links)
        + "\n  </body>\n</html>\n",
        encoding="utf-8",
    )

    # 3. Machine-readable `wheels.json` + human landing page `index.html`
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    py_tags = sorted(
        {
            m.group(1)
            for fn in by_filename
            if (m := re.search(r"-(cp\d+)-", fn))
        }
    )
    manifest = {
        "schema": 1,
        "platform": "linux_wasm64",
        "triple": "wasm64-submilli-linux-musl",
        "python": py_tags or ["cp313"],
        "generated_at": now,
        "package_count": len(grouped),
        "wheel_count": len(by_filename),
        "wheels": sorted(by_filename.values(), key=lambda x: x["filename"]),
    }
    (out_dir / "wheels.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    def _render_wheels_cell(items: list[dict[str, str]]) -> str:
        return "<br/>".join(f"<code>{html.escape(item['filename'])}</code>" for item in items)

    rows_html = "\n".join(
        f"      <tr><td><a href=\"simple/{html.escape(k)}/\">{html.escape(k)}</a></td>"
        f"<td>{html.escape(v[-1]['version'])}</td>"
        f"<td>{_render_wheels_cell(v)}</td></tr>"
        for k, v in sorted(grouped.items())
    )
    py_summary = ", ".join(py_tags) if py_tags else "cp313"
    (out_dir / "index.html").write_text(
        f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8"/>
  <title>WasmOS Python Wheels (linux_wasm64)</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; }}
    pre {{ background: #f4f4f5; padding: 1rem; border-radius: 6px; overflow-x: auto; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 1rem; }}
    th, td {{ text-align: left; padding: 0.45rem 0.6rem; border-bottom: 1px solid #e4e4e7; vertical-align: top; }}
  </style>
</head>
<body>
  <h1>WasmOS Python Wheel Index (<code>linux_wasm64</code>)</h1>
  <p>Prebuilt native C, C++, Cython, and Rust (<code>PyO3</code>) wheels for <code>wasm64-submilli-linux-musl</code> ({html.escape(py_summary)}). Total packages: <strong>{len(grouped)}</strong> ({len(by_filename)} wheels).</p>
  <pre>pip install --extra-index-url https://wasmos-pkgs.github.io/wheels/simple/ --prefer-binary &lt;package&gt;</pre>
  <p><a href="simple/">PEP 503 Simple Index</a> · <a href="wheels.json">wheels.json</a> · <a href="https://github.com/wasmos-pkgs/wheels">GitHub Repository</a></p>
  <table>
    <thead><tr><th>Package</th><th>Latest Version</th><th>Wheels</th></tr></thead>
    <tbody>
{rows_html}
    </tbody>
  </table>
</body>
</html>
""",
        encoding="utf-8",
    )
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    print(f"Generated PEP 503 index: {len(grouped)} packages ({len(by_filename)} wheels) -> {out_dir}", flush=True)


if __name__ == "__main__":
    main()
