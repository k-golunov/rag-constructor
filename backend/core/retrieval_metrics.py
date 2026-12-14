"""Deterministic ranking metrics over exact evidence spans."""

from pydantic import Field

from backend.db.metric_schemas import (
    Assessment,
    Contract,
    DataRequirement,
    EvaluatorDescriptor,
)

VERSION = "1.0.0"


class RetrievalParameters(Contract):
    k: int | None = Field(default=None, ge=1, le=100)


class RetrievalMetric:
    requires_answer = False
    parameters_model = RetrievalParameters

    def __init__(self, metric_id, title, description):
        self.descriptor = EvaluatorDescriptor(
            id=metric_id,
            version=VERSION,
            title=title,
            description=description,
            kind="metric",
            requirements=[
                DataRequirement(
                    field="retrieved_chunks",
                    condition="present",
                    description="Сохранённая выдача, включая пустой список",
                ),
                DataRequirement(
                    field="evidence", description="Размеченные подтверждающие выдержки"
                ),
            ],
            parameters_schema=RetrievalParameters.model_json_schema(),
        )

    async def evaluate(self, sample, parameters):
        result = evidence_coverage(sample, parameters.k)
        if isinstance(result, Assessment):
            return result
        details = result
        rank = details["first_match_rank"]
        found = details["found"]
        total = details["expected"]
        value = {
            "hit_rate": float(rank is not None),
            "mrr": 1.0 / rank if rank else 0.0,
            "evidence_recall": found / total,
        }[self.descriptor.id]
        position = f" Первое покрытие на позиции {rank}." if rank else ""
        return Assessment(
            status="scored",
            value=value,
            explanation=f"Найдено {found} из {total} подтверждений в первых {details['k']} результатах.{position}",
            details=details,
        )


RETRIEVAL_EVALUATORS = {
    metric.descriptor.id: metric
    for metric in (
        RetrievalMetric(
            "hit_rate", "Hit Rate", "Доля вопросов с хотя бы одним подтверждением."
        ),
        RetrievalMetric("mrr", "MRR", "Средний обратный ранг первого подтверждения."),
        RetrievalMetric(
            "evidence_recall", "Evidence Recall", "Средняя доля покрытых выдержек."
        ),
    )
}


def _skip(code, explanation):
    return Assessment(status="skipped", reason_code=code, explanation=explanation)


def retrieval_preflight(sample):
    if sample.unanswerable:
        return _skip(
            "unanswerable", "В документах нет ответа. Для метрик поиска нужен эталон."
        )
    if sample.processing_status in ("pending", "running"):
        return _skip("search_pending", "Попытка ещё не завершена.")
    if sample.retrieval_status == "error" or (
        sample.retrieval_status == "not_started" and sample.processing_status == "error"
    ):
        return Assessment(
            status="error",
            reason_code="search_failed",
            explanation="Поиск завершился с ошибкой.",
        )
    return None


def evidence_coverage(sample, requested_k):
    cutoff = requested_k if requested_k is not None else sample.retrieval_top_k
    if cutoff is None or sample.retrieval_top_k is None:
        return _skip(
            "missing_top_k", "В сохранённой попытке неизвестна глубина поиска."
        )
    if cutoff > sample.retrieval_top_k:
        return _skip(
            "cutoff_exceeds_search",
            "Запрошено больше позиций, чем собиралось при поиске.",
        )
    if (
        sample.retrieval_status not in ("success", "no_context")
        or sample.retrieved_chunks is None
    ):
        return _skip("missing_retrieval", "Нет сохранённого списка результатов поиска.")

    unique_evidence = {}
    for evidence in sample.evidence or ():
        start, end = evidence.start_char, evidence.end_char
        if (
            start is None
            or end is None
            or start < 0
            or end - start != len(evidence.quote)
            or not evidence.quote.strip()
            or not evidence.source_text_sha256
            or not evidence.document_sha256
        ):
            return _skip(
                "invalid_evidence_span",
                "В эталоне не хватает точных координат или контрольной суммы.",
            )
        key = (
            evidence.document_version_id,
            evidence.document_sha256,
            evidence.source_text_sha256,
            start,
            end,
        )
        if key in unique_evidence and unique_evidence[key].quote != evidence.quote:
            return _skip(
                "invalid_evidence_span",
                "Эталонные выдержки с одинаковыми координатами различаются.",
            )
        unique_evidence[key] = evidence

    if not unique_evidence:
        return _skip(
            "missing_evidence", "Для вопроса не размечены подтверждающие выдержки."
        )
    ranked = sorted(sample.retrieved_chunks, key=lambda chunk: chunk.rank)
    chunks = [chunk for chunk in ranked if chunk.rank <= cutoff]
    if [chunk.rank for chunk in chunks] != list(range(1, len(chunks) + 1)):
        return _skip(
            "invalid_ranks",
            "В сохранённом порядке поиска есть пропущенные или повторные позиции.",
        )

    by_document = {}
    for chunk in chunks:
        if not chunk.text.strip():
            continue
        if chunk.document_version_id is None or not chunk.document_sha256:
            return _skip(
                "missing_chunk_source",
                "Не удалось подтвердить источник найденного фрагмента.",
            )
        by_document.setdefault(chunk.document_version_id, []).append(chunk)

    matches = []
    for evidence in unique_evidence.values():
        covered = bytearray(not char.isspace() for char in evidence.quote)
        matching_chunks = []
        completed_at = None
        for chunk in by_document.get(evidence.document_version_id, []):
            if (
                chunk.document_sha256 != evidence.document_sha256
                or chunk.source_text_sha256 != evidence.source_text_sha256
                or chunk.start_char is None
                or chunk.end_char is None
                or chunk.end_char - chunk.start_char != len(chunk.text)
            ):
                return _skip(
                    "unverified_chunk_span",
                    "Координаты найденного фрагмента не удалось подтвердить в версии исходного текста.",
                )
            start = max(chunk.start_char, evidence.start_char)
            end = min(chunk.end_char, evidence.end_char)
            if start >= end:
                continue
            left, right = start - evidence.start_char, end - evidence.start_char
            snippet = chunk.text[start - chunk.start_char : end - chunk.start_char]
            if snippet != evidence.quote[left:right]:
                return _skip(
                    "chunk_text_mismatch",
                    "Текст найденного фрагмента расходится с эталоном по тем же координатам.",
                )
            if completed_at is not None or not any(covered[left:right]):
                continue
            matching_chunks.append({"id": chunk.id, "rank": chunk.rank})
            covered[left:right] = bytes(right - left)
            if not any(covered):
                completed_at = chunk.rank

        matches.append(
            {
                "document_version_id": str(evidence.document_version_id),
                "file_name": evidence.file_name,
                "start_char": evidence.start_char,
                "end_char": evidence.end_char,
                "rank": completed_at,
                "chunks": matching_chunks,
            }
        )

    ranks = [match["rank"] for match in matches if match["rank"] is not None]
    return {
        "k": cutoff,
        "retrieved": len(chunks),
        "first_match_rank": min(ranks, default=None),
        "found": len(ranks),
        "expected": len(matches),
        "evidence": matches,
    }
