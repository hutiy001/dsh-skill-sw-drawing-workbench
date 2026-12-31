"""Bounded one-shot subprocess supervisor for isolated SolidWorks workers.

The supervisor never imports COM libraries. A launched worker that times out,
crashes, or emits an invalid response has an UNKNOWN external outcome: callers
must not automatically retry CAD mutations.
"""
from __future__ import absolute_import

import json
import os
import subprocess
import sys
import tempfile

from .worker_protocol import (
    MAX_MESSAGE_BYTES, WorkerProtocolError, validate_worker_request,
    validate_worker_response,
)

MAX_STDERR_BYTES = 64 * 1024
MAX_WORKER_RUNTIME_SECONDS = 600


class WorkerSupervisorError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _read_bounded(handle, limit):
    handle.flush()
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(0)
    return handle.read(limit + 1), size


def _terminate(process):
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=3)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass
        try:
            process.wait(timeout=3)
        except Exception:
            pass


class WorkerSupervisor(object):
    """Launch one worker process per request; never use shell command strings."""

    def __init__(self, worker_script, python_executable=None, cwd=None, env=None):
        self.worker_script = os.path.abspath(worker_script)
        self.python_executable = python_executable or sys.executable
        self.cwd = os.path.abspath(cwd) if cwd else os.path.dirname(self.worker_script)
        self.env = dict(env or {})
        if not os.path.isfile(self.worker_script):
            raise WorkerSupervisorError("WORKER_SCRIPT_NOT_FOUND",
                                         "Worker script does not exist")

    def execute(self, request, timeout_seconds=None):
        try:
            request = validate_worker_request(request)
        except WorkerProtocolError as exc:
            raise WorkerSupervisorError(exc.code, str(exc))
        if timeout_seconds is None:
            timeout_seconds = request["timeout_ms"] / 1000.0
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
            raise WorkerSupervisorError("WORKER_TIMEOUT_INVALID", "timeout_seconds must be numeric")
        if timeout_seconds <= 0 or timeout_seconds > MAX_WORKER_RUNTIME_SECONDS:
            raise WorkerSupervisorError("WORKER_TIMEOUT_INVALID",
                                         "Worker runtime must be between 0 and 600 seconds")
        payload = (json.dumps(request, ensure_ascii=False, allow_nan=False,
                              sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        if len(payload) > MAX_MESSAGE_BYTES + 1:
            raise WorkerSupervisorError("WORKER_MESSAGE_TOO_LARGE",
                                         "Worker request exceeds the 1 MiB limit")

        env = os.environ.copy()
        env.update(self.env)
        env["PYTHONUTF8"] = "1"
        command = [self.python_executable, self.worker_script, "--stdio"]
        stdout_file = tempfile.TemporaryFile()
        stderr_file = tempfile.TemporaryFile()
        process = None
        try:
            kwargs = {
                "stdin": subprocess.PIPE, "stdout": stdout_file, "stderr": stderr_file,
                "cwd": self.cwd, "env": env, "shell": False, "close_fds": True,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True
            try:
                process = subprocess.Popen(command, **kwargs)
            except OSError as exc:
                return {
                    "transport_state": "NOT_STARTED", "outcome_unknown": False,
                    "error": {"code": "WORKER_LAUNCH_FAILED", "message": str(exc)},
                }
            try:
                process.communicate(input=payload, timeout=float(timeout_seconds))
            except subprocess.TimeoutExpired:
                _terminate(process)
                return {
                    "transport_state": "OUTCOME_UNKNOWN", "outcome_unknown": True,
                    "process_exit_code": process.poll(),
                    "error": {"code": "WORKER_TIMEOUT",
                              "message": "Worker timed out after launch; CAD side effects may have occurred"},
                    "stderr": self._stderr(stderr_file),
                }

            stdout, stdout_size = _read_bounded(stdout_file, MAX_MESSAGE_BYTES)
            if stdout_size > MAX_MESSAGE_BYTES:
                return {
                    "transport_state": "OUTCOME_UNKNOWN", "outcome_unknown": True,
                    "process_exit_code": process.returncode,
                    "error": {"code": "WORKER_RESPONSE_TOO_LARGE",
                              "message": "Worker response exceeded the 1 MiB limit"},
                    "stderr": self._stderr(stderr_file),
                }
            lines = stdout.decode("utf-8", "strict").splitlines()
            if len(lines) != 1:
                return {
                    "transport_state": "OUTCOME_UNKNOWN", "outcome_unknown": True,
                    "process_exit_code": process.returncode,
                    "error": {"code": "WORKER_RESPONSE_MISSING_OR_AMBIGUOUS",
                              "message": "Worker must emit exactly one JSON response line"},
                    "stderr": self._stderr(stderr_file),
                }
            try:
                response = json.loads(lines[0])
                response = validate_worker_response(response, request["request_id"])
            except (ValueError, WorkerProtocolError, UnicodeError) as exc:
                return {
                    "transport_state": "OUTCOME_UNKNOWN", "outcome_unknown": True,
                    "process_exit_code": process.returncode,
                    "error": {"code": "WORKER_RESPONSE_INVALID", "message": str(exc)},
                    "stderr": self._stderr(stderr_file),
                }
            if process.returncode != 0:
                return {
                    "transport_state": "OUTCOME_UNKNOWN", "outcome_unknown": True,
                    "process_exit_code": process.returncode,
                    "error": {"code": "WORKER_EXIT_NONZERO",
                              "message": "Worker returned a response but exited non-zero"},
                    "response": response, "stderr": self._stderr(stderr_file),
                }
            return {
                "transport_state": "COMPLETED", "outcome_unknown": False,
                "process_exit_code": process.returncode,
                "response": response, "stderr": self._stderr(stderr_file),
            }
        finally:
            if process is not None and process.poll() is None:
                _terminate(process)
            stdout_file.close()
            stderr_file.close()

    @staticmethod
    def _stderr(handle):
        raw, size = _read_bounded(handle, MAX_STDERR_BYTES)
        text = raw[:MAX_STDERR_BYTES].decode("utf-8", "replace")
        if size > MAX_STDERR_BYTES:
            text += "\n[stderr truncated]"
        return text
