"""Read-only report over the latest saved attempt of each batch result."""

import csv
import io
import json
from collections import defaultdict
from statistics import mean

from fastapi import HTTPException
from sqlalchemy import and_, func

from backend.core import batch as batches
from backend.core.evaluators import checksum, evaluate_saved_input
from backend.core.metric_inputs import (
    execution_secrets,
    resolve_legacy_spans,
    saved_metric_input,
)
from backend.core.metrics_analysis import csv_safe
from backend.core.response_trace import redact
from backend.core.retrieval_metrics import (
    RETRIEVAL_EVALUATORS,
    VERSION,
    retrieval_preflight,
)
from backend.db.models import (
    BatchQuestionResult,
    BatchResultAttempt,
    BatchVariant,
    ConfigurationVersion,
    ExecutionRun,
    IndexVersion,
    Project,
    QuestionSet,
    QuestionSetVersion,
)

METRICS = tuple(RETRIEVAL_EVALUATORS)


def _latest_attempts(db, batch_id):
    latest = (
        db.query(
            BatchResultAttempt.result_id,
            func.max(BatchResultAttempt.number).label("number"),
        )
        .join(
            BatchQuestionResult, BatchQuestionResult.id == BatchResultAttempt.result_id
        )
        .join(BatchVariant, BatchVariant.id == BatchQuestionResult.variant_id)
        .filter(BatchVariant.batch_run_id == batch_id)
        .group_by(BatchResultAttempt.result_id)
        .subquery()
    )
    return (
        db.query(BatchQuestionResult, ExecutionRun)
        .join(BatchVariant, BatchVariant.id == BatchQuestionResult.variant_id)
        .outerjoin(latest, latest.c.result_id == BatchQuestionResult.id)
        .outerjoin(
            BatchResultAttempt,
            and_(
                BatchResultAttempt.result_id == latest.c.result_id,
                BatchResultAttempt.number == latest.c.number,
            ),
        )
        .outerjoin(ExecutionRun, ExecutionRun.id == BatchResultAttempt.execution_run_id)
        .filter(BatchVariant.batch_run_id == batch_id)
        .order_by(
            BatchVariant.position,
            BatchQuestionResult.question_position,
            BatchQuestionResult.repeat_number,
        )
    )


