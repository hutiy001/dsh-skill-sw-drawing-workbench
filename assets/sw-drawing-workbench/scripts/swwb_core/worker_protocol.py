"""Versioned, bounded JSON envelope for isolated worker communication."""
from __future__ import absolute_import

import json
import uuid

PROTOCOL_VERSION = "1.0"
MAX_MESSAGE_BYTES = 1024 * 1024
MIN_TIMEOUT_MS = 1000
MAX_TIMEOUT_MS = 600000
VALID_RESPONSE_STATES = {"SUCCEEDED", "FAILED", "BLOCKED", "PARTIAL", "CANCELLED"}


class WorkerProtocolError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _encoded_size(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False,
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise WorkerProtocolError("WORKER_JSON_INVALID", str(exc))
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise WorkerProtocolError("WORKER_MESSAGE_TOO_LARGE",
                                  "Worker message exceeds the 1 MiB limit")
    return len(encoded)


def create_worker_request(operation, payload, timeout_ms=60000, request_id=None):
    if not isinstance(operation, str) or not operation.strip():
        raise WorkerProtocolError("WORKER_OPERATION_REQUIRED", "operation must be a non-empty string")
    if not isinstance(payload, dict):
        raise WorkerProtocolError("WORKER_PAYLOAD_INVALID", "payload must be a JSON object")
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int):
        raise WorkerProtocolError("WORKER_TIMEOUT_INVALID", "timeout_ms must be an integer")
    if timeout_ms < MIN_TIMEOUT_MS or timeout_ms > MAX_TIMEOUT_MS:
        raise WorkerProtocolError("WORKER_TIMEOUT_INVALID",
                                  "timeout_ms must be between 1000 and 600000")
    request_id = request_id or "REQ-" + uuid.uuid4().hex
    if not isinstance(request_id, str) or not request_id.strip():
        raise WorkerProtocolError("WORKER_REQUEST_ID_INVALID", "request_id must be a non-empty string")
    request = {
        "protocol_version": PROTOCOL_VERSION,
        "message_type": "REQUEST",
        "request_id": request_id,
        "operation": operation.strip(),
        "timeout_ms": timeout_ms,
        "payload": payload,
    }
    _encoded_size(request)
    return request


def validate_worker_request(request):
    """Validate a worker request envelope before any external side effect."""
    if not isinstance(request, dict):
        raise WorkerProtocolError("WORKER_REQUEST_INVALID", "Request must be a JSON object")
    _encoded_size(request)
    if request.get("protocol_version") != PROTOCOL_VERSION:
        raise WorkerProtocolError("WORKER_PROTOCOL_VERSION_UNSUPPORTED",
                                  "Worker request protocol version is unsupported")
    if request.get("message_type") != "REQUEST":
        raise WorkerProtocolError("WORKER_MESSAGE_TYPE_INVALID",
                                  "Worker request message_type must be REQUEST")
    request_id = request.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        raise WorkerProtocolError("WORKER_REQUEST_ID_INVALID",
                                  "request_id must be a non-empty string")
    operation = request.get("operation")
    if not isinstance(operation, str) or not operation.strip():
        raise WorkerProtocolError("WORKER_OPERATION_REQUIRED",
                                  "operation must be a non-empty string")
    timeout_ms = request.get("timeout_ms")
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int):
        raise WorkerProtocolError("WORKER_TIMEOUT_INVALID",
                                  "timeout_ms must be an integer")
    if timeout_ms < MIN_TIMEOUT_MS or timeout_ms > MAX_TIMEOUT_MS:
        raise WorkerProtocolError("WORKER_TIMEOUT_INVALID",
                                  "timeout_ms must be between 1000 and 600000")
    if not isinstance(request.get("payload"), dict):
        raise WorkerProtocolError("WORKER_PAYLOAD_INVALID",
                                  "payload must be a JSON object")
    return dict(request)


def validate_worker_response(response, expected_request_id):
    if not isinstance(response, dict):
        raise WorkerProtocolError("WORKER_RESPONSE_INVALID", "Response must be a JSON object")
    _encoded_size(response)
    if response.get("protocol_version") != PROTOCOL_VERSION:
        raise WorkerProtocolError("WORKER_PROTOCOL_VERSION_UNSUPPORTED",
                                  "Worker response protocol version is unsupported")
    if response.get("message_type") != "RESPONSE":
        raise WorkerProtocolError("WORKER_MESSAGE_TYPE_INVALID",
                                  "Worker response message_type must be RESPONSE")
    request_id = response.get("request_id")
    if not isinstance(expected_request_id, str) or request_id != expected_request_id:
        raise WorkerProtocolError("WORKER_REQUEST_ID_MISMATCH",
                                  "Worker response request_id does not match the request")
    status = response.get("status")
    if status not in VALID_RESPONSE_STATES:
        raise WorkerProtocolError("WORKER_RESPONSE_STATUS_INVALID",
                                  "Worker response status is unsupported")
    if status in ("FAILED", "BLOCKED"):
        error = response.get("error")
        if not isinstance(error, dict) or not isinstance(error.get("code"), str) or not error["code"].strip():
            raise WorkerProtocolError("WORKER_ERROR_REQUIRED",
                                      "FAILED/BLOCKED response requires a structured error object with code")
        if not isinstance(error.get("message"), str) or not error["message"].strip():
            raise WorkerProtocolError("WORKER_ERROR_REQUIRED",
                                      "Structured worker error requires a message")
    result = response.get("result", {})
    if not isinstance(result, dict):
        raise WorkerProtocolError("WORKER_RESULT_INVALID", "Worker result must be a JSON object")
    validated = dict(response)
    validated["execution_state"] = "WORKER_RESPONSE_VALIDATED"
    validated["machine_validation_state"] = "MACHINE_VALIDATION_PENDING"
    validated["engineering_acceptance_state"] = "NOT_EVALUATED"
    return validated
