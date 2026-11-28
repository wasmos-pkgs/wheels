#!/usr/bin/env python3
"""Prepare `/tmp/wasmos-sdk` for cross-compiling `linux_wasm64` Python wheels:
  1. Pulls `wasmos-pkgs/toolchain:latest` into `<sdk>/toolchain` (from GHCR or `sdk-v0.2.0` release fallback)
  2. Merges `musl`, `zlib`, `bzip2`, `xz`, `sqlite`, `ncurses`, `openssl`, `python` directly into `<sdk>/toolchain/sysroot`
     (and symlinks `<sdk>/sysroot -> toolchain/sysroot` so `wasm64-submilli-linux-musl-clang` finds all headers/libs by default)
  3. Builds static `-fPIC` C libraries (`libyaml`, `jpeg-9f`, `libpng`, `libxml2`, `libxslt`) + LLVM 21 `libc++`/`libc++abi`
  4. Prepares the PIC Rust `wasm64-submilli-linux-musl` `build-std` sysroot (`libc` 0.2.195) + `pyo3` config
  5. Generates `<sdk>/cross-python/{sitecustomize.py,_wasmos_sysconfigdata.py}` for host CPython 3.13 cross-builds
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import urllib.error

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import oci  # noqa: E402

TRIPLE = "wasm64-submilli-linux-musl"
BASE_OCI_PKGS = ["musl", "zlib", "bzip2", "xz", "sqlite", "ncurses", "openssl"]
SDK_RELEASE_BASE = os.environ.get(
    "WASMOS_SDK_RELEASE_URL",
    "https://github.com/wasmos-pkgs/wheels/releases/download/sdk-v0.2.0",
)


def python_oci_pkg(py_ver: str) -> str:
    return "python" if py_ver == "3.13" else f"python{py_ver}"


def render_sitecustomize(py_ver: str) -> str:
    py_nodot = py_ver.replace(".", "")
    return SITECUSTOMIZE_TEMPLATE.replace("__PY_VER__", py_ver).replace("__PY_NODOT__", py_nodot)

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
        ["--disable-shared", "--enable-static", "--without-python", "--without-lzma"],
    ),
    (
        "libxslt-1.1.42",
        "https://download.gnome.org/sources/libxslt/1.1/libxslt-1.1.42.tar.xz",
        "lib/libxslt.a",
        ["--disable-shared", "--enable-static", "--without-python", "--without-crypto"],
    ),
]

SITECUSTOMIZE_TEMPLATE = '''"""Cross-compilation hooks for host CPython __PY_VER__ when `WASMOS_CROSS_WHEEL=1`."""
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
    _cflags = f"-O2 -fPIC -I{_sr}/include/python__PY_VER__ -I{_sr}/include {_extra_cflags}".strip()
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
        "CPPFLAGS": f"-I{_sr}/include/python__PY_VER__ -I{_sr}/include {_extra_cflags}".strip(),
        "LDFLAGS": _ldflags,
        "LDSHARED": _ldshared,
        "BLDSHARED": _ldshared,
        "LDCXXSHARED": _ldcxxshared,
        "EXT_SUFFIX": ".cpython-__PY_NODOT__-wasm64-linux-musl.so",
        "SOABI": "cpython-__PY_NODOT__-wasm64-linux-musl",
        "SHLIB_SUFFIX": ".so",
        "INCLUDEPY": f"{_sr}/include/python__PY_VER__",
        "CONFINCLUDEPY": f"{_sr}/include/python__PY_VER__",
        "INCLUDEDIR": f"{_sr}/include",
        "LIBDIR": f"{_sr}/lib",
        "MULTIARCH": "wasm64-linux-musl",
        "HOST_GNU_TYPE": "wasm64-submilli-linux-musl",
        "Py_GIL_DISABLED": 0,
    })

    _orig_get_path = sysconfig.get_path
    def _wasmos_get_path(name, *args, **kwargs):
        if name in ("include", "platinclude"):
            return f"{_sr}/include/python__PY_VER__"
        return _orig_get_path(name, *args, **kwargs)
    sysconfig.get_path = _wasmos_get_path

    _orig_get_paths = sysconfig.get_paths
    def _wasmos_get_paths(*args, **kwargs):
        p = dict(_orig_get_paths(*args, **kwargs))
        p["include"] = f"{_sr}/include/python__PY_VER__"
        p["platinclude"] = f"{_sr}/include/python__PY_VER__"
        return p
    sysconfig.get_paths = _wasmos_get_paths
'''


def run(cmd: list[str], cwd: pathlib.Path | None = None, env: dict[str, str] | None = None) -> None:
    print(f">>> {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def curl_download(url: str, dst: pathlib.Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    run(["curl", "-fsSL", "--retry", "3", "-o", str(dst), url])


def load_sdk_release_manifest(cache_dir: pathlib.Path) -> dict[str, str]:
    manifest_file = cache_dir / "sdk-manifest.json"
    if not manifest_file.is_file():
        curl_download(f"{SDK_RELEASE_BASE}/sdk-manifest.json", manifest_file)
    data = json.loads(manifest_file.read_text(encoding="utf-8"))
    return dict(data.get("sha256", {}))


def pull_or_release_extract(
    org: str,
    pkg: str,
    dest: pathlib.Path,
    release_filename: str,
    cache_dir: pathlib.Path,
) -> None:
    try:
        oci.pull_oci_archive(f"{org}/{pkg}", "latest", dest)
        return
    except (urllib.error.HTTPError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"[info] GHCR pull for {org}/{pkg}:latest unavailable ({exc}); fetching {release_filename} from {SDK_RELEASE_BASE}", flush=True)

    digests = load_sdk_release_manifest(cache_dir)
    archive = cache_dir / release_filename
    if not archive.is_file():
        curl_download(f"{SDK_RELEASE_BASE}/{release_filename}", archive)
    expected = digests.get(release_filename)
    if expected:
        actual = sha256_file(archive)
        if actual != expected:
            raise RuntimeError(f"SHA-256 mismatch for {release_filename}: expected {expected}, got {actual}")
    dest.mkdir(parents=True, exist_ok=True)
    is_zstd = release_filename.endswith(".zst")
    run(["tar", "--zstd" if is_zstd else "-z", "-xf", str(archive), "-C", str(dest)])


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
            curl_download(url, archive)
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
        if name.startswith("libxml2"):
            cfg_cmd.append(f"--with-zlib={sysroot}")
        if name.startswith("libxslt"):
            cfg_cmd.append(f"--with-libxml-prefix={sysroot}")
        run(cfg_cmd, cwd=src, env=env)
        run(["make", f"-j{os.cpu_count() or 4}"], cwd=src, env=env)
        run(["make", "install"], cwd=src, env=env)
        for la in (sysroot / "lib").glob("*.la"):
            la.unlink()


def build_libcxx(tc_dir: pathlib.Path, sysroot: pathlib.Path, work_dir: pathlib.Path) -> None:
    if (
        (sysroot / "lib/libc++.a").is_file()
        and (sysroot / "lib/libunwind.a").is_file()
        and (sysroot / "include/c++/v1/vector").is_file()
    ):
        print("[cached] libc++, libc++abi & Unwind-wasm", flush=True)
        return
    llvm_dir = work_dir / "llvm-cxx"
    if llvm_dir.exists():
        shutil.rmtree(llvm_dir)
    run(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "--filter=blob:none",
            "--sparse",
            "--branch",
            "llvmorg-21.1.8",
            "https://github.com/llvm/llvm-project.git",
            str(llvm_dir),
        ]
    )
    run(
        [
            "git",
            "sparse-checkout",
            "set",
            "cmake",
            "llvm/cmake",
            "llvm/utils/llvm-lit",
            "third-party",
            "libc",
            "runtimes",
            "libcxx",
            "libcxxabi",
            "libunwind",
        ],
        cwd=llvm_dir,
    )
    build_dir = work_dir / "build-libcxx"
    if build_dir.exists():
        shutil.rmtree(build_dir)
    gen = "Ninja" if shutil.which("ninja") else "Unix Makefiles"
    cc = str(tc_dir / f"bin/{TRIPLE}-clang")
    cxx = str(tc_dir / f"bin/{TRIPLE}-clang++")
    ar = str(tc_dir / f"bin/{TRIPLE}-ar")
    ranlib = str(tc_dir / f"bin/{TRIPLE}-ranlib")
    cxx_flags = "-O2 -fPIC -fwasm-exceptions -D_LIBCPP_HAS_MUSL_LIBC=1"
    run(
        [
            "cmake",
            "-G",
            gen,
            "-S",
            str(llvm_dir / "runtimes"),
            "-B",
            str(build_dir),
            "-DCMAKE_BUILD_TYPE=Release",
            "-DLLVM_ENABLE_RUNTIMES=libcxx;libcxxabi",
            "-DLLVM_INCLUDE_TESTS=OFF",
            "-DCMAKE_SYSTEM_NAME=Linux",
            f"-DCMAKE_C_COMPILER={cc}",
            f"-DCMAKE_CXX_COMPILER={cxx}",
            f"-DCMAKE_AR={ar}",
            f"-DCMAKE_RANLIB={ranlib}",
            "-DCMAKE_C_COMPILER_WORKS=ON",
            "-DCMAKE_CXX_COMPILER_WORKS=ON",
            f"-DCMAKE_C_FLAGS={cxx_flags}",
            f"-DCMAKE_CXX_FLAGS={cxx_flags}",
            "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
            f"-DCMAKE_INSTALL_PREFIX={sysroot}",
            "-DLIBCXX_HAS_MUSL_LIBC=ON",
            "-DLIBCXX_ENABLE_SHARED=OFF",
            "-DLIBCXX_ENABLE_STATIC=ON",
            "-DLIBCXX_ENABLE_FILESYSTEM=ON",
            "-DLIBCXX_ENABLE_THREADS=ON",
            "-DLIBCXX_ENABLE_EXCEPTIONS=ON",
            "-DLIBCXX_CXX_ABI=libcxxabi",
            "-DLIBCXX_INCLUDE_BENCHMARKS=OFF",
            "-DLIBCXX_INCLUDE_TESTS=OFF",
            "-DLIBCXXABI_ENABLE_SHARED=OFF",
            "-DLIBCXXABI_ENABLE_STATIC=ON",
            "-DLIBCXXABI_ENABLE_THREADS=ON",
            "-DLIBCXXABI_ENABLE_EXCEPTIONS=ON",
            "-DLIBCXXABI_USE_LLVM_UNWINDER=OFF",
            "-DLIBCXXABI_INCLUDE_TESTS=OFF",
        ]
    )
    run(["cmake", "--build", str(build_dir), "-j", str(os.cpu_count() or 4)])
    run(["cmake", "--install", str(build_dir)])

    # Compile LLVM's WebAssembly unwinder (`Unwind-wasm.c`) with `-fwasm-exceptions` and archive
    # it directly into both `libc++abi.a` and `libunwind.a` so every C++ wheel resolves
    # `_Unwind_RaiseException` / `_Unwind_DeleteException` via native Wasm EH (`__cpp_exception`).
    unwind_obj = work_dir / "Unwind-wasm.o"
    run(
        [
            cc,
            "-O2",
            "-fPIC",
            "-fwasm-exceptions",
            "-fexceptions",
            "-fvisibility=hidden",
            "-DNDEBUG",
            "-D_LIBUNWIND_HIDE_SYMBOLS=1",
            "-std=c23",
            f"-I{llvm_dir / 'libunwind/include'}",
            f"-I{llvm_dir / 'libunwind/src'}",
            "-c",
            str(llvm_dir / "libunwind/src/Unwind-wasm.c"),
            "-o",
            str(unwind_obj),
        ]
    )
    run([ar, "rcs", str(sysroot / "lib/libc++abi.a"), str(unwind_obj)])
    run([ranlib, str(sysroot / "lib/libc++abi.a")])
    run([ar, "rcs", str(sysroot / "lib/libunwind.a"), str(unwind_obj)])
    run([ranlib, str(sysroot / "lib/libunwind.a")])
    unwind_obj.unlink(missing_ok=True)

    shutil.rmtree(llvm_dir, ignore_errors=True)
    shutil.rmtree(build_dir, ignore_errors=True)


def install_sanitized_cc_wrappers(tc_dir: pathlib.Path) -> None:
    """Wrap `<tc>/bin/wasm64-submilli-linux-musl-{clang,clang++,gcc,g++,cc,c++}` so setup.py
    scripts (e.g. Pillow) that inject host `-I/usr/include` or `-L/usr/lib` never poison cross-builds.
    Runs under `/usr/bin/python3 -I -S` with only `os`/`sys` so host `PYTHONPATH`/`sitecustomize`
    never interferes with the compiler wrapper.
    """
    filter_py = tc_dir / "bin/_wasmos_cc_filter.py"
    filter_py.write_text(
        f"""#!/usr/bin/python3 -IS
