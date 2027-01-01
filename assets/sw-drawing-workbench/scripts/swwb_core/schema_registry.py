"""Minimal JSON Schema subset registry for stable, dependency-free contracts."""

from __future__ import annotations

import json
import os

from .errors import ErrorCategory, WorkbenchError


class SchemaRegistry:
    def __init__(self, schema_root=None):
        self.schema_root = os.path.abspath(schema_root) if schema_root else None
        self._schemas = {}

    def register(self, schema_id, schema):
        if not isinstance(schema_id, str) or not schema_id:
            raise WorkbenchError("SCHEMA_ID_INVALID", "schema_id must be non-empty",
                                 category=ErrorCategory.SCHEMA)
        if not isinstance(schema, dict):
            raise WorkbenchError("SCHEMA_INVALID", "schema must be an object",
                                 category=ErrorCategory.SCHEMA)
        self._schemas[schema_id] = schema

    def load(self, filename, schema_id=None):
        if not self.schema_root:
            raise WorkbenchError("SCHEMA_ROOT_MISSING", "schema_root is not configured",
                                 category=ErrorCategory.INPUT)
        root = os.path.realpath(self.schema_root)
        path = os.path.realpath(os.path.join(root, filename))
        try:
            inside_root = os.path.commonpath([root, path]) == root
        except ValueError:
            inside_root = False
        if not inside_root:
            raise WorkbenchError("SCHEMA_PATH_FORBIDDEN", "Schema path escapes schema_root",
                                 category=ErrorCategory.SECURITY)
        with open(path, "r", encoding="utf-8") as handle:
            schema = json.load(handle)
        self.register(schema_id or schema.get("$id") or filename, schema)
        return schema_id or schema.get("$id") or filename

    def validate(self, schema_id, instance):
        if schema_id not in self._schemas:
            raise WorkbenchError("SCHEMA_NOT_REGISTERED", "Unknown schema: " + schema_id,
                                 category=ErrorCategory.SCHEMA)
        errors = []
        self._validate_node(instance, self._schemas[schema_id], "$", errors)
        if errors:
            raise WorkbenchError(
                "SCHEMA_VALIDATION_FAILED",
                "Instance does not satisfy " + schema_id,
                category=ErrorCategory.SCHEMA,
                details={"violations": errors},
            )
        return True

    def _validate_node(self, value, schema, path, errors):
        expected = schema.get("type")
        type_ok = {
            "object": lambda x: isinstance(x, dict),
            "array": lambda x: isinstance(x, list),
            "string": lambda x: isinstance(x, str),
            "number": lambda x: isinstance(x, (int, float)) and not isinstance(x, bool),
            "integer": lambda x: isinstance(x, int) and not isinstance(x, bool),
            "boolean": lambda x: isinstance(x, bool),
            "null": lambda x: x is None,
        }
        if expected in type_ok and not type_ok[expected](value):
            errors.append({"path": path, "rule": "type", "expected": expected})
            return
        if "enum" in schema and value not in schema["enum"]:
            errors.append({"path": path, "rule": "enum", "allowed": schema["enum"]})
        if isinstance(value, dict):
            for key in schema.get("required", []):
                if key not in value:
                    errors.append({"path": path, "rule": "required", "field": key})
            properties = schema.get("properties", {})
            additional = schema.get("additionalProperties", True)
            for key, child in value.items():
                if key in properties:
                    self._validate_node(child, properties[key], path + "." + key, errors)
                elif additional is False:
                    errors.append({"path": path, "rule": "additionalProperties", "field": key})
                elif isinstance(additional, dict):
                    self._validate_node(child, additional, path + "." + key, errors)
        if isinstance(value, list) and isinstance(schema.get("items"), dict):
            for index, child in enumerate(value):
                self._validate_node(child, schema["items"], "%s[%d]" % (path, index), errors)
        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                errors.append({"path": path, "rule": "minLength", "limit": schema["minLength"]})
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                errors.append({"path": path, "rule": "minimum", "limit": schema["minimum"]})
