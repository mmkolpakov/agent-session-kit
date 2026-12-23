"""Optional SSH signature verification seam (`ssh-keygen -Y verify`) for multi-team sign-off.

Solo mode (no `ASKIT_ALLOWED_SIGNERS` configured): permits local unsigned human actions while
explicitly tagging them `status="unsigned-local"` (never claiming cryptographic verification).
Team mode (`ASKIT_ALLOWED_SIGNERS` or `--allowed-signers` configured): fails closed unless a
valid SSH signature over the canonical JSON payload verifies against `allowed_signers`.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_SIGNING_NAMESPACE = "askit"


def resolve_allowed_signers(explicit: str | None = None) -> str | None:
    raw = explicit if explicit is not None else os.environ.get("ASKIT_ALLOWED_SIGNERS")
    if not raw or not str(raw).strip():
        return None
    return os.path.abspath(os.path.expanduser(str(raw).strip()))


def canonical_payload_bytes(kind: str, fields: dict[str, Any]) -> bytes:
    clean_kind = str(kind).strip()
    if not clean_kind:
        raise ValueError("Signing payload kind must be non-empty.")
    if not isinstance(fields, dict):
        raise ValueError("Signing payload fields must be a dict.")
    obj = {"kind": clean_kind, "fields": fields}
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_canonical_payload(
    key_path: str | Path,
    *,
    kind: str,
    fields: dict[str, Any],
    out_sig_path: str | Path,
    signing_namespace: str = DEFAULT_SIGNING_NAMESPACE,
) -> Path:
    """Create a detached SSH signature (`ssh-keygen -Y sign`) over canonical payload bytes."""
    kp = Path(os.path.expanduser(str(key_path))).resolve()
    if not kp.is_file():
        raise FileNotFoundError(f"SSH private key not found: {kp}")
    payload = canonical_payload_bytes(kind, fields)
    with tempfile.TemporaryDirectory(prefix="askit-sign-") as td:
        msg_path = Path(td) / "payload.json"
        msg_path.write_bytes(payload)
        proc = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", str(kp), "-n", signing_namespace, str(msg_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"ssh-keygen -Y sign failed: {(proc.stderr or proc.stdout).strip()}")
        sig_src = Path(f"{msg_path}.sig")
        dst = Path(os.path.expanduser(str(out_sig_path))).resolve()
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(sig_src.read_bytes())
        return dst


def verify_human_authority(
    *,
    kind: str,
    fields: dict[str, Any],
    principal: str | None = None,
    signature_file: str | None = None,
    allowed_signers: str | None = None,
    signing_namespace: str = DEFAULT_SIGNING_NAMESPACE,
    require_verified: bool = False,
) -> dict[str, str]:
    """Verify human authority: unsigned-local in solo mode, fail-closed SSH verify in team/non-local mode."""
    signers = resolve_allowed_signers(allowed_signers)
    eff_principal = (principal or os.environ.get("USER") or "local").strip() or "local"

    if not signers:
        if require_verified:
            raise ValueError(
                "Verified SSH signature is required (non-local namespace or team policy): "
                "configure ASKIT_ALLOWED_SIGNERS / --allowed-signers and pass --principal + --signature."
            )
        if signature_file:
            raise ValueError(
                "Refusing to accept --signature without --allowed-signers or ASKIT_ALLOWED_SIGNERS."
            )
        return {"status": "unsigned-local", "principal": eff_principal}

    if not os.path.isfile(signers):
        raise FileNotFoundError(f"allowed_signers file not found: {signers}")
    if not signature_file or not str(signature_file).strip():
        raise ValueError(
            f"Team signing policy is active ({signers}): human authority requires --signature <file>."
        )
    sig_path = os.path.abspath(os.path.expanduser(str(signature_file).strip()))
    if not os.path.isfile(sig_path):
        raise FileNotFoundError(f"Signature file not found: {sig_path}")
    if not principal or not principal.strip():
        raise ValueError("Team signing policy requires explicit --principal (signer identity in allowed_signers).")

    payload = canonical_payload_bytes(kind, fields)
    proc = subprocess.run(
        [
            "ssh-keygen",
            "-Y",
            "verify",
            "-f",
            signers,
            "-I",
            principal.strip(),
            "-n",
            signing_namespace,
            "-s",
            sig_path,
        ],
        input=payload,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise ValueError(f"SSH signature verification failed for principal={principal!r}: {err}")
    return {
        "status": "ssh-verified",
        "principal": principal.strip(),
        "namespace": signing_namespace,
    }
