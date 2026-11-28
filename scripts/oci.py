#!/usr/bin/env python3
"""Minimal zero-dependency OCI Distribution v2 client for pulling `ghcr.io/wasmos-pkgs/*`."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pathlib
import subprocess
import urllib.error
import urllib.parse
import urllib.request

REGISTRY = os.environ.get("WASMOS_OCI_REGISTRY", "ghcr.io")
OCI_MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return f"sha256:{h.hexdigest()}"


def get_bearer_token(repo: str, actions: str = "pull") -> str:
    token_env = os.environ.get("GHCR_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    user_env = os.environ.get("GHCR_USER") or os.environ.get("GITHUB_ACTOR") or "wasmos-pkgs"
    query = urllib.parse.urlencode({"service": REGISTRY, "scope": f"repository:{repo}:{actions}"})
    req = urllib.request.Request(f"https://{REGISTRY}/token?{query}")
    if token_env:
        basic = base64.b64encode(f"{user_env}:{token_env}".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {basic}")
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tok = data.get("token") or data.get("access_token")
    if not tok:
        raise RuntimeError(f"Missing token in {REGISTRY} auth response")
    return str(tok)


def pull_oci_archive(repo: str, tag: str, dest: pathlib.Path) -> None:
    token = get_bearer_token(repo, "pull")
    base = f"https://{REGISTRY}"
    req = urllib.request.Request(
        f"{base}/v2/{repo}/manifests/{tag}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": f"{OCI_MANIFEST_MEDIA_TYPE}, application/vnd.docker.distribution.manifest.v2+json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        manifest = json.loads(resp.read().decode("utf-8"))
    layers = manifest.get("layers", [])
    if not layers:
        raise RuntimeError(f"Manifest {repo}:{tag} has no layers")

    dest.mkdir(parents=True, exist_ok=True)
    for layer in layers:
        digest = layer["digest"]
        is_zstd = "zstd" in layer.get("mediaType", "")
        suffix = ".tar.zst" if is_zstd else ".tar.gz"
        tmp_blob = dest / f".oci-layer-{digest.split(':')[-1][:12]}{suffix}"
        try:
            subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "-H",
                    f"Authorization: Bearer {token}",
                    "-o",
                    str(tmp_blob),
                    f"{base}/v2/{repo}/blobs/{digest}",
                ],
                check=True,
            )
            actual = sha256_file(tmp_blob)
            if actual != digest:
                raise RuntimeError(f"Digest mismatch for {repo}:{tag}: expected {digest}, got {actual}")
            tar_cmd = ["tar", "--zstd" if is_zstd else "-z", "-xf", str(tmp_blob), "-C", str(dest)]
            subprocess.run(tar_cmd, check=True)
        finally:
            if tmp_blob.exists():
                tmp_blob.unlink()
    print(f"Pulled {REGISTRY}/{repo}:{tag} -> {dest}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_pull = sub.add_parser("pull")
    p_pull.add_argument("--repo", required=True)
    p_pull.add_argument("--tag", default="latest")
    p_pull.add_argument("--dest", type=pathlib.Path, required=True)
    args = parser.parse_args()
    if args.cmd == "pull":
        pull_oci_archive(args.repo, args.tag, args.dest)


if __name__ == "__main__":
    main()
