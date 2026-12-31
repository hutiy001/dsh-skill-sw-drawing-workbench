"""Local CAD asset intelligence: logical assets, revisions, files, fingerprints and derivations.

This module is metadata/index orchestration. It does not pretend to edit SolidWorks
assembly references; a CAD adapter must produce a current PASS rebind evidence record.
"""
from __future__ import absolute_import

import hashlib
import json
import os
import re
import shutil
import unicodedata
import uuid

from .errors import ErrorCategory, WorkbenchError
from .evidence import EvidenceBus
from .protocol import stable_fingerprint
from .store import json_dumps, utc_now


ASSET_STATES = {"QUARANTINED", "UNVERIFIED", "VERIFIED", "DEPRECATED", "RESTRICTED"}
REVISION_STATES = {"ACTIVE", "SUPERSEDED", "STALE", "QUARANTINED"}
FILE_STATES = {"ACTIVE", "MISSING", "STALE", "QUARANTINED", "RESTRICTED"}
FINGERPRINT_TYPES = {"GEOMETRY", "INTERFACE"}
DERIVATION_STATES = {
    "PLANNED", "MAPPED_PENDING_VALIDATION", "COMPLETE", "STALE", "FAILED"
}
SUPPORTED_FORMATS = {
    ".sldprt": "SLDPRT", ".sldasm": "SLDASM", ".slddrw": "SLDDRW",
    ".step": "STEP", ".stp": "STEP", ".stl": "STL", ".igs": "IGES",
    ".iges": "IGES", ".pdf": "PDF", ".dxf": "DXF", ".dwg": "DWG",
    ".x_t": "PARASOLID", ".x_b": "PARASOLID", ".3mf": "3MF",
    ".obj": "OBJ", ".png": "PNG", ".jpg": "IMAGE", ".jpeg": "IMAGE",
}


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _safe_id(value, field):
    if not isinstance(value, str) or not value.strip():
        raise WorkbenchError("ASSET_INPUT_INVALID", field + " is required",
                             category=ErrorCategory.INPUT)
    return value.strip()


def _normal(value):
    return unicodedata.normalize("NFKC", str(value or "")).casefold().strip()


