"""Provider-neutral online CAD catalog discovery and provenance review.

Network access is deliberately injected through provider adapters. This module does
not scrape websites, bypass logins, or infer redistribution rights from free access.
"""
from __future__ import annotations

import hashlib
import ipaddress
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from .errors import ErrorCategory, WorkbenchError
from .store import json_dumps, utc_now


SOURCE_TIERS = {
    "MANUFACTURER": 100,
    "AUTHORIZED_DISTRIBUTOR": 85,
    "SUPPLIER_CATALOG": 80,
    "AGGREGATOR": 65,
    "COMMUNITY": 35,
    "UNKNOWN": 0,
}
LICENSE_STATES = {"UNKNOWN", "REVIEW_REQUIRED", "ALLOWED_FOR_LOCAL_CAD", "RESTRICTED"}
CAD_FORMATS = {"SLDPRT", "SLDASM", "STEP", "IGES", "PARASOLID", "STL", "3MF", "OBJ", "DXF", "DWG"}


def validate_external_https_url(value, field="url"):
    """Accept only absolute HTTPS URLs without embedded credentials or local IPs."""
    if not isinstance(value, str) or not value.strip():
        raise WorkbenchError("CATALOG_URL_INVALID", field + " must be a non-empty URL",
                             category=ErrorCategory.INPUT)
    parsed = urlsplit(value.strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise WorkbenchError("CATALOG_URL_INVALID", field + " must use HTTPS",
                             category=ErrorCategory.SECURITY)
    if parsed.username or parsed.password:
        raise WorkbenchError("CATALOG_URL_INVALID", field + " must not contain credentials",
                             category=ErrorCategory.SECURITY)
    host = parsed.hostname.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(host)
        if not address.is_global:
            raise WorkbenchError("CATALOG_URL_PRIVATE_HOST",
                                 field + " must not target a private or reserved IP",
                                 category=ErrorCategory.SECURITY)
    except ValueError:
        if host in {"localhost", "localhost.localdomain"} or "." not in host:
            raise WorkbenchError("CATALOG_URL_PRIVATE_HOST",
                                 field + " must use a public DNS hostname",
                                 category=ErrorCategory.SECURITY)
    return value.strip()


def _candidate_id(provider_id, product_url, part_number):
    raw = "|".join([provider_id, product_url, part_number or ""])
    return "CAND-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24].upper()


@dataclass
class CatalogCandidate:
    provider_id: str
    source_tier: str
    title: str
    product_url: str
    cad_download_url: Optional[str] = None
    manufacturer: str = ""
    part_number: str = ""
    cad_format: str = ""
    description: str = ""
    dimensions_mm: Dict[str, Any] = field(default_factory=dict)
    license_state: str = "UNKNOWN"
    license_summary: str = ""
    license_evidence_ref: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    candidate_id: str = ""

    def normalize(self):
        if not isinstance(self.provider_id, str) or not self.provider_id.strip():
            raise WorkbenchError("CATALOG_PROVIDER_ID_INVALID", "provider_id is required",
                                 category=ErrorCategory.INPUT)
        if self.source_tier not in SOURCE_TIERS:
            raise WorkbenchError("CATALOG_SOURCE_TIER_INVALID",
                                 "Unknown catalog source tier: " + str(self.source_tier),
                                 category=ErrorCategory.VALIDATION)
        if self.license_state not in LICENSE_STATES:
            raise WorkbenchError("CATALOG_LICENSE_STATE_INVALID",
                                 "Unknown license state: " + str(self.license_state),
                                 category=ErrorCategory.VALIDATION)
        self.title = str(self.title or "").strip()
        if not self.title:
            raise WorkbenchError("CATALOG_TITLE_REQUIRED", "Candidate title is required",
                                 category=ErrorCategory.INPUT)
        self.product_url = validate_external_https_url(self.product_url, "product_url")
        if self.cad_download_url:
            self.cad_download_url = validate_external_https_url(
                self.cad_download_url, "cad_download_url"
            )
        self.cad_format = str(self.cad_format or "").upper().strip()
        if self.cad_format and self.cad_format not in CAD_FORMATS:
            raise WorkbenchError("CATALOG_FORMAT_UNSUPPORTED",
                                 "Unsupported CAD format: " + self.cad_format,
                                 category=ErrorCategory.VALIDATION)
        if not isinstance(self.dimensions_mm, dict) or not isinstance(self.metadata, dict):
            raise WorkbenchError("CATALOG_METADATA_INVALID",
                                 "dimensions_mm and metadata must be objects",
                                 category=ErrorCategory.VALIDATION)
        self.candidate_id = self.candidate_id or _candidate_id(
            self.provider_id, self.product_url, self.part_number
        )
        return self

    def to_dict(self):
        self.normalize()
        return {
            "candidate_id": self.candidate_id,
            "provider_id": self.provider_id,
            "source_tier": self.source_tier,
            "source_priority": SOURCE_TIERS[self.source_tier],
            "title": self.title,
            "manufacturer": self.manufacturer,
            "part_number": self.part_number,
            "product_url": self.product_url,
            "cad_download_url": self.cad_download_url,
            "cad_format": self.cad_format,
            "description": self.description,
            "dimensions_mm": dict(self.dimensions_mm),
            "license_state": self.license_state,
            "license_summary": self.license_summary,
            "license_evidence_ref": self.license_evidence_ref,
            "metadata": dict(self.metadata),
        }


class CatalogProvider:
    """Adapter contract. Implementations must obey provider terms and rate limits."""
    provider_id = "abstract"
    source_tier = "UNKNOWN"
    display_name = "Abstract catalog provider"

    def search(self, query, filters=None):
        raise NotImplementedError


class CallableCatalogProvider(CatalogProvider):
    """Wrap an authorized API client; credentials stay outside the workbench DB."""
    def __init__(self, provider_id, source_tier, display_name, search_callable):
        if source_tier not in SOURCE_TIERS:
            raise WorkbenchError("CATALOG_SOURCE_TIER_INVALID", "Invalid source tier",
                                 category=ErrorCategory.INPUT)
        if not callable(search_callable):
            raise WorkbenchError("CATALOG_PROVIDER_CLIENT_REQUIRED",
                                 "An authorized provider client is required",
                                 category=ErrorCategory.INPUT)
        self.provider_id = provider_id
        self.source_tier = source_tier
        self.display_name = display_name
        self._search = search_callable

    def search(self, query, filters=None):
        return self._search(query, filters or {})


class CatalogSearchService:
    """Search enabled provider adapters and persist normalized candidate provenance."""
    def __init__(self, store, providers=None):
        self.store = store
        self.providers = {}
        for provider in providers or []:
            self.register_provider(provider)

    def register_provider(self, provider):
        if not isinstance(provider, CatalogProvider):
            raise WorkbenchError("CATALOG_PROVIDER_INVALID",
                                 "Provider must implement CatalogProvider",
                                 category=ErrorCategory.INPUT)
        if not provider.provider_id or provider.provider_id == "abstract":
            raise WorkbenchError("CATALOG_PROVIDER_ID_INVALID", "Provider ID is required",
                                 category=ErrorCategory.INPUT)
        self.providers[provider.provider_id] = provider

    def search(self, query, filters=None, provider_ids=None):
        query = str(query or "").strip()
        if not query:
            raise WorkbenchError("CATALOG_QUERY_REQUIRED", "Search query is required",
                                 category=ErrorCategory.INPUT)
        selected = set(provider_ids or self.providers.keys())
        unknown = selected - set(self.providers)
        if unknown:
            raise WorkbenchError("CATALOG_PROVIDER_NOT_FOUND",
                                 "Unknown providers: " + ", ".join(sorted(unknown)),
                                 category=ErrorCategory.INPUT)
        candidates, provider_errors = [], []
        for provider_id in sorted(selected):
            provider = self.providers[provider_id]
            try:
                rows = provider.search(query, filters or {})
                for row in rows or []:
                    if isinstance(row, CatalogCandidate):
                        candidate = row
                    elif isinstance(row, dict):
                        candidate = CatalogCandidate(
                            provider_id=provider.provider_id,
                            source_tier=provider.source_tier,
                            **row
                        )
                    else:
                        raise WorkbenchError("CATALOG_RESULT_INVALID",
                                             "Provider result must be a mapping",
                                             category=ErrorCategory.VALIDATION)
                    if candidate.provider_id != provider.provider_id:
                        raise WorkbenchError("CATALOG_PROVIDER_MISMATCH",
                                             "Candidate provider does not match adapter",
                                             category=ErrorCategory.SECURITY)
                    if candidate.source_tier != provider.source_tier:
                        raise WorkbenchError("CATALOG_TIER_MISMATCH",
                                             "Candidate source tier cannot override provider trust",
                                             category=ErrorCategory.SECURITY)
                    candidates.append(candidate.to_dict())
            except Exception as exc:
                provider_errors.append({
                    "provider_id": provider_id,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                })
        candidates.sort(key=lambda item: (
            -item["source_priority"], item["manufacturer"].casefold(),
            item["title"].casefold(), item["candidate_id"]
        ))
        now = utc_now()
        with self.store.transaction():
            for item in candidates:
                self.store.connection.execute(
                    "INSERT INTO online_model_candidates("
                    "candidate_id,provider_id,source_tier,title,manufacturer,part_number,"
                    "product_url,cad_download_url,cad_format,description,dimensions_json,"
                    "license_state,license_summary,license_evidence_ref,metadata_json,"
                    "search_query,review_status,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(candidate_id) DO UPDATE SET "
                    "title=excluded.title,manufacturer=excluded.manufacturer,"
                    "cad_download_url=excluded.cad_download_url,cad_format=excluded.cad_format,"
                    "description=excluded.description,dimensions_json=excluded.dimensions_json,"
                    "metadata_json=excluded.metadata_json,search_query=excluded.search_query,"
                    "updated_at=excluded.updated_at",
                    (item["candidate_id"], item["provider_id"], item["source_tier"],
                     item["title"], item["manufacturer"], item["part_number"],
                     item["product_url"], item["cad_download_url"], item["cad_format"],
                     item["description"], json_dumps(item["dimensions_mm"]),
                     item["license_state"], item["license_summary"],
                     item["license_evidence_ref"], json_dumps(item["metadata"]),
                     query, "PENDING_REVIEW", now, now),
                )
        return {
            "query": query,
            "candidate_count": len(candidates),
            "candidates": candidates,
            "provider_errors": provider_errors,
            "search_fingerprint": "sha256:" + hashlib.sha256(
                json_dumps({"query": query, "candidates": candidates}).encode("utf-8")
            ).hexdigest(),
        }

    def list_candidates(self, review_status=None, limit=100):
        sql = "SELECT * FROM online_model_candidates"
        params = []
        if review_status:
            sql += " WHERE review_status=?"
            params.append(review_status)
        sql += " ORDER BY created_at DESC,candidate_id LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        rows = self.store.connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def review_license(self, candidate_id, license_state, evidence_ref, reviewer, summary=""):
        if license_state not in LICENSE_STATES or license_state == "UNKNOWN":
            raise WorkbenchError("CATALOG_LICENSE_REVIEW_INVALID",
                                 "A review must explicitly resolve the license state",
                                 category=ErrorCategory.VALIDATION)
        if not evidence_ref or not reviewer:
            raise WorkbenchError("CATALOG_LICENSE_EVIDENCE_REQUIRED",
                                 "License review requires evidence_ref and reviewer",
                                 category=ErrorCategory.VALIDATION)
        now = utc_now()
        with self.store.transaction():
            row = self.store.connection.execute(
                "SELECT candidate_id FROM online_model_candidates WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
            if not row:
                raise WorkbenchError("CATALOG_CANDIDATE_NOT_FOUND",
                                     "Candidate does not exist",
                                     category=ErrorCategory.INPUT)
            self.store.connection.execute(
                "UPDATE online_model_candidates SET license_state=?,license_summary=?,"
                "license_evidence_ref=?,license_reviewer=?,review_status=?,updated_at=? "
                "WHERE candidate_id=?",
                (license_state, summary, evidence_ref, reviewer,
                 "LICENSE_APPROVED" if license_state == "ALLOWED_FOR_LOCAL_CAD"
                 else ("REJECTED" if license_state == "RESTRICTED" else "REVIEW_REQUIRED"),
                 now, candidate_id),
            )
            self.store.connection.execute(
                "INSERT INTO online_model_license_reviews("
                "review_id,candidate_id,license_state,evidence_ref,reviewer,summary,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("LICREV-" + uuid.uuid4().hex.upper(), candidate_id, license_state,
                 evidence_ref, reviewer, summary, now),
            )
        return dict(self.store.connection.execute(
            "SELECT * FROM online_model_candidates WHERE candidate_id=?", (candidate_id,)
        ).fetchone())
