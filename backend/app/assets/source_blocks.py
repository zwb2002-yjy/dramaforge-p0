"""Private receipts from the original attempt's bounded local source processing."""

from __future__ import annotations

import hashlib
import json
import re
from asyncio import get_running_loop
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from uuid import UUID

from anyio import to_thread
from pydantic import TypeAdapter, ValidationError

from app.assets.source_processors import media, ocr, pdf
from app.assets.source_processors.contracts import (
    MAX_LOCATIONS,
    MAX_PDF_RASTER_PAGES,
    MAX_TEXT_CHARACTERS,
    BlockSpan,
    ParsedBlock,
    ParsedSource,
    SourceParseError,
)
from app.assets.source_processors.registry import detect_format, parse_source
from app.storage.minio_store import ObjectStore

BLOCK_SCHEMA_VERSION = 2
MAX_RECEIPT_BYTES = 32 * 1024 * 1024
_PARSED_BLOCK = TypeAdapter(ParsedBlock)


@dataclass(frozen=True)
class BlockSource:
    project_id: UUID | None
    revision_id: UUID
    attempt: int
    content_hash: str
    processor_profile_revision: str
    owner_id: UUID | None = None

    def __post_init__(self) -> None:
        if (self.project_id is None) == (self.owner_id is None):
            raise ValueError("Source processing needs exactly one storage scope")

    def object_key(self, span: BlockSpan, *, result_contract: str | None) -> str:
        namespace = f"{result_contract}/" if result_contract else ""
        scope = (
            f"projects/{self.project_id}" if self.project_id is not None
            else f"knowledge/{self.owner_id}"
        )
        return (
            f"{scope}/source-blocks/{self.content_hash}/"
            f"{self.revision_id}/{self.attempt}/{self.processor_profile_revision}/"
            f"{namespace}{span.unit}-{span.index:04d}.json"
        )


@dataclass(frozen=True)
class BlockReceipt:
    span: BlockSpan
    input_hash: str
    receipt_hash: str
    result: ParsedBlock

    def evidence(self) -> dict[str, object]:
        return {
            **asdict(self.span),
            "input_hash": self.input_hash,
            "receipt_hash": self.receipt_hash,
        }


def _json_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()


def _digest(value: object) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


async def _load(
    store: ObjectStore, *, key: str, span: BlockSpan, identity: dict[str, object],
) -> BlockReceipt | None:
    try:
        size = await store.get_size(object_key=key)
    except KeyError:
        return None
    if not 0 < size <= MAX_RECEIPT_BYTES:
        raise SourceParseError("source_block_receipt_invalid")
    raw = await store.get_range(object_key=key, offset=0, length=size)
    if len(raw) != size:
        raise SourceParseError("source_block_receipt_invalid")
    try:
        envelope = json.loads(raw)
        payload = envelope["payload"]
        digest = envelope["receipt_hash"]
        input_hash = payload["input_hash"]
        if (
            payload["identity"] != identity
            or not isinstance(input_hash, str)
            or re.fullmatch(r"[0-9a-f]{64}", input_hash) is None
            or digest != _digest(payload)
        ):
            raise ValueError("receipt does not match the source block")
        result = _PARSED_BLOCK.validate_python(payload["result"])
    except (KeyError, TypeError, ValueError, ValidationError):
        raise SourceParseError("source_block_receipt_invalid") from None
    return BlockReceipt(span, input_hash, digest, result)


async def _process_blocks(
    *,
    store: ObjectStore,
    source: BlockSource,
    spans: tuple[BlockSpan, ...],
    processor_identity: list[dict[str, object]],
    parse: Callable[[BlockSpan, int], tuple[str, ParsedBlock]],
    check_source: Callable[[], Awaitable[None]],
    block_deadline: float | None,
    max_new_blocks: int | None,
    result_contract: str | None = None,
    on_block: Callable[[dict[str, object]], None] | None,
) -> list[BlockReceipt] | None:
    receipts = []
    processed = 0
    characters = 0
    locations = 0
    raster_pages = 0
    clock = get_running_loop().time
    for span in spans:
        await check_source()
        key = source.object_key(span, result_contract=result_contract)
        identity = {
            "schema_version": BLOCK_SCHEMA_VERSION,
            "source_hash": source.content_hash,
            "revision_id": str(source.revision_id),
            **({"project_id": str(source.project_id)} if source.project_id is not None
               else {"owner_id": str(source.owner_id)}),
            "attempt": source.attempt,
            "processor_profile_revision": source.processor_profile_revision,
            "span": asdict(span),
            "processors": processor_identity,
        }
        receipt = await _load(store, key=key, span=span, identity=identity)
        encoded = None
        if receipt is None:
            if (max_new_blocks is not None and processed >= max_new_blocks) or (
                processed and block_deadline is not None and clock() >= block_deadline
            ):
                return None
            input_hash, result = await to_thread.run_sync(
                parse, span, MAX_PDF_RASTER_PAGES - raster_pages,
            )
            # The file or attempt can change while the native tool is running.
            await check_source()
            payload = {"identity": identity, "input_hash": input_hash, "result": asdict(result)}
            digest = _digest(payload)
            encoded = _json_bytes({"payload": payload, "receipt_hash": digest})
            if len(encoded) > MAX_RECEIPT_BYTES:
                raise SourceParseError("source_content_limit")
            receipt = BlockReceipt(span, input_hash, digest, result)
        raster_pages += receipt.result.counts.get("raster_pages", 0)
        if raster_pages > MAX_PDF_RASTER_PAGES:
            raise SourceParseError("source_pdf_raster_limit")
        characters += sum(len(fragment.text) for fragment in receipt.result.fragments)
        locations += len(receipt.result.fragments)
        if characters > MAX_TEXT_CHARACTERS or locations > MAX_LOCATIONS:
            raise SourceParseError("source_content_limit")
        if encoded is not None:
            await store.put_bytes(
                object_key=key, data=encoded,
                mime_type="application/vnd.dramaforge.source-block+json",
            )
            processed += 1
        receipts.append(receipt)
        if on_block is not None:
            on_block(receipt.evidence())
    return receipts