class AssetLibrary:
    """SQLite-backed logical asset registry with explicit filesystem trust roots."""

    def __init__(self, store, allowed_roots=None):
        self.store = store
        self.allowed_roots = []
        for root in (allowed_roots or []):
            self.add_allowed_root(root)
        self.evidence = EvidenceBus(store)
        # Registered roots persist in SQLite and are re-authorized on each process start.
        for row in self.store.connection.execute(
            "SELECT path FROM library_roots WHERE enabled=1 ORDER BY path"
        ).fetchall():
            if os.path.isdir(row["path"]):
                self.add_allowed_root(row["path"])

    def add_allowed_root(self, root):
        if not isinstance(root, str) or not root.strip():
            raise WorkbenchError("ASSET_ROOT_INVALID", "Allowed asset root is required",
                                 category=ErrorCategory.INPUT)
        canonical = os.path.realpath(os.path.abspath(root))
        if not os.path.isdir(canonical):
            raise WorkbenchError("ASSET_ROOT_MISSING", "Allowed asset root does not exist",
                                 category=ErrorCategory.IO, details={"root": canonical})
        if canonical not in self.allowed_roots:
            self.allowed_roots.append(canonical)
        return canonical

    def register_library_root(self, path, label=None, scan_mode="INCREMENTAL"):
        """Persist an explicitly user-selected model-library root; never scans it."""
        if not isinstance(path, str) or not path.strip():
            raise WorkbenchError("ASSET_ROOT_INVALID", "Allowed asset root is required",
                                 category=ErrorCategory.INPUT)
        canonical = os.path.realpath(os.path.abspath(path))
        if not os.path.isdir(canonical):
            raise WorkbenchError("ASSET_ROOT_MISSING", "Allowed asset root does not exist",
                                 category=ErrorCategory.IO, details={"root": canonical})
        database_parent = os.path.realpath(os.path.dirname(self.store.db_path))
        try:
            database_overlap = os.path.commonpath([canonical, database_parent]) in {
                canonical, database_parent
            }
        except ValueError:
            database_overlap = False
        if database_overlap:
            raise WorkbenchError(
                "ASSET_ROOT_CONTAINS_WORKBENCH_STATE",
                "Choose a model library folder separate from the workbench database directory",
                category=ErrorCategory.SECURITY,
                details={"requested_path": canonical, "database_parent": database_parent},
            )
        for existing in self.list_library_roots(include_disabled=True):
            existing_path = os.path.realpath(os.path.abspath(existing["path"]))
            try:
                overlap = os.path.commonpath([canonical, existing_path]) in {
                    canonical, existing_path
                }
            except ValueError:
                overlap = False
            if overlap and os.path.normcase(canonical) != os.path.normcase(existing_path):
                raise WorkbenchError(
                    "ASSET_ROOT_OVERLAP",
                    "Library roots must not overlap; register the common parent once to avoid duplicate indexing",
                    category=ErrorCategory.VALIDATION,
                    details={"requested_path": canonical, "existing_path": existing_path,
                             "existing_root_id": existing["root_id"]},
                )
        mode = str(scan_mode or "INCREMENTAL").upper()
        if mode not in {"FULL", "INCREMENTAL"}:
            raise WorkbenchError("ASSET_SCAN_MODE_INVALID",
                                 "scan_mode must be FULL or INCREMENTAL",
                                 category=ErrorCategory.INPUT)
        root_id = "ROOT-" + uuid.uuid5(uuid.NAMESPACE_URL, canonical.casefold()).hex[:20].upper()
        now = utc_now()
        display = str(label or os.path.basename(canonical.rstrip(os.sep)) or canonical)
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO library_roots(root_id,path,label,enabled,scan_mode,"
                "last_scan_at,last_scan_summary_json,created_at,updated_at) "
                "VALUES(?,?,?,1,?,NULL,'{}',?,?) "
                "ON CONFLICT(path) DO UPDATE SET label=excluded.label,enabled=1,"
                "scan_mode=excluded.scan_mode,updated_at=excluded.updated_at",
                (root_id, canonical, display, mode, now, now),
            )
        self.add_allowed_root(canonical)
        row = self.store.connection.execute(
            "SELECT * FROM library_roots WHERE path=?", (canonical,)
        ).fetchone()
        return dict(row)

    def list_library_roots(self, include_disabled=True):
        sql = "SELECT * FROM library_roots"
        if not include_disabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY path"
        return [dict(row) for row in self.store.connection.execute(sql).fetchall()]

    def set_library_root_enabled(self, root_id, enabled=False):
        row = self.store.get_row("library_roots", "root_id", root_id)
        if not row:
            raise WorkbenchError("ASSET_ROOT_NOT_REGISTERED", "Unknown library root",
                                 category=ErrorCategory.INPUT)
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE library_roots SET enabled=?,updated_at=? WHERE root_id=?",
                (1 if enabled else 0, now, root_id),
            )
        if not enabled:
            self.allowed_roots = [
                root for root in self.allowed_roots
                if os.path.normcase(root) != os.path.normcase(row["path"])
            ]
        elif os.path.isdir(row["path"]):
            self.add_allowed_root(row["path"])
        return self.store.get_row("library_roots", "root_id", root_id)

    def update_library_root_path(self, root_id, new_path):
        """Rebind a registered root after a user moves the folder; preserve asset IDs."""
        root_row = self.store.get_row("library_roots", "root_id", root_id)
        if not root_row:
            raise WorkbenchError("ASSET_ROOT_NOT_REGISTERED", "Unknown library root",
                                 category=ErrorCategory.INPUT)
        if not isinstance(new_path, str) or not new_path.strip():
            raise WorkbenchError("ASSET_ROOT_INVALID", "New library root path is required",
                                 category=ErrorCategory.INPUT)
        canonical = os.path.realpath(os.path.abspath(new_path))
        if not os.path.isdir(canonical):
            raise WorkbenchError("ASSET_ROOT_MISSING", "New library root does not exist",
                                 category=ErrorCategory.IO, details={"root": canonical})
        database_parent = os.path.realpath(os.path.dirname(self.store.db_path))
        try:
            database_overlap = os.path.commonpath([canonical, database_parent]) in {
                canonical, database_parent
            }
        except ValueError:
            database_overlap = False
        if database_overlap:
            raise WorkbenchError(
                "ASSET_ROOT_CONTAINS_WORKBENCH_STATE",
                "Choose a model library folder separate from the workbench database directory",
                category=ErrorCategory.SECURITY,
                details={"requested_path": canonical, "database_parent": database_parent},
            )
        for existing in self.list_library_roots(include_disabled=True):
            if existing["root_id"] == root_id:
                continue
            existing_path = os.path.realpath(os.path.abspath(existing["path"]))
            try:
                overlap = os.path.commonpath([canonical, existing_path]) in {
                    canonical, existing_path
                }
            except ValueError:
                overlap = False
            if overlap:
                raise WorkbenchError("ASSET_ROOT_OVERLAP",
                                     "Updated library root overlaps another registered root",
                                     category=ErrorCategory.VALIDATION,
                                     details={"requested_path": canonical,
                                              "existing_path": existing_path})
        old_root = os.path.realpath(os.path.abspath(root_row["path"]))
        rows = self.store.connection.execute(
            "SELECT * FROM physical_files ORDER BY file_id"
        ).fetchall()
        rebound = 0
        missing = 0
        changed = 0
        now = utc_now()
        with self.store.transaction():
            for file_row in rows:
                metadata = json.loads(file_row["metadata_json"])
                if metadata.get("source_root_id") != root_id:
                    continue
                relative = metadata.get("relative_path")
                if not relative:
                    continue
                candidate = os.path.realpath(os.path.join(canonical, *relative.split("/")))
                try:
                    if os.path.commonpath([canonical, candidate]) != canonical:
                        continue
                except ValueError:
                    continue
                exists = os.path.isfile(candidate)
                observed_hash = _sha256_file(candidate) if exists else None
                status = file_row["status"]
                if not exists:
                    status = "MISSING"
                    missing += 1
                elif observed_hash != file_row["content_hash"]:
                    status = "STALE"
                    changed += 1
                    self.store.connection.execute(
                        "UPDATE asset_revisions SET status='STALE' WHERE asset_revision_id=?",
                        (file_row["asset_revision_id"],),
                    )
                    self.store.connection.execute(
                        "UPDATE assets SET lifecycle_status=CASE "
                        "WHEN lifecycle_status='VERIFIED' THEN 'UNVERIFIED' ELSE lifecycle_status END,"
                        "updated_at=? WHERE current_revision_id=?",
                        (now, file_row["asset_revision_id"]),
                    )
                    self.store.connection.execute(
                        "UPDATE asset_fingerprints SET status='STALE' WHERE asset_revision_id=?",
                        (file_row["asset_revision_id"],),
                    )
                elif status == "MISSING":
                    # Reappearance at the same bytes is still quarantined pending revision review.
                    status = "QUARANTINED"
                metadata["size_bytes"] = os.path.getsize(candidate) if exists else metadata.get("size_bytes")
                metadata["mtime_ns"] = (getattr(os.stat(candidate), "st_mtime_ns",
                                                int(os.stat(candidate).st_mtime * 1000000000))
                                        if exists else metadata.get("mtime_ns"))
                self.store.connection.execute(
                    "UPDATE physical_files SET path=?,status=?,metadata_json=?,updated_at=? "
                    "WHERE file_id=?",
                    (candidate, status, json_dumps(metadata), now, file_row["file_id"]),
                )
                rebound += 1
            self.store.connection.execute(
                "UPDATE library_roots SET path=?,last_scan_at=NULL,"
                "last_scan_summary_json='{}',updated_at=? WHERE root_id=?",
                (canonical, now, root_id),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_LIBRARY_ROOT_PATH_UPDATED",
                "ASSET-LIBRARY", None, "asset-library",
                {"root_id": root_id, "old_path": old_root, "new_path": canonical,
                 "rebound_files": rebound, "missing_files": missing,
                 "changed_files": changed},
            )
        self.allowed_roots = [
            root for root in self.allowed_roots
            if os.path.normcase(root) != os.path.normcase(old_root)
        ]
        if root_row["enabled"]:
            self.add_allowed_root(canonical)
        return {
            "root_id": root_id, "old_path": old_root, "new_path": canonical,
            "rebound_files": rebound, "missing_files": missing,
            "changed_files": changed,
        }

    def preview_library_scan(self, root_id, exclude_dirs=None, persist=True):
        """Read-only scan preview: counts names/formats/bytes but creates no asset records."""
        row = self.store.get_row("library_roots", "root_id", root_id)
        if not row or not row["enabled"]:
            raise WorkbenchError("ASSET_ROOT_NOT_ENABLED", "Library root is missing or disabled",
                                 category=ErrorCategory.VALIDATION)
        root = self.add_allowed_root(row["path"])
        excluded = set(_normal(x) for x in (
            exclude_dirs or [".git", ".svn", "__pycache__", "node_modules",
                             "_archive", "_deprecated_fork", "quarantine"]
        ))
        by_format = {}
        groups = set()
        manifest_entries = []
        total_bytes = 0
        file_count = 0
        skipped_symlinks = 0
        for current, dirs, filenames in os.walk(root, topdown=True, followlinks=False):
            safe_dirs = []
            for name in dirs:
                candidate = os.path.join(current, name)
                if _normal(name) in excluded:
                    continue
                if os.path.islink(candidate):
                    skipped_symlinks += 1
                    continue
                safe_dirs.append(name)
            dirs[:] = safe_dirs
            for filename in filenames:
                full_path = os.path.join(current, filename)
                if os.path.islink(full_path):
                    skipped_symlinks += 1
                    continue
                ext = os.path.splitext(filename)[1].lower()
                fmt = SUPPORTED_FORMATS.get(ext)
                if not fmt:
                    continue
                try:
                    stat = os.stat(full_path)
                    rel = os.path.relpath(full_path, root).replace("\\", "/")
                    parent, leaf = os.path.split(rel)
                    stem = os.path.splitext(leaf)[0]
                    kind = ("ASSEMBLY" if fmt == "SLDASM" else
                            "DRAWING" if fmt in {"SLDDRW", "PDF", "DXF", "DWG"} else
                            "PART" if fmt in {"SLDPRT", "STEP", "STL", "IGES", "PARASOLID", "3MF", "OBJ"} else
                            "REFERENCE")
                    groups.add((parent.casefold(), stem.casefold(), kind))
                    manifest_entries.append({
                        "relative_path": rel.casefold(),
                        "format": fmt,
                        "size_bytes": int(stat.st_size),
                        "mtime_ns": getattr(stat, "st_mtime_ns",
                                            int(stat.st_mtime * 1000000000)),
                    })
                    by_format[fmt] = by_format.get(fmt, 0) + 1
                    total_bytes += int(stat.st_size)
                    file_count += 1
                except OSError:
                    continue
        manifest_entries.sort(key=lambda item: (item["relative_path"], item["format"]))
        preview_id = "SCAN-" + uuid.uuid4().hex
        summary = {
            "preview_id": preview_id,
            "manifest_fingerprint": stable_fingerprint(manifest_entries),
            "root_id": root_id, "path": root, "scan_mode": row["scan_mode"],
            "file_count": file_count,
            "logical_asset_candidates": len(groups), "total_bytes": total_bytes,
            "by_format": dict(sorted(by_format.items())),
            "skipped_symlinks": skipped_symlinks,
            "read_only": True, "requires_confirmation": True,
        }
        if persist:
            now = utc_now()
            with self.store.transaction():
                self.store.connection.execute(
                    "INSERT INTO library_scan_runs(scan_id,root_id,status,summary_json,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (preview_id, root_id, "PREVIEWED", json_dumps(summary), now),
                )
        return summary

    def scan_library_root(self, root_id, confirm=False, preview_id=None,
                          actor="library-scanner", exclude_dirs=None, full=False):
        """Index a registered root after explicit confirmation; source files stay untouched."""
        if confirm is not True:
            raise WorkbenchError("ASSET_SCAN_CONFIRMATION_REQUIRED",
                                 "A scan must be explicitly confirmed after preview",
                                 category=ErrorCategory.VALIDATION)
        if not preview_id:
            raise WorkbenchError("ASSET_SCAN_PREVIEW_REQUIRED",
                                 "A scan requires the preview_id shown to the user",
                                 category=ErrorCategory.VALIDATION)
        preview_row = self.store.get_row("library_scan_runs", "scan_id", preview_id)
        if (not preview_row or preview_row["root_id"] != root_id
                or preview_row["status"] != "PREVIEWED"):
            raise WorkbenchError("ASSET_SCAN_PREVIEW_INVALID",
                                 "Preview token is unknown, belongs to another root, or was already used",
                                 category=ErrorCategory.VALIDATION)
        approved_preview = json.loads(preview_row["summary_json"])
        row = self.store.get_row("library_roots", "root_id", root_id)
        if not row or not row["enabled"]:
            raise WorkbenchError("ASSET_ROOT_NOT_ENABLED", "Library root is missing or disabled",
                                 category=ErrorCategory.VALIDATION)
        root = self.add_allowed_root(row["path"])
        current_preview = self.preview_library_scan(
            root_id, exclude_dirs=exclude_dirs, persist=False,
        )
        if current_preview["manifest_fingerprint"] != approved_preview.get("manifest_fingerprint"):
            with self.store.transaction():
                self.store.connection.execute(
                    "UPDATE library_scan_runs SET status='FAILED' WHERE scan_id=? AND status='PREVIEWED'",
                    (preview_id,),
                )
            refreshed_preview = self.preview_library_scan(
                root_id, exclude_dirs=exclude_dirs, persist=True,
            )
            raise WorkbenchError(
                "ASSET_SCAN_PREVIEW_STALE",
                "The library changed after preview. Review the new preview before confirming.",
                category=ErrorCategory.VALIDATION,
                details={"previous_preview_id": preview_id,
                         "new_preview": refreshed_preview},
            )
        preview = approved_preview
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE library_scan_runs SET status='COMPLETED' WHERE scan_id=? AND status='PREVIEWED'",
                (preview_id,),
            )
        force_hash = bool(full) or row["scan_mode"] == "FULL"
        excluded = set(_normal(x) for x in (
            exclude_dirs or [".git", ".svn", "__pycache__", "node_modules",
                             "_archive", "_deprecated_fork", "quarantine"]
        ))
        groups = {}
        seen_paths = set()
        for current, dirs, filenames in os.walk(root, topdown=True, followlinks=False):
            dirs[:] = [
                name for name in dirs
                if _normal(name) not in excluded and not os.path.islink(os.path.join(current, name))
            ]
            for filename in filenames:
                full_path = os.path.join(current, filename)
                if os.path.islink(full_path):
                    continue
                ext = os.path.splitext(filename)[1].lower()
                fmt = SUPPORTED_FORMATS.get(ext)
                if not fmt:
                    continue
                try:
                    full_path = self._resolve_allowed_file(full_path)
                    stat = os.stat(full_path)
                except (OSError, WorkbenchError):
                    continue
                rel = os.path.relpath(full_path, root).replace("\\", "/")
                parent, leaf = os.path.split(rel)
                stem = os.path.splitext(leaf)[0]
                kind = ("ASSEMBLY" if fmt == "SLDASM" else
                        "DRAWING" if fmt in {"SLDDRW", "PDF", "DXF", "DWG"} else
                        "PART" if fmt in {"SLDPRT", "STEP", "STL", "IGES", "PARASOLID", "3MF", "OBJ"} else
                        "REFERENCE")
                key = (parent.casefold(), stem.casefold(), kind)
                groups.setdefault(key, {"name": stem, "parent": parent, "kind": kind,
                                        "files": []})["files"].append(
                    {"path": full_path, "relative_path": rel, "format": fmt,
                     "size_bytes": int(stat.st_size), "mtime_ns": getattr(stat, "st_mtime_ns",
                                                                           int(stat.st_mtime * 1000000000))}
                )
                seen_paths.add(os.path.normcase(full_path))
        imported_assets = 0
        imported_files = 0
        unchanged_files = 0
        changed_files = 0
        missing_files = 0
        reappeared_files = 0
        for key, group in groups.items():
            group_key = "|".join((root_id, key[0], key[1], key[2]))
            asset_id = "LIB-" + uuid.uuid5(uuid.NAMESPACE_URL, group_key).hex[:20].upper()
            asset = self.store.get_row("assets", "asset_id", asset_id)
            if not asset:
                self.register_asset(
                    asset_id, group["name"],
                    category=(group["parent"].split("/")[0] if group["parent"] else "Uncategorized"),
                    asset_type=group["kind"], scope="LIBRARY",
                    lifecycle_status="QUARANTINED",
                    provenance={"source": "user-selected-library-root", "root_id": root_id,
                                "relative_directory": group["parent"]},
                    metadata={"grouping": "relative-directory+stem+asset-type"},
                    actor=actor,
                )
                revision_id = asset_id + "-R001"
                self.create_asset_revision(
                    asset_id, revision_id,
                    {"manifest_schema": "swwb.asset.v1", "source_root_id": root_id,
                     "relative_directory": group["parent"], "source_scan": "initial"},
                    actor=actor,
                )
                imported_assets += 1
            else:
                revision_id = asset["current_revision_id"]
                revision = self.store.get_row("asset_revisions", "asset_revision_id", revision_id)
                if not revision or revision["status"] != "ACTIVE":
                    continue
            for item in group["files"]:
                existing = self.store.connection.execute(
                    "SELECT * FROM physical_files WHERE path=? ORDER BY updated_at DESC LIMIT 1",
                    (item["path"],),
                ).fetchone()
                if existing:
                    old_meta = json.loads(existing["metadata_json"])
                    same_stat = (old_meta.get("size_bytes") == item["size_bytes"]
                                 and old_meta.get("mtime_ns") == item["mtime_ns"])
                    if (same_stat and not force_hash
                            and existing["status"] in {"ACTIVE", "QUARANTINED", "STALE"}):
                        unchanged_files += 1
                        continue
                    observed_hash = _sha256_file(item["path"])
                    metadata = {"source_root_id": root_id,
                                "relative_path": item["relative_path"],
                                "size_bytes": item["size_bytes"],
                                "mtime_ns": item["mtime_ns"]}
                    if observed_hash == existing["content_hash"]:
                        was_missing = existing["status"] == "MISSING"
                        with self.store.transaction():
                            self.store.connection.execute(
                                "UPDATE physical_files SET status=CASE WHEN status='MISSING' "
                                "THEN 'QUARANTINED' ELSE status END,metadata_json=?,updated_at=? "
                                "WHERE file_id=?",
                                (json_dumps(metadata), utc_now(), existing["file_id"]),
                            )
                        if was_missing:
                            # Reappearance does not reactivate a previously stale revision.
                            reappeared_files += 1
                        unchanged_files += 1
                    else:
                        self.refresh_physical_file(existing["file_id"], actor=actor)
                        metadata["observed_hash_pending_review"] = observed_hash
                        with self.store.transaction():
                            self.store.connection.execute(
                                "UPDATE physical_files SET metadata_json=?,updated_at=? WHERE file_id=?",
                                (json_dumps(metadata), utc_now(), existing["file_id"]),
                            )
                        changed_files += 1
                    continue
                file_id = "LIBFILE-" + uuid.uuid5(
                    uuid.NAMESPACE_URL, root_id + "|" + item["relative_path"].casefold()
                ).hex[:20].upper()
                self.register_physical_file(
                    file_id, revision_id, item["path"],
                    file_role=("NATIVE" if item["format"] in {"SLDPRT", "SLDASM", "SLDDRW"}
                               else "NEUTRAL"),
                    file_format=item["format"],
                    metadata={"source_root_id": root_id,
                              "relative_path": item["relative_path"],
                              "size_bytes": item["size_bytes"],
                              "mtime_ns": item["mtime_ns"]},
                    actor=actor,
                )
                imported_files += 1
        # Mark indexed files no longer present under this root as MISSING, never delete them.
        root_prefix = os.path.normcase(root)
        indexed = self.store.connection.execute(
            "SELECT * FROM physical_files ORDER BY path"
        ).fetchall()
        for file_row in indexed:
            path_value = os.path.normcase(os.path.realpath(os.path.abspath(file_row["path"])))
            try:
                inside = os.path.commonpath([root_prefix, path_value]) == root_prefix
            except ValueError:
                inside = False
            if inside and path_value not in seen_paths and file_row["status"] not in {"MISSING", "STALE"}:
                with self.store.transaction():
                    self.store.connection.execute(
                        "UPDATE physical_files SET status='MISSING',updated_at=? WHERE file_id=?",
                        (utc_now(), file_row["file_id"]),
                    )
                    self.store.connection.execute(
                        "UPDATE asset_revisions SET status='STALE' WHERE asset_revision_id=?",
                        (file_row["asset_revision_id"],),
                    )
                    self.store.connection.execute(
                        "UPDATE assets SET lifecycle_status=CASE "
                        "WHEN lifecycle_status='VERIFIED' THEN 'UNVERIFIED' ELSE lifecycle_status END,"
                        "updated_at=? WHERE current_revision_id=?",
                        (utc_now(), file_row["asset_revision_id"]),
                    )
                missing_files += 1
        summary = {
            "root_id": root_id, "path": root, "scan_mode": "FULL" if force_hash else "INCREMENTAL",
            "preview": preview,
            "imported_assets": imported_assets, "imported_files": imported_files,
            "unchanged_files": unchanged_files, "changed_files": changed_files,
            "missing_files": missing_files, "reappeared_files": reappeared_files,
            "logical_asset_groups": len(groups),
            "status": "completed_with_warnings" if changed_files or missing_files or reappeared_files else "completed",
            "source_files_modified": False,
        }
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE library_roots SET last_scan_at=?,last_scan_summary_json=?,updated_at=? "
                "WHERE root_id=?",
                (now, json_dumps(summary), now, root_id),
            )
            self.store.connection.execute(
                "INSERT INTO library_scan_runs(scan_id,root_id,status,summary_json,created_at) "
                "VALUES(?,?,?,?,?)",
                ("SCAN-" + uuid.uuid4().hex, root_id, "COMPLETED",
                 json_dumps(summary), now),
            )
        return summary

    def _resolve_allowed_file(self, path):
        if not isinstance(path, str) or not path.strip():
            raise WorkbenchError("ASSET_FILE_PATH_INVALID", "Physical file path is required",
                                 category=ErrorCategory.INPUT)
        canonical = os.path.realpath(os.path.abspath(path))
        allowed = False
        for root in self.allowed_roots:
            try:
                if os.path.commonpath([root, canonical]) == root:
                    allowed = True
                    break
            except ValueError:
                continue
        if not allowed:
            raise WorkbenchError(
                "ASSET_PATH_FORBIDDEN",
                "Physical asset file must remain inside an explicitly allowed root",
                category=ErrorCategory.SECURITY,
                details={"path": canonical, "allowed_roots": list(self.allowed_roots)},
            )
        if not os.path.isfile(canonical):
            raise WorkbenchError("ASSET_FILE_MISSING", "Physical asset file does not exist",
                                 category=ErrorCategory.IO, details={"path": canonical})
        return canonical

    def register_asset(self, asset_id, name, category="", asset_type="PART",
                       scope="LIBRARY", owner_project_id=None,
                       lifecycle_status="QUARANTINED", provenance=None,
                       license_ref=None, metadata=None, actor="asset-library"):
        asset_id = _safe_id(asset_id, "asset_id")
        name = _safe_id(name, "name")
        asset_type = _safe_id(asset_type, "asset_type").upper()
        scope = _safe_id(scope, "scope").upper()
        if scope not in {"LIBRARY", "PROJECT"}:
            raise WorkbenchError("ASSET_SCOPE_INVALID", "scope must be LIBRARY or PROJECT",
                                 category=ErrorCategory.INPUT)
        if scope == "PROJECT":
            if not owner_project_id or not self.store.get_row("projects", "project_id", owner_project_id):
                raise WorkbenchError("ASSET_OWNER_INVALID", "PROJECT assets require an existing owner project",
                                     category=ErrorCategory.VALIDATION)
        elif owner_project_id is not None:
            raise WorkbenchError("ASSET_OWNER_INVALID", "LIBRARY assets cannot have a project owner",
                                 category=ErrorCategory.VALIDATION)
        if lifecycle_status not in ASSET_STATES:
            raise WorkbenchError("ASSET_STATE_INVALID", "Unsupported asset lifecycle status",
                                 category=ErrorCategory.INPUT)
        if lifecycle_status == "VERIFIED":
            raise WorkbenchError(
                "ASSET_VERIFICATION_REQUIRED",
                "Assets cannot be registered as VERIFIED; use verify_asset with current evidence",
                category=ErrorCategory.VALIDATION,
            )
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO assets(asset_id,owner_project_id,scope,asset_type,name,category,"
                "lifecycle_status,provenance_json,license_ref,metadata_json,current_revision_id,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?, ?,NULL,?,?)",
                (asset_id, owner_project_id, scope, asset_type, name, str(category or ""),
                 lifecycle_status, json_dumps(dict(provenance or {})), license_ref,
                 json_dumps(dict(metadata or {})), now, now),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_REGISTERED", owner_project_id or "ASSET-LIBRARY",
                None, actor, {"asset_id": asset_id, "scope": scope,
                              "lifecycle_status": lifecycle_status},
            )
        return self.store.get_row("assets", "asset_id", asset_id)

    def verify_asset(self, asset_id, license_evidence_id, validation_evidence_ids,
                     actor="asset-verifier"):
        asset = self.store.get_row("assets", "asset_id", asset_id)
        if not asset:
            raise WorkbenchError("ASSET_NOT_FOUND", "Unknown logical asset: " + str(asset_id),
                                 category=ErrorCategory.INPUT)
        if not asset["current_revision_id"]:
            raise WorkbenchError("ASSET_CURRENT_REVISION_MISSING",
                                 "Asset must have a current revision before verification",
                                 category=ErrorCategory.VALIDATION)
        current_revision = self.store.get_row(
            "asset_revisions", "asset_revision_id", asset["current_revision_id"]
        )
        active_file = self.store.connection.execute(
            "SELECT 1 FROM physical_files WHERE asset_revision_id=? "
            "AND status IN ('ACTIVE','QUARANTINED') LIMIT 1",
            (asset["current_revision_id"],),
        ).fetchone()
        if not current_revision or current_revision["status"] != "ACTIVE" or not active_file:
            raise WorkbenchError("ASSET_CURRENT_REVISION_INVALID",
                                 "Asset verification requires an ACTIVE current revision with an ACTIVE physical file",
                                 category=ErrorCategory.VALIDATION)
        current_files = self.store.connection.execute(
            "SELECT file_id,content_hash FROM physical_files "
            "WHERE asset_revision_id=? AND status IN ('ACTIVE','QUARANTINED') ORDER BY file_id",
            (asset["current_revision_id"],),
        ).fetchall()
        current_file_hashes = {row["file_id"]: row["content_hash"] for row in current_files}
        if not isinstance(validation_evidence_ids, list) or not validation_evidence_ids:
            raise WorkbenchError("ASSET_VALIDATION_EVIDENCE_MISSING",
                                 "At least one current PASS validation evidence is required",
                                 category=ErrorCategory.VALIDATION)
        license_evidence = self.store.get_row("evidence", "evidence_id", license_evidence_id)
        if not license_evidence or license_evidence["check_id"] != "asset-license-review:" + asset_id:
            raise WorkbenchError("ASSET_LICENSE_EVIDENCE_INVALID",
                                 "A license review evidence record bound to this asset is required",
                                 category=ErrorCategory.VALIDATION)
        license_result = json.loads(license_evidence["result_json"])
        if (license_evidence["status"] != "PASS"
                or license_result.get("asset_id") != asset_id
                or not license_result.get("license_ref")
                or not license_result.get("derivatives_allowed")
                or not self.evidence.is_eligible(
                    license_evidence_id, license_evidence["project_id"],
                    license_evidence["revision_id"])):
            raise WorkbenchError(
                "ASSET_LICENSE_EVIDENCE_INVALID",
                "License evidence must be current PASS, identify this asset, provide license_ref, "
                "and explicitly permit derivatives",
                category=ErrorCategory.VALIDATION,
            )
        for evidence_id in validation_evidence_ids:
            item = self.store.get_row("evidence", "evidence_id", evidence_id)
            if (not item or item["status"] != "PASS"
                    or not item["check_id"].startswith("asset-validation:")
                    or json.loads(item["result_json"]).get("asset_id") != asset_id
                    or json.loads(item["result_json"]).get("asset_revision_id") != asset["current_revision_id"]
                    or json.loads(item["result_json"]).get("physical_file_hashes") != current_file_hashes
                    or not self.evidence.is_eligible(evidence_id, item["project_id"],
                                                     item["revision_id"])):
                raise WorkbenchError(
                    "ASSET_VALIDATION_EVIDENCE_INVALID",
                    "Every validation must be current PASS asset-validation evidence bound to this asset",
                    category=ErrorCategory.VALIDATION,
                    details={"evidence_id": evidence_id},
                )
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE physical_files SET status='ACTIVE',updated_at=? "
                "WHERE asset_revision_id=? AND status='QUARANTINED'",
                (now, asset["current_revision_id"]),
            )
            self.store.connection.execute(
                "UPDATE assets SET lifecycle_status='VERIFIED',license_ref=?,updated_at=? "
                "WHERE asset_id=?",
                (license_result["license_ref"], now, asset_id),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_VERIFIED",
                asset["owner_project_id"] or "ASSET-LIBRARY", None, actor,
                {"asset_id": asset_id, "license_evidence_id": license_evidence_id,
                 "validation_evidence_ids": validation_evidence_ids,
                 "license_ref": license_result["license_ref"]},
            )
        return self.store.get_row("assets", "asset_id", asset_id)

    def create_asset_revision(self, asset_id, asset_revision_id, manifest,
                              parent_asset_revision_id=None, actor="asset-library"):
        asset = self.store.get_row("assets", "asset_id", asset_id)
        if not asset:
            raise WorkbenchError("ASSET_NOT_FOUND", "Unknown logical asset: " + str(asset_id),
                                 category=ErrorCategory.INPUT)
        if not isinstance(manifest, dict):
            raise WorkbenchError("ASSET_MANIFEST_INVALID", "Asset manifest must be a JSON object",
                                 category=ErrorCategory.INPUT)
        if parent_asset_revision_id:
            parent = self.store.get_row("asset_revisions", "asset_revision_id",
                                        parent_asset_revision_id)
            if not parent:
                raise WorkbenchError("ASSET_PARENT_REVISION_NOT_FOUND",
                                     "Parent asset revision does not exist",
                                     category=ErrorCategory.INPUT)
        current = self.store.connection.execute(
            "SELECT COALESCE(MAX(revision_number),0) AS n FROM asset_revisions WHERE asset_id=?",
            (asset_id,),
        ).fetchone()
        number = int(current["n"]) + 1
        fingerprint = stable_fingerprint(manifest)
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE asset_revisions SET status='SUPERSEDED' WHERE asset_id=? AND status='ACTIVE'",
                (asset_id,),
            )
            self.store.connection.execute(
                "INSERT INTO asset_revisions(asset_revision_id,asset_id,revision_number,"
                "parent_asset_revision_id,manifest_json,content_fingerprint,status,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (asset_revision_id, asset_id, number, parent_asset_revision_id,
                 json_dumps(manifest), fingerprint, "ACTIVE", now),
            )
            self.store.connection.execute(
                "UPDATE assets SET current_revision_id=?,"
                "lifecycle_status=CASE WHEN lifecycle_status='VERIFIED' THEN 'UNVERIFIED' "
                "ELSE lifecycle_status END,updated_at=? WHERE asset_id=?",
                (asset_revision_id, now, asset_id),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_REVISION_CREATED",
                asset["owner_project_id"] or "ASSET-LIBRARY", None, actor,
                {"asset_id": asset_id, "asset_revision_id": asset_revision_id,
                 "revision_number": number, "parent_asset_revision_id": parent_asset_revision_id,
                 "content_fingerprint": fingerprint},
            )
        return self.store.get_row("asset_revisions", "asset_revision_id", asset_revision_id)

    def register_physical_file(self, file_id, asset_revision_id, path,
                               file_role="NATIVE", file_format=None, metadata=None,
                               actor="asset-library"):
        file_id = _safe_id(file_id, "file_id")
        revision = self.store.get_row("asset_revisions", "asset_revision_id", asset_revision_id)
        if not revision:
            raise WorkbenchError("ASSET_REVISION_NOT_FOUND", "Unknown asset revision",
                                 category=ErrorCategory.INPUT)
        asset = self.store.get_row("assets", "asset_id", revision["asset_id"])
        if revision["status"] != "ACTIVE" or asset["current_revision_id"] != asset_revision_id:
            raise WorkbenchError("ASSET_REVISION_NOT_CURRENT",
                                 "Physical files can only be registered to the current ACTIVE asset revision",
                                 category=ErrorCategory.VALIDATION)
        full_path = self._resolve_allowed_file(path)
        ext = os.path.splitext(full_path)[1].lower()
        fmt = (file_format or SUPPORTED_FORMATS.get(ext) or ext.lstrip(".").upper())
        content_hash = _sha256_file(full_path)
        size = os.path.getsize(full_path)
        asset = self.store.get_row("assets", "asset_id", revision["asset_id"])
        file_status = "QUARANTINED" if asset["lifecycle_status"] == "QUARANTINED" else "ACTIVE"
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO physical_files(file_id,asset_revision_id,format,file_role,path,"
                "content_hash,size_bytes,status,metadata_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (file_id, asset_revision_id, fmt, str(file_role).upper(), full_path,
                 content_hash, size, file_status, json_dumps(dict(metadata or {})), now, now),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_PHYSICAL_FILE_REGISTERED",
                self.store.get_row("assets", "asset_id", revision["asset_id"])["owner_project_id"]
                or "ASSET-LIBRARY", None, actor,
                {"asset_revision_id": asset_revision_id, "file_id": file_id,
                 "format": fmt, "content_hash": content_hash},
            )
        return self.store.get_row("physical_files", "file_id", file_id)

    def record_fingerprint(self, fingerprint_id, asset_revision_id, fingerprint_type,
                           descriptor, units="mm", coordinate_system="CS-WORLD",
                           source="UNVERIFIED_IMPORT", confidence=0.5,
                           actor="asset-library"):
        if fingerprint_type not in FINGERPRINT_TYPES:
            raise WorkbenchError("ASSET_FINGERPRINT_TYPE_INVALID",
                                 "fingerprint_type must be GEOMETRY or INTERFACE",
                                 category=ErrorCategory.INPUT)
        if not isinstance(descriptor, dict):
            raise WorkbenchError("ASSET_FINGERPRINT_INVALID", "Fingerprint descriptor must be an object",
                                 category=ErrorCategory.INPUT)
        if not isinstance(confidence, (int, float)) or confidence < 0 or confidence > 1:
            raise WorkbenchError("ASSET_FINGERPRINT_CONFIDENCE_INVALID",
                                 "confidence must be between 0 and 1",
                                 category=ErrorCategory.INPUT)
        if fingerprint_type == "GEOMETRY":
            bbox = descriptor.get("bbox_mm")
            if not isinstance(bbox, list) or len(bbox) != 3:
                raise WorkbenchError("ASSET_GEOMETRY_DESCRIPTOR_INVALID",
                                     "Geometry descriptor requires bbox_mm with three dimensions",
                                     category=ErrorCategory.INPUT)
            for key in ("volume_mm3", "surface_area_mm2", "solid_count", "face_count"):
                if key not in descriptor:
                    raise WorkbenchError("ASSET_GEOMETRY_DESCRIPTOR_INVALID",
                                         "Geometry descriptor missing " + key,
                                         category=ErrorCategory.INPUT)
        else:
            interfaces = descriptor.get("interfaces")
            if not isinstance(interfaces, list):
                raise WorkbenchError("ASSET_INTERFACE_DESCRIPTOR_INVALID",
                                     "Interface descriptor requires an interfaces array",
                                     category=ErrorCategory.INPUT)
        revision = self.store.get_row("asset_revisions", "asset_revision_id", asset_revision_id)
        if not revision:
            raise WorkbenchError("ASSET_REVISION_NOT_FOUND", "Unknown asset revision",
                                 category=ErrorCategory.INPUT)
        asset = self.store.get_row("assets", "asset_id", revision["asset_id"])
        if revision["status"] != "ACTIVE" or asset["current_revision_id"] != asset_revision_id:
            raise WorkbenchError("ASSET_REVISION_NOT_CURRENT",
                                 "Fingerprints can only be recorded on the current ACTIVE revision",
                                 category=ErrorCategory.VALIDATION)
        fingerprint_value = stable_fingerprint({
            "fingerprint_type": fingerprint_type,
            "algorithm": "descriptor-v1",
            "units": units,
            "coordinate_system": coordinate_system,
            "descriptor": descriptor,
        })
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO asset_fingerprints(fingerprint_id,asset_revision_id,fingerprint_type,"
                "algorithm,fingerprint_value,descriptor_json,units,coordinate_system,source,"
                "confidence,status,verification_ref,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?)",
                (fingerprint_id, asset_revision_id, fingerprint_type, "descriptor-v1",
                 fingerprint_value, json_dumps(descriptor), units, coordinate_system,
                 str(source), float(confidence), "UNVERIFIED", now),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_FINGERPRINT_RECORDED",
                self.store.get_row("assets", "asset_id", revision["asset_id"])["owner_project_id"]
                or "ASSET-LIBRARY", None, actor,
                {"fingerprint_id": fingerprint_id, "asset_revision_id": asset_revision_id,
                 "fingerprint_type": fingerprint_type, "fingerprint_value": fingerprint_value},
            )
        return self.store.get_row("asset_fingerprints", "fingerprint_id", fingerprint_id)

    def verify_fingerprint(self, fingerprint_id, evidence_id, actor="asset-verifier"):
        fingerprint = self.store.get_row("asset_fingerprints", "fingerprint_id", fingerprint_id)
        evidence = self.store.get_row("evidence", "evidence_id", evidence_id)
        if not fingerprint or not evidence:
            raise WorkbenchError("ASSET_FINGERPRINT_EVIDENCE_MISSING",
                                 "Fingerprint or evidence record does not exist",
                                 category=ErrorCategory.INPUT)
        fingerprint_revision = self.store.get_row(
            "asset_revisions", "asset_revision_id", fingerprint["asset_revision_id"]
        )
        if fingerprint["status"] != "UNVERIFIED" or not fingerprint_revision or fingerprint_revision["status"] != "ACTIVE":
            raise WorkbenchError("ASSET_FINGERPRINT_NOT_CURRENT",
                                 "Only an UNVERIFIED fingerprint on an ACTIVE revision can be verified",
                                 category=ErrorCategory.VALIDATION)
        import json as _json
        result = _json.loads(evidence["result_json"])
        if (evidence["status"] != "PASS"
                or evidence["check_id"] != "asset-fingerprint:" + fingerprint_id
                or result.get("fingerprint_id") != fingerprint_id
                or result.get("fingerprint_value") != fingerprint["fingerprint_value"]
                or not self.evidence.is_eligible(evidence_id, evidence["project_id"],
                                                 evidence["revision_id"])):
            raise WorkbenchError("ASSET_FINGERPRINT_EVIDENCE_INVALID",
                                 "A current PASS evidence record explicitly bound to this fingerprint is required",
                                 category=ErrorCategory.VALIDATION)
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE asset_fingerprints SET status='VERIFIED',verification_ref=? "
                "WHERE fingerprint_id=? AND status='UNVERIFIED'",
                (evidence_id, fingerprint_id),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_FINGERPRINT_VERIFIED",
                evidence["project_id"], evidence["revision_id"], actor,
                {"fingerprint_id": fingerprint_id, "evidence_id": evidence_id},
            )
        return self.store.get_row("asset_fingerprints", "fingerprint_id", fingerprint_id)

    def add_dependency(self, upstream_revision_id, downstream_revision_id,
                       relation="contains", actor="asset-library"):
        if upstream_revision_id == downstream_revision_id:
            raise WorkbenchError("ASSET_DEPENDENCY_CYCLE", "An asset revision cannot depend on itself",
                                 category=ErrorCategory.VALIDATION)
        upstream = self.store.get_row("asset_revisions", "asset_revision_id", upstream_revision_id)
        downstream = self.store.get_row("asset_revisions", "asset_revision_id", downstream_revision_id)
        if not upstream or not downstream:
            raise WorkbenchError("ASSET_DEPENDENCY_NOT_FOUND",
                                 "Both asset revisions must exist",
                                 category=ErrorCategory.INPUT)
        if upstream["status"] != "ACTIVE" or downstream["status"] != "ACTIVE":
            raise WorkbenchError("ASSET_DEPENDENCY_REVISION_STALE",
                                 "Dependencies can only be created between ACTIVE asset revisions",
                                 category=ErrorCategory.VALIDATION)
        with self.store.transaction():
            cycle = self.store.connection.execute(
                "WITH RECURSIVE reach(node) AS ("
                " SELECT downstream_revision_id FROM asset_dependencies WHERE upstream_revision_id=?"
                " UNION SELECT e.downstream_revision_id FROM asset_dependencies e JOIN reach r"
                " ON e.upstream_revision_id=r.node)"
                " SELECT 1 FROM reach WHERE node=? LIMIT 1",
                (downstream_revision_id, upstream_revision_id),
            ).fetchone()
            if cycle:
                raise WorkbenchError("ASSET_DEPENDENCY_CYCLE", "Dependency edge would create a cycle",
                                     category=ErrorCategory.VALIDATION)
            self.store.connection.execute(
                "INSERT INTO asset_dependencies(upstream_revision_id,downstream_revision_id,relation,created_at) "
                "VALUES(?,?,?,?)",
                (upstream_revision_id, downstream_revision_id, str(relation), utc_now()),
            )
            owner = self.store.get_row("assets", "asset_id", downstream["asset_id"])["owner_project_id"]
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_DEPENDENCY_ADDED",
                owner or "ASSET-LIBRARY", None, actor,
                {"upstream_revision_id": upstream_revision_id,
                 "downstream_revision_id": downstream_revision_id, "relation": relation},
            )

    def _dependency_closure(self, root_revision_id):
        rows = self.store.connection.execute(
            "WITH RECURSIVE closure(node) AS ("
            " SELECT ? UNION SELECT e.upstream_revision_id FROM asset_dependencies e "
            " JOIN closure c ON e.downstream_revision_id=c.node)"
            " SELECT node FROM closure ORDER BY node",
            (root_revision_id,),
        ).fetchall()
        return [row["node"] for row in rows]

    def _source_hashes(self, revision_ids):
        result = {}
        for revision_id in revision_ids:
            rows = self.store.connection.execute(
                "SELECT file_id,content_hash,status,path FROM physical_files "
                "WHERE asset_revision_id=? AND status='ACTIVE' ORDER BY file_id",
                (revision_id,),
            ).fetchall()
            result[revision_id] = [dict(row) for row in rows]
        return result

    def _source_snapshot_current(self, snapshot):
        for revision_id, files in snapshot.items():
            for item in files:
                if item.get("status") != "ACTIVE":
                    return False
                try:
                    path = self._resolve_allowed_file(item["path"])
                except WorkbenchError:
                    return False
                if _sha256_file(path) != item.get("content_hash"):
                    return False
        return True

    def plan_derivation(self, derivation_id, parent_asset_revision_id, child_asset_id,
                        child_asset_revision_id, child_name, operation_plan,
                        category="", actor="asset-derivation"):
        parent_revision = self.store.get_row("asset_revisions", "asset_revision_id",
                                             parent_asset_revision_id)
        if not parent_revision:
            raise WorkbenchError("ASSET_PARENT_REVISION_NOT_FOUND", "Unknown parent asset revision",
                                 category=ErrorCategory.INPUT)
        parent_asset = self.store.get_row("assets", "asset_id", parent_revision["asset_id"])
        if (parent_revision["status"] != "ACTIVE"
                or parent_asset["current_revision_id"] != parent_asset_revision_id):
            raise WorkbenchError("ASSET_PARENT_REVISION_NOT_CURRENT",
                                 "Derivation source must be the current ACTIVE asset revision",
                                 category=ErrorCategory.VALIDATION)
        if parent_asset["lifecycle_status"] in {"QUARANTINED", "RESTRICTED", "DEPRECATED"}:
            raise WorkbenchError("ASSET_PARENT_NOT_DERIVABLE",
                                 "Quarantined, restricted or deprecated assets cannot be derived",
                                 category=ErrorCategory.VALIDATION,
                                 details={"lifecycle_status": parent_asset["lifecycle_status"]})
        if not isinstance(operation_plan, dict) or not operation_plan:
            raise WorkbenchError("ASSET_DERIVATION_PLAN_INVALID",
                                 "A non-empty operation plan is required",
                                 category=ErrorCategory.INPUT)
        parent_files = self.store.connection.execute(
            "SELECT 1 FROM physical_files WHERE asset_revision_id=? AND status='ACTIVE' LIMIT 1",
            (parent_asset_revision_id,),
        ).fetchone()
        if not parent_files:
            raise WorkbenchError("ASSET_PARENT_FILES_MISSING",
                                 "Parent revision must have at least one active physical file",
                                 category=ErrorCategory.VALIDATION)
        closure = self._dependency_closure(parent_asset_revision_id)
        for source_revision_id in closure:
            source_revision = self.store.get_row("asset_revisions", "asset_revision_id",
                                                 source_revision_id)
            source_asset = self.store.get_row("assets", "asset_id", source_revision["asset_id"])
            source_file = self.store.connection.execute(
                "SELECT 1 FROM physical_files WHERE asset_revision_id=? AND status='ACTIVE' LIMIT 1",
                (source_revision_id,),
            ).fetchone()
            if (source_revision["status"] != "ACTIVE"
                    or source_asset["current_revision_id"] != source_revision_id
                    or not source_file):
                raise WorkbenchError("ASSET_DEPENDENCY_CLOSURE_STALE",
                                     "Every source in the dependency closure must be current and have an ACTIVE file",
                                     category=ErrorCategory.VALIDATION,
                                     details={"asset_revision_id": source_revision_id})
        source_hashes = self._source_hashes(closure)
        self.register_asset(
            child_asset_id, child_name, category=category,
            asset_type=parent_asset["asset_type"], scope=parent_asset["scope"],
            owner_project_id=parent_asset["owner_project_id"],
            lifecycle_status="UNVERIFIED",
            provenance={"derived_from_asset_id": parent_asset["asset_id"],
                        "derived_from_revision_id": parent_asset_revision_id},
            license_ref=parent_asset["license_ref"],
            metadata={"derivation_id": derivation_id},
            actor=actor,
        )
        child_revision = self.create_asset_revision(
            child_asset_id, child_asset_revision_id,
            {"derived_from": parent_asset_revision_id, "operation_plan": operation_plan},
            parent_asset_revision_id=parent_asset_revision_id, actor=actor,
        )
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO derivations(derivation_id,parent_asset_revision_id,child_asset_revision_id,"
                "operation_plan_json,dependency_closure_json,source_hashes_json,reference_map_json,"
                "rebind_evidence_ref,validation_refs_json,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,NULL,?,?,?,?)",
                (derivation_id, parent_asset_revision_id, child_asset_revision_id,
                 json_dumps(operation_plan), json_dumps(closure), json_dumps(source_hashes),
                 "{}", "[]", "PLANNED", now, now),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_DERIVATION_PLANNED",
                parent_asset["owner_project_id"] or "ASSET-LIBRARY", None, actor,
                {"derivation_id": derivation_id, "parent_asset_revision_id": parent_asset_revision_id,
                 "child_asset_revision_id": child_revision["asset_revision_id"],
                 "dependency_closure": closure},
            )
        return self.store.get_row("derivations", "derivation_id", derivation_id)

    def record_derivation_mapping(self, derivation_id, reference_map, rebind_evidence_id,
                                  actor="asset-derivation"):
        derivation = self.store.get_row("derivations", "derivation_id", derivation_id)
        if not derivation or derivation["status"] != "PLANNED":
            raise WorkbenchError("ASSET_DERIVATION_NOT_PLANNED",
                                 "Derivation must exist in PLANNED state",
                                 category=ErrorCategory.VALIDATION)
        if not isinstance(reference_map, dict):
            raise WorkbenchError("ASSET_REFERENCE_MAP_INVALID", "reference_map must be an object",
                                 category=ErrorCategory.INPUT)
        closure = json.loads(derivation["dependency_closure_json"])
        source_snapshot = json.loads(derivation["source_hashes_json"])
        if (self._source_hashes(closure) != source_snapshot
                or not self._source_snapshot_current(source_snapshot)):
            raise WorkbenchError("ASSET_DERIVATION_SOURCE_CHANGED",
                                 "A source file changed or became unavailable after the derivation plan was created",
                                 category=ErrorCategory.VALIDATION)
        if set(reference_map) != set(closure):
            raise WorkbenchError("ASSET_DEPENDENCY_CLOSURE_INCOMPLETE",
                                 "Reference map must cover the complete dependency closure",
                                 category=ErrorCategory.VALIDATION,
                                 details={"missing": sorted(set(closure) - set(reference_map)),
                                          "unexpected": sorted(set(reference_map) - set(closure))})
        if reference_map.get(derivation["parent_asset_revision_id"]) != derivation["child_asset_revision_id"]:
            raise WorkbenchError("ASSET_ROOT_REFERENCE_INVALID",
                                 "Parent root must map to the new child asset revision",
                                 category=ErrorCategory.VALIDATION)
        if len(set(reference_map.values())) != len(reference_map):
            raise WorkbenchError("ASSET_REFERENCE_MAP_NOT_ONE_TO_ONE",
                                 "Each source dependency must map to a distinct derived revision",
                                 category=ErrorCategory.VALIDATION)
        for old_revision, new_revision in reference_map.items():
            if old_revision == new_revision:
                raise WorkbenchError("ASSET_COPY_ON_WRITE_VIOLATION",
                                     "Derived dependency cannot point back to its source revision",
                                     category=ErrorCategory.VALIDATION)
            target_revision = self.store.get_row("asset_revisions", "asset_revision_id", new_revision)
            if not target_revision or target_revision["status"] != "ACTIVE":
                raise WorkbenchError("ASSET_REFERENCE_TARGET_MISSING",
                                     "Mapped target must be an existing ACTIVE asset revision: " + str(new_revision),
                                     category=ErrorCategory.INPUT)
            target_file = self.store.connection.execute(
                "SELECT 1 FROM physical_files WHERE asset_revision_id=? AND status='ACTIVE' LIMIT 1",
                (new_revision,),
            ).fetchone()
            if not target_file:
                raise WorkbenchError("ASSET_REFERENCE_TARGET_FILE_MISSING",
                                     "Every mapped dependency requires an ACTIVE physical file",
                                     category=ErrorCategory.VALIDATION,
                                     details={"asset_revision_id": new_revision})
        evidence = self.store.get_row("evidence", "evidence_id", rebind_evidence_id)
        rebind_result = json.loads(evidence["result_json"]) if evidence else {}
        if (not evidence or evidence["status"] != "PASS"
                or evidence["check_id"] != "asset-reference-rebind"
                or rebind_result.get("derivation_id") != derivation_id
                or rebind_result.get("child_asset_revision_id") != derivation["child_asset_revision_id"]
                or rebind_result.get("reference_map_fingerprint") != stable_fingerprint(reference_map)
                or not self.evidence.is_eligible(rebind_evidence_id, evidence["project_id"],
                                                 evidence["revision_id"])):
            raise WorkbenchError("ASSET_REBIND_EVIDENCE_INVALID",
                                 "Current PASS asset-reference-rebind evidence is required",
                                 category=ErrorCategory.VALIDATION)
        now = utc_now()
        with self.store.transaction():
            # Recreate the complete dependency graph using child-side revisions.
            old_edges = self.store.connection.execute(
                "SELECT upstream_revision_id,downstream_revision_id,relation FROM asset_dependencies"
            ).fetchall()
            closure_set = set(closure)
            for edge in old_edges:
                if edge["upstream_revision_id"] in closure_set and edge["downstream_revision_id"] in closure_set:
                    self.store.connection.execute(
                        "INSERT OR IGNORE INTO asset_dependencies(upstream_revision_id,"
                        "downstream_revision_id,relation,created_at) VALUES(?,?,?,?)",
                        (reference_map[edge["upstream_revision_id"]],
                         reference_map[edge["downstream_revision_id"]],
                         edge["relation"], now),
                    )
            self.store.connection.execute(
                "UPDATE derivations SET reference_map_json=?,rebind_evidence_ref=?,"
                "status='MAPPED_PENDING_VALIDATION',updated_at=? WHERE derivation_id=?",
                (json_dumps(reference_map), rebind_evidence_id, now, derivation_id),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_DERIVATION_REFERENCES_MAPPED",
                evidence["project_id"], evidence["revision_id"], actor,
                {"derivation_id": derivation_id, "rebind_evidence_id": rebind_evidence_id,
                 "mapped_revision_count": len(reference_map)},
            )
        return self.store.get_row("derivations", "derivation_id", derivation_id)

    def complete_derivation(self, derivation_id, validation_evidence_ids,
                            actor="asset-derivation"):
        derivation = self.store.get_row("derivations", "derivation_id", derivation_id)
        if not derivation or derivation["status"] != "MAPPED_PENDING_VALIDATION":
            raise WorkbenchError("ASSET_DERIVATION_NOT_READY",
                                 "Derivation requires a complete reference map and rebind evidence",
                                 category=ErrorCategory.VALIDATION)
        if not isinstance(validation_evidence_ids, list) or not validation_evidence_ids:
            raise WorkbenchError("ASSET_DERIVATION_VALIDATION_MISSING",
                                 "At least one independent validation evidence record is required",
                                 category=ErrorCategory.VALIDATION)
        source_snapshot = json.loads(derivation["source_hashes_json"])
        if (self._source_hashes(json.loads(derivation["dependency_closure_json"])) != source_snapshot
                or not self._source_snapshot_current(source_snapshot)):
            raise WorkbenchError("ASSET_DERIVATION_SOURCE_CHANGED",
                                 "A source file changed or became unavailable before derivation completion",
                                 category=ErrorCategory.VALIDATION)
        rebind = self.store.get_row("evidence", "evidence_id", derivation["rebind_evidence_ref"])
        rebind_result = json.loads(rebind["result_json"]) if rebind else {}
        expected_map_fingerprint = stable_fingerprint(json.loads(derivation["reference_map_json"]))
        if (not rebind or rebind["check_id"] != "asset-reference-rebind"
                or rebind_result.get("derivation_id") != derivation_id
                or rebind_result.get("child_asset_revision_id") != derivation["child_asset_revision_id"]
                or rebind_result.get("reference_map_fingerprint") != expected_map_fingerprint
                or not self.evidence.is_eligible(
                    rebind["evidence_id"], rebind["project_id"], rebind["revision_id"]
                )):
            raise WorkbenchError("ASSET_REBIND_EVIDENCE_STALE",
                                 "Reference-rebind evidence is no longer current",
                                 category=ErrorCategory.VALIDATION)
        for evidence_id in validation_evidence_ids:
            item = self.store.get_row("evidence", "evidence_id", evidence_id)
            validation_result = json.loads(item["result_json"]) if item else {}
            if (not item or item["status"] != "PASS"
                    or item["check_id"] != "asset-derivation-validation"
                    or validation_result.get("derivation_id") != derivation_id
                    or validation_result.get("child_asset_revision_id") != derivation["child_asset_revision_id"]
                    or validation_result.get("reference_map_fingerprint") != expected_map_fingerprint
                    or not self.evidence.is_eligible(evidence_id, item["project_id"], item["revision_id"])):
                raise WorkbenchError("ASSET_DERIVATION_VALIDATION_INVALID",
                                     "Every derivation validation must be current PASS evidence",
                                     category=ErrorCategory.VALIDATION,
                                     details={"evidence_id": evidence_id})
        child_revision = self.store.get_row(
            "asset_revisions", "asset_revision_id", derivation["child_asset_revision_id"]
        )
        file_row = self.store.connection.execute(
            "SELECT 1 FROM physical_files WHERE asset_revision_id=? AND status='ACTIVE' LIMIT 1",
            (derivation["child_asset_revision_id"],),
        ).fetchone()
        if not file_row:
            raise WorkbenchError("ASSET_DERIVATION_OUTPUT_MISSING",
                                 "Child revision must have an active physical file",
                                 category=ErrorCategory.VALIDATION)
        child_asset = self.store.get_row("assets", "asset_id", child_revision["asset_id"])
        parent_revision = self.store.get_row(
            "asset_revisions", "asset_revision_id", derivation["parent_asset_revision_id"]
        )
        parent_asset = self.store.get_row("assets", "asset_id", parent_revision["asset_id"])
        new_state = "VERIFIED" if (
            parent_asset["lifecycle_status"] == "VERIFIED" and parent_asset["license_ref"]
        ) else "UNVERIFIED"
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE derivations SET validation_refs_json=?,status='COMPLETE',updated_at=? "
                "WHERE derivation_id=?",
                (json_dumps(validation_evidence_ids), now, derivation_id),
            )
            self.store.connection.execute(
                "UPDATE assets SET lifecycle_status=?,updated_at=? WHERE asset_id=?",
                (new_state, now, child_asset["asset_id"]),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_DERIVATION_COMPLETED",
                child_asset["owner_project_id"] or "ASSET-LIBRARY", None, actor,
                {"derivation_id": derivation_id, "child_asset_id": child_asset["asset_id"],
                 "lifecycle_status": new_state, "validation_evidence_ids": validation_evidence_ids},
            )
        return self.store.get_row("derivations", "derivation_id", derivation_id)

    def add_usage(self, project_id, revision_id, asset_revision_id, usage_role="COMPONENT",
                  allow_unverified=False):
        project = self.store.get_row("projects", "project_id", project_id)
        revision = self.store.get_row("revisions", "revision_id", revision_id)
        asset_revision = self.store.get_row("asset_revisions", "asset_revision_id", asset_revision_id)
        if not project or not revision or revision["project_id"] != project_id or not asset_revision:
            raise WorkbenchError("ASSET_USAGE_REFERENCE_INVALID",
                                 "Project, project revision and asset revision must exist and match",
                                 category=ErrorCategory.VALIDATION)
        asset = self.store.get_row("assets", "asset_id", asset_revision["asset_id"])
        if (asset_revision["status"] != "ACTIVE"
                or asset["current_revision_id"] != asset_revision_id):
            raise WorkbenchError("ASSET_USAGE_REVISION_STALE",
                                 "Only the current ACTIVE asset revision can be added to a project",
                                 category=ErrorCategory.VALIDATION)
        permitted_states = {"VERIFIED"} if not allow_unverified else {"VERIFIED", "UNVERIFIED"}
        if asset["lifecycle_status"] not in permitted_states:
            raise WorkbenchError("ASSET_NOT_USABLE",
                                 "Asset lifecycle status prevents project use",
                                 category=ErrorCategory.VALIDATION,
                                 details={"lifecycle_status": asset["lifecycle_status"]})
        with self.store.transaction():
            self.store.connection.execute(
                "INSERT INTO asset_usage(project_id,revision_id,asset_revision_id,usage_role,created_at) "
                "VALUES(?,?,?,?,?)",
                (project_id, revision_id, asset_revision_id, usage_role, utc_now()),
            )

    def search_assets(self, query="", formats=None, lifecycle_statuses=None,
                      include_unverified=False, limit=50):
        if lifecycle_statuses is None:
            lifecycle_statuses = ["VERIFIED"]
            if include_unverified:
                lifecycle_statuses.append("UNVERIFIED")
        statuses = list(lifecycle_statuses)
        if not statuses or any(state not in ASSET_STATES for state in statuses):
            raise WorkbenchError("ASSET_SEARCH_STATUS_INVALID",
                                 "Search requires one or more valid lifecycle statuses",
                                 category=ErrorCategory.INPUT)
        sql = (
            "SELECT a.*,r.asset_revision_id,r.revision_number,r.content_fingerprint,"
            "r.status AS revision_status FROM assets a "
            "LEFT JOIN asset_revisions r ON r.asset_revision_id=a.current_revision_id "
            "WHERE a.lifecycle_status IN (" + ",".join(["?"] * len(statuses)) + ") "
            "AND r.status='ACTIVE'"
        )
        args = list(statuses)
        rows = self.store.connection.execute(sql, args).fetchall()
        q = _normal(query)
        allowed_formats = set(str(x).upper().lstrip(".") for x in formats) if formats else None
        results = []
        for row in rows:
            data = dict(row)
            name_score = 1.0 if q and q in _normal(data["name"]) else 0.0
            category_score = 0.85 if q and q in _normal(data["category"]) else 0.0
            if q and not (name_score or category_score):
                continue
            files = []
            if data["asset_revision_id"]:
                file_rows = self.store.connection.execute(
                    "SELECT * FROM physical_files WHERE asset_revision_id=? ORDER BY format,file_id",
                    (data["asset_revision_id"],),
                ).fetchall()
                files = [dict(x) for x in file_rows
                         if allowed_formats is None or x["format"].upper() in allowed_formats]
                if data["lifecycle_status"] == "VERIFIED":
                    files = [x for x in files if x["status"] == "ACTIVE"]
                if allowed_formats and not files:
                    continue
            data["physical_files"] = files
            data["score"] = max(name_score, category_score)
            data["manifest"] = json.loads(
                self.store.get_row("asset_revisions", "asset_revision_id",
                                   data["asset_revision_id"])["manifest_json"]
            ) if data["asset_revision_id"] else {}
            results.append(data)
        results.sort(key=lambda x: (-x["score"], _normal(x["category"]), _normal(x["name"])))
        return results[:max(1, int(limit))]

    def find_exact_duplicates(self):
        rows = self.store.connection.execute(
            "SELECT content_hash,COUNT(*) AS n FROM physical_files "
            "WHERE content_hash IS NOT NULL AND status='ACTIVE' "
            "GROUP BY content_hash HAVING COUNT(*) > 1 ORDER BY n DESC,content_hash"
        ).fetchall()
        groups = []
        for row in rows:
            files = self.store.connection.execute(
                "SELECT file_id,asset_revision_id,format,path FROM physical_files "
                "WHERE content_hash=? AND status='ACTIVE' ORDER BY file_id",
                (row["content_hash"],),
            ).fetchall()
            groups.append({"content_hash": row["content_hash"], "count": row["n"],
                           "files": [dict(x) for x in files],
                           "merge_recommended": False})
        return groups

    def refresh_physical_file(self, file_id, actor="asset-library"):
        file_row = self.store.get_row("physical_files", "file_id", file_id)
        if not file_row:
            raise WorkbenchError("ASSET_PHYSICAL_FILE_NOT_FOUND", "Unknown physical file",
                                 category=ErrorCategory.INPUT)
        path = os.path.realpath(os.path.abspath(file_row["path"]))
        allowed = False
        for root in self.allowed_roots:
            try:
                if os.path.commonpath([root, path]) == root:
                    allowed = True
                    break
            except ValueError:
                continue
        if not allowed:
            raise WorkbenchError("ASSET_PATH_FORBIDDEN",
                                 "Registered asset path is outside all explicitly allowed roots",
                                 category=ErrorCategory.SECURITY)
        new_hash = _sha256_file(path) if os.path.isfile(path) else None
        if new_hash == file_row["content_hash"]:
            return {"changed": False, "stale_revision_ids": []}
        source_revision = file_row["asset_revision_id"]
        rows = self.store.connection.execute(
            "WITH RECURSIVE reach(node) AS ("
            " SELECT ? UNION SELECT e.downstream_revision_id FROM asset_dependencies e "
            " JOIN reach r ON e.upstream_revision_id=r.node)"
            " SELECT node FROM reach",
            (source_revision,),
        ).fetchall()
        impacted = [row["node"] for row in rows]
        now = utc_now()
        with self.store.transaction():
            self.store.connection.execute(
                "UPDATE physical_files SET status='STALE',updated_at=? WHERE file_id=?",
                (now, file_id),
            )
            for revision_id in impacted:
                self.store.connection.execute(
                    "UPDATE asset_revisions SET status='STALE' WHERE asset_revision_id=?",
                    (revision_id,),
                )
                self.store.connection.execute(
                    "UPDATE assets SET lifecycle_status=CASE "
                    "WHEN lifecycle_status='VERIFIED' THEN 'UNVERIFIED' ELSE lifecycle_status END,"
                    "updated_at=? WHERE current_revision_id=?",
                    (now, revision_id),
                )
                self.store.connection.execute(
                    "UPDATE physical_files SET status='STALE',updated_at=? WHERE asset_revision_id=?",
                    (now, revision_id),
                )
                self.store.connection.execute(
                    "UPDATE asset_fingerprints SET status='STALE' WHERE asset_revision_id=?",
                    (revision_id,),
                )
            self.store.connection.execute(
                "UPDATE derivations SET status='STALE',updated_at=? "
                "WHERE parent_asset_revision_id IN (" + ",".join(["?"] * len(impacted)) + ") "
                "OR child_asset_revision_id IN (" + ",".join(["?"] * len(impacted)) + ")",
                tuple([now] + impacted + impacted),
            )
            self.store.emit_event(
                "EVT-" + uuid.uuid4().hex, "ASSET_PHYSICAL_FILE_CHANGED",
                "ASSET-LIBRARY", None, actor,
                {"file_id": file_id, "asset_revision_id": source_revision,
                 "old_hash": file_row["content_hash"], "observed_hash": new_hash,
                 "stale_asset_revision_ids": impacted},
            )
        return {"changed": True, "observed_hash": new_hash,
                "stale_revision_ids": impacted}

    def import_legacy_index(self, index_path, source_root, actor="legacy-index-migration"):
        """Import legacy file-level index as quarantined logical asset candidates.

        Grouping heuristic is deliberately conservative: normalized category + parent
        directory + stem. No licence or engineering verification is inferred.
        """
        root = self.add_allowed_root(source_root)
        with open(index_path, "r", encoding="utf-8") as handle:
            index = json.load(handle)
        items = index.get("items", [])
        if not isinstance(items, list):
            raise WorkbenchError("ASSET_LEGACY_INDEX_INVALID", "Legacy index items must be an array",
                                 category=ErrorCategory.VALIDATION)
        groups = {}
        skipped = []
        for item in items:
            if not isinstance(item, dict) or not item.get("rel_path"):
                skipped.append({"item": item, "reason": "invalid_entry"})
                continue
            rel = str(item["rel_path"]).replace("\\", "/")
            if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel) or ".." in rel.split("/"):
                skipped.append({"rel_path": rel, "reason": "unsafe_relative_path"})
                continue
            directory, filename = os.path.split(rel)
            stem, ext = os.path.splitext(filename)
            category = str(item.get("category") or "")
            key = ( _normal(category), _normal(directory), _normal(stem) )
            groups.setdefault(key, {"name": str(item.get("name") or stem),
                                    "category": category, "items": []})["items"].append(
                {"rel_path": rel, "ext": ext.lower(), "name": str(item.get("name") or stem)}
            )
        imported_assets = 0
        imported_files = 0
        existing_assets = 0
        for key, group in groups.items():
            stable_key = "|".join(key)
            asset_id = "LEGACY-" + uuid.uuid5(uuid.NAMESPACE_URL, stable_key).hex[:16].upper()
            revision_id = asset_id + "-R001"
            if self.store.get_row("assets", "asset_id", asset_id):
                existing_assets += 1
                continue
            self.register_asset(
                asset_id, group["name"], category=group["category"], asset_type="UNKNOWN",
                scope="LIBRARY", lifecycle_status="QUARANTINED",
                provenance={"source": "partlib/index.json", "migration": "legacy-file-index",
                            "legacy_group_key": stable_key},
                license_ref=None,
                metadata={"legacy_item_count": len(group["items"]),
                          "legacy_formats": sorted(set(x["ext"].lstrip(".").upper()
                                                        for x in group["items"]))},
                actor=actor,
            )
            self.create_asset_revision(
                asset_id, revision_id,
                {"manifest_schema": "swwb.asset.v1", "migration_status": "UNVERIFIED",
                 "legacy_items": group["items"]},
                actor=actor,
            )
            imported_assets += 1
            for item in group["items"]:
                candidate = os.path.realpath(os.path.join(root, *item["rel_path"].split("/")))
                try:
                    if os.path.commonpath([root, candidate]) != root:
                        skipped.append({"rel_path": item["rel_path"], "reason": "path_escape"})
                        continue
                except ValueError:
                    skipped.append({"rel_path": item["rel_path"], "reason": "path_escape"})
                    continue
                exists = os.path.isfile(candidate)
                file_id = "LEGACY-FILE-" + uuid.uuid5(
                    uuid.NAMESPACE_URL, stable_key + "|" + item["rel_path"]
                ).hex[:16].upper()
                if self.store.get_row("physical_files", "file_id", file_id):
                    continue
                now = utc_now()
                fmt = SUPPORTED_FORMATS.get(item["ext"], item["ext"].lstrip(".").upper())
                content_hash = _sha256_file(candidate) if exists else None
                size = os.path.getsize(candidate) if exists else None
                with self.store.transaction():
                    self.store.connection.execute(
                        "INSERT INTO physical_files(file_id,asset_revision_id,format,file_role,path,"
                        "content_hash,size_bytes,status,metadata_json,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (file_id, revision_id, fmt,
                         "NATIVE" if fmt in {"SLDPRT", "SLDASM"} else "NEUTRAL",
                         candidate, content_hash, size,
                         "QUARANTINED" if exists else "MISSING",
                         json_dumps({"legacy_rel_path": item["rel_path"]}), now, now),
                    )
                imported_files += 1
        return {"imported_assets": imported_assets, "imported_files": imported_files,
                "existing_assets": existing_assets, "skipped": skipped,
                "legacy_item_count": len(items), "group_count": len(groups)}
