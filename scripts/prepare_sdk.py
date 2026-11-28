#!/usr/bin/env python3
"""Prepare `/tmp/wasmos-sdk` for cross-compiling `linux_wasm64` Python wheels:
  1. Pulls `wasmos-pkgs/toolchain:latest` into `<sdk>/toolchain` (unless already present)
  2. Pulls `musl`, `zlib`, `bzip2`, `xz`, `sqlite`, `ncurses`, `openssl`, `python` into `<sdk>/sysroot`
  3. Builds static `-fPIC` C libraries (`libyaml`, `jpeg-9f`, `libpng`, `libxml2`, `libxslt`) into `<sdk>/sysroot`
  4. Prepares the PIC Rust `wasm64-submilli-linux-musl` `build-std` sysroot (`libc` 0.2.195) + `pyo3` config
  5. Generates `<sdk>/cross-python/sitecustomize.py` for host CPython 3.13 cross-builds
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import oci  # noqa: E402

TRIPLE = "wasm64-submilli-linux-musl"
OCI_PKGS = ["musl", "zlib", "bzip2", "xz", "sqlite", "ncurses", "openssl", "python"]

STATIC_PIC_LIBS = [
    (
        "yaml-0.2.5",
        "https://github.com/yaml/libyaml/releases/download/0.2.5/yaml-0.2.5.tar.gz",
        "lib/libyaml.a",
        ["--disable-shared", "--enable-static"],
    ),
    (
        "jpeg-9f",
        "https://ijg.org/files/jpegsrc.v9f.tar.gz",
        "lib/libjpeg.a",
        ["--disable-shared", "--enable-static"],
    ),
    (
        "libpng-1.6.47",
        "https://download.sourceforge.net/libpng/libpng-1.6.47.tar.xz",
        "lib/libpng16.a",
        ["--disable-shared", "--enable-static", "CPPFLAGS=-DPNG_ARM_NEON_OPT=0"],
    ),
    (
        "libxml2-2.13.6",
        "https://download.gnome.org/sources/libxml2/2.13/libxml2-2.13.6.tar.xz",
        "lib/libxml2.a",
        ["--disable-shared", "--enable-static", "--without-python", "--without-lzma", "--with-zlib"],
    ),
    (
        "libxslt-1.1.42",
        "https://download.gnome.org/sources/libxslt/1.1/libxslt-1.1.42.tar.xz",
        "lib/libxslt.a",
        ["--disable-shared", "--enable-static", "--without-python", "--without-crypto"],
    ),
]

SITECUSTOMIZE_PY = '''"""Cross-compilation hooks for host CPython 3.13 when `WASMOS_CROSS_WHEEL=1`."""
import os

if os.environ.get("WASMOS_CROSS_WHEEL") == "1":
    import platform
    import sysconfig

    _sdk = os.environ["WASMOS_SDK_DIR"]
    _tc = f"{_sdk}/toolchain"
    _sr = f"{_sdk}/sysroot"
    _extra_cflags = os.environ.get("WASMOS_EXTRA_CFLAGS", "")
    _extra_ldflags = os.environ.get("WASMOS_EXTRA_LDFLAGS", "")

    _cc = f"{_tc}/bin/wasm64-submilli-linux-musl-clang"
    _cxx = f"{_tc}/bin/wasm64-submilli-linux-musl-clang++"
    _ar = f"{_tc}/bin/wasm64-submilli-linux-musl-ar"
    _ranlib = f"{_tc}/bin/wasm64-submilli-linux-musl-ranlib"
    _cflags = f"-O2 -fPIC -I{_sr}/include/python3.13 -I{_sr}/include {_extra_cflags}".strip()
    _ldflags = f"-L{_sr}/lib {_extra_ldflags}".strip()
    _ldshared = f"{_cc} -shared {_ldflags}".strip()
    _ldcxxshared = f"{_cxx} -shared {_ldflags}".strip()

    sysconfig.get_platform = lambda: "linux-wasm64"
    platform.machine = lambda: "wasm64"
    platform.processor = lambda: "wasm64"

    _orig_uname = os.uname
    def _wasmos_uname():
        u = _orig_uname()
        return os.uname_result((u.sysname, u.nodename, u.release, u.version, "wasm64"))
    os.uname = _wasmos_uname

    _cv = sysconfig.get_config_vars()
    _cv.update({
        "CC": _cc,
        "CXX": _cxx,
        "AR": _ar,
        "RANLIB": _ranlib,
        "CCSHARED": "-fPIC",
        "CFLAGS": _cflags,
        "CPPFLAGS": f"-I{_sr}/include/python3.13 -I{_sr}/include {_extra_cflags}".strip(),
        "LDFLAGS": _ldflags,
        "LDSHARED": _ldshared,
        "BLDSHARED": _ldshared,
        "LDCXXSHARED": _ldcxxshared,
        "EXT_SUFFIX": ".cpython-313-wasm64-linux-musl.so",
        "SOABI": "cpython-313-wasm64-linux-musl",
        "SHLIB_SUFFIX": ".so",
        "INCLUDEPY": f"{_sr}/include/python3.13",
        "CONFINCLUDEPY": f"{_sr}/include/python3.13",
        "INCLUDEDIR": f"{_sr}/include",
        "LIBDIR": f"{_sr}/lib",
        "MULTIARCH": "wasm64-linux-musl",
        "HOST_GNU_TYPE": "wasm64-submilli-linux-musl",
        "Py_GIL_DISABLED": 0,
    })

    _orig_get_path = sysconfig.get_path
    def _wasmos_get_path(name, *args, **kwargs):
        if name in ("include", "platinclude"):
            return f"{_sr}/include/python3.13"
        return _orig_get_path(name, *args, **kwargs)
    sysconfig.get_path = _wasmos_get_path

    _orig_get_paths = sysconfig.get_paths
    def _wasmos_get_paths(*args, **kwargs):
        p = dict(_orig_get_paths(*args, **kwargs))
        p["include"] = f"{_sr}/include/python3.13"
        p["platinclude"] = f"{_sr}/include/python3.13"
        return p
    sysconfig.get_paths = _wasmos_get_paths
'''


def run(cmd: list[str], cwd: pathlib.Path | None = None, env: dict[str, str] | None = None) -> None:
    print(f">>> {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def copy_merge(src: pathlib.Path, dst: pathlib.Path) -> None:
    if not src.exists():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        target = dst / item.name
        if item.is_symlink():
            if target.exists() or target.is_symlink():
                target.unlink()
            os.symlink(os.readlink(item), target)
        elif item.is_dir():
            copy_merge(item, target)
        else:
            if target.exists() or target.is_symlink():
                target.unlink()
            shutil.copy2(item, target)


def patch_config_sub(src_root: pathlib.Path) -> None:
    for cfg_sub in src_root.rglob("config.sub"):
        cfg_sub.write_text('#!/bin/sh\necho "$1"\n', encoding="utf-8")
        cfg_sub.chmod(0o755)


def build_static_pic_libs(tc_dir: pathlib.Path, sysroot: pathlib.Path, work_dir: pathlib.Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PATH"] = f"{sysroot / 'bin'}:{tc_dir / 'bin'}:{env.get('PATH', '')}"
    env["CC"] = str(tc_dir / f"bin/{TRIPLE}-clang")
    env["CXX"] = str(tc_dir / f"bin/{TRIPLE}-clang++")
    env["AR"] = str(tc_dir / f"bin/{TRIPLE}-ar")
    env["RANLIB"] = str(tc_dir / f"bin/{TRIPLE}-ranlib")
    env["STRIP"] = str(tc_dir / f"bin/{TRIPLE}-strip")
    env["CFLAGS"] = f"-O2 -fPIC -I{sysroot / 'include'}"
    env["CPPFLAGS"] = f"-I{sysroot / 'include'}"
    env["LDFLAGS"] = f"-L{sysroot / 'lib'}"
    env["PKG_CONFIG_PATH"] = str(sysroot / "lib/pkgconfig")
    env["PKG_CONFIG_LIBDIR"] = str(sysroot / "lib/pkgconfig")

    for name, url, marker_rel, extra_cfg in STATIC_PIC_LIBS:
        if (sysroot / marker_rel).is_file():
            print(f"[cached] {name} ({marker_rel})", flush=True)
            continue
        archive = work_dir / url.rsplit("/", 1)[-1]
        if not archive.is_file():
            print(f"Downloading {url}...", flush=True)
            req = urllib.request.Request(url, headers={"User-Agent": "wasmos-wheels/1.0"})
            with urllib.request.urlopen(req, timeout=120) as resp:
                archive.write_bytes(resp.read())
        ext_dir = work_dir / f"src-{name}"
        if ext_dir.exists():
            shutil.rmtree(ext_dir)
        ext_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, "r:*") as tf:
            tf.extractall(ext_dir)
        subdirs = [d for d in ext_dir.iterdir() if d.is_dir()]
        src = subdirs[0] if len(subdirs) == 1 else ext_dir
        patch_config_sub(src)

        cfg_cmd = [
            "./configure",
            f"--host={TRIPLE}",
            f"--prefix={sysroot}",
            *extra_cfg,
        ]
        if name.startswith("libxslt"):
            cfg_cmd.append(f"--with-libxml-prefix={sysroot}")
        run(cfg_cmd, cwd=src, env=env)
        run(["make", f"-j{os.cpu_count() or 4}"], cwd=src, env=env)
        run(["make", "install"], cwd=src, env=env)
        # Remove any `.la` libtool files so clang/pkg-config never read stale paths
        for la in (sysroot / "lib").glob("*.la"):
            la.unlink()


def fix_pkgconfig_prefixes(sysroot: pathlib.Path) -> None:
    pc_dir = sysroot / "lib/pkgconfig"
    if not pc_dir.is_dir():
        return
    for pc in pc_dir.glob("*.pc"):
        lines = []
        for line in pc.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("prefix="):
                lines.append(f"prefix={sysroot}")
            else:
                lines.append(line)
        pc.write_text("\n".join(lines) + "\n", encoding="utf-8")


def prepare_rust_pyo3(sdk_dir: pathlib.Path, tc_dir: pathlib.Path, sysroot: pathlib.Path) -> None:
    sys.path.insert(0, str(tc_dir / "rust"))
    import patch_rust_src  # noqa: E402

    rust_sysroot, libc_dir = patch_rust_src.prepare_patched_sysroot(sdk_dir / "rust-sysroot")
    libc_toml = libc_dir / "Cargo.toml"
    txt = libc_toml.read_text(encoding="utf-8")
    if 'version = "0.2.185"' in txt:
        libc_toml.write_text(txt.replace('version = "0.2.185"', 'version = "0.2.195"', 1), encoding="utf-8")

    pic_target_dir = sdk_dir / "pic-target"
    pic_target_dir.mkdir(parents=True, exist_ok=True)
    spec = json.loads((tc_dir / f"rust/{TRIPLE}.json").read_text(encoding="utf-8"))
    spec["relocation-model"] = "pic"
    spec["position-independent-executables"] = True
    spec["dynamic-linking"] = True
    spec["has-rpath"] = True
    spec["crt-static-default"] = False
    spec["crt-static-respected"] = True
    (pic_target_dir / f"{TRIPLE}.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")

    linker_py = sdk_dir / "wasm64_rust_pic_linker.py"
    linker_py.write_text(
        f"""#!/usr/bin/env python3
