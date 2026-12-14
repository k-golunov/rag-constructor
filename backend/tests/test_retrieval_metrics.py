"""Contract, exact source spans, and the saved-batch workflow."""

import asyncio
import csv
import io
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from langchain_text_splitters import RecursiveCharacterTextSplitter as LegacySplitter

from backend.config import settings
from backend.core.evaluators import evaluate_saved_input
from backend.core.ingestion.splitter import SEPARATORS, RecursiveCharacterTextSplitter
from backend.core.retrieval_analysis import summarize
from backend.core.retrieval_metrics import RETRIEVAL_EVALUATORS
from backend.db.metric_schemas import Evidence, MetricInput, Provenance, RetrievedChunk
from backend.db.models import DocumentVersion, EvaluationCheck, ExecutionRun
from backend.tests import test_batches as batches
from backend.tests import test_question_sets as sets
from backend.tests import test_rag_pipeline as pipeline
from backend.tests.conftest import TestingSessionLocal

rag = pipeline.rag
qs = sets.qs

FIRST = UUID(int=1)
SECOND = UUID(int=2)
SOURCE = "Цена 15 евро.\n\nСрок три дня."
DIGEST = sha256(SOURCE.encode()).hexdigest()


def evidence(start, end):
    return Evidence(
        document_version_id=FIRST,
        document_sha256="file",
        file_name="source.txt",
        quote=SOURCE[start:end],
        start_char=start,
        end_char=end,
        source_text_sha256=DIGEST,
    )


def chunk(rank, start, end, document=FIRST):
    return RetrievedChunk(
        id=f"chunk-{rank}",
        rank=rank,
        document_version_id=document,
        document_sha256="file",
        source_text_sha256=DIGEST,
        text=SOURCE[start:end],
        start_char=start,
        end_char=end,
    )


def sample(**changes):
    return MetricInput(
        **{
            "question": "Цена и срок?",
            "processing_status": "success",
            "retrieval_status": "success",
            "retrieval_top_k": 5,
            "provenance": Provenance(
                **dict.fromkeys(
                    [
                        "project_id",
                        "batch_id",
                        "variant_id",
                        "result_id",
                        "question_example_id",
                        "question_set_version_id",
                        "execution_run_id",
                        "configuration_version_id",
                        "index_version_id",
                    ],
                    FIRST,
                ),
                repeat_number=1,
                question_set_sha256="dataset",
                source_trace_sha256="trace",
                source_trace_schema_version=1,
                question_isolated=True,
            ),
            "evidence": [evidence(0, 13), evidence(15, len(SOURCE))],
            "retrieved_chunks": [
                chunk(1, 0, 13, SECOND),
                chunk(2, 0, 4),
                chunk(3, 5, 13),
            ],
            **changes,
        }
    )


def score(value, k=None):
    async def evaluate_all():
        return [
            await evaluate_saved_input(value, evaluator, {"k": k})
            for evaluator in RETRIEVAL_EVALUATORS.values()
        ]

    return asyncio.run(evaluate_all())


def test_rank_credit_at_complete_coverage_across_chunks():
    metrics = score(sample(), 3)
    assert [entry.value for entry in metrics] == [1, 1 / 3, 1 / 2]
    assert metrics[0].details["first_match_rank"] == 3
    assert [part["rank"] for part in metrics[0].details["evidence"][0]["chunks"]] == [
        2,
        3,
    ]
    assert [entry.value for entry in score(sample(), 2)] == [0, 0, 0]


def test_document_and_exact_span_required_with_overlaps_and_duplicates():
    value = sample(
        evidence=[evidence(0, 13), evidence(0, 13), evidence(15, len(SOURCE))],
        retrieved_chunks=[
            chunk(1, 15, len(SOURCE)),
            chunk(2, 15, len(SOURCE)),
            chunk(3, 0, 8),
            chunk(4, 5, 13),
        ],
    )
    assert [entry.value for entry in score(value, 3)] == [1, 1, 1 / 2]
    assert [entry.value for entry in score(value, 4)] == [1, 1, 1]
    wrong_passage = sample(
        evidence=[evidence(0, 13)], retrieved_chunks=[chunk(1, 15, len(SOURCE))]
    )
    assert [entry.value for entry in score(wrong_passage)] == [0, 0, 0]


