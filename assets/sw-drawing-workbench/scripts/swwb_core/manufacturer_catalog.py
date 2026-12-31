"""Local, evidence-backed manufacturer catalog feed adapter.

The adapter consumes a manufacturer-exported JSON feed or a feed prepared from
an authorized official catalog export. It does not scrape product websites.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from urllib.parse import urlsplit

from .errors import ErrorCategory, WorkbenchError
from .online_catalog import CatalogProvider, validate_external_https_url


def _host(value):
    return (urlsplit(validate_external_https_url(value)).hostname or "").lower().rstrip(".")


def _inside(root, path):
    root = os.path.realpath(os.path.abspath(root))
    target = os.path.realpath(os.path.abspath(path))
    try:
        return os.path.commonpath([root, target]) == root
    except ValueError:
        return False


class ManufacturerFeedProvider(CatalogProvider):
    """Search an explicitly registered manufacturer JSON feed, offline and read-only.

    Feed trust is established by the operator's feed evidence and hostname allowlist.
    License status is always UNKNOWN until the existing human review workflow resolves it.
    """

    source_tier = "MANUFACTURER"

    def __init__(self, provider_id, manufacturer, feed_path, feed_root,
                 official_hosts, feed_evidence_ref, download_hosts=None):
        self.provider_id = str(provider_id or "").strip()
        self.display_name = str(manufacturer or "").strip() + " official catalog feed"
        self.manufacturer = str(manufacturer or "").strip()
        self.feed_root = os.path.realpath(os.path.abspath(feed_root))
        self.feed_path = os.path.realpath(os.path.abspath(feed_path))
        self.official_hosts = {str(x).lower().strip().rstrip(".") for x in (official_hosts or [])}
        self.download_hosts = {
            str(x).lower().strip().rstrip(".") for x in (download_hosts or official_hosts or [])
        }
        self.feed_evidence_ref = str(feed_evidence_ref or "").strip()
        if not self.provider_id or not self.manufacturer or not self.feed_evidence_ref:
            raise WorkbenchError("MANUFACTURER_FEED_CONFIG_INVALID",
                                 "provider_id, manufacturer and feed_evidence_ref are required",
                                 category=ErrorCategory.INPUT)
        if not self.official_hosts:
            raise WorkbenchError("MANUFACTURER_HOST_ALLOWLIST_REQUIRED",
                                 "At least one official product hostname is required",
                                 category=ErrorCategory.INPUT)
        if not _inside(self.feed_root, self.feed_path):
            raise WorkbenchError("MANUFACTURER_FEED_PATH_FORBIDDEN",
                                 "Feed file must be inside the registered feed root",
                                 category=ErrorCategory.SECURITY)
        if not os.path.isfile(self.feed_path):
            raise WorkbenchError("MANUFACTURER_FEED_NOT_FOUND",
                                 "Manufacturer feed file does not exist",
                                 category=ErrorCategory.INPUT)
        self._records, self.feed_hash = self._load_feed()

    def _load_feed(self):
        try:
            with open(self.feed_path, "rb") as handle:
                raw = handle.read()
            document = json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:
            raise WorkbenchError("MANUFACTURER_FEED_INVALID",
                                 "Cannot read manufacturer JSON feed: " + str(exc),
                                 category=ErrorCategory.VALIDATION)
        records = document.get("items") if isinstance(document, dict) else document
        if not isinstance(records, list):
            raise WorkbenchError("MANUFACTURER_FEED_INVALID",
                                 "Feed must be a JSON array or an object with an items array",
                                 category=ErrorCategory.VALIDATION)
        return records, "sha256:" + hashlib.sha256(raw).hexdigest()

    def search(self, query, filters=None):
        query = str(query or "").strip().casefold()
        filters = filters or {}
        if not query:
            raise WorkbenchError("CATALOG_QUERY_REQUIRED", "Search query is required",
                                 category=ErrorCategory.INPUT)
        output = []
        for index, record in enumerate(self._records):
            if not isinstance(record, dict):
                continue
            title = str(record.get("title") or "").strip()
            if not title:
                continue
            manufacturer = str(record.get("manufacturer") or self.manufacturer).strip()
            part_number = str(record.get("part_number") or "").strip()
            description = str(record.get("description") or "").strip()
            haystack = " ".join([title, manufacturer, part_number, description]).casefold()
            if not all(token in haystack for token in query.split()):
                continue
            if filters.get("manufacturer") and \
                    str(filters["manufacturer"]).casefold() not in manufacturer.casefold():
                continue
            if filters.get("part_number") and \
                    str(filters["part_number"]).casefold() not in part_number.casefold():
                continue
            cad_format = str(record.get("cad_format") or "").upper().strip()
            if filters.get("cad_format") and cad_format != str(filters["cad_format"]).upper():
                continue
            product_url = validate_external_https_url(record.get("product_url"), "product_url")
            if _host(product_url) not in self.official_hosts:
                raise WorkbenchError("MANUFACTURER_PRODUCT_HOST_FORBIDDEN",
                                     "Product URL is not on a configured official hostname",
                                     category=ErrorCategory.SECURITY,
                                     details={"record_index": index, "host": _host(product_url)})
            download_url = record.get("cad_download_url")
            if download_url:
                download_url = validate_external_https_url(download_url, "cad_download_url")
                if _host(download_url) not in self.download_hosts:
                    raise WorkbenchError("MANUFACTURER_DOWNLOAD_HOST_FORBIDDEN",
                                         "CAD download URL is not on an approved manufacturer/CDN host",
                                         category=ErrorCategory.SECURITY,
                                         details={"record_index": index, "host": _host(download_url)})
            dimensions = record.get("dimensions_mm") or {}
            if not isinstance(dimensions, dict):
                raise WorkbenchError("MANUFACTURER_DIMENSIONS_INVALID",
                                     "dimensions_mm must be an object",
                                     category=ErrorCategory.VALIDATION)
            metadata = dict(record.get("metadata") or {})
            metadata.update({
                "feed_evidence_ref": self.feed_evidence_ref,
                "feed_sha256": self.feed_hash,
                "feed_record_index": index,
                "manufacturer_feed_provider": self.provider_id,
                "source_kind": "MANUFACTURER_EXPORTED_FEED",
            })
            output.append({
                "title": title,
                "manufacturer": manufacturer,
                "part_number": part_number,
                "product_url": product_url,
                "cad_download_url": download_url,
                "cad_format": cad_format,
                "description": description,
                "dimensions_mm": dimensions,
                "license_state": "UNKNOWN",
                "license_summary": "Manufacturer source feed; item-level CAD usage terms still require review.",
                "license_evidence_ref": "",
                "metadata": metadata,
            })
        return output
