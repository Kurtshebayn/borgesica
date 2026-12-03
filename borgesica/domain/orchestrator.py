"""TranslationOrchestrator — per-chunk translation loop, sequential or parallel.

Dependency rule: only stdlib + pydantic + domain models/ports/helpers.
No I/O, no adapter imports.

Concurrency (run(workers=N)): with N > 1, up to N chunks have provider calls
running at once on worker threads. Only _translate_with_retry runs there;
the calling thread keeps the budget check, prompt assembly, every checkpoint
write and every progress callback, so the store is never written from two
threads. The budget guard reserves each in-flight chunk's projection, and the
glossary is frozen for the run. The numbered steps below describe one chunk.

Design (continue-on-error — replaces M2-0 per-chunk flow):
  TranslationOrchestrator.run(job, chunks, glossary, config, on_progress, cancel_flag,
                              narrators, workers)
    For each PENDING chunk (started in index order):
      1. Check cancel_flag BEFORE the chunk (cooperative, not mid-chunk).
      2. Budget check: if cost_so_far + in-flight projections + projected_cost
         > budget_usd → wait for the chunks in flight and re-check; with none
         in flight, raise BudgetExceeded (PAUSES the job unconditionally —
         unaffected by continue_on_error).
      3. Prose guard: strip(source_text); if the stripped result is empty/whitespace-only
         OR contains no alphabetic characters, persist the chunk DONE with
         translated_text = source_text (pass-through), make ZERO provider calls, and
         move to the next chunk. Applies identically regardless of continue_on_error.
      4. Build system prompt via ContextManager (current glossary + the chunk's
         chapter narrator; no rolling summary — nothing crosses chunks).
      5. PRIMARY (placeholders-in-text): tokenize_tags(source_text) replaces every
         inline tag with an opaque numbered placeholder (attributes — hrefs,
         classes, ids — never leave the orchestrator) and sends THAT to the
         provider. After translate, validate_placeholders(source, translated):
           - pass → restore_tags() puts the real tags back → chunk DONE.
           - mismatch → retry (≤2 additional, 3 total).
      6. If quality_mode="reflective": critique + revise on the placeholder-ized
         user prompt. Persisted text = REVISE step output, restored.
      7. FALLBACK (only after 3 placeholders-in-text attempts all fail validation):
         strip(source) → translate plain text (fresh provider call) → reinsert(tags)
         → validate_tags:
           - pass → chunk DONE using fallback output.
           - fail (or provider raises) → chunk FAILED. Whether the job PAUSES is
             gated by JobConfig.continue_on_error:
               - continue_on_error=True (default): job does NOT pause — proceed
                 to the next chunk; the job still finishes DONE with this chunk
                 FAILED (translated_text=None; writers fall back to source_text).
               - continue_on_error=False (--strict): job PAUSES immediately, stop.
      8. checkpoint.save_chunk(DONE or FAILED) — idempotent.
      9. Merge glossary_additions (locked wins; new terms added as unlocked).
     10. job.cost_usd += chunk cost; emit on_progress(Progress(...)).
    After loop: job.status = DONE — even if one or more chunks ended FAILED (only
    reached when continue_on_error=True or no chunk failed; a strict-mode PAUSE
    returns early and never reaches this point).

Resume semantics:
  - DONE chunks are skipped (0 provider calls for them).
  - Continue from first non-DONE chunk.
  - CANCELLED / PAUSED / CREATED are all valid entry statuses for run().
  - RUNNING is the only invalid entry status → raises JobStateError.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from borgesica.domain.context import INLINE_TAG_RULES, ContextManager
from borgesica.domain.cost import (
    _tool_schema_tokens,
    _waste_factor,
    chunk_output_tokens,
    CostEstimator,
    spend_prices,
    usage_cost,
)
from borgesica.domain.errors import (
    BudgetExceeded,
    JobStateError,
    MalformedOutput,
    ProviderError,
)
from borgesica.domain.glossary import (
    apply_additions,
    character_gender_evidence,
    seed_character_gender,
)
from borgesica.domain.markup import (
    follows_source_lines,
    reinsert,
    restore_tags,
    salvage_placeholders,
    strip,
    strip_all_tags,
    tokenize_tags,
    validate_placeholders,
    validate_segments,
    validate_tags,
)
from borgesica.domain.language import detect_unexpected_script
from borgesica.domain.prose import has_translatable_prose
from borgesica.domain.narrators import NarratorFact, chapter_key
from borgesica.domain.models import (
    Chunk,
    ChunkStatus,
    CorpusSample,
    Glossary,
    Job,
    JobConfig,
    JobStatus,
    Progress,
    TranslationUnit,
    Usage,
)
from borgesica.domain.ports import (
    CheckpointStore,
    CorpusStore,
    ProgressCallback,
    TranslationProvider,
)

logger = logging.getLogger(__name__)

# Maximum retries for tag-mismatch (initial attempt + 2 retries = 3 total)
_MAX_TAG_RETRIES = 2

# Reflective mode calls: translate (draft) → critique → revise
_REFLECTIVE_PASSES = 3

# System prompt used for the critique step in reflective mode.
#
# Both this prompt and _REVISE_SYSTEM operate on placeholder-bearing text (the
# draft/critique/revise sequence runs on the SAME tokenize_tags() output as
# the primary path — see _translate_reflective), yet neither mentioned markup
# before this fix. A revise step that silently drops or renumbers a
# placeholder wastes a retry or trips the fallback, so both prompts embed the
# SAME INLINE_TAG_RULES text the primary path already uses (imported from
# context.py, not re-described here) — one source of truth instead of two
# paraphrases that could drift apart.
_CRITIQUE_SYSTEM = f"""\
You are a translation quality reviewer. Review the following translation for:
1. Literal calques or unnatural phrasing
2. Register inconsistency
3. Any loss of meaning or image from the source

{INLINE_TAG_RULES}

The draft may contain numbered placeholder markers (⟦1⟧, ⟦/1⟧, ...) standing in
for inline formatting tags. A placeholder marker present, verbatim and in a
sensible position is NOT a translation defect — do NOT flag it, mention it, or
suggest removing it in your critique. Judge the surrounding prose only.

Return a JSON object:
  {{
    "translation": "<your critique notes, NOT the translation>",
    "glossary_additions": []
  }}"""

# System prompt used for the revise step in reflective mode
_REVISE_SYSTEM = f"""\
You are a professional literary translator. You have received a draft translation
and a critique of its weaknesses. Produce a revised translation that addresses
the critique while remaining faithful to the source.

{INLINE_TAG_RULES}