@pytest.mark.parametrize(
    ("changes", "status", "reason"),
    [
        ({"unanswerable": True}, "skipped", "unanswerable"),
        ({"retrieved_chunks": None}, "skipped", "missing_data"),
        ({"evidence": []}, "skipped", "missing_data"),
        (
            {"processing_status": "error", "retrieval_status": "error"},
            "error",
            "search_failed",
        ),
        (
            {
                "retrieved_chunks": [
                    chunk(1, 0, 13).model_copy(update={"start_char": None})
                ]
            },
            "skipped",
            "unverified_chunk_span",
        ),
        ({"retrieved_chunks": [chunk(2, 0, 13)]}, "skipped", "invalid_ranks"),
        (
            {
                "retrieved_chunks": [
                    chunk(1, 0, 13).model_copy(update={"text": "Цена 99 евро."})
                ]
            },
            "skipped",
            "chunk_text_mismatch",
        ),
    ],
)
def test_unscorable_inputs_report_the_reason(changes, status, reason):
    assert [
        (entry.status, entry.reason_code, entry.value)
        for entry in score(sample(**changes))
    ] == [(status, reason, None)] * 3


def test_empty_search_and_generation_error_are_distinct():
    assert [
        entry.value
        for entry in score(sample(retrieved_chunks=[], retrieval_status="no_context"))
    ] == [0, 0, 0]
    assert [entry.value for entry in score(sample(processing_status="error"))] == [
        1,
        1 / 3,
        1 / 2,
    ]
    assert score(sample(), 6)[0].reason_code == "cutoff_exceeds_search"


@pytest.mark.parametrize("size,overlap", [(100, 0), (100, 20), (137, 50)])
def test_splitter_preserves_legacy_chunks_and_tracks_actual_positions(size, overlap):
    text = (
        "  Повторяющийся заголовок\n\n" + "слово " * 36 + "конец.  Следующее.\n"
    ) * 4
    text += "🙂" * 175
    legacy = LegacySplitter(
        chunk_size=size, chunk_overlap=overlap, separators=list(SEPARATORS)
    )
    docs = RecursiveCharacterTextSplitter(size, overlap).split_text(text, {})
    assert [doc.text for doc in docs] == legacy.split_text(text)
    starts = [doc.metadata["start_char"] for doc in docs]
    assert starts == sorted(set(starts))
    assert all(
        text[doc.metadata["start_char"] : doc.metadata["end_char"]] == doc.text
        and doc.metadata["source_text_sha256"] == sha256(text.encode()).hexdigest()
        for doc in docs
    )


@pytest.fixture
def evaluation_batch(qs, monkeypatch):
    monkeypatch.setattr(
        "backend.api.batches.publish_job", lambda *args, **kwargs: False
    )
    monkeypatch.setattr(settings, "BATCH_JOB_MAX_ATTEMPTS", 1)
    version = sets.create(
        qs,
        [
            {
                "question": pipeline.QUESTION,
                "split": "test",
                "evidence": [
                    {"document_version_id": qs.document_id, "quote": pipeline.ANSWER},
                ],
            },
            {"question": "Кто основал архив?", "unanswerable": True, "split": "test"},
        ],
    )
    for example in version["examples"]:
        version = sets.approve(qs, version, example["id"])
    batch = batches.make(qs, version, repeats=2)
    return qs, batch, f"{qs.batches}/{batch['id']}/retrieval-metrics"


