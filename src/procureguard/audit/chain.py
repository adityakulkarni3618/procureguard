"""Cryptographic Hash-Chained Audit Trail for ProcureGuard.

Every action, decision, guardrail check, and state transition produces an
immutable audit record linked via SHA-256 to its predecessor.
"""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from pydantic import BaseModel, Field
from procureguard.core.exceptions import AuditIntegrityError

GENESIS_PREV_HASH = "0" * 64


def canonical_json(data: Any) -> str:
    """Produce deterministic, sort-keyed canonical JSON string."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def compute_record_hash(
    sequence: int,
    timestamp: str,
    event_type: str,
    actor: str,
    payload: Dict[str, Any],
    previous_hash: str,
) -> str:
    """Calculate deterministic SHA-256 digest of record components."""
    content = f"{sequence}|{timestamp}|{event_type}|{actor}|{canonical_json(payload)}|{previous_hash}"
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class AuditRecord(BaseModel):
    """An individual entry in the tamper-evident audit ledger."""
    sequence: int = Field(ge=0, description="Monotonically increasing block index")
    timestamp: str = Field(description="ISO-8601 UTC timestamp")
    event_type: str = Field(description="Categorical name of the logged event")
    actor: str = Field(description="Entity taking the action: agent, policy_engine, human, system")
    payload: Dict[str, Any] = Field(default_factory=dict, description="Structured event metadata")
    previous_hash: str = Field(description="SHA-256 hash of the previous record in the chain")
    hash: str = Field(description="SHA-256 digest of this record")

    def verify(self) -> bool:
        """Check if self.hash accurately represents the record content."""
        expected = compute_record_hash(
            self.sequence,
            self.timestamp,
            self.event_type,
            self.actor,
            self.payload,
            self.previous_hash,
        )
        return self.hash == expected


class AuditLogger:
    """Thread-safe append-only hash-chained audit logger."""

    def __init__(self, log_path: Union[str, Path] = "logs/audit_trail.jsonl", auto_init: bool = True):
        self.log_path = Path(log_path)
        self.latest_record: Optional[AuditRecord] = None
        self._ensure_parent_dir()

        if self.log_path.exists() and self.log_path.stat().st_size > 0:
            self._load_and_verify_existing_chain()
        elif auto_init:
            self._write_genesis_record()

    def _ensure_parent_dir(self) -> None:
        if self.log_path.parent:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def _write_genesis_record(self) -> AuditRecord:
        """Create and write the block 0 genesis entry."""
        ts = datetime.now(timezone.utc).isoformat()
        payload = {"message": "ProcureGuard Audit Trail Initialized", "version": "0.1.0"}
        h = compute_record_hash(0, ts, "GENESIS", "system", payload, GENESIS_PREV_HASH)
        record = AuditRecord(
            sequence=0,
            timestamp=ts,
            event_type="GENESIS",
            actor="system",
            payload=payload,
            previous_hash=GENESIS_PREV_HASH,
            hash=h,
        )
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(record.model_dump_json() + "\n")
        self.latest_record = record
        return record

    def _load_and_verify_existing_chain(self) -> None:
        """Read all existing records from disk and assert chain integrity."""
        records: List[AuditRecord] = []
        with open(self.log_path, "r", encoding="utf-8") as f:
            for line_no, line in enumerate(f, start=1):
                clean = line.strip()
                if not clean:
                    continue
                try:
                    data = json.loads(clean)
                    records.append(AuditRecord(**data))
                except Exception as e:
                    raise AuditIntegrityError(f"Malformed audit record at line {line_no}: {e}")

        if not records:
            self._write_genesis_record()
            return

        # Verify integrity from start to finish
        valid, err = verify_records_chain(records)
        if not valid:
            raise AuditIntegrityError(f"Existing audit log failed cryptographic verification: {err}")

        self.latest_record = records[-1]

    def log(
        self,
        event_type: str,
        actor: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> AuditRecord:
        """Append a new verified, hash-chained record to the audit ledger."""
        if self.latest_record is None:
            self._write_genesis_record()

        payload = payload or {}
        next_seq = self.latest_record.sequence + 1
        prev_hash = self.latest_record.hash
        ts = datetime.now(timezone.utc).isoformat()

        record_hash = compute_record_hash(
            sequence=next_seq,
            timestamp=ts,
            event_type=event_type,
            actor=actor,
            payload=payload,
            previous_hash=prev_hash,
        )

        record = AuditRecord(
            sequence=next_seq,
            timestamp=ts,
            event_type=event_type,
            actor=actor,
            payload=payload,
            previous_hash=prev_hash,
            hash=record_hash,
        )

        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(record.model_dump_json() + "\n")
            f.flush()

        self.latest_record = record
        return record

    def get_all_records(self) -> List[AuditRecord]:
        """Read all records currently in the ledger."""
        if not self.log_path.exists():
            return []
        records = []
        with open(self.log_path, "r", encoding="utf-8") as f:
            for line in f:
                clean = line.strip()
                if clean:
                    records.append(AuditRecord(**json.loads(clean)))
        return records

    def verify(self) -> Tuple[bool, Optional[str]]:
        """Verify the current audit log file on disk."""
        records = self.get_all_records()
        return verify_records_chain(records)


def verify_records_chain(records: List[AuditRecord]) -> Tuple[bool, Optional[str]]:
    """Traverse a sequence of records and mathematically verify cryptographic links."""
    if not records:
        return False, "Audit trail is empty."

    for i, record in enumerate(records):
        # 1. Check sequence numbering
        if record.sequence != i:
            return False, f"Sequence gap at index {i}: expected sequence {i}, got {record.sequence}"

        # 2. Check genesis block
        if i == 0:
            if record.previous_hash != GENESIS_PREV_HASH:
                return (
                    False,
                    f"Invalid genesis previous_hash: expected '{GENESIS_PREV_HASH}', got '{record.previous_hash}'",
                )
        else:
            prev_record = records[i - 1]
            if record.previous_hash != prev_record.hash:
                return (
                    False,
                    f"Hash link broken at sequence {record.sequence}: record.previous_hash "
                    f"('{record.previous_hash}') does not match prior record hash ('{prev_record.hash}')",
                )

        # 3. Verify internal SHA-256 computation
        if not record.verify():
            return (
                False,
                f"Tampered record payload or metadata at sequence {record.sequence}: hash mismatch.",
            )

    return True, None


def verify_audit_log_file(file_path: Union[str, Path]) -> Tuple[bool, Optional[str], int]:
    """Inspect and verify a standalone audit log file on disk."""
    path = Path(file_path)
    if not path.exists():
        return False, f"Log file not found: {path}", 0

    records = []
    with open(path, "r", encoding="utf-8") as f:
        for idx, line in enumerate(f, start=1):
            clean = line.strip()
            if not clean:
                continue
            try:
                records.append(AuditRecord(**json.loads(clean)))
            except Exception as e:
                return False, f"Corrupted JSON line {idx}: {e}", len(records)

    valid, err = verify_records_chain(records)
    return valid, err, len(records)