import os, sys
mode = sys.argv[1]
raw_args = sys.argv[2:]
tc_root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
clang = os.path.join(tc_root, "llvm/bin/clang++" if mode == "cxx" else "llvm/bin/clang")
sysroot = os.path.join(tc_root, "sysroot")

BAD_INC = {{"/usr/include", "/usr/local/include", "/usr/include/x86_64-linux-gnu"}}
BAD_LIB = {{"/usr/lib", "/usr/local/lib", "/lib", "/lib64", "/usr/lib64", "/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu"}}

cleaned = []
skip_next = False
for i, a in enumerate(raw_args):
    if skip_next:
        skip_next = False
        continue
    if a in ("-I", "-isystem", "-idirafter") and i + 1 < len(raw_args) and raw_args[i + 1].rstrip("/") in BAD_INC:
        skip_next = True
        continue
    if a in ("-L",) and i + 1 < len(raw_args) and raw_args[i + 1].rstrip("/") in BAD_LIB:
        skip_next = True
        continue
    if a.startswith("-I") and a[2:].rstrip("/") in BAD_INC:
        continue
    if a.startswith("-L") and a[2:].rstrip("/") in BAD_LIB:
        continue
    cleaned.append(a)

extra = []
if mode == "cxx" or any(a.endswith((".cc", ".cpp", ".cxx", ".C")) for a in cleaned):
    extra.append("-fwasm-exceptions")
    if os.path.isdir(os.path.join(sysroot, "include/c++/v1")):
        extra.append(f"-isystem{{sysroot}}/include/c++/v1")

