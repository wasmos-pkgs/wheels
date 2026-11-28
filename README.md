# wasmos-pkgs/wheels

[![Build & Publish linux_wasm64 Wheels](https://github.com/wasmos-pkgs/wheels/actions/workflows/ci.yml/badge.svg)](https://github.com/wasmos-pkgs/wheels/actions/workflows/ci.yml)

Prebuilt **`cp313-cp313-linux_wasm64`** / **`cp38-abi3-linux_wasm64`** Python wheels and **PEP 503 Simple Repository** for [WasmOS](https://github.com/submilli/wasm-os) (`wasm64-submilli-linux-musl` + dynamic CPython 3.13).

## Usage inside WasmOS (`pip` / `uv`)

`wasmos-python:latest` preconfigures `/etc/pip.conf` automatically. You can also pass `--extra-index-url` explicitly:

```bash
pip install --extra-index-url https://wasmos-pkgs.github.io/wheels/simple/ --prefer-binary \
  pydantic fastapi uvicorn httpx aiohttp cryptography pyyaml pillow lxml orjson tiktoken psutil
```

Pure-Python packages (`py3-none-any.whl`) are resolved directly from PyPI, while native C, C++, Cython, and Rust (`PyO3`) extensions are served as prebuilt `linux_wasm64` wheels from this index with zero in-guest compilation required.

## Architecture

- **`wheels.toml`** — Declarative catalog of 54 foundational native Python packages (`setuptools` C/C++/Cython cross-driver, `pyo3` Rust `cdylib` cross-driver, and `openssl-cryptography`).
- **`scripts/prepare_sdk.py`** — Assembles the `wasm64-submilli-linux-musl` cross-SDK from `ghcr.io/wasmos-pkgs/*`, builds static `-fPIC` support libraries (`libyaml`, `jpeg`, `libpng`, `libxml2`, `libxslt`, `libc++`, `libc++abi`), prepares the PIC Rust `build-std` sysroot, and generates `cross-python/{sitecustomize.py,_wasmos_sysconfigdata.py}` for host CPython 3.13 cross-builds.
- **`scripts/build_wheel.py`** — Cross-compiles packages from PyPI sdists, strips debug sections while preserving `dylink.0` + `submilli.target` + `submilli.fork_exports`, validates that every `.so` in the wheel is a genuine `wasm64` shared object, and stamps `cp313-cp313-linux_wasm64`.
- **`scripts/build_index.py`** — Generates the static PEP 503 Simple Repository (`https://wasmos-pkgs.github.io/wheels/simple/`) backed by GitHub Release `wheels-v1` assets.
