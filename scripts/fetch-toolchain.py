#!/usr/bin/env python3
"""Download, verify by pinned SHA-256 digest, and assemble the WasmOS toolchain from
`wasmos-pkgs/toolchain` GitHub Releases (configured in `toolchain.toml`).

Digests are pinned in `[toolchain.digests]` inside `toolchain.toml`; builds never
trust unpinned remote checksums. Use `--update-digests` when intentionally bumping
toolchain release tags in `toolchain.toml`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import toml_loader as tomllib  # noqa: E402

TRIPLE = "wasm64-submilli-linux-musl"
DEFAULT_MANIFEST = REPO_ROOT / "toolchain.toml"


def detect_host() -> str:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    os_part = {"linux": "linux", "darwin": "darwin", "windows": "windows"}.get(sys_name, sys_name)
    arch_part = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(mach, mach)
    return f"{os_part}-{arch_part}"


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def normalize_sha256(raw: str) -> str:
    val = raw.strip().lower()
    if val.startswith("sha256:"):
        val = val[len("sha256:") :]
    if len(val) != 64 or any(c not in "0123456789abcdef" for c in val):
        raise SystemExit(f"Invalid SHA-256 digest in toolchain.toml: {raw!r}")
    return val


def load_toolchain_manifest(manifest_path: pathlib.Path = DEFAULT_MANIFEST) -> dict[str, object]:
    data = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    abi_sec = data.get("abi")
    if not isinstance(abi_sec, dict) or "major" not in abi_sec:
        raise SystemExit(f"{manifest_path} is missing `[abi] major = <N>`")
    abi_major = int(abi_sec["major"])
    if abi_major < 1:
        raise SystemExit(f"Invalid ABI major version {abi_major} in {manifest_path}")

    tc = data.get("toolchain")
    if not isinstance(tc, dict):
        raise SystemExit(f"{manifest_path} is missing `[toolchain]` section")

    raw_digests = tc.get("digests")
    if not isinstance(raw_digests, dict) or not raw_digests:
        raise SystemExit(
            f"{manifest_path} is missing `[toolchain.digests]` pinned SHA-256 digests"
        )
    digests = {str(k): f"sha256:{normalize_sha256(str(v))}" for k, v in raw_digests.items()}
    return {
        "abi_major": abi_major,
        "repo": str(tc["repo"]),
        "release": str(tc.get("release", "")).strip(),
        "postlink": str(tc["postlink"]),
        "llvm": str(tc["llvm"]),
        "musl": str(tc["musl"]),
        "libcxx": str(tc.get("libcxx", "")),
        "rustc": str(tc["rustc"]),
        "digests": digests,
    }


def get_abi_major(manifest_path: pathlib.Path = DEFAULT_MANIFEST) -> int:
    return int(load_toolchain_manifest(manifest_path)["abi_major"])


def get_toolchain_digest(manifest_path: pathlib.Path = DEFAULT_MANIFEST) -> str:
    """Return a stable SHA-256 fingerprint of the pinned ABI + toolchain + digests."""
    cfg = load_toolchain_manifest(manifest_path)
    canonical = json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def download_url(url: str, dest: pathlib.Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url)
    tok = (
        os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or os.environ.get("GHCR_TOKEN")
        or ""
    )
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=300) as resp, tmp.open("wb") as f:
        shutil.copyfileobj(resp, f)
    tmp.replace(dest)


def fetch_and_extract(
    repo: str,
    tag: str,
    asset: str,
    cache_dir: pathlib.Path,
    dest_dir: pathlib.Path,
    *,
    expected_digest: str | None = None,
    manifest_path: pathlib.Path = DEFAULT_MANIFEST,
) -> str:
    """Download `asset` from GitHub Release `tag`, verify its pinned SHA-256 digest, and extract it."""
    if expected_digest is None:
        cfg = load_toolchain_manifest(manifest_path)
        digests = cfg["digests"]
        assert isinstance(digests, dict)
        if asset not in digests:
            raise SystemExit(
                f"Asset '{asset}' has no pinned SHA-256 digest in {manifest_path} ([toolchain.digests]). "
                f"Run `python3 scripts/fetch-toolchain.py --update-digests` after publishing the release."
            )
        expected_digest = str(digests[asset])

    expected_hex = normalize_sha256(expected_digest)
    base = f"https://github.com/{repo}/releases/download/{tag}"

    archive = cache_dir / asset
    if not archive.is_file() or sha256_file(archive) != expected_hex:
        print(f"Downloading {base}/{asset} (pinned sha256:{expected_hex[:12]}...)", flush=True)
        download_url(f"{base}/{asset}", archive)
        actual = sha256_file(archive)
        if actual != expected_hex:
            archive.unlink(missing_ok=True)
            raise SystemExit(
                f"Pinned SHA-256 mismatch for {asset}: expected sha256:{expected_hex}, got sha256:{actual}"
            )
    else:
        print(f"Using cached {asset} (pinned sha256:{expected_hex[:12]}... OK)", flush=True)

    dest_dir.mkdir(parents=True, exist_ok=True)
    zstd_proc = subprocess.Popen(["zstd", "-dc", str(archive)], stdout=subprocess.PIPE)
    assert zstd_proc.stdout is not None
    tar_proc = subprocess.Popen(["tar", "-xf", "-", "-C", str(dest_dir)], stdin=zstd_proc.stdout)
    zstd_proc.stdout.close()
    tar_rc = tar_proc.wait()
    zstd_rc = zstd_proc.wait()
    if tar_rc != 0 or zstd_rc != 0:
        raise SystemExit(f"Failed to extract {archive} (zstd={zstd_rc}, tar={tar_rc})")
    return f"sha256:{expected_hex}"


def update_digests(manifest_path: pathlib.Path, cache_dir: pathlib.Path) -> None:
    """Refresh `[toolchain.digests]` in `manifest_path` from release `SHA256SUMS.txt`."""
    data = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    abi_major = int(data["abi"]["major"])  # type: ignore[index]
    tc = data["toolchain"]  # type: ignore[index]
    assert isinstance(tc, dict)
    repo = str(tc["repo"])
    release = str(tc.get("release", "")).strip()
    tool_order = ("postlink", "llvm", "musl", "libcxx", "rustc")

    new_digests: list[tuple[str, str]] = []
    cache_dir.mkdir(parents=True, exist_ok=True)
    if release:
        sums_url = f"https://github.com/{repo}/releases/download/{release}/SHA256SUMS.txt"
        sums_path = cache_dir / f"{release}-SHA256SUMS.txt"
        print(f"Fetching {sums_url}", flush=True)
        download_url(sums_url, sums_path)
        prefixes = tuple(f"{str(tc.get(k, '')).strip()}-" for k in tool_order if str(tc.get(k, "")).strip())
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            parts = line.strip().split()
            if len(parts) < 2:
                continue
            digest_hex = normalize_sha256(parts[0])
            asset_name = parts[1]
            if asset_name.startswith("llvm-dev-"):
                continue
            if prefixes and not asset_name.startswith(prefixes):
                continue
            new_digests.append((asset_name, f"sha256:{digest_hex}"))
    else:
        for key in tool_order:
            tag = str(tc.get(key, "")).strip()
            if not tag:
                continue
            sums_url = f"https://github.com/{repo}/releases/download/{tag}/{tag}-SHA256SUMS.txt"
            sums_path = cache_dir / f"{tag}-SHA256SUMS.txt"
            print(f"Fetching {sums_url}", flush=True)
            download_url(sums_url, sums_path)
            for line in sums_path.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split()
                if len(parts) < 2:
                    continue
                digest_hex = normalize_sha256(parts[0])
                asset_name = parts[1]
                if asset_name.startswith("llvm-dev-"):
                    continue
                new_digests.append((asset_name, f"sha256:{digest_hex}"))

    lines = [
        "[abi]",
        f"major = {abi_major}",
        "",
        "[toolchain]",
        f'repo = "{repo}"',
    ]
    if release:
        lines.append(f'release = "{release}"')
    for key in tool_order:
        val = str(tc.get(key, "")).strip()
        if val:
            lines.append(f'{key} = "{val}"')
    lines.extend(["", "[toolchain.digests]"])
    for asset_name, digest in new_digests:
        lines.append(f'"{asset_name}" = "{digest}"')
    manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Updated {len(new_digests)} pinned digests in {manifest_path}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch digest-pinned WasmOS toolchain releases")
    parser.add_argument("--manifest", type=pathlib.Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--dest", type=pathlib.Path, default=None)
    parser.add_argument("--cache-dir", type=pathlib.Path, default=REPO_ROOT / "build/_toolchain-cache")
    parser.add_argument("--host", default=detect_host())
    parser.add_argument(
        "--update-digests",
        action="store_true",
        help="Refresh [toolchain.digests] in toolchain.toml from release SHA256SUMS.txt",
    )
    args = parser.parse_args()

    if args.update_digests:
        update_digests(args.manifest.resolve(), args.cache_dir.resolve())
        return
    if args.dest is None:
        parser.error("--dest is required unless --update-digests is set")

    manifest_path = args.manifest.resolve()
    cfg = load_toolchain_manifest(manifest_path)
    repo = str(cfg["repo"])
    release = str(cfg.get("release", "")).strip()
    postlink_tag = str(cfg["postlink"])
    llvm_tag = str(cfg["llvm"])
    musl_tag = str(cfg["musl"])
    libcxx_tag = str(cfg["libcxx"])
    rustc_tag = str(cfg["rustc"])

    dest = args.dest.resolve()
    cache_dir = args.cache_dir.resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)

    hid = args.host
    fetch_and_extract(repo, release or postlink_tag, f"{postlink_tag}-{hid}.tar.zst", cache_dir, dest, manifest_path=manifest_path)
    fetch_and_extract(repo, release or llvm_tag, f"{llvm_tag}-{hid}.tar.zst", cache_dir, dest, manifest_path=manifest_path)
    fetch_and_extract(repo, release or musl_tag, f"{musl_tag}-wasm64.tar.zst", cache_dir, dest, manifest_path=manifest_path)
    if libcxx_tag:
        fetch_and_extract(repo, release or libcxx_tag, f"{libcxx_tag}-wasm64.tar.zst", cache_dir, dest, manifest_path=manifest_path)
    fetch_and_extract(repo, release or rustc_tag, f"{rustc_tag}-{hid}.tar.zst", cache_dir, dest / "rustc", manifest_path=manifest_path)

    # Place wasmos-postlink beside clang so Clang locates it via GetProgramPath
    postlink_src = dest / "bin/wasmos-postlink"
    postlink_dst = dest / "llvm/bin/wasmos-postlink"
    if not postlink_src.is_file():
        raise SystemExit(f"Missing {postlink_src}")
    shutil.copy2(postlink_src, postlink_dst)
    postlink_dst.chmod(0o755)

    # Place compiler-rt builtins in Clang's resource directory
    builtins_a = dest / "sysroot/lib/libclang_rt.builtins-wasm64.a"
    if not builtins_a.is_file():
        raise SystemExit(f"Missing {builtins_a}")
    resource_dir = subprocess.check_output(
        [str(dest / "llvm/bin/clang"), f"--target={TRIPLE}", "-print-resource-dir"],
        text=True,
    ).strip()
    for dst in (
        pathlib.Path(resource_dir) / "lib/linux/libclang_rt.builtins-wasm64.a",
        pathlib.Path(resource_dir) / "lib/wasm64-unknown-linux-musl/libclang_rt.builtins.a",
    ):
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(builtins_a, dst)

    tc_digest = get_toolchain_digest(manifest_path)
    print(f"Assembled WasmOS toolchain ({hid}, ABI v{cfg['abi_major']}, {tc_digest[:19]}...) -> {dest}", flush=True)


if __name__ == "__main__":
    main()