os.execv(clang, [clang, "--target={TRIPLE}", f"--sysroot={{sysroot}}", *extra, *cleaned])
""",
        encoding="utf-8",
    )
    filter_py.chmod(0o755)
    for name in ("clang", "gcc", "cc"):
        p = tc_dir / f"bin/{TRIPLE}-{name}"
        p.write_text(f'#!/bin/sh\nexec /usr/bin/python3 -IS "$(dirname "$0")/_wasmos_cc_filter.py" cc "$@"\n', encoding="utf-8")
        p.chmod(0o755)
    for name in ("clang++", "g++", "c++"):
        p = tc_dir / f"bin/{TRIPLE}-{name}"
        p.write_text(f'#!/bin/sh\nexec /usr/bin/python3 -IS "$(dirname "$0")/_wasmos_cc_filter.py" cxx "$@"\n', encoding="utf-8")
        p.chmod(0o755)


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
    for cfg_bin in ("xml2-config", "xslt-config"):
        p = sysroot / "bin" / cfg_bin
        if p.is_file():
            txt = p.read_text(encoding="utf-8", errors="replace")
            lines = [f"prefix={sysroot}" if l.startswith("prefix=") else l for l in txt.splitlines()]
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            p.chmod(0o755)


def prepare_rust_pyo3(
    sdk_dir: pathlib.Path,
    tc_dir: pathlib.Path,
    sysroot: pathlib.Path,
    py_ver: str,
) -> None:
    py_nodot = py_ver.replace(".", "")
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
    spec["dll-prefix"] = "lib"
    spec["dll-suffix"] = ".so"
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
    "--sysroot={sysroot}",
    "-L{sysroot / 'lib'}",
    *args,
    "{sysroot / 'lib/libclang_rt.builtins-wasm64.a'}",
]
sys.exit(subprocess.call(cmd))
""",
        encoding="utf-8",
    )
    linker_py.chmod(0o755)
    linker_sh = sdk_dir / "wasm64-rust-pic-linker.sh"
    linker_sh.write_text(f'#!/bin/sh\nexec python3 "{linker_py}" "$@"\n', encoding="utf-8")
    linker_sh.chmod(0o755)

    pyo3_cfg = sdk_dir / f"pyo3-wasm64-cp{py_nodot}.txt"
    pyo3_cfg.write_text(
        "\n".join(
            [
                "implementation=CPython",
                f"version={py_ver}",
                "shared=true",
                "abi3=false",
                f"lib_name=python{py_ver}",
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
    parser.add_argument("--python-version", default=os.environ.get("WASMOS_PYTHON_VERSION", "3.13"))
    args = parser.parse_args()

    py_ver = args.python_version.strip()
    py_nodot = py_ver.replace(".", "")
    py_pkg = python_oci_pkg(py_ver)
    oci_pkgs = [*BASE_OCI_PKGS, py_pkg]

    sdk_dir = args.sdk_dir.resolve()
    sdk_dir.mkdir(parents=True, exist_ok=True)
    tc_dir = sdk_dir / "toolchain"
    rootfs_dir = sdk_dir / "rootfs"
    cache_dir = sdk_dir / "src-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Preserve any cached static libs if actions/cache restored `<sdk>/cached-sysroot`
    cached_sr = sdk_dir / "cached-sysroot"

    if not (tc_dir / f"bin/{TRIPLE}-clang").is_file():
        pull_or_release_extract(args.org, "toolchain", tc_dir, "toolchain-linux-amd64.tar.zst", cache_dir)
    install_sanitized_cc_wrappers(tc_dir)

    sysroot = tc_dir / "sysroot"
    sdk_sysroot_link = sdk_dir / "sysroot"
    if not sdk_sysroot_link.exists() and not sdk_sysroot_link.is_symlink():
        sdk_sysroot_link.symlink_to("toolchain/sysroot")

    if cached_sr.is_dir():
        copy_merge(cached_sr, sysroot)

    if not (sysroot / f"include/python{py_ver}/Python.h").is_file():
        rootfs_dir.mkdir(parents=True, exist_ok=True)
        for pkg in oci_pkgs:
            pull_or_release_extract(args.org, pkg, rootfs_dir, f"{pkg}.tar.gz", cache_dir)
        copy_merge(rootfs_dir / "lib", sysroot / "lib")
        copy_merge(rootfs_dir / "usr", sysroot)
        libc_sym = sysroot / "lib/libc.so"
        if libc_sym.is_symlink() and str(os.readlink(libc_sym)).startswith("/"):
            libc_sym.unlink()
            shutil.copy2(rootfs_dir / "lib/libc.so", libc_sym)
        # Remove target wasm64 `python*` executables from sysroot/bin so host PATH never resolves them
        for py_exe in (sysroot / "bin").glob("python*"):
            if py_exe.exists() or py_exe.is_symlink():
                py_exe.unlink()

    build_static_pic_libs(tc_dir, sysroot, cache_dir)
    build_libcxx(tc_dir, sysroot, cache_dir)

    fix_pkgconfig_prefixes(sysroot)

    # Save built static libraries + C++ headers into `cached-sysroot` for GitHub Actions cache
    cached_sr.mkdir(parents=True, exist_ok=True)
    for rel in (
        "lib/libyaml.a",
        "lib/libjpeg.a",
        "lib/libpng16.a",
        "lib/libpng.a",
        "lib/libxml2.a",
        "lib/libxslt.a",
        "lib/libexslt.a",
        "lib/libc++.a",
        "lib/libc++abi.a",
        "lib/libunwind.a",
    ):
        src_f = sysroot / rel
        if src_f.exists() or src_f.is_symlink():
            dst_f = cached_sr / rel
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            if dst_f.exists() or dst_f.is_symlink():
                dst_f.unlink()
            if src_f.is_symlink():
                os.symlink(os.readlink(src_f), dst_f)
            else:
                shutil.copy2(src_f, dst_f)
    for dir_rel in ("include/c++", "include/libxml2", "include/libxslt", "include/libexslt", "include/libpng16", "lib/pkgconfig", "bin"):
        if (sysroot / dir_rel).is_dir():
            copy_merge(sysroot / dir_rel, cached_sr / dir_rel)
    for hdr in ("yaml.h", "jpeglib.h", "jconfig.h", "jmorecfg.h", "jerror.h", "png.h", "pngconf.h", "pnglibconf.h"):
        if (sysroot / "include" / hdr).exists():
            (cached_sr / "include").mkdir(parents=True, exist_ok=True)
            shutil.copy2(sysroot / "include" / hdr, cached_sr / "include" / hdr)

    prepare_rust_pyo3(sdk_dir, tc_dir, sysroot, py_ver)

    cross_py = sdk_dir / "cross-python"
    cross_py.mkdir(parents=True, exist_ok=True)
    (cross_py / "sitecustomize.py").write_text(render_sitecustomize(py_ver), encoding="utf-8")
    (sdk_dir / "sdk-python-version.txt").write_text(py_ver + "\n", encoding="utf-8")

    orig_sysconfig_files = sorted((sysroot / f"lib/python{py_ver}").glob("_sysconfigdata*.py"))
    ns: dict[str, object] = {}
    if orig_sysconfig_files:
        exec(orig_sysconfig_files[0].read_text(encoding="utf-8"), ns)
    btv = dict(ns.get("build_time_vars") or {})  # type: ignore[arg-type]
    sr_str = str(sdk_dir / "sysroot")
    cc = f"{tc_dir}/bin/{TRIPLE}-clang"
    cxx = f"{tc_dir}/bin/{TRIPLE}-clang++"
    cflags = f"-O2 -fPIC -I{sr_str}/include/python{py_ver} -I{sr_str}/include"
    ldflags = f"-L{sr_str}/lib"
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
            "CPPFLAGS": f"-I{sr_str}/include/python{py_ver} -I{sr_str}/include",
            "CONFIGURE_CPPFLAGS": f"-I{sr_str}/include",
            "LDFLAGS": ldflags,
            "CONFIGURE_LDFLAGS": ldflags,
            "LDSHARED": f"{cc} -shared {ldflags}",
            "BLDSHARED": f"{cc} -shared {ldflags}",
            "LDCXXSHARED": f"{cxx} -shared {ldflags}",
            "EXT_SUFFIX": f".cpython-{py_nodot}-wasm64-linux-musl.so",
            "SOABI": f"cpython-{py_nodot}-wasm64-linux-musl",
            "SHLIB_SUFFIX": ".so",
            "INCLUDEPY": f"{sr_str}/include/python{py_ver}",
            "CONFINCLUDEPY": f"{sr_str}/include/python{py_ver}",
            "INCLUDEDIR": f"{sr_str}/include",
            "CONFINCLUDEDIR": f"{sr_str}/include",
            "LIBDIR": f"{sr_str}/lib",
            "MULTIARCH": "wasm64-linux-musl",
            "HOST_GNU_TYPE": TRIPLE,
        }
    )
    (cross_py / "_wasmos_sysconfigdata.py").write_text(
        f"# Auto-generated WasmOS target sysconfigdata\nbuild_time_vars = {btv!r}\n",
        encoding="utf-8",
    )

    shutil.rmtree(rootfs_dir, ignore_errors=True)
    shutil.rmtree(cache_dir, ignore_errors=True)
    print(f"Prepared WasmOS Wheel SDK (Python {py_ver}) at {sdk_dir}", flush=True)


if __name__ == "__main__":
    main()
