"""Versioned, bounded JSON contract for isolated CAD worker processes.

This module defines/validates messages only. It does not launch SolidWorks or claim
that a worker has executed against a CAD application.
"""
from __future__ import absolute_import

import json
import uuid

WORKER_PROTOCOL_VERSION = "1.0"
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_TIMEOUT_MS = 10 * 60 * 1000
VALID_STATUSES = frozenset(("SUCCEEDED", "FAILED", "BLOCKED", "PARTIAL"))


class WorkerProtocolError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _json_size(value):
    try:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise WorkerProtocolError("WORKER_MESSAGE_NOT_JSON", "Worker message must be finite JSON data")
    return len(payload.encode("utf-8"))


def create_worker_request(operation, payload, timeout_ms=120000, request_id=None):
    if not isinstance(operation, str) or not operation.strip():
        raise WorkerProtocolError("WORKER_OPERATION_REQUIRED", "Worker operation is required")
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int):
        raise WorkerProtocolError("WORKER_TIMEOUT_INVALID", "timeout_ms must be an integer")
    if timeout_ms < 1000 or timeout_ms > MAX_TIMEOUT_MS:
        raise WorkerProtocolError("WORKER_TIMEOUT_OUT_OF_RANGE",
                                  "timeout_ms must be between 1000 and 600000")
    if not isinstance(payload, dict):
        raise WorkerProtocolError("WORKER_PAYLOAD_INVALID", "Worker payload must be an object")
    envelope = {
        "protocol_version": WORKER_PROTOCOL_VERSION,
        "message_type": "REQUEST",
        "request_id": request_id or ("SWWB-" + uuid.uuid4().hex),
        "operation": operation,
        "timeout_ms": timeout_ms,
        "payload": payload,
    }
    if _json_size(envelope) > MAX_MESSAGE_BYTES:
        raise WorkerProtocolError("WORKER_MESSAGE_TOO_LARGE", "Worker request exceeds 1 MiB")
    return envelope


def validate_worker_response(response, expected_request_id):
    if not isinstance(response, dict):
        raise WorkerProtocolError("WORKER_RESPONSE_INVALID", "Worker response must be an object")
    if _json_size(response) > MAX_MESSAGE_BYTES:
        raise WorkerProtocolError("WORKER_MESSAGE_TOO_LARGE", "Worker response exceeds 1 MiB")
    if response.get("protocol_version") != WORKER_PROTOCOL_VERSION:
        raise WorkerProtocolError("WORKER_PROTOCOL_UNSUPPORTED", "Worker protocol version mismatch")
    if response.get("message_type") != "RESPONSE":
        raise WorkerProtocolError("WORKER_MESSAGE_TYPE_INVALID", "Expected RESPONSE message")
    if response.get("request_id") != expected_request_id:
        raise WorkerProtocolError("WORKER_REQUEST_ID_MISMATCH", "Response does not match active request")
    if response.get("status") not in VALID_STATUSES:
        raise WorkerProtocolError("WORKER_STATUS_INVALID", "Worker status is not recognized")
    if not isinstance(response.get("result", {}), dict):
        raise WorkerProtocolError("WORKER_RESULT_INVALID", "Worker result must be an object")
    error = response.get("error")
    if response["status"] in ("FAILED", "BLOCKED") and not isinstance(error, dict):
        raise WorkerProtocolError("WORKER_ERROR_REQUIRED", "Failed/blocked responses require structured error")
    if error is not None and not isinstance(error, dict):
        raise WorkerProtocolError("WORKER_ERROR_INVALID", "Worker error must be structured")
    return {
        "request_id": expected_request_id,
        "status": response["status"],
        "result": dict(response.get("result") or {}),
        "error": dict(error) if error else None,
        "warnings": list(response.get("warnings") or []),
        "execution_state": "WORKER_RESPONSE_VALIDATED",
        "machine_validation_state": "MACHINE_VALIDATION_PENDING",
    }


def encode_message(message):
    size = _json_size(message)
    if size > MAX_MESSAGE_BYTES:
        raise WorkerProtocolError("WORKER_MESSAGE_TOO_LARGE", "Worker message exceeds 1 MiB")
    return json.dumps(message, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