def test_report_and_csv_are_reproducible_without_reprocessing(
    evaluation_batch, monkeypatch
):
    qs, batch, url = evaluation_batch
    preview = qs.client.get(url).json()
    assert (
        preview["is_partial"]
        and preview["summary"][0]["metrics"]["hit_rate"]["mean"] is None
    )
    assert qs.client.get(url, params={"k": 2}).status_code == 422
    batches.run(qs, batch)
    before = qs.completion.call_count
    search = AsyncMock(side_effect=AssertionError("Must not search again"))
    monkeypatch.setattr(qs.store, "search", search)
    response = qs.client.get(url)
    assert response.status_code == 200, response.text
    report = response.json()
    assert not report["is_partial"]
    assert report["k"] == 1
    assert len(report["results"]) == 8
    for variant in report["summary"]:
        for metric in variant["metrics"].values():
            assert metric["mean"] == 1.0 and metric["scored_questions"] == 1
            assert metric["skipped_questions"] == 1 and metric["error_questions"] == 0
            assert metric["attempt_counts"] == {"scored": 2, "skipped": 2, "error": 0}
    assert qs.client.get(url).json()["snapshot_sha256"] == report["snapshot_sha256"]
    assert (
        qs.client.get(
            url, params={"format": "csv", "snapshot_sha256": preview["snapshot_sha256"]}
        ).status_code
        == 409
    )
    csv_response = qs.client.get(
        url, params={"format": "csv", "snapshot_sha256": report["snapshot_sha256"]}
    )
    assert csv_response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(csv_response.content.decode("utf-8-sig"))))
    assert len(rows) == 6 + 24
    assert {row["row_type"] for row in rows} == {"summary", "result"}
    assert report == qs.client.get(url, params={"download": "true"}).json()
    assert qs.client.get(url.replace(qs.project_id, str(uuid4()))).status_code == 404
    assert qs.completion.call_count == before
    search.assert_not_called()
    with TestingSessionLocal() as db:
        assert db.query(EvaluationCheck).count() == 0


def test_legacy_trace_uses_exact_source_and_scores_after_llm_error(
    evaluation_batch, monkeypatch
):
    qs, batch, url = evaluation_batch
    monkeypatch.setattr(qs.completion, "side_effect", RuntimeError("Unavailable"))
    batches.run(qs, batch)
    row = batches.answers(qs, batch)[0]
    run_id = row["attempts"][-1]["execution_run_id"]
    with TestingSessionLocal() as db:
        run = db.get(ExecutionRun, UUID(run_id))
        assert run.status == "error"
        trace = dict(run.response_trace)
        trace["retrieved_chunks"] = [
            {
                key: value
                for key, value in chunk.items()
                if key not in {"start_char", "end_char", "source_text_sha256"}
            }
            for chunk in trace["retrieved_chunks"]
        ]
        run.response_trace = trace
        db.commit()

    endpoint = f"{qs.batches}/{batch['id']}/results/{row['id']}/evaluation-checks"
    record = qs.client.post(endpoint, json={"evaluator_id": "mrr"}).json()
    assert record["output"]["value"] == 1
    assert record["input"]["retrieved_chunks"][0]["start_char"] is not None
    with TestingSessionLocal() as db:
        source = db.get(DocumentVersion, UUID(qs.document_id))
        Path(source.file_path).write_text("different content")
    report = qs.client.get(url).json()
    affected = next(
        item for item in report["results"] if item["execution_run_id"] == run_id
    )
    assert affected["metrics"]["mrr"]["reason_code"] == "unverified_chunk_span"


def test_summary_gives_questions_equal_weight_across_repeats_and_keeps_failures():
    variant = SimpleNamespace(
        id=FIRST,
        name="first",
        configuration_version_id=FIRST,
        index_version_id=SECOND,
        applied_settings={"top_k": 5},
    )

    def row(question, status, value=None):
        return {
            "variant_id": str(FIRST),
            "question_example_id": question,
            "metrics": {
                key: {"status": status, "value": value} for key in RETRIEVAL_EVALUATORS
            },
        }

    rows = [
        row("A", "scored", 0),
        row("A", "scored", 1),
        row("B", "scored", 1),
        row("B", "error"),
        row("C", "skipped"),
        row("C", "skipped"),
    ]
    assert summarize(rows, [variant])[0]["metrics"]["hit_rate"] == {
        "mean": 0.75,
        "scored_questions": 2,
        "skipped_questions": 1,
        "error_questions": 1,
        "attempt_counts": {"scored": 3, "skipped": 2, "error": 1},
    }
