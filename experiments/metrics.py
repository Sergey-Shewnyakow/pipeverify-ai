"""Binary fault-detection metrics with explicit unresolved cases."""

from __future__ import annotations

from typing import Any


def confusion(rows: list[dict[str, Any]]) -> dict[str, int | float]:
    tp = fp = fn = tn = unresolved = 0
    for row in rows:
        predicted = row["prediction"]
        if predicted == "unresolved":
            unresolved += 1
        elif row["faulty"] and predicted == "fault":
            tp += 1
        elif not row["faulty"] and predicted == "fault":
            fp += 1
        elif row["faulty"]:
            fn += 1
        else:
            tn += 1
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    fpr = fp / (fp + tn) if fp + tn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "unresolved": unresolved,
            "coverage": (len(rows) - unresolved) / len(rows) if rows else 0.0,
            "precision": precision, "recall": recall, "f1": f1, "fpr": fpr}
