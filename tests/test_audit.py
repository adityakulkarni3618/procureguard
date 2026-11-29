"""Unit tests for the tamper-evident hash-chained audit logger."""

import json
from pathlib import Path
import pytest
from procureguard.audit.chain import (
    GENESIS_PREV_HASH,
    AuditLogger,
    AuditRecord,
    compute_record_hash,
    verify_audit_log_file,
    verify_records_chain,
)
from procureguard.core.exceptions import AuditIntegrityError


def test_genesis_block_creation(temp_audit_path: Path):
    logger = AuditLogger(log_path=temp_audit_path)
    records = logger.get_all_records()
    assert len(records) == 1

    genesis = records[0]
    assert genesis.sequence == 0
    assert genesis.event_type == "GENESIS"
    assert genesis.actor == "system"
    assert genesis.previous_hash == GENESIS_PREV_HASH
    assert genesis.verify() is True

    valid, err = logger.verify()
    assert valid is True
    assert err is None


def test_append_records_and_chain_linking(temp_audit_path: Path):
    logger = AuditLogger(log_path=temp_audit_path)

    r1 = logger.log("NAVIGATE", "agent", {"url": "http://mock-apex.local"})
    r2 = logger.log("EXTRACT", "agent", {"count": 5})
    r3 = logger.log("POLICY_CHECK", "policy_engine", {"status": "PASSED"})

    assert r1.sequence == 1
    assert r1.previous_hash == logger.get_all_records()[0].hash

    assert r2.sequence == 2
    assert r2.previous_hash == r1.hash

    assert r3.sequence == 3
    assert r3.previous_hash == r2.hash

    valid, err = logger.verify()
    assert valid is True
    assert err is None


def test_reload_existing_valid_chain(temp_audit_path: Path):
    logger1 = AuditLogger(log_path=temp_audit_path)
    logger1.log("EVENT_A", "agent", {"key": "value"})
    logger1.log("EVENT_B", "agent", {"key": "value2"})

    # Create new logger instance pointing to the same file
    logger2 = AuditLogger(log_path=temp_audit_path)
    assert logger2.latest_record.sequence == 2

    # Appending from second logger continues the chain
    r3 = logger2.log("EVENT_C", "agent", {"key": "value3"})
    assert r3.sequence == 3

    valid, err = logger2.verify()
    assert valid is True


def test_tamper_detection_modified_payload(temp_audit_path: Path):
    logger = AuditLogger(log_path=temp_audit_path)
    logger.log("ACTION_1", "agent", {"price": 100.0})
    logger.log("ACTION_2", "agent", {"price": 200.0})

    # Read records, maliciously alter record 1's price
    lines = temp_audit_path.read_text(encoding="utf-8").strip().splitlines()
    rec1_data = json.loads(lines[1])
    rec1_data["payload"]["price"] = 9999.0  # Fraudulent change
    lines[1] = json.dumps(rec1_data)

    temp_audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Verification must catch the tampering
    valid, err, count = verify_audit_log_file(temp_audit_path)
    assert valid is False
    assert "Tampered record payload" in err


def test_tamper_detection_broken_chain_link(temp_audit_path: Path):
    logger = AuditLogger(log_path=temp_audit_path)
    logger.log("ACTION_1", "agent", {"item": "A"})
    logger.log("ACTION_2", "agent", {"item": "B"})

    # Deliberately falsify previous_hash in record 2
    lines = temp_audit_path.read_text(encoding="utf-8").strip().splitlines()
    rec2_data = json.loads(lines[2])
    rec2_data["previous_hash"] = "f" * 64
    # Recompute self hash to pretend payload matches
    rec2_data["hash"] = compute_record_hash(
        rec2_data["sequence"],
        rec2_data["timestamp"],
        rec2_data["event_type"],
        rec2_data["actor"],
        rec2_data["payload"],
        rec2_data["previous_hash"],
    )
    lines[2] = json.dumps(rec2_data)
    temp_audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    valid, err, count = verify_audit_log_file(temp_audit_path)
    assert valid is False
    assert "Hash link broken" in err


def test_tamper_detection_sequence_gap(temp_audit_path: Path):
    logger = AuditLogger(log_path=temp_audit_path)
    logger.log("ACTION_1", "agent", {})
    logger.log("ACTION_2", "agent", {})

    # Delete record 1, leaving sequence 0 and sequence 2
    lines = temp_audit_path.read_text(encoding="utf-8").strip().splitlines()
    tampered_lines = [lines[0], lines[2]]
    temp_audit_path.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")

    valid, err, count = verify_audit_log_file(temp_audit_path)
    assert valid is False
    assert "Sequence gap" in err


def test_logger_raises_integrity_error_on_corrupted_file(temp_audit_path: Path):
    logger = AuditLogger(log_path=temp_audit_path)
    logger.log("ACTION_1", "agent", {})

    # Append corrupted JSON line
    with open(temp_audit_path, "a", encoding="utf-8") as f:
        f.write("{broken_json\n")

    with pytest.raises(AuditIntegrityError):
        AuditLogger(log_path=temp_audit_path)