def _with_receipts(result: ParsedSource, receipts: list[BlockReceipt]) -> ParsedSource:
    return replace(
        result,
        processor_evidence={
            **result.processor_evidence,
            "blocks": [receipt.evidence() for receipt in receipts],
        },
    )


async def parse_pdf_with_blocks(
    original: Path,
    *,
    store: ObjectStore,
    source: BlockSource,
    check_source: Callable[[], Awaitable[None]],
    block_deadline: float | None,
    max_new_blocks: int | None,
    on_block: Callable[[dict[str, object]], None] | None = None,
) -> ParsedSource | None:
    page_spans = await to_thread.run_sync(pdf.page_spans, original)
    if not page_spans:
        raise SourceParseError("source_pdf_invalid")
    page_count = page_spans[-1][1]
    spans = tuple(
        BlockSpan(index, start, end, "pdf_pages")
        for index, (start, end) in enumerate(page_spans)
    )
    uses = [await to_thread.run_sync(pdf.pdftotext_use)]
    language = await to_thread.run_sync(pdf.optional_ocr_language)
    if language is not None:
        uses.append(await to_thread.run_sync(ocr.processor_use, language))

    def parse(span: BlockSpan, raster_budget: int) -> tuple[str, ParsedBlock]:
        part = pdf.parse_pdf_part(
            original, page_start=span.start, page_end=span.end, raster_budget=raster_budget,
        )
        if part.processors != tuple(uses):
            # A changing installation cannot publish under a different receipt identity.
            raise SourceParseError("source_block_receipt_invalid")
        return source.content_hash, ParsedBlock(
            part.fragments, part.processors, {
                "pages_with_text": part.pages_with_text,
                "pages_ocr": part.pages_ocr,
                "omitted_pages": part.omitted_pages,
                "raster_pages": part.raster_pages,
            },
        )

    receipts = await _process_blocks(
        store=store, source=source, spans=spans,
        processor_identity=[use.evidence() for use in uses],
        parse=parse, check_source=check_source,
        block_deadline=block_deadline, max_new_blocks=max_new_blocks,
        on_block=on_block,
    )
    if receipts is None:
        return None
    parts = [
        pdf.PdfPart(
            page_start=receipt.span.start,
            page_end=receipt.span.end,
            fragments=receipt.result.fragments,
            processors=receipt.result.processors,
            page_count=page_count,
            pages_with_text=receipt.result.counts["pages_with_text"],
            pages_ocr=receipt.result.counts["pages_ocr"],
            omitted_pages=receipt.result.counts["omitted_pages"],
            raster_pages=receipt.result.counts["raster_pages"],
        )
        for receipt in receipts
    ]
    return _with_receipts(pdf.merge_parts(parts, page_count), receipts)


async def parse_original(
    original: Path, *, filename: str, store: ObjectStore, source: BlockSource,
    check_source: Callable[[], Awaitable[None]], block_deadline: float | None = None,
    max_new_blocks: int | None = None,
    on_block: Callable[[dict[str, object]], None] | None = None,
) -> ParsedSource | None:
    with original.open("rb") as stream:
        format_kind = detect_format(filename, stream.read(12))
    if format_kind == "pdf":
        return await parse_pdf_with_blocks(
            original, store=store, source=source, check_source=check_source,
            block_deadline=block_deadline, max_new_blocks=max_new_blocks,
            on_block=on_block,
        )
    if format_kind in {"audio", "video"}:
        return await parse_media_with_blocks(
            original, extension=Path(filename).suffix.lower(), store=store, source=source,
            check_source=check_source, block_deadline=block_deadline, max_new_blocks=max_new_blocks,
            on_block=on_block,
        )
    data = await to_thread.run_sync(original.read_bytes)
    return await to_thread.run_sync(partial(parse_source, filename=filename, data=data))


async def parse_media_with_blocks(
    original: Path,
    *,
    extension: str,
    store: ObjectStore,
    source: BlockSource,
    check_source: Callable[[], Awaitable[None]],
    block_deadline: float | None,
    max_new_blocks: int | None,
    on_block: Callable[[dict[str, object]], None] | None = None,
) -> ParsedSource | None:
    plan = await to_thread.run_sync(partial(media.plan_media, original, extension=extension))

    def parse(span: BlockSpan, _raster_budget: int) -> tuple[str, ParsedBlock]:
        data = media.stage_media_block(original, plan, span)
        digest = hashlib.sha256(data).hexdigest()
        return digest, media.parse_media_block(data, plan, span)

    receipts = await _process_blocks(
        store=store, source=source, spans=plan.spans,
        processor_identity=[use.evidence() for use in plan.processors],
        parse=parse, check_source=check_source,
        block_deadline=block_deadline, max_new_blocks=max_new_blocks,
        result_contract=media.MEDIA_BLOCK_CONTRACT if plan.media.has_audio else None,
        on_block=on_block,
    )
    if receipts is None:
        return None
    result = media.merge_media_blocks(plan, [item.result for item in receipts])
    return _with_receipts(result, receipts)