def summarize(rows, variants):
    """Average scored repeats per question, then give each question equal weight."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["variant_id"]].append(row)
    summaries = []
    for variant in variants:
        variant_id = str(variant.id)
        variant_rows = grouped[variant_id]
        metrics = {}
        for metric in METRICS:
            per_question = defaultdict(list)
            skipped = set()
            errors = set()
            counts = dict.fromkeys(("scored", "skipped", "error"), 0)
            for row in variant_rows:
                output = row["metrics"][metric]
                status = output["status"]
                counts[status] += 1
                question = row["question_example_id"]
                if status == "scored":
                    per_question[question].append(output["value"])
                elif status == "skipped":
                    skipped.add(question)
                else:
                    errors.add(question)
            metrics[metric] = {
                "mean": (
                    mean(mean(scores) for scores in per_question.values())
                    if per_question
                    else None
                ),
                "scored_questions": len(per_question),
                "skipped_questions": len(skipped),
                "error_questions": len(errors),
                "attempt_counts": counts,
            }
        summaries.append(
            {
                "variant_id": variant_id,
                "name": variant.name,
                "configuration_version_id": str(variant.configuration_version_id),
                "index_version_id": str(variant.index_version_id),
                "search_top_k": variant.applied_settings.get("top_k"),
                "metrics": metrics,
            }
        )
    return summaries


async def report(db, batch, k):
    variants = batches.variants(db, batch)
    depths = [variant.applied_settings.get("top_k") for variant in variants]
    known_depths = [depth for depth in depths if type(depth) is int and depth > 0]
    max_k = min(known_depths, default=None)
    if max_k is not None and k is not None and k > max_k:
        raise HTTPException(
            422, f"Для сравнения вариантов выберите k не больше {max_k}."
        )
    cutoff = k if k is not None else max_k
    version = db.get(QuestionSetVersion, batch.question_set_version_id)
    dataset = db.get(QuestionSet, version.question_set_id)
    examples = {entry["id"]: entry for entry in version.examples}
    variants_by_id = {variant.id: variant for variant in variants}
    # Keep these ORM rows alive for the lifetime of the report so db.get()
    # in the saved-input adapter can reuse the session's identity map.
    pinned_rows = [
        db.get(model, identifier)
        for model, identifiers in (
            (
                ConfigurationVersion,
                {variant.configuration_version_id for variant in variants},
            ),
            (IndexVersion, {variant.index_version_id for variant in variants}),
        )
        for identifier in identifiers
    ]
    project = db.get(Project, batch.project_id)
    legacy_sources = {}
    rows = []
    has_incomplete_attempts = False
    for result, run in _latest_attempts(db, batch.id).yield_per(100):
        question_id = str(result.question_example_id)
        example = examples.get(question_id, {})
        sample = saved_metric_input(
            db, result, variants_by_id[result.variant_id], batch, version, example, run
        )
        has_incomplete_attempts |= sample.processing_status in ("pending", "running")
        if retrieval_preflight(sample) is None and not sample.integrity_errors:
            sample = resolve_legacy_spans(db, sample, legacy_sources, cutoff or 0)
        metrics = {}
        for name, evaluator in RETRIEVAL_EVALUATORS.items():
            output = await evaluate_saved_input(sample, evaluator, {"k": cutoff})
            metrics[name] = output.model_dump(mode="json", exclude={"details"})
            # The evidence matches and actual cutoff are shared by all three metrics.
        details = output.details
        rows.append(
            {
                "result_id": str(result.id),
                "execution_run_id": str(run.id) if run else None,
                "variant_id": str(result.variant_id),
                "question_example_id": question_id,
                "question": sample.question,
                "category": sample.category,
                "repeat_number": result.repeat_number,
                "retrieval_status": sample.retrieval_status,
                "metrics": metrics,
                "details": details,
            }
        )
    del pinned_rows
    data = {
        "batch_id": str(batch.id),
        "batch_name": batch.name,
        "is_partial": batch.status not in ("completed", "completed_with_errors")
        or has_incomplete_attempts,
        "dataset": {
            "id": str(dataset.id),
            "name": dataset.name,
            "version_id": str(version.id),
            "version": version.number,
            "sha256": version.sha256,
            "documents_sha256": version.documents_sha256,
            "selection": batch.selection,
        },
        "method_version": VERSION,
        "k": cutoff,
        "max_k": max_k,
        "summary": summarize(rows, variants),
        "results": rows,
    }
    safe_data = redact(data, execution_secrets(project))
    return {**safe_data, "snapshot_sha256": checksum(safe_data)}


def export_csv(report_data):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "row_type",
            "batch_id",
            "dataset_version_id",
            "dataset_sha256",
            "documents_sha256",
            "is_partial",
            "method_version",
            "k",
            "variant_id",
            "configuration_version_id",
            "index_version_id",
            "question_id",
            "question",
            "category",
            "repeat",
            "attempt_id",
            "metric",
            "status",
            "value",
            "scored_questions",
            "skipped_questions",
            "error_questions",
            "reason_code",
            "explanation",
            "details",
        ]
    )
    base = [
        report_data["batch_id"],
        report_data["dataset"]["version_id"],
        report_data["dataset"]["sha256"],
        report_data["dataset"]["documents_sha256"],
        report_data["is_partial"],
        report_data["method_version"],
        report_data["k"],
    ]
    summary_by_variant = {item["variant_id"]: item for item in report_data["summary"]}
    for item in report_data["summary"]:
        for name, metric in item["metrics"].items():
            writer.writerow(
                [
                    "summary",
                    *base,
                    item["variant_id"],
                    item["configuration_version_id"],
                    item["index_version_id"],
                    "",
                    "",
                    "",
                    "",
                    "",
                    name,
                    "",
                    metric["mean"],
                    metric["scored_questions"],
                    metric["skipped_questions"],
                    metric["error_questions"],
                    "",
                    "",
                    json.dumps(metric["attempt_counts"]),
                ]
            )
    for row in report_data["results"]:
        variant = summary_by_variant[row["variant_id"]]
        for name, metric in row["metrics"].items():
            writer.writerow(
                [
                    "result",
                    *base,
                    row["variant_id"],
                    variant["configuration_version_id"],
                    variant["index_version_id"],
                    row["question_example_id"],
                    csv_safe(row["question"]),
                    csv_safe(row["category"]),
                    row["repeat_number"],
                    row["execution_run_id"],
                    name,
                    metric["status"],
                    metric["value"],
                    "",
                    "",
                    "",
                    metric["reason_code"],
                    metric["explanation"],
                    json.dumps(row["details"], ensure_ascii=False),
                ]
            )
    return buffer.getvalue()