import subprocess, sys
args = [a for a in sys.argv[1:] if a != "-static" and not a.startswith("--target=")]
cmd = [
    "{tc_dir / 'llvm/bin/clang'}",
    "-shared",
    "--target={TRIPLE}",
    "--sysroot={tc_dir / 'sysroot'}",
    "-L{sysroot / 'lib'}",
    *args,
    "{tc_dir / 'sysroot/lib/libclang_rt.builtins-wasm64.a'}",
]
sys.exit(subprocess.call(cmd))
""",
        encoding="utf-8",
    )
    linker_py.chmod(0o755)
    linker_sh = sdk_dir / "wasm64-rust-pic-linker.sh"
    linker_sh.write_text(f'#!/bin/sh\nexec python3 "{linker_py}" "$@"\n', encoding="utf-8")
    linker_sh.chmod(0o755)

    pyo3_cfg = sdk_dir / "pyo3-wasm64-cp313.txt"
    pyo3_cfg.write_text(
        "\n".join(
            [
                "implementation=CPython",
                "version=3.13",
                "shared=true",
                "abi3=false",
                "lib_name=python3.13",
                f"lib_dir={sysroot / 'lib'}",
                "pointer_width=64",
                "build_flags=",
                "suppress_build_script_link_lines=true",
                "",
            ]
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["RUSTC_BOOTSTRAP"] = "1"
    run(
        [
            "cargo",
            "update",
            "-p",
            "libc",
            "--manifest-path",
            str(rust_sysroot / "lib/rustlib/src/rust/library/Cargo.toml"),
            "--config",
            f'patch.crates-io.libc.path="{libc_dir}"',
        ],
        env=env,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk-dir", type=pathlib.Path, default=pathlib.Path("/tmp/wasmos-sdk"))
    parser.add_argument("--org", default=os.environ.get("WASMOS_OCI_ORG", "wasmos-pkgs"))
    args = parser.parse_args()

    sdk_dir = args.sdk_dir.resolve()
    tc_dir = sdk_dir / "toolchain"
    rootfs_dir = sdk_dir / "rootfs"
    sysroot = sdk_dir / "sysroot"

    if not (tc_dir / f"bin/{TRIPLE}-clang").is_file():
        oci.pull_oci_archive(f"{args.org}/toolchain", "latest", tc_dir)

    if not (sysroot / "include/python3.13/Python.h").is_file():
        rootfs_dir.mkdir(parents=True, exist_ok=True)
        for pkg in OCI_PKGS:
            oci.pull_oci_archive(f"{args.org}/{pkg}", "latest", rootfs_dir)
        copy_merge(tc_dir / "sysroot", sysroot)
        copy_merge(rootfs_dir / "lib", sysroot / "lib")
        copy_merge(rootfs_dir / "usr", sysroot)
        # Resolve `/lib/libc.so` absolute symlink inside sysroot/lib
        libc_sym = sysroot / "lib/libc.so"
        if libc_sym.is_symlink() and str(os.readlink(libc_sym)).startswith("/"):
            libc_sym.unlink()
            shutil.copy2(rootfs_dir / "lib/libc.so", libc_sym)

    build_static_pic_libs(tc_dir, sysroot, sdk_dir / "src-cache")
    fix_pkgconfig_prefixes(sysroot)
    prepare_rust_pyo3(sdk_dir, tc_dir, sysroot)

    cross_py = sdk_dir / "cross-python"
    cross_py.mkdir(parents=True, exist_ok=True)
    (cross_py / "sitecustomize.py").write_text(SITECUSTOMIZE_PY, encoding="utf-8")

    # Generate `_wasmos_sysconfigdata.py` from target CPython's `_sysconfigdata__linux_wasm64-linux-musl.py`
    # so both stdlib `sysconfig` and `setuptools._distutils.sysconfig` see exact wasm64 target vars!
    orig_sysconfig_files = sorted((rootfs_dir / "usr/lib/python3.13").glob("_sysconfigdata*.py"))
    if not orig_sysconfig_files:
        orig_sysconfig_files = sorted((sysroot / "lib/python3.13").glob("_sysconfigdata*.py"))
    ns: dict[str, object] = {}
    if orig_sysconfig_files:
        exec(orig_sysconfig_files[0].read_text(encoding="utf-8"), ns)
    btv = dict(ns.get("build_time_vars") or {})  # type: ignore[arg-type]
    cc = f"{tc_dir}/bin/{TRIPLE}-clang"
    cxx = f"{tc_dir}/bin/{TRIPLE}-clang++"
    cflags = f"-O2 -fPIC -I{sysroot}/include/python3.13 -I{sysroot}/include"
    ldflags = f"-L{sysroot}/lib"
    btv.update(
        {
            "CC": cc,
            "CXX": cxx,
            "AR": f"{tc_dir}/bin/{TRIPLE}-ar",
            "RANLIB": f"{tc_dir}/bin/{TRIPLE}-ranlib",
            "CCSHARED": "-fPIC",
            "CFLAGS": cflags,
            "CONFIGURE_CFLAGS": cflags,
            "PY_CFLAGS": cflags,
            "PY_STDMODULE_CFLAGS": cflags,
            "CPPFLAGS": f"-I{sysroot}/include/python3.13 -I{sysroot}/include",
            "CONFIGURE_CPPFLAGS": f"-I{sysroot}/include",
            "LDFLAGS": ldflags,
            "CONFIGURE_LDFLAGS": ldflags,
            "LDSHARED": f"{cc} -shared {ldflags}",
            "BLDSHARED": f"{cc} -shared {ldflags}",
            "LDCXXSHARED": f"{cxx} -shared {ldflags}",
            "EXT_SUFFIX": ".cpython-313-wasm64-linux-musl.so",
            "SOABI": "cpython-313-wasm64-linux-musl",
            "SHLIB_SUFFIX": ".so",
            "INCLUDEPY": f"{sysroot}/include/python3.13",
            "CONFINCLUDEPY": f"{sysroot}/include/python3.13",
            "INCLUDEDIR": f"{sysroot}/include",
            "CONFINCLUDEDIR": f"{sysroot}/include",
            "LIBDIR": f"{sysroot}/lib",
            "MULTIARCH": "wasm64-linux-musl",
            "HOST_GNU_TYPE": TRIPLE,
        }
    )
    (cross_py / "_wasmos_sysconfigdata.py").write_text(
        f"# Auto-generated WasmOS target sysconfigdata\nbuild_time_vars = {btv!r}\n",
        encoding="utf-8",
    )

    print(f"Prepared WasmOS Wheel SDK at {sdk_dir}", flush=True)


if __name__ == "__main__":
    main()
