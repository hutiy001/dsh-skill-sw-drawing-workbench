"""FMEA worksheet generation without fabricated severity/occurrence/detection scores."""
from __future__ import absolute_import

import copy


def generate_fmea(feature_graph, risk_inputs=None):
    if not isinstance(feature_graph, dict) or not isinstance(feature_graph.get("nodes"), list):
        raise ValueError("A validated Feature Graph with nodes is required")
    risk_inputs = risk_inputs or {}
    if not isinstance(risk_inputs, dict):
        raise ValueError("risk_inputs must be an object keyed by feature node ID")
    rows = []
    for node in feature_graph["nodes"]:
        node_id = node.get("id")
        supplied = risk_inputs.get(node_id, {})
        if not isinstance(supplied, dict):
            supplied = {}
        ratings = {}
        for key in ("severity", "occurrence", "detection"):
            value = supplied.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                      or value < 1 or value > 10):
                raise ValueError("%s must be an approved integer from 1 to 10 or null" % key)
            ratings[key] = value
        rpn = None
        if all(ratings[key] is not None for key in ("severity", "occurrence", "detection")):
            rpn = ratings["severity"] * ratings["occurrence"] * ratings["detection"]
        rows.append({
            "feature_node_id": node_id,
            "operation": node.get("operation"),
            "failure_mode": supplied.get("failure_mode"),
            "effect": supplied.get("effect"),
            "cause": supplied.get("cause"),
            "current_controls": copy.deepcopy(supplied.get("current_controls") or []),
            "severity": ratings["severity"],
            "occurrence": ratings["occurrence"],
            "detection": ratings["detection"],
            "rpn": rpn,
            "recommended_action": supplied.get("recommended_action"),
            "owner": supplied.get("owner"),
            "due_date": supplied.get("due_date"),
            "residual_risk": supplied.get("residual_risk"),
            "rating_state": "APPROVED_INPUT" if rpn is not None else "RATINGS_REQUIRED",
        })
    return {"fmea_version": "1.0", "rows": rows,
            "summary": {"total_rows": len(rows),
                        "rows_with_approved_rpn": sum(1 for row in rows if row["rpn"] is not None),
                        "rows_requiring_ratings": sum(1 for row in rows if row["rpn"] is None)}}
