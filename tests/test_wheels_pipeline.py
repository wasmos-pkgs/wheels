#!/usr/bin/env python3
"""Unit tests for ABI-versioned, digest-pinned wasmos-wheels pipeline."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))


def load_script(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def minimal_wasm_dylink_with_abi(major: int) -> bytes:
    payload = b"smli" + major.to_bytes(2, "little") + (0).to_bytes(2, "little") + b"\x00\x00\x00\x00" + (0).to_bytes(4, "little")

    def custom_section(name: str, body: bytes) -> bytes:
        nb = name.encode("utf-8")
        sec = bytes([len(nb)]) + nb + body
        return b"\x00" + bytes([len(sec)]) + sec

    return b"\x00asm\x01\x00\x00\x00" + custom_section("dylink.0", b"\x00") + custom_section("submilli.target", payload)


class WheelsPipelineTests(unittest.TestCase):
    def test_toolchain_manifest_pinned(self) -> None:
        ft = load_script("ft_wheels", "fetch-toolchain.py")
        cfg = ft.load_toolchain_manifest(REPO_ROOT / "toolchain.toml")
        self.assertGreaterEqual(cfg["abi_major"], 1)
        self.assertTrue(cfg["digests"])

    def test_submilli_target_abi_validation(self) -> None:
        bw = load_script("bw_wheels", "build_wheel.py")
        wasm_v1 = minimal_wasm_dylink_with_abi(1)
        wasm_v2 = minimal_wasm_dylink_with_abi(2)
        self.assertEqual(bw.parse_submilli_target_abi_major(wasm_v1), 1)
        self.assertEqual(bw.parse_submilli_target_abi_major(wasm_v2), 2)

        with tempfile.TemporaryDirectory() as td:
            tdir = pathlib.Path(td)
            noop_strip = tdir / "noop-strip"
            noop_strip.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            noop_strip.chmod(0o755)

            so_v1 = tdir / "mod.so"
            so_v1.write_bytes(wasm_v1)
            bw.strip_and_validate_wasm_so(so_v1, noop_strip, expected_abi=1)
            with self.assertRaises(RuntimeError) as ctx:
                bw.strip_and_validate_wasm_so(so_v1, noop_strip, expected_abi=2)
            self.assertIn("ABI major mismatch", str(ctx.exception))

    def test_abi_scoped_pep503_index(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = pathlib.Path(td)
            whls = tdir / "whls"
            whls.mkdir()
            whl_path = whls / "markupsafe-3.0.2-cp313-cp313-linux_wasm64.whl"
            with zipfile.ZipFile(whl_path, "w") as zf:
                zf.writestr("markupsafe-3.0.2.dist-info/METADATA", "Metadata-Version: 2.1\nName: MarkupSafe\nVersion: 3.0.2\n")
            out_dir = tdir / "site/v2"
            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "build_index.py"),
                    "--wheels-dir",
                    str(whls),
                    "--abi",
                    "2",
                    "--toolchain-digest",
                    "sha256:deadbeef",
                    "--out-dir",
                    str(out_dir),
                ],
                check=True,
            )
            manifest = json.loads((out_dir / "wheels.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema"], 2)
            self.assertEqual(manifest["abi"], 2)
            self.assertEqual(manifest["toolchain_digest"], "sha256:deadbeef")
            self.assertTrue((out_dir / "simple/markupsafe/index.html").is_file())
            self.assertIn("wheels-v2/markupsafe-3.0.2", (out_dir / "simple/markupsafe/index.html").read_text(encoding="utf-8"))

    def test_no_latest_in_wheels_scripts(self) -> None:
        for rel in ("scripts/prepare_sdk.py", "scripts/oci.py", ".github/workflows/ci.yml"):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn(':latest"', txt, f"Found :latest in {rel}")
            self.assertNotIn('"latest"', txt, f"Found 'latest' in {rel}")


if __name__ == "__main__":
    unittest.main()
