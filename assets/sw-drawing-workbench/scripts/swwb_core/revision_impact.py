"""Deterministic baseline diff and downstream engineering impact analysis."""
from __future__ import absolute_import
import hashlib
import json

SCHEMA = "swwb.revision-impact.v1"
CRITICAL_TOKENS = frozenset((
    "geometry", "dimension", "material", "interface", "mate", "constraint",
    "tolerance", "load", "stress", "safety", "motion", "kinematic",
    "manufacturing", "process", "wall_thickness", "clearance",
))
ADMIN_TOKENS = frozenset(("title", "description", "note", "owner", "comment", "label"))


class RevisionImpactError(ValueError):
    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _fingerprint(value):
    return "sha256:" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _diff(old, new, path=""):
    changes = []
    if type(old) is not type(new):
        return [{"path": path or "/", "change": "MODIFIED", "before": old, "after": new}]
    if isinstance(old, dict):
        for key in sorted(set(old) | set(new)):
            child = path + "/" + str(key)
            if key not in old:
                changes.append({"path": child, "change": "ADDED", "after": new[key]})
            elif key not in new:
                changes.append({"path": child, "change": "REMOVED", "before": old[key]})
            else:
                changes.extend(_diff(old[key], new[key], child))
    elif isinstance(old, list):
        if old != new:
            changes.append({"path": path or "/", "change": "MODIFIED",
                            "before": old, "after": new})
    elif old != new:
        changes.append({"path": path or "/", "change": "MODIFIED",
                        "before": old, "after": new})
    return changes


def _component_id(path):
    parts = [part for part in path.split("/") if part]
    for index, part in enumerate(parts[:-1]):
        if part.lower() in ("components", "component") and index + 1 < len(parts):
            return parts[index + 1]
    return None


def _critical(change):
    path = change.get("path", "").lower().replace("-", "_")
    tokens = set(path.split("/"))
    return any(token in CRITICAL_TOKENS for token in tokens)


def _dependency_edges(graph):
    edges = []
    if graph is None:
        return edges
    if isinstance(graph, dict):
        for component, dependencies in graph.items():
            if not isinstance(component, str) or not isinstance(dependencies, list):
                raise RevisionImpactError("REVISION_DEPENDENCY_GRAPH_INVALID",
                                          "dependency graph maps component IDs to lists")
            for dependency in dependencies:
                if not isinstance(dependency, str) or not dependency.strip():
                    raise RevisionImpactError("REVISION_DEPENDENCY_GRAPH_INVALID",
                                              "dependency IDs must be non-empty strings")
                edges.append((dependency, component))
    elif isinstance(graph, list):
        for item in graph:
            if not isinstance(item, dict):
                raise RevisionImpactError("REVISION_DEPENDENCY_GRAPH_INVALID",
                                          "dependency edges must be objects")
            source = item.get("depends_on")
            target = item.get("component_id")
            if (not isinstance(source, str) or not source.strip()
                    or not isinstance(target, str) or not target.strip()):
                raise RevisionImpactError("REVISION_DEPENDENCY_GRAPH_INVALID",
                                          "dependency edge requires depends_on and component_id")
            edges.append((source, target))
    else:
        raise RevisionImpactError("REVISION_DEPENDENCY_GRAPH_INVALID",
                                  "dependency graph must be an object or list")
    return edges


def _downstream(seeds, edges):
    adjacency = {}
    for source, target in edges:
        adjacency.setdefault(source, set()).add(target)
    visited = set(seeds)
    queue = list(sorted(seeds))
    while queue:
        current = queue.pop(0)
        for target in sorted(adjacency.get(current, ())):
            if target not in visited:
                visited.add(target)
                queue.append(target)
    return sorted(visited - set(seeds))


def analyze_revision_impact(previous_baseline, current_baseline, dependency_graph=None):
    if not isinstance(previous_baseline, dict) or not isinstance(current_baseline, dict):
        raise RevisionImpactError("REVISION_BASELINE_INVALID",
                                  "Both baselines must be JSON objects")
    changes = _diff(previous_baseline, current_baseline)
    direct = sorted(set(component for component in
                        (_component_id(item["path"]) for item in changes) if component))
    edges = _dependency_edges(dependency_graph)
    downstream = _downstream(direct, edges)
    critical = [item for item in changes if _critical(item)]
    component_structure_changes = [
        item for item in changes
        if item["path"].lower().startswith("/components/")
        and item["change"] in ("ADDED", "REMOVED")
    ]
    administrative = [
        item for item in changes
        if any(token in ADMIN_TOKENS for token in item["path"].lower().split("/"))
        and not _critical(item)
    ]
    impact = {
        "schema_version": SCHEMA,
        "previous_baseline_fingerprint": _fingerprint(previous_baseline),
        "current_baseline_fingerprint": _fingerprint(current_baseline),
        "change_count": len(changes),
        "changes": changes,
        "directly_affected_components": direct,
        "downstream_affected_components": downstream,
        "rebuild_scope": sorted(set(direct + downstream)),
        "critical_change_count": len(critical),
        "requires_engineering_review": bool(critical or component_structure_changes),
        "administrative_only": bool(changes) and len(administrative) == len(changes),
        "recommended_actions": [
            "Create a new immutable revision; never overwrite a frozen baseline.",
            "Rebuild and revalidate all directly and downstream affected components.",
            "Re-run assembly quality checks when geometry, interface, mate or constraint data changes.",
            "Require independent engineering review for critical changes before CAD execution.",
        ] if changes else ["No baseline changes detected; no rebuild is required."],
        "prohibited_auto_actions": [
            "Do not auto-approve engineering-critical changes.",
            "Do not mutate CAD files during impact analysis.",
            "Do not assume unchanged component IDs imply unchanged physical geometry.",
        ],
        "execution_state": "PLAN_ONLY",
    }
    impact["impact_fingerprint"] = _fingerprint(impact)
    return impact


def verify_revision_impact(impact):
    if not isinstance(impact, dict) or impact.get("schema_version") != SCHEMA:
        raise RevisionImpactError("REVISION_IMPACT_SCHEMA_INVALID",
                                  "Unsupported revision impact schema")
    body = dict(impact)
    supplied = body.pop("impact_fingerprint", None)
    if not isinstance(supplied, str) or _fingerprint(body) != supplied:
        raise RevisionImpactError("REVISION_IMPACT_FINGERPRINT_INVALID",
                                  "Revision impact content changed after analysis")
    if impact.get("execution_state") != "PLAN_ONLY":
        raise RevisionImpactError("REVISION_IMPACT_STATE_INVALID",
                                  "Impact analysis must remain PLAN_ONLY")
    return True