Return a JSON object:
  {{
    "translation": "<revised translation>",
    "glossary_additions": []
  }}"""

# Appended to the system prompt for SRT cue-batch chunks (segmented contract),
# and for a prose chunk's retries after its free-text reply split or merged
# paragraphs. {unit} names what a segment is ("subtitle segments" or
# "paragraphs").
# The exact count is stated per chunk because "one per segment" alone is what
# models silently violate on unpunctuated speech-to-text fragments. Segments
# carry explicit [k] index markers because blank-line separation alone is
# ambiguous to the model: a two-line cue looks like two segments, and one
# miscounted chunk desynchronizes the whole positional mapping.
_SEGMENT_SYSTEM_INSTRUCTION = """\
[SEGMENTS]
This chunk contains exactly {n} {unit}. Each source segment \
begins with an index marker line "[k]" (from [1] to [{n}]); everything until \
the next marker belongs to that ONE segment, even across line breaks. Fill \
the "translations" array with EXACTLY {n} strings — item k is the \
translation of segment [k]. Do NOT copy the index markers into the \
translations. Never merge, split, or reorder segments; a segment that ends \
mid-sentence must stay mid-sentence."""

# Leading "[k]" echo of the index markers in a returned translation item.
_INDEX_MARKER_RE = re.compile(r"^\[\d+\]\s*")

# How long a parallel run blocks waiting for a chunk before looping. Only an
# upper bound on signal latency: an unbounded wait cannot be interrupted by
# Ctrl+C on Windows.
_WAIT_POLL_SECONDS = 0.5


# Key under Chunk.meta for the best translation a FAILED chunk produced:
# {"text": ..., "aligned": bool}. "aligned" is True when it has as many
# "\n\n" segments as the source, i.e. it can be placed node by node.
REJECTED_CANDIDATE_KEY = "rejected_candidate"

# Set on a chunk the person chose to keep after validation rejected it: the
# text is theirs now, so it no longer counts as a problem to review.
ACCEPTED_BY_USER_KEY = "accepted_by_user"


def _finished_chunk(
    chunk: Chunk,
    outcome: tuple[
        TranslationUnit | None, str | None, float, bool, str | None, str | None
    ],
) -> Chunk:
    """The chunk as it is saved once _translate_with_retry returned
    *outcome*: DONE with its translation, or FAILED when no attempt passed."""
    final_unit, final_text, _, passed_validation, validation_errors, attempt_errors = outcome
    if final_unit is None:
        # meta may carry the best rejected translation (set by
        # _translate_with_retry) for the person to accept later.
        return chunk.model_copy(
            update={
                "status": ChunkStatus.FAILED,
                "passed_validation": passed_validation,
                "validation_errors": validation_errors,
                "attempt_errors": attempt_errors,
            }
        )
    return chunk.model_copy(
        update={
            "meta": {k: v for k, v in chunk.meta.items() if k != REJECTED_CANDIDATE_KEY},
            "status": ChunkStatus.DONE,
            "translated_text": final_text,
            "passed_validation": passed_validation,
            "validation_errors": validation_errors,
            "attempt_errors": attempt_errors,
        }
    )


def _attempt_errors(issues: list[str]) -> str | None:
    """The rejected attempts of a chunk that passed: JSON, or None when the
    first attempt passed."""
    return json.dumps(issues) if issues else None


class _InlineExecutor:
    """Executor for workers=1: runs each call at once on the calling thread,
    so a sequential run makes its provider calls exactly where it always did.
    The returned future is already done."""

    def __enter__(self) -> _InlineExecutor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future:
        future: Future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as exc:
            future.set_exception(exc)
        return future


def _add_usage(a: Usage, b: Usage) -> Usage:
    """Sum two token-Usage value objects field-wise (immutable — returns a new
    Usage). Used to fold prior-step usage onto a mid-sequence exception so no
    billed spend is dropped."""
    return Usage(
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cached_input_tokens=a.cached_input_tokens + b.cached_input_tokens,
        cache_write_input_tokens=a.cache_write_input_tokens + b.cache_write_input_tokens,
    )


def _indexed_segments(texts: list[str]) -> str:
    """Render segment texts as the indexed user prompt: "[k]\\n<text>" blocks
    separated by blank lines. Markers are transport only — they never enter
    chunk.source_text or the checkpoint format. *texts* are already in the
    form sent to the provider (placeholder markers, not raw tags — see
    tokenize_tags)."""
    return "\n\n".join(
        f"[{i}]\n{text}" for i, text in enumerate(texts, start=1)
    )


def _segmented_text(
    unit: TranslationUnit, fallback_text: str, segment_count: int
) -> str:
    """Join an aligned translations array into the "\\n\\n" checkpoint format.

    A leading "[k]" marker echoed back by the model is stripped (markers are
    transport, never content). Blank lines INSIDE one segment are collapsed
    to a single newline — they would desynchronize the writer's positional
    split. A missing or misaligned array falls back to the legacy string so
    the existing segment validation drives the retry flow.
    """
    if unit.translations is not None and len(unit.translations) == segment_count:
        return "\n\n".join(
            re.sub(r"\n\s*\n", "\n", _INDEX_MARKER_RE.sub("", seg.strip()))
            for seg in unit.translations
        )
    return fallback_text


class TranslationOrchestrator:
    """Per-chunk translation loop, sequential or parallel (see run's workers).

    Pure domain — knows only ports and domain helpers.
    No I/O, no adapter imports.

    Args:
        provider:        TranslationProvider for translate() calls.
        checkpoint:      CheckpointStore for persisting job/chunk state.
        context_manager: ContextManager for system prompt assembly.
        cost_estimator:  CostEstimator for per-chunk budget projection.
    """

    def __init__(
        self,
        provider: TranslationProvider,  # type: ignore[type-arg]
        checkpoint: CheckpointStore,  # type: ignore[type-arg]
        context_manager: ContextManager,
        cost_estimator: CostEstimator,
        provider_name: str = "unknown",
        corpus_store: CorpusStore | None = None,  # type: ignore[type-arg]
    ) -> None:
        self._provider = provider
        self._checkpoint = checkpoint
        self._ctx = context_manager
        self._cost_est = cost_estimator
        # Provenance: the adapter's provider name, available in the same
        # scope as chunk.source_text/final_text at chunk-DONE (design
        # decision #6). Additive with a safe default — no required new
        # constructor argument for existing call sites.
        self._provider_name = provider_name
        # Optional corpus capture collaborator (design decision #6). Default
        # None → zero behavior change when absent. Writes are best-effort:
        # a raising CorpusStore never fails the job (decision #10).
        self._corpus_store = corpus_store

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def run(
        self,
        job: Job,
        chunks: list[Chunk],
        glossary: Glossary,
        config: JobConfig,
        on_progress: ProgressCallback,
        cancel_flag: threading.Event,
        narrators: dict[str, NarratorFact] | None = None,
        workers: int = 1,
    ) -> Job:
        """Execute (or resume) the translation loop for *job*.

        Args:
            job:         The Job entity (status must NOT be RUNNING).
            chunks:      All chunks for the job (DONE ones are skipped).
            glossary:    Current live glossary (may be pre-populated).
            config:      JobConfig (model, quality_mode, budget_usd, …).
            on_progress: Callback invoked after each chunk completes.
            cancel_flag: threading.Event; checked BEFORE each chunk.
            narrators:   First-person narrator facts by chapter key, as a
                         person set them in the review. A chunk gets the fact
                         of its own chapter, or none.
            workers:     How many chunks may be translated at once. 1 (the
                         default) is the sequential loop, with the provider
                         called on this thread. Above 1, worker threads make
                         the provider calls while this thread keeps every
                         budget check, checkpoint write and progress callback,
                         and the glossary stays as given (mid-run additions
                         are not applied). A stop — cancel, budget, strict
                         failure — starts no new chunk and lets the running
                         ones finish and be saved first.

        Returns:
            Updated Job with final status (DONE, PAUSED, or CANCELLED).

        Raises:
            ValueError:     if workers < 1.
            JobStateError:  if job.status == RUNNING on entry.
            BudgetExceeded: if projected cost for the next chunk would exceed
                            the budget left after the chunks in flight.
        """
        if workers < 1:
            raise ValueError(f"workers must be at least 1, got {workers}")

        # Guard: RUNNING is the only invalid entry state.
        if job.status == JobStatus.RUNNING:
            raise JobStateError(
                job_id=job.id,
                current_status=str(job.status),
            )

        # Check cancel before touching anything.
        if cancel_flag.is_set():
            updated_job = job.model_copy(
                update={"status": JobStatus.CANCELLED, "updated_at": datetime.now(UTC)}
            )
            self._checkpoint.save_job(updated_job)
            return updated_job

        # Sort chunks by index for deterministic ordering.
        ordered_chunks = sorted(chunks, key=lambda c: c.index)

        # Track running cost (may already be non-zero from previous runs).
        running_cost = job.cost_usd

        # Character-gender evidence, counted ONCE over the whole English
        # source. Scanning it per chunk would spend 53s re-deriving the same
        # answer on a real book; the source does not change during a run.
        #
        # The ENGLISH original, never the translation: a Spanish rendering
        # already carries the fabricated agreement the anchor exists to
        # correct, so seeding from it would launder the defect into a fact.
        gender_evidence = character_gender_evidence(
            "\n\n".join(c.source_text for c in ordered_chunks)
        )

        # Mutable glossary reference — may grow via mid-run additions.
        # Seeded up front for terms an extractor already put there; mid-run
        # additions are seeded as they arrive, which on a CLI run (empty
        # glossary, NullGlossaryExtractor) is where every character enters.
        live_glossary = seed_character_gender(glossary, gender_evidence)
        # Provisional-rendering tally, loaded so a resumed job keeps counting
        # instead of restarting every term's vote from scratch.
        live_votes = self._checkpoint.load_votes(job.id)

        # A parallel run translates from the glossary a person reviewed before
        # the run: chunks finish in any order, so an addition merged mid-run
        # would reach an arbitrary subset of the chunks still to come. A
        # sequential run keeps merging them as it always did.
        freeze_glossary = workers > 1

        # `position` is 1-based within this run: extracted chunks keep their
        # ORIGINAL book indices, so chunk.index is not a fraction of
        # total_chunks and must never be used as one. Already-DONE chunks are
        # skipped (resume semantics).
        pending = [
            (position, chunk)
            for position, chunk in enumerate(ordered_chunks, start=1)
            if chunk.status != ChunkStatus.DONE
        ]
        next_pending = 0
        # Chunks of this run that are finished, already-DONE ones included.
        completed = len(ordered_chunks) - len(pending)
        # Chunks whose provider calls are running: future -> (position, chunk,
        # projected cost reserved against the budget while the call runs).
        in_flight: dict[Future, tuple[int, Chunk, float]] = {}
        # Why no further chunk may start. The first reason wins: a cancel
        # followed by a strict failure still ends CANCELLED.
        stop: JobStatus | None = None
        budget_exceeded = False
        error: Exception | None = None

        executor = (
            ThreadPoolExecutor(max_workers=workers, thread_name_prefix="borgesica-chunk")
            if workers > 1
            else _InlineExecutor()
        )
        with executor, self._saving_in_flight_on_error(
            job, in_flight, spent=lambda: running_cost
        ):
            while True:
                # Start chunks while a worker is free and nothing asked to stop.
                while (
                    stop is None
                    and error is None
                    and len(in_flight) < workers
                    and next_pending < len(pending)
                ):
                    position, chunk = pending[next_pending]

                    # Cooperative cancel check — BEFORE the chunk.
                    if cancel_flag.is_set():
                        stop = JobStatus.CANCELLED
                        break

                    # The narrator of THIS chunk's chapter only: a book can have
                    # several narrators, and a chapter nobody set gets no fact.
                    key = chapter_key(chunk)
                    narrator = narrators.get(key) if narrators and key else None

                    # Budget check — BEFORE the provider call. Every chunk in
                    # flight holds its projection until its real cost is known,
                    # so concurrent calls cannot jointly overshoot the budget.
                    projected = 0.0
                    if config.budget_usd is not None:
                        projected = self._project_chunk_cost(
                            chunk, config, live_glossary, narrator=narrator
                        )
                        reserved = sum(p for _, _, p in in_flight.values())
                        if running_cost + reserved + projected > config.budget_usd:
                            if in_flight:
                                # Real costs land below their projections, so
                                # the room may reappear: re-check once the
                                # running calls have settled.
                                break
                            stop = JobStatus.PAUSED
                            budget_exceeded = True
                            break
                    next_pending += 1

                    # Prose guard: chunks with no translatable prose (empty/
                    # whitespace-only after stripping ALL markup, or made only of
                    # digits, strict roman numerals, and punctuation — front-matter
                    # page lists like "i ii iii 1 2 3") pass through verbatim with
                    # ZERO provider calls and ZERO cost. strip_all_tags (not strip)
                    # so void/unknown tags don't count as prose: an <img> nested in
                    # a <p> serializes into source_text and its src/alt letters
                    # used to defeat the guard — a real cover burned provider
                    # calls. This is deliberately conservative — one prose token
                    # anywhere makes the chunk translatable, so this guard has zero
                    # false positives (never silently skips a translatable
                    # sentence). Applies identically regardless of
                    # continue_on_error.
                    stripped_text = strip_all_tags(chunk.source_text)
                    if not has_translatable_prose(stripped_text):
                        passthrough_chunk = chunk.model_copy(
                            update={
                                "status": ChunkStatus.DONE,
                                "translated_text": chunk.source_text,
                            }
                        )
                        self._checkpoint.save_chunk(job.id, passthrough_chunk)
                        completed += 1
                        on_progress(
                            Progress(
                                job_id=job.id,
                                chunk_index=chunk.index,
                                position=position,
                                completed=completed,
                                total_chunks=len(ordered_chunks),
                                cost_usd=running_cost,
                                status=JobStatus.RUNNING,
                            )
                        )
                        continue

                    # Build system prompt for this chunk.
                    system_prompt = self._ctx.build_system_prompt(
                        config, live_glossary, narrator=narrator
                    )

                    # Fetch price once per chunk (same model throughout).
                    # Real spend, so time-of-day pricing applies here.
                    in_price, out_price, cache_price = spend_prices(
                        self._provider, config.model, datetime.now(UTC)
                    )

                    # PRIMARY: send source_text WITH tags (do NOT strip up front).
                    # The system prompt instructs the model to carry every tag
                    # with its word. FALLBACK (if primary exhausted): strip →
                    # translate plain → reinsert. Only this runs on a worker.
                    future = executor.submit(
                        self._translate_with_retry,
                        chunk=chunk,
                        system=system_prompt.text,
                        config=config,
                        in_price=in_price,
                        out_price=out_price,
                        cache_price=cache_price,
                    )
                    in_flight[future] = (position, chunk, projected)

                if not in_flight:
                    break

                # A bounded wait, so Ctrl+C still reaches a CLI run on Windows.
                done, _ = wait(
                    in_flight, timeout=_WAIT_POLL_SECONDS, return_when=FIRST_COMPLETED
                )
                # Settle in book order when several finish together, so the
                # saves and progress events of one wake-up are deterministic.
                for future in sorted(done, key=lambda f: in_flight[f][0]):
                    position, chunk, _ = in_flight.pop(future)
                    try:
                        outcome = future.result()
                    except Exception as exc:
                        # Not a provider failure (those end the chunk FAILED):
                        # a bug. Start nothing more, save what is still
                        # running, then let it surface.
                        if error is None:
                            error = exc
                        continue
                    (
                        final_unit,
                        final_text,
                        call_cost,
                        passed_validation,
                        validation_errors,
                        _,
                    ) = outcome

                    # Accrue the real cost of ALL calls made (regardless of
                    # success or failure): reflective charges 3 calls, and a
                    # failed chunk accrues the cost of every attempt made.
                    running_cost += call_cost

                    finished_chunk = _finished_chunk(chunk, outcome)
                    # Persist the chunk as DONE or FAILED (idempotent upsert).
                    self._checkpoint.save_chunk(job.id, finished_chunk)
                    completed += 1

                    if final_unit is None:
                        # All retries exhausted — chunk FAILED. Whether the job
                        # PAUSES is gated by JobConfig.continue_on_error.
                        if not config.continue_on_error:
                            if stop is None:
                                stop = JobStatus.PAUSED
                            continue
                        # continue_on_error=True: do NOT pause — keep going.
                        on_progress(
                            Progress(
                                job_id=job.id,
                                chunk_index=chunk.index,
                                position=position,
                                completed=completed,
                                total_chunks=len(ordered_chunks),
                                cost_usd=running_cost,
                                status=JobStatus.RUNNING,
                            )
                        )
                        continue

                    # Corpus capture (design decisions #6/#10): engine-wide,
                    # best-effort, write-only. Only real translated DONE chunks
                    # are captured — never pass-through or FAILED.
                    self._capture_corpus(
                        job.id, finished_chunk, config, passed_validation
                    )

                    # Merge glossary additions (locked wins; new terms added as
                    # unlocked). A new term is committed at once but stays
                    # provisional: repeated proposals are tallied and the
                    # plurality replaces it at quorum, so one draw at
                    # temperature > 0 no longer fixes the rendering for the rest
                    # of the book.
                    if final_unit.glossary_additions and not freeze_glossary:
                        live_glossary, live_votes = apply_additions(
                            live_glossary, live_votes, final_unit.glossary_additions
                        )
                        # Anchor whatever just arrived. Cheap: a dict lookup per
                        # unclassified entry against evidence counted once above.
                        live_glossary = seed_character_gender(
                            live_glossary, gender_evidence
                        )
                        self._checkpoint.save_glossary(job.id, live_glossary)
                        self._checkpoint.save_votes(job.id, live_votes)

                    on_progress(
                        Progress(
                            job_id=job.id,
                            chunk_index=chunk.index,
                            position=position,
                            completed=completed,
                            total_chunks=len(ordered_chunks),
                            cost_usd=running_cost,
                            status=JobStatus.RUNNING,
                        )
                    )

        if error is not None:
            # Persist what was paid — the chunks drained after the error
            # included — so a resume's budget guard starts from the real
            # spend, and the job is never left RUNNING.
            self._checkpoint.save_job(
                job.model_copy(
                    update={
                        "status": JobStatus.PAUSED,
                        "cost_usd": running_cost,
                        "completed_chunks": completed,
                        "updated_at": datetime.now(UTC),
                    }
                )
            )
            raise error

        if stop is not None:
            stopped_job = job.model_copy(
                update={
                    "status": stop,
                    "cost_usd": running_cost,
                    "completed_chunks": completed,
                    "updated_at": datetime.now(UTC),
                }
            )
            self._checkpoint.save_job(stopped_job)
            if budget_exceeded:
                raise BudgetExceeded(job_id=job.id, cost_so_far=running_cost)
            return stopped_job

        # All chunks processed (or all were already DONE).
        done_job = job.model_copy(
            update={
                "status": JobStatus.DONE,
                "cost_usd": running_cost,
                "completed_chunks": completed,
                "updated_at": datetime.now(UTC),
            }
        )
        self._checkpoint.save_job(done_job)
        return done_job

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _project_chunk_cost(
        self,
        chunk: Chunk,
        config: JobConfig,
        glossary: Glossary | None = None,
        narrator: NarratorFact | None = None,
    ) -> float:
        """Estimate the cost of translating a single chunk (pre-call budget GUARD only).

        This is a CONSERVATIVE PROJECTION used before the provider call to decide
        whether to proceed.  It is NOT used to accrue actual cost — that comes from
        TranslationResult.usage after each real call.  Do NOT remove this method;
        the budget guard requires it.

        Unlike the pre-flight CostEstimator, this runs mid-loop with the LIVE
        glossary and narrator in hand — the very objects that build the next
        prompt — so the dynamic block is measured exactly rather than budgeted.
        The projection therefore RISES as the glossary accumulates, which is
        when the real per-call cost rises too. A job may now pause partway
        through where it previously blew past its budget in silence.
        """
        source_tokens = self._provider.count_tokens(chunk.source_text, config.model)
        # Per-call system prompt (static block + dynamic block) is paid on
        # EVERY call — on thin SRT chunks it dominates the call cost.
        static_tokens = self._provider.count_tokens(
            self._ctx.get_static_block(config), config.model
        )
        # Measured, not mirrored: this is the same builder that produces the
        # prompt a few lines later in run(). See cost.py for the stale-constant
        # regression that made mirroring it a bug.
        dynamic_tokens = self._provider.count_tokens(
            self._ctx.build_dynamic_block(
                glossary if glossary is not None else Glossary(),
                config.glossary_budget_tokens,
                narrator=narrator,
            ),
            config.model,
        )
        # Tool schema (input_schema in tools=) is billed as input on every call.
        schema_tokens = _tool_schema_tokens(self._provider, chunk, config.model)
        input_tokens = source_tokens + static_tokens + dynamic_tokens + schema_tokens
        # Output through the SHARED model, not a local restatement of it: the
        # translation EXPANDS against its source (Spanish costs more tokens than
        # the English it renders) plus the JSON envelope. This line used to read
        # `source_tokens + _OUTPUT_ENVELOPE_TOKENS`, which kept the parity
        # assumption after cost.py dropped it and under-projected output ~16%.
        output_tokens = chunk_output_tokens(source_tokens, config.source_type)
        # Nav-label chunks always single-pass, regardless of quality_mode (D3):
        # the critique/revise cycle yields no quality gain for short factual
        # nav labels, and the orchestrator must not over-project 3x budget for
        # a chunk that will only ever make 1 real call.
        is_nav_label = chunk.meta.get("kind") == "nav-label"
        passes = 1 if is_nav_label else (3 if config.quality_mode == "reflective" else 1)
        in_price, out_price = self._provider.price(config.model)
        # This PROJECTION deliberately prices every input token at the cache-MISS
        # rate, unlike the accrual of real spend in usage_cost. Projecting the
        # discount would mean predicting how much of the next chunk's prompt the
        # provider will serve from cache, which nothing here can know. Assuming
        # no cache is the conservative direction for a budget guard: it pauses
        # early rather than overspending. The accrued running_cost it is compared
        # against IS cache-aware, so the guard no longer fires at half the real
        # budget — it now errs only on the side of caution.
        happy_path = (
            input_tokens * passes / 1_000_000 * in_price
            + output_tokens * passes / 1_000_000 * out_price
        )
        # The budget guard protects against the CEILING: apply the provider's
        # retry / tier-fallthrough waste factor so a chunk that could realistically
        # cost 2-3x its happy-path price does not silently blow the budget.
        return happy_path * _waste_factor(self._provider)

    @contextmanager
    def _saving_in_flight_on_error(
        self,
        job: Job,
        in_flight: dict[Future, tuple[int, Chunk, float]],
        spent: Callable[[], float],
    ) -> Iterator[None]:
        """Save every chunk still in flight when the run loop itself raises.

        A worker's own exception is settled by the loop. This covers the
        calling thread raising instead — Ctrl+C, a store write or a progress
        callback failing — while other calls are running: they finish anyway
        (the executor waits for them), so their paid translations are saved
        rather than retried on resume, and the job is saved PAUSED with
        *spent* (the run's cost so far) plus what those calls cost, so a
        resume's budget guard starts from the real spend. Best-effort: a save
        that fails here is logged and never masks the original exception.
        """
        try:
            yield
        except BaseException:
            cost = spent()
            for future, (_, chunk, _) in list(in_flight.items()):
                try:
                    # Bounded, like the run loop's wait: a second Ctrl+C
                    # still gets through on Windows.
                    while not future.done():
                        wait([future], timeout=_WAIT_POLL_SECONDS)
                    outcome = future.result()
                    cost += outcome[2]
                    self._checkpoint.save_chunk(job.id, _finished_chunk(chunk, outcome))
                except Exception:
                    logger.warning(
                        "Could not save chunk %d of job %s after the run "
                        "loop failed — it will be translated again on resume",
                        chunk.index,
                        job.id,
                        exc_info=True,
                    )
            try:
                self._checkpoint.save_job(
                    job.model_copy(
                        update={
                            "status": JobStatus.PAUSED,
                            "cost_usd": cost,
                            "updated_at": datetime.now(UTC),
                        }
                    )
                )
            except Exception:
                logger.warning(
                    "Could not save the cost of job %s after the run loop failed",
                    job.id,
                    exc_info=True,
                )
            raise

    def _capture_corpus(
        self,
        job_id: str,
        done_chunk: Chunk,
        config: JobConfig,
        passed_validation: bool,
    ) -> None:
        """Best-effort corpus capture at the real chunk-DONE point.

        No-op when no corpus_store is injected (default None — zero behavior
        change). A raised exception from the store is logged and swallowed —
        it MUST NOT fail, pause, or otherwise affect the translation job
        (design decision #10: silent best-effort).
        """
        if self._corpus_store is None:
            return
        try:
            sample = CorpusSample(
                job_id=job_id,
                chunk_index=done_chunk.index,
                source_text=done_chunk.source_text,
                translated_text=done_chunk.translated_text,
                provider=self._provider_name,
                model=config.model,
                quality_mode=config.quality_mode,
                passed_validation=passed_validation,
                validation_errors=done_chunk.validation_errors,
            )
            self._corpus_store.save_sample(sample)
        except Exception:
            logger.warning(
                "Corpus capture failed for job %s chunk %d — dropping sample "
                "(best-effort, does not affect the translation job)",
                job_id,
                done_chunk.index,
                exc_info=True,
            )

    def _translate_with_retry(
        self,
        chunk: Chunk,
        system: str,
        config: JobConfig,
        in_price: float,
        out_price: float,
        cache_price: float,
    ) -> tuple[TranslationUnit | None, str | None, float, bool, str | None]:
        """Attempt translation using the placeholder-based PRIMARY path, with
        up to _MAX_TAG_RETRIES retries on placeholder-sequence mismatch, then
        a deterministic FALLBACK (strip → translate plain → reinsert) if all
        primary attempts fail.

        PRIMARY (placeholders-in-text):
          - tokenize_tags(chunk.source_text) replaces every inline tag with an
            opaque numbered placeholder (see markup.tokenize_tags) BEFORE
            anything is sent to the provider — attributes (hrefs, classes,
            ids) never leave the orchestrator.
          - validate_placeholders(source_placeholder_text, translated_text,
            tag_registry) on the raw output: every id present exactly once,
            correctly paired/nested. Sibling reordering is accepted (flagged,
            not rejected — see markup.PlaceholderValidation).
          - validate_segments(source, translated_text): the "\\n\\n" segment
            count must match the source (writers map segments to document
            nodes positionally) — unaffected by placeholders vs raw tags,
            since neither carries "\\n\\n". A mismatched output is NEVER
            accepted: nothing can tell where the split or merge happened, so
            every node after it would receive another paragraph's text. A
            prose mismatch switches the remaining attempts to the indexed
            translations-array contract (one schema-pinned item per source
            paragraph); if no attempt aligns, the chunk ends FAILED
            (resumable) — without the strip/reinsert fallback call, unless
            some attempt also failed on placeholders.
          - Retry up to _MAX_TAG_RETRIES times (3 total attempts) on mismatch.
          - On acceptance, restore_tags() puts the real tags (with their
            original attributes) back before the text is persisted.

        FALLBACK (strip/reinsert deterministic path) — UNCHANGED safety net:
          - Applied only after all primary attempts fail.
          - strip(source) → translate plain text (fresh provider call) → reinsert(tags).
          - This path never uses placeholders: it operates on real tags via
            the original strip()/reinsert()/validate_tags() trio, exactly as
            before the placeholder rework.
          - validate_tags and validate_segments; if both pass → chunk DONE
            using fallback output.
          - If provider raises or validate_tags fails → return (None, None, total_cost, False).

        Returns:
            (TranslationUnit, translated_text, total_call_cost, passed_validation,
            validation_errors, attempt_errors) on success. passed_validation is True for the
            happy-path first-try match AND the strip/reinsert fallback success
            (both are full placeholder/tag + segment validation passes) —
            False for the wrong-script best-effort acceptance of a prose chunk
            (design decision #7: DONE does NOT imply validation passed) and False
            when both primary and fallback are exhausted (chunk FAILED —
            caller ignores the flag's semantic weight there since
            translated_text is None, but it is still threaded consistently).
            (None, None, total_call_cost, False, validation_errors,
            attempt_errors) if both primary and fallback fail.
            total_call_cost is the SUM of real usage costs from ALL calls made
            (including failed attempts and the fallback call).
            validation_errors (T4b amendment) is a JSON-serialized list of the
            validator issue messages collected across every failed/mismatched
            attempt — None whenever passed_validation ends up True (a clean
            pass discards prior transient mismatches from earlier attempts).
            attempt_errors is the same list kept regardless of the outcome —
            None only when the first attempt passed — so the calls spent on
            retries of a chunk that eventually passed stay explainable.
        """
        # PRIMARY: tokenize once up front. Real tags (with attributes) live
        # ONLY in tag_registry from this point on — the provider never sees
        # them; it sees numbered placeholders instead (see markup.tokenize_tags).
        source_placeholder_text, tag_registry = tokenize_tags(chunk.source_text)
        user_prompt = source_placeholder_text
        total_call_cost = 0.0
        # T4b: validator issue messages collected across every mismatched or
        # failed attempt (placeholder mismatch, segment mismatch, fallback
        # failure). Serialized to JSON only when the chunk ends up NOT passing
        # validation.
        validation_issues: list[str] = []

        # The best REJECTED translation, kept so a chunk that ends FAILED can
        # still show the person what the model produced (and let them accept
        # it). One that has the source's segment count beats one that does not;
        # among equals the latest wins. Stored on chunk.meta only on failure.
        chunk.meta.pop(REJECTED_CANDIDATE_KEY, None)
        best_rejected: dict | None = None

        def _remember_rejected(text: str) -> None:
            nonlocal best_rejected
            if not text.strip():
                return
            aligned = validate_segments(chunk.source_text, text)
            if best_rejected is None or aligned or not best_rejected["aligned"]:
                best_rejected = {"text": text, "aligned": aligned}

        def _keep_rejected() -> None:
            if best_rejected is not None:
                chunk.meta[REJECTED_CANDIDATE_KEY] = best_rejected

        # Segmented (SRT) contract: cue-batch chunks request the translations
        # ARRAY — cue boundaries as structured data, not blank-line convention
        # (models "correct" blank lines between unpunctuated speech-to-text
        # fragments; they fill a fixed-length array reliably). The user prompt
        # carries explicit [k] index markers over the PLACEHOLDER-ized text
        # (SrtChunker builds chunk.source_text as the "\n\n" join of the same
        # cue texts, so splitting the tokenized chunk on "\n\n" reproduces the
        # per-cue placeholder text without re-tokenizing each cue separately —
        # ids stay unique and consistent across the whole chunk). Validation
        # and checkpointing keep using the marker-free chunk.source_text.
        cue_batches = chunk.meta.get("cue_batches")
        segment_count = len(cue_batches) if cue_batches else None
        segment_unit = "subtitle segments"
        if segment_count is not None:
            placeholder_segments = source_placeholder_text.split("\n\n")
            if len(placeholder_segments) != segment_count:
                # Defensive fallback for the (already-broken-elsewhere) case
                # of a cue whose own text contains "\n\n" — falls back to
                # per-cue raw text so segmentation stays correct; those tags
                # then travel un-tokenized for this chunk only.
                placeholder_segments = [cb["text"] for cb in cue_batches]
            # A cue's own line breaks are display wrapping, not structure:
            # models answer a two-line cue with two array items, which on a
            # real film was 35 of 37 rejected attempts. The SrtWriter re-wraps
            # every cue to line_length, so sending each cue on one line loses
            # nothing.
            placeholder_segments = [
                " ".join(seg.split("\n")) for seg in placeholder_segments
            ]
            user_prompt = _indexed_segments(placeholder_segments)
            system = (
                f"{system}\n\n"
                + _SEGMENT_SYSTEM_INSTRUCTION.format(n=segment_count, unit=segment_unit)
            )
        # Passed as **kwargs so providers (and test fakes) that predate
        # segment_count keep working on the prose path.
        segment_kwargs = (
            {} if segment_count is None else {"segment_count": segment_count}
        )
        # Same **kwargs discipline for the per-job output cap: only jobs that
        # set one pass it, so providers and fakes that predate it keep working.
        if config.max_output_tokens is not None:
            segment_kwargs["max_output_tokens"] = config.max_output_tokens

        # Nav-label chunks always single-pass, regardless of quality_mode (D3):
        # short factual nav labels gain nothing from critique/revise, and the
        # orchestrator has no other per-chunk-kind branch — this is the ONLY one.
        is_nav_label = chunk.meta.get("kind") == "nav-label"

        # Last segment-ALIGNED attempt rejected only for its script — accepted
        # after the loop (prose only) if no compliant output arrives.
        best_effort: tuple[TranslationUnit, str] | None = None
        # A segment-MISMATCHED attempt is never kept: the writers map
        # segments to document nodes by position, and nothing can tell where
        # the split or merge happened, so every node after it would receive
        # another paragraph's text.
        segment_mismatched = False
        # Any attempt that failed the placeholder check: the strip/reinsert
        # fallback exists for exactly that, even after a segment mismatch.
        placeholder_failed = False

        # --- PRIMARY: tags-in-text attempts ---
        for attempt in range(_MAX_TAG_RETRIES + 1):  # 0, 1, 2
            try:
                if config.quality_mode == "reflective" and not is_nav_label:
                    unit, translated_text, call_cost = self._translate_reflective(
                        system=system,
                        user=user_prompt,
                        config=config,
                        in_price=in_price,
                        out_price=out_price,
                        cache_price=cache_price,
                        segment_count=segment_count,
                        segment_unit=segment_unit,
                    )
                    total_call_cost += call_cost
                else:
                    result = self._provider.translate(
                        system=system,
                        user=user_prompt,
                        model=config.model,
                        **segment_kwargs,
                    )
                    unit = result.unit
                    translated_text = result.unit.translation
                    total_call_cost += usage_cost(
                        result.usage, in_price, out_price, cache_price
                    )
            except (MalformedOutput, ProviderError) as exc:
                # The provider gave up on this attempt (after its own tiers/retries).
                # Treat it as a failed attempt: retry, or fall through to the
                # deterministic fallback after the last attempt. A single flaky
                # chunk must NOT crash the whole run — worst case the chunk ends
                # FAILED and the job PAUSED (resumable), never stranded RUNNING.
                # Cost fix: the provider's internal billed-but-failed calls carry
                # real usage on the exception — accrue it so the budget guard sees
                # the true spend of failed chunks (previously charged $0).
                total_call_cost += usage_cost(exc.usage, in_price, out_price, cache_price)
                validation_issues.append(f"attempt {attempt + 1}: provider error ({exc})")
                continue

            # Segmented contract: an aligned translations array becomes the
            # canonical "\n\n" join (validate_segments then passes by
            # construction); anything else keeps the legacy string so the
            # existing mismatch retry / best-effort flow applies.
            if segment_count is not None:
                translated_text = _segmented_text(unit, translated_text, segment_count)

            # Validate the placeholder SEQUENCE in the raw translation
            # (placeholders-in-text primary path) — multiset + pairing/nesting,
            # not a raw tag count (see markup.validate_placeholders).
            placeholder_result = validate_placeholders(
                source_placeholder_text, translated_text, tag_registry
            )
            if placeholder_result.valid:
                if placeholder_result.reordered:
                    # Legitimate — sibling word-order changes are allowed, not
                    # rejected (see markup.PlaceholderValidation). Logged only
                    # so a real run's translations are inspectable, never
                    # threaded into validation_issues (that would defeat the
                    # "flag, don't reject" decision by tainting passed_validation).
                    logger.info(
                        "Chunk %d attempt %d: placeholder sibling order differs "
                        "from source (translation-driven word order) — accepted",
                        chunk.index,
                        attempt + 1,
                    )
                if cue_batches and validate_segments(
                    chunk.source_text, translated_text
                ) and follows_source_lines(
                    chunk.source_text.split("\n\n"), translated_text.split("\n\n")
                ):
                    # Right count, wrong cues: the model rendered source LINE
                    # k as item k. Placing it would show every later cue's
                    # text under another cue's timing — reject it like a count
                    # mismatch and retry.
                    validation_issues.append(
                        f"attempt {attempt + 1}: cue shift (the translation "
                        "follows the source lines, not its cues)"
                    )
                    segment_mismatched = True
                    _remember_rejected(restore_tags(translated_text, tag_registry))
                    continue
                if validate_segments(chunk.source_text, translated_text):
                    # Structure can be perfect while the LANGUAGE is wrong: a
                    # real run shipped one chunk translated into Chinese
                    # because every check above reasons about shape only.
                    # Deterministic and local — no extra provider call.
                    foreign = detect_unexpected_script(
                        translated_text, config.target_lang
                    )
                    if foreign is None:
                        restored_text = restore_tags(translated_text, tag_registry)
                        return (
                            unit,
                            restored_text,
                            total_call_cost,
                            True,
                            None,
                            _attempt_errors(validation_issues),
                        )
                    validation_issues.append(
                        f"attempt {attempt + 1}: output is in {foreign} script, "
                        f"not {config.target_lang}"
                    )
                    best_effort = (unit, translated_text)
                    continue
                # Segment-count mismatch (model merged/split "\n\n" paragraphs,
                # which desynchronizes the writer's positional node mapping):
                # discard it and retry for a compliant one.
                src_segs = len(chunk.source_text.split("\n\n"))
                got_segs = len(translated_text.split("\n\n"))
                validation_issues.append(
                    f"attempt {attempt + 1}: segment count mismatch "
                    f"(expected {src_segs}, got {got_segs})"
                )
                segment_mismatched = True
                _remember_rejected(restore_tags(translated_text, tag_registry))
                if segment_count is None:
                    # Prose: a free-text retry tends to split the same
                    # paragraph again. Switch the remaining attempts to the
                    # indexed translations array (the SRT contract), whose
                    # schema pins exactly one item per source paragraph —
                    # same number of calls, alignment by construction.
                    paragraphs = source_placeholder_text.split("\n\n")
                    if len(paragraphs) == src_segs:
                        segment_count = src_segs
                        segment_unit = "paragraphs"
                        user_prompt = _indexed_segments(paragraphs)
                        system = (
                            f"{system}\n\n"
                            + _SEGMENT_SYSTEM_INSTRUCTION.format(
                                n=segment_count, unit=segment_unit
                            )
                        )
                        segment_kwargs["segment_count"] = segment_count
                continue

            # Placeholder mismatch — retry unless this was the last attempt.
            placeholder_failed = True
            _remember_rejected(
                salvage_placeholders(source_placeholder_text, translated_text, tag_registry)
            )
            validation_issues.append(
                f"attempt {attempt + 1}: placeholder mismatch "
                f"({'; '.join(placeholder_result.issues)})"
            )

        # All attempts exhausted with at least one placeholder-valid output.
        #
        # PROSE whose only defect was the output SCRIPT (segments aligned):
        # accept the last one, flagged passed_validation=False — every
        # paragraph still lands in its own node.
        #
        # Anything segment-mismatched (prose or SRT), and SRT in the wrong
        # script: end the chunk FAILED. A misaligned output cannot be placed —
        # the EpubWriter would shift every paragraph after the divergence, the
        # SrtWriter would desynchronize cue timing. FAILED surfaces in the CLI
        # skip summary and `resume` retries exactly these chunks. The
        # strip/reinsert fallback below exists for PLACEHOLDER failures and
        # would cost another call without fixing segmentation — skip it,
        # unless some attempt did fail on placeholders (the fallback checks
        # segments too, so it cannot reintroduce a misaligned reply).
        if best_effort is not None and not cue_batches:
            logger.warning(
                "Chunk %d: output script check failed after %d attempts — "
                "accepting best effort",
                chunk.index,
                _MAX_TAG_RETRIES + 1,
            )
            best_unit, best_text = best_effort
            return (
                best_unit,
                restore_tags(best_text, tag_registry),
                total_call_cost,
                False,
                json.dumps(validation_issues),
                json.dumps(validation_issues),
            )
        if best_effort is not None or (segment_mismatched and not placeholder_failed):
            logger.warning(
                "Chunk %d: no output aligned with the source %s after %d "
                "attempts — chunk FAILED (resume retries only failed chunks)",
                chunk.index,
                segment_unit,
                _MAX_TAG_RETRIES + 1,
            )
            issues = json.dumps(validation_issues)
            _keep_rejected()
            return None, None, total_call_cost, False, issues, issues

        # --- FALLBACK: strip → translate plain → reinsert ---
        # All primary (placeholders-in-text) attempts exhausted.
        # Apply the OLD deterministic path as a last resort — real tags,
        # no placeholders, unchanged from before the placeholder rework.
        try:
            plain_source, tags = strip(chunk.source_text)
            fallback_result = self._provider.translate(
                system=system,
                user=plain_source,
                model=config.model,
            )
            total_call_cost += usage_cost(
                fallback_result.usage, in_price, out_price, cache_price
            )
            fallback_unit = fallback_result.unit
            fallback_text = reinsert(fallback_unit.translation, tags, plain_source)
            if not validate_tags(chunk.source_text, fallback_text):
                validation_issues.append("fallback: tag count mismatch after strip/reinsert")
                # Its tags are unreliable: offer it as plain text.
                _remember_rejected(strip_all_tags(fallback_text))
            elif not validate_segments(chunk.source_text, fallback_text):
                _remember_rejected(fallback_text)
                # Same positional-mapping hazard as a primary reply.
                src_segs = len(chunk.source_text.split("\n\n"))
                got_segs = len(fallback_text.split("\n\n"))
                validation_issues.append(
                    "fallback: segment count mismatch "
                    f"(expected {src_segs}, got {got_segs})"
                )
            else:
                return (
                    fallback_unit,
                    fallback_text,
                    total_call_cost,
                    True,
                    None,
                    _attempt_errors(validation_issues),
                )
        except (MalformedOutput, ProviderError) as exc:
            # Provider failed during the fallback call — treat as total failure
            # (chunk FAILED, job PAUSED). Any OTHER exception (a real bug in
            # strip/reinsert, etc.) is intentionally NOT caught here so it surfaces
            # instead of being silently mislabeled as a tag failure.
            # Cost fix: accrue the billed-but-failed usage carried on the exception
            # so the fallback call's real cost is not dropped.
            total_call_cost += usage_cost(exc.usage, in_price, out_price, cache_price)
            validation_issues.append(f"fallback: provider error ({exc})")

        # Both primary and fallback failed.
        issues = json.dumps(validation_issues)
        _keep_rejected()
        return None, None, total_call_cost, False, issues, issues

    def _translate_reflective(
        self,
        system: str,
        user: str,
        config: JobConfig,
        in_price: float,
        out_price: float,
        cache_price: float,
        segment_count: int | None = None,
        segment_unit: str = "subtitle segments",
    ) -> tuple[TranslationUnit, str, float]:
        """Execute the translate → critique → revise loop.

        As of M2-0, the user prompt is the source text WITH inline tags (tags-in-text
        primary path). The REVISE step's output is returned as the translated_text;
        the caller validates tags against chunk.source_text.

        Each of the 3 provider calls accrues real usage; the total is returned
        as the third element so the orchestrator can add it to running_cost
        regardless of whether this reflective pass ultimately passed validation.

        Returns (final_unit, translated_text, total_cost) where:
          - final_unit: the REVISE step's TranslationUnit
          - translated_text: the REVISE step's translation (caller validates tags)
          - total_cost: sum of real usage costs for all 3 calls (draft+critique+revise)
        """
        total_cost = 0.0

        # Real token usage of the calls that have ALREADY succeeded in this
        # reflective sequence. If a later step (critique/revise) raises after an
        # earlier step was billed, the exception must carry this accrued usage so
        # the caller's `except (MalformedOutput, ProviderError)` handler accrues
        # the FULL spend — not just the single failing call's usage. Without
        # this, the draft (and critique) spend is discarded with the unwinding
        # local `total_cost`, undercounting running_cost and silently weakening
        # the budget guard (REL-003).
        accrued_usage = Usage()

        # Segmented (SRT) contract applies to the DRAFT and REVISE calls — the
        # calls whose output is a translation. The CRITIQUE call returns notes,
        # not a translation, so it keeps the plain single-string contract.
        segment_kwargs = (
            {} if segment_count is None else {"segment_count": segment_count}
        )
        # Same **kwargs discipline for the per-job output cap: only jobs that
        # set one pass it, so providers and fakes that predate it keep working.
        if config.max_output_tokens is not None:
            segment_kwargs["max_output_tokens"] = config.max_output_tokens

        try:
            # Step 1: Draft translation (user prompt has tags)
            draft_result = self._provider.translate(
                system=system, user=user, model=config.model, **segment_kwargs
            )
            accrued_usage = _add_usage(accrued_usage, draft_result.usage)
            total_cost += usage_cost(draft_result.usage, in_price, out_price, cache_price)
            draft_unit = draft_result.unit
            draft_text = draft_unit.translation

            # Step 2: Critique
            critique_prompt = (
                f"Source text:\n{user}\n\n"
                f"Draft translation:\n{draft_text}\n\n"
                "Please critique the draft translation above."
            )
            critique_result = self._provider.translate(
                system=_CRITIQUE_SYSTEM,
                user=critique_prompt,
                model=config.model,
            )
            accrued_usage = _add_usage(accrued_usage, critique_result.usage)
            total_cost += usage_cost(critique_result.usage, in_price, out_price, cache_price)
            critique_text = critique_result.unit.translation

            # Step 3: Revise
            revise_prompt = (
                f"Source text:\n{user}\n\n"
                f"Draft translation:\n{draft_text}\n\n"
                f"Critique:\n{critique_text}\n\n"
                "Please produce a revised translation."
            )
            revise_system = _REVISE_SYSTEM
            if segment_count is not None:
                revise_system = (
                    f"{_REVISE_SYSTEM}\n\n"
                    + _SEGMENT_SYSTEM_INSTRUCTION.format(n=segment_count, unit=segment_unit)
                )
            revised_result = self._provider.translate(
                system=revise_system,
                user=revise_prompt,
                model=config.model,
                **segment_kwargs,
            )
            accrued_usage = _add_usage(accrued_usage, revised_result.usage)
            total_cost += usage_cost(revised_result.usage, in_price, out_price, cache_price)
            revised_unit = revised_result.unit
        except (MalformedOutput, ProviderError) as exc:
            # Fold the already-billed usage of prior successful steps into the
            # exception's own usage so no reflective spend is lost as the local
            # frame unwinds. `exc.usage` already carries the failing call's real
            # billed-but-failed usage; adding `accrued_usage` makes it the true
            # total for the whole partial sequence. All calls use config.model,
            # so the caller's single (in_price, out_price) converts it correctly.
            exc.usage = _add_usage(exc.usage, accrued_usage)
            raise

        # Return the REVISE output directly; caller validates tags.
        return revised_unit, revised_unit.translation, total_cost
