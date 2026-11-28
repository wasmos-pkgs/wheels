#!/usr/bin/env python3
"""Minimal zero-dependency OCI Distribution v2 client for pulling digest-pinned
ABI-versioned packages from `ghcr.io/wasmos-pkgs/*` (never `:latest`).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import pathlib
import subprocess
import tarfile
import urllib.error
import urllib.parse
import urllib.request

REGISTRY = os.environ.get("WASMOS_OCI_REGISTRY", "ghcr.io")
ABI_LABEL_KEY = "org.wasmos.abi"
OCI_MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return f"sha256:{h.hexdigest()}"


def _scheme() -> str:
    if REGISTRY == "localhost" or REGISTRY.startswith(("localhost:", "127.0.0.1", "[::1]")):
        return "http"
    return "https"


def get_bearer_token(repo: str, actions: str = "pull") -> str:
    if _scheme() == "http":
        return ""
    token_env = os.environ.get("GHCR_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    user_env = os.environ.get("GHCR_USER") or os.environ.get("GITHUB_ACTOR") or "wasmos-pkgs"
    query = urllib.parse.urlencode({"service": REGISTRY, "scope": f"repository:{repo}:{actions}"})
    url = f"https://{REGISTRY}/token?{query}"
    attempts: list[str | None] = []
    if token_env:
        attempts.append(base64.b64encode(f"{user_env}:{token_env}".encode("utf-8")).decode("ascii"))
    attempts.append(None)

    last_err: Exception | None = None
    for basic in attempts:
        req = urllib.request.Request(url)
        if basic is not None:
            req.add_header("Authorization", f"Basic {basic}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            tok = data.get("token") or data.get("access_token")
            if tok:
                return str(tok)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Failed acquiring {REGISTRY} pull token for {repo}: {last_err}")


def _verify_manifest_abi(repo: str, ref: str, manifest: dict[str, object], expected_abi: int | None) -> None:
    if expected_abi is None:
        return
    annotations = manifest.get("annotations")
    raw_abi = annotations.get(ABI_LABEL_KEY) if isinstance(annotations, dict) else None
    if raw_abi is None:
        if expected_abi > 1:
            raise RuntimeError(
                f"ABI mismatch: {repo} ({ref}) is missing {ABI_LABEL_KEY} annotation, expected ABI v{expected_abi}"
            )
        return
    if int(str(raw_abi).strip()) != expected_abi:
        raise RuntimeError(
            f"ABI mismatch: {repo} ({ref}) declares {ABI_LABEL_KEY}={raw_abi!r}, expected {expected_abi}"
        )


def fetch_manifest(
    repo: str,
    ref: str,
    *,
    expected_abi: int | None = None,
) -> tuple[dict[str, object], str, str]:
    token = get_bearer_token(repo, "pull")
    base = f"{_scheme()}://{REGISTRY}"
    headers = {
        "Accept": f"{OCI_MANIFEST_MEDIA_TYPE}, application/vnd.docker.distribution.manifest.v2+json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{base}/v2/{repo}/manifests/{ref}", headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
    actual_digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    if ref.startswith("sha256:") and actual_digest != ref:
        raise RuntimeError(f"Manifest digest mismatch for {repo}@{ref}: got {actual_digest}")
    manifest = json.loads(raw.decode("utf-8"))
    _verify_manifest_abi(repo, ref, manifest, expected_abi)
    return manifest, actual_digest, token


def fetch_index(org: str, abi_major: int) -> dict[str, object]:
    """Fetch and validate `ghcr.io/<org>/index:v<abi_major>` (never `:latest`)."""
    repo = f"{org}/index"
    tag = f"v{abi_major}"
    manifest, _, token = fetch_manifest(repo, tag, expected_abi=abi_major)
    layers = manifest.get("layers", [])
    if not layers:
        raise RuntimeError(f"Index manifest {repo}:{tag} has no layers")
    layer_digest = str(layers[0]["digest"])
    base = f"{_scheme()}://{REGISTRY}"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = urllib.request.Request(f"{base}/v2/{repo}/blobs/{layer_digest}", headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        payload = resp.read()
    actual = f"sha256:{hashlib.sha256(payload).hexdigest()}"
    if actual != layer_digest:
        raise RuntimeError(f"Index layer digest mismatch: expected {layer_digest}, got {actual}")
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tf:
        for member in tf.getmembers():
            if member.name.lstrip("./") == "index.json":
                f = tf.extractfile(member)
                assert f is not None
                doc = json.loads(f.read().decode("utf-8"))
                if int(doc.get("abi", 1)) != abi_major:
                    raise RuntimeError(
                        f"ABI mismatch: {repo}:{tag} index.json declares abi={doc.get('abi')!r}, expected {abi_major}"
                    )
                return doc
    raise RuntimeError(f"{repo}:{tag} did not contain index.json")


def pull_oci_archive(
    repo: str,
    ref: str,
    dest: pathlib.Path,
    *,
    expected_abi: int | None = None,
    expected_manifest_digest: str | None = None,
    expected_layer_digest: str | None = None,
) -> tuple[str, str]:
    manifest, manifest_digest, token = fetch_manifest(repo, ref, expected_abi=expected_abi)
    if expected_manifest_digest and manifest_digest != expected_manifest_digest:
        raise RuntimeError(
            f"Manifest digest mismatch for {repo} ({ref}): expected {expected_manifest_digest}, got {manifest_digest}"
        )
    layers = manifest.get("layers", [])
    if not layers:
        raise RuntimeError(f"Manifest {repo} ({ref}) has no layers")
    first_layer = str(layers[0]["digest"])
    if expected_layer_digest and first_layer != expected_layer_digest:
        raise RuntimeError(
            f"Layer digest mismatch for {repo} ({ref}): expected {expected_layer_digest}, got {first_layer}"
        )

    base = f"{_scheme()}://{REGISTRY}"
    dest.mkdir(parents=True, exist_ok=True)
    for layer in layers:
        digest = str(layer["digest"])
        is_zstd = "zstd" in str(layer.get("mediaType", ""))
        suffix = ".tar.zst" if is_zstd else ".tar.gz"
        tmp_blob = dest / f".oci-layer-{digest.split(':')[-1][:12]}{suffix}"
        try:
            cmd = ["curl", "-fsSL", "-o", str(tmp_blob)]
            if token:
                cmd.extend(["-H", f"Authorization: Bearer {token}"])
            cmd.append(f"{base}/v2/{repo}/blobs/{digest}")
            subprocess.run(cmd, check=True)
            actual = sha256_file(tmp_blob)
            if actual != digest:
                raise RuntimeError(f"Digest mismatch for {repo} ({ref}): expected {digest}, got {actual}")
            tar_cmd = ["tar", "--zstd" if is_zstd else "-z", "-xf", str(tmp_blob), "-C", str(dest)]
            subprocess.run(tar_cmd, check=True)
        finally:
            if tmp_blob.exists():
                tmp_blob.unlink()
    sep = "@" if ref.startswith("sha256:") else ":"
    print(f"Pulled {REGISTRY}/{repo}{sep}{ref} -> {dest}", flush=True)
    return manifest_digest, first_layer


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_pull = sub.add_parser("pull")
    p_pull.add_argument("--repo", required=True)
    p_pull.add_argument("--ref", required=True, help="ABI-versioned tag or sha256:... digest")
    p_pull.add_argument("--dest", type=pathlib.Path, required=True)
    p_pull.add_argument("--abi", type=int, default=None)
    args = parser.parse_args()
    if args.cmd == "pull":
        pull_oci_archive(args.repo, args.ref, args.dest, expected_abi=args.abi)


if __name__ == "__main__":
    main()
