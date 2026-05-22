"""Artifact store implementation for EAGV3 Session 6.
Content-addressable parallel store for large tool payloads (>4KB).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from schemas import Artifact

ARTIFACTS_DIR = Path("state/artifacts")


class ArtifactStore:
    def __init__(self, store_dir: Path = ARTIFACTS_DIR):
        self.store_dir = store_dir
        self.store_dir.mkdir(parents=True, exist_ok=True)

    def put(self, blob: bytes, *, content_type: str, source: str, descriptor: str) -> str:
        """Store raw bytes content-addressably if not already present.
        Returns the artifact handle string (art:<sha256-prefix>).
        """
        # Compute SHA-256 hash and take first 16 characters for the prefix
        sha256_hash = hashlib.sha256(blob).hexdigest()
        artifact_id = f"art:{sha256_hash[:16]}"

        bin_path = self.store_dir / f"{artifact_id}.bin"
        json_path = self.store_dir / f"{artifact_id}.json"

        # Write raw bytes (deduplicating if identical file already exists)
        if not bin_path.exists():
            bin_path.write_bytes(blob)

        # Write metadata JSON matching Artifact schema
        meta = Artifact(
            id=artifact_id,
            content_type=content_type,
            size_bytes=len(blob),
            source=source,
            descriptor=descriptor
        )
        json_path.write_text(meta.model_dump_json(indent=2), encoding="utf-8")

        return artifact_id

    def get_bytes(self, artifact_id: str) -> bytes:
        """Retrieve raw bytes for a given artifact handle."""
        bin_path = self.store_dir / f"{artifact_id}.bin"
        if not bin_path.exists():
            raise FileNotFoundError(f"Artifact binary not found: {artifact_id}")
        return bin_path.read_bytes()

    def get_meta(self, artifact_id: str) -> Artifact:
        """Retrieve metadata for a given artifact handle as an Artifact Pydantic model."""
        json_path = self.store_dir / f"{artifact_id}.json"
        if not json_path.exists():
            raise FileNotFoundError(f"Artifact metadata not found: {artifact_id}")
        return Artifact.model_validate_json(json_path.read_text(encoding="utf-8"))

    def exists(self, artifact_id: str) -> bool:
        """Check if both binary and metadata files exist for the artifact handle."""
        bin_path = self.store_dir / f"{artifact_id}.bin"
        json_path = self.store_dir / f"{artifact_id}.json"
        return bin_path.exists() and json_path.exists()
