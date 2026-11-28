#!/usr/bin/env python3
"""Prepare `/tmp/wasmos-sdk` for cross-compiling `linux_wasm64` Python wheels:
  1. Fetches the digest-pinned WasmOS toolchain (`postlink`, `llvm`, `musl`, `libcxx`, `rustc`)
     from `wasmos-pkgs/toolchain` using `toolchain.toml` (never `:latest`).
  2. Pulls `musl`, `zlib`, `bzip2`, `xz`, `sqlite`, `ncurses`, `openssl`, and `python*`
     by immutable `@sha256:<manifest_digest>` from `ghcr.io/wasmos-pkgs/index:v<abi>` into `<sdk>/toolchain/sysroot`.
  3. Builds static `-fPIC` C libraries (`libyaml`, `jpeg-9f`, `libpng`, `libxml2`, `libxslt`).
  4. Derives the PIC `cdylib` Rust target JSON directly from `<sdk>/toolchain/rustc/bin/rustc`
     (single target source of truth, M0-04) and generates `pyo3` config.
  5. Generates `<sdk>/cross-python/{sitecustomize.py,_wasmos_sysconfigdata.py}`.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
import oci  # noqa: E402

TRIPLE = "wasm64-submilli-linux-musl"
BASE_OCI_PKGS = ["musl", "zlib", "bzip2", "xz", "sqlite", "ncurses", "openssl"]


def _load_fetch_toolchain():
    spec = importlib.util.spec_from_file_location("fetch_toolchain", SCRIPTS_DIR / "fetch-toolchain.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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


def pull_indexed_packages(
    org: str,
    abi_major: int,
    pkg_names: list[str],
    dest: pathlib.Path,
) -> dict[str, str]:
    """Pull `pkg_names` by immutable `@sha256:<manifest_digest>` from `index:v<abi_major>`."""
    idx = oci.fetch_index(org, abi_major)
    by_name = {str(p["name"]): p for p in idx.get("packages", [])}  # type: ignore[union-attr]
    pulled: dict[str, str] = {}
    for pkg in pkg_names:
        entry = by_name.get(pkg)
        if not entry:
            raise SystemExit(f"Package '{pkg}' not found in {org}/index:v{abi_major}")
        if int(entry.get("abi", 1)) != abi_major:
            raise SystemExit(
                f"ABI mismatch for '{pkg}': index entry has abi={entry.get('abi')!r}, expected {abi_major}"
            )
        md = str(entry.get("manifest_digest", ""))
        ld = str(entry.get("layer_digest", ""))
        if not md.startswith("sha256:"):
            raise SystemExit(f"Package '{pkg}' in index:v{abi_major} is missing a pinned sha256 manifest_digest")
        oci.pull_oci_archive(
            f"{org}/{pkg}",
            md,
            dest,
            expected_abi=abi_major,
            expected_manifest_digest=md,
            expected_layer_digest=ld or None,
        )
        pulled[pkg] = md
    return pulled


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
    """Derive a PIC `cdylib` target JSON directly from `<tc>/rustc/bin/rustc` (single target
    source of truth, M0-04) and generate the PIC linker wrapper + `pyo3` config.
    """
    py_nodot = py_ver.replace(".", "")
    rustc_bin = tc_dir / "rustc/bin/rustc"
    if not rustc_bin.is_file():
        raise SystemExit(f"Missing toolchain rustc at {rustc_bin}")

    env = os.environ.copy()
    env["RUSTC_BOOTSTRAP"] = "1"
    raw_spec = subprocess.check_output(
        [
            str(rustc_bin),
            "-Z",
            "unstable-options",
            "--print",
            "target-spec-json",
            "--target",
            TRIPLE,
        ],
        env=env,
        text=True,
    )
    spec = json.loads(raw_spec)
    spec.pop("is-builtin", None)
    spec["relocation-model"] = "pic"
    spec["position-independent-executables"] = True
    spec["dynamic-linking"] = True
    spec["has-rpath"] = True
    spec["crt-static-default"] = False
    spec["crt-static-respected"] = True
    spec["crt-static-allows-dylibs"] = True
    spec["dll-prefix"] = "lib"
    spec["dll-suffix"] = ".so"
    if spec.get("tls-model") == "local-exec":
        spec["tls-model"] = "local-dynamic"

    pic_target_dir = sdk_dir / "pic-target"
    pic_target_dir.mkdir(parents=True, exist_ok=True)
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sdk-dir", type=pathlib.Path, default=pathlib.Path("/tmp/wasmos-sdk"))
    parser.add_argument("--manifest", type=pathlib.Path, default=REPO_ROOT / "toolchain.toml")
    parser.add_argument("--org", default=os.environ.get("WASMOS_OCI_ORG", "wasmos-pkgs"))
    parser.add_argument("--python-version", default=os.environ.get("WASMOS_PYTHON_VERSION", "3.13"))
    args = parser.parse_args()

    fetch_tc = _load_fetch_toolchain()
    manifest_path = args.manifest.resolve()
    abi_major = int(fetch_tc.get_abi_major(manifest_path))
    tc_digest = str(fetch_tc.get_toolchain_digest(manifest_path))

    py_ver = args.python_version.strip()
    py_nodot = py_ver.replace(".", "")
    py_pkg = python_oci_pkg(py_ver)
    oci_pkgs = [*BASE_OCI_PKGS, py_pkg]

    sdk_dir = args.sdk_dir.resolve()
    sdk_dir.mkdir(parents=True, exist_ok=True)
    tc_dir = sdk_dir / "toolchain"
    rootfs_dir = sdk_dir / "rootfs"
    cache_dir = sdk_dir / "src-cache"
    tc_cache = sdk_dir / "tc-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    tc_cache.mkdir(parents=True, exist_ok=True)

    # Preserve any cached static PIC libs if actions/cache restored `<sdk>/cached-sysroot`
    cached_sr = sdk_dir / "cached-sysroot"

    if not (tc_dir / f"bin/{TRIPLE}-clang").is_file():
        run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "fetch-toolchain.py"),
                "--manifest",
                str(manifest_path),
                "--dest",
                str(tc_dir),
                "--cache-dir",
                str(tc_cache),
            ]
        )
    install_sanitized_cc_wrappers(tc_dir)

    sysroot = tc_dir / "sysroot"
    # `wasmos-pkgs/toolchain` libcxx archives `Unwind-wasm.o` into `libc++abi.a`.
    # Provide `libunwind.a -> libc++abi.a` symlink for builds that explicitly pass `-lunwind`.
    libunwind_a = sysroot / "lib/libunwind.a"
    if (sysroot / "lib/libc++abi.a").is_file() and not (libunwind_a.exists() or libunwind_a.is_symlink()):
        os.symlink("libc++abi.a", libunwind_a)

    sdk_sysroot_link = sdk_dir / "sysroot"
    if not sdk_sysroot_link.exists() and not sdk_sysroot_link.is_symlink():
        sdk_sysroot_link.symlink_to("toolchain/sysroot")

    if cached_sr.is_dir():
        copy_merge(cached_sr, sysroot)

    if not (sysroot / f"include/python{py_ver}/Python.h").is_file():
        rootfs_dir.mkdir(parents=True, exist_ok=True)
        pull_indexed_packages(args.org, abi_major, oci_pkgs, rootfs_dir)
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
    fix_pkgconfig_prefixes(sysroot)

    # Save built static PIC libraries into `cached-sysroot` for GitHub Actions cache
    cached_sr.mkdir(parents=True, exist_ok=True)
    for rel in (
        "lib/libyaml.a",
        "lib/libjpeg.a",
        "lib/libpng16.a",
        "lib/libpng.a",
        "lib/libxml2.a",
        "lib/libxslt.a",
        "lib/libexslt.a",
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
    for dir_rel in ("include/libxml2", "include/libxslt", "include/libexslt", "include/libpng16", "lib/pkgconfig", "bin"):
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
    (sdk_dir / "sdk-abi-major.txt").write_text(f"{abi_major}\n", encoding="utf-8")
    (sdk_dir / "sdk-toolchain-digest.txt").write_text(f"{tc_digest}\n", encoding="utf-8")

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
    shutil.rmtree(tc_cache, ignore_errors=True)
    print(f"Prepared WasmOS Wheel SDK (Python {py_ver}, ABI v{abi_major}, {tc_digest[:19]}...) at {sdk_dir}", flush=True)


if __name__ == "__main__":
    main()
