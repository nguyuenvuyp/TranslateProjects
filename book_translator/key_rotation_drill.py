from __future__ import annotations

import argparse
import base64
import json
import os
import tempfile
from pathlib import Path

from .storage import EncryptedObjectStorage, LocalObjectStorage


def encoded_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")


def run_drill() -> dict[str, object]:
    object_key = "tenants/drill/jobs/key-rotation/artifact.bin"
    plaintext = b"document-ai artifact key rotation evidence"
    old_key = encoded_key()
    new_key = encoded_key()

    with tempfile.TemporaryDirectory(prefix="document-ai-key-rotation-") as temporary:
        root = Path(temporary)
        inner = LocalObjectStorage(root)
        old_storage = EncryptedObjectStorage(
            inner, old_key, active_key_id="old-version"
        )
        old_storage.put_bytes(object_key, plaintext, "application/octet-stream")
        raw_path = root / ".platform" / "objects" / object_key
        old_ciphertext = raw_path.read_bytes()

        rotating_storage = EncryptedObjectStorage(
            inner,
            new_key,
            active_key_id="new-version",
            decryption_keys={"old-version": old_key},
        )
        recovered_before_rewrap = root / "before.bin"
        rotating_storage.download_file(object_key, recovered_before_rewrap)
        rotating_storage.put_bytes(
            object_key, recovered_before_rewrap.read_bytes(), "application/octet-stream"
        )
        new_ciphertext = raw_path.read_bytes()

        new_only_storage = EncryptedObjectStorage(
            inner, new_key, active_key_id="new-version"
        )
        recovered_after_rewrap = root / "after.bin"
        new_only_storage.download_file(object_key, recovered_after_rewrap)

        checks = {
            "old_ciphertext_hides_plaintext": plaintext not in old_ciphertext,
            "old_object_readable_during_rotation": recovered_before_rewrap.read_bytes()
            == plaintext,
            "rewrap_changed_ciphertext": new_ciphertext != old_ciphertext,
            "new_key_id_present": b"new-version" in new_ciphertext,
            "new_only_keyring_reads_rewrapped_object": recovered_after_rewrap.read_bytes()
            == plaintext,
        }
        return {
            "schema_version": 1,
            "drill": "artifact_encryption_key_rotation",
            "storage_backend": "temporary-local",
            "algorithm": "AES-256-GCM",
            "checks": checks,
            "passed": all(checks.values()),
            "note": (
                "This deterministic local drill validates keyring compatibility and rewrap; "
                "production KMS rotation remains environment-specific."
            ),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the artifact key-rotation safety drill.")
    parser.add_argument("--report", type=Path, help="Optional atomic JSON evidence output")
    args = parser.parse_args()
    report = run_drill()
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    print(payload, end="")
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.report.with_suffix(args.report.suffix + ".tmp")
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(args.report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
