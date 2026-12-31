"""Agnes China ``agnes_cn_v1`` image and video protocol profile.

The profile owns every wire path. Provider Connection hosts therefore stay at
``https://api.agnes-ai.cn`` and never include ``/v1``. Paid create requests are
single-attempt: transport ambiguity is returned as ``unknown_submission`` so a
caller cannot accidentally hide a duplicate POST inside the adapter.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpx
from pydantic import JsonValue

from app.config import Settings, get_settings
from app.providers.egress import guarded_provider_transport
from app.providers.http_client import provider_http_client
from app.providers.submission_gate import submission_gate
from app.providers.transport_errors import (
    error_code_for_status as _error_code,
)
from app.providers.transport_errors import (
    retry_after_seconds as _retry_after_seconds,
)

AGNES_CN_PROFILE = "agnes_cn_v1"
AGNES_CN_HOST = "https://api.agnes-ai.cn"
AGNES_IMAGE_PATH = "/v1/images/generations"
AGNES_VIDEO_CREATE_PATH = "/v1/videos"
AGNES_VIDEO_BY_ID_PATH = "/agnesapi"
_ALLOWED_REFERENCE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
_MAX_REFERENCE_BYTES = 20 * 1024 * 1024
_AGNES_IMAGE_SIZE = "1K"
_AGNES_IMAGE_RATIO = "9:16"
_AGNES_IMAGE_WIDTH = 736
_AGNES_IMAGE_HEIGHT = 1312
_AGNES_VIDEO_NUM_FRAMES = 121
_AGNES_VIDEO_FRAME_RATE = 24
_AGNES_VIDEO_DURATION_SECONDS = 5
# A video_queue_full 503 refuses before creating a task, so retrying after a
# short wait is safe. It is the only 5xx that maps to the retryable rate limit.
_AGNES_VIDEO_QUEUE_RETRY_SECONDS = 15.0


def normalize_agnes_host(value: str) -> str:
    """Normalize a compatibility ``.../v1`` setting into a profile-independent host."""
    raw = value.strip().rstrip("/")
    if raw.endswith("/v1"):
        raw = raw[:-3]
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment:
        raise ValueError("Agnes host must be an HTTPS origin")
    if parsed.path not in {"", "/"}:
        raise ValueError("Agnes host must not contain a path")
    return f"https://{parsed.netloc}"


def _require_prompt(prompt: str) -> str:
    value = prompt.strip()
    if not value:
        raise ValueError("prompt must be non-empty")
    return value


def _reference_data_uri(*, data: bytes, mime_type: str) -> tuple[str, str]:
    mime = mime_type.strip().lower()
    if mime not in _ALLOWED_REFERENCE_MIMES:
        raise ValueError("canonical image MIME is not allowed")
    if not data or len(data) > _MAX_REFERENCE_BYTES:
        raise ValueError("canonical image byte size is invalid")
    fingerprint = hashlib.sha256(data).hexdigest()
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}", fingerprint


def _require_https_reference(value: str) -> str:
    reference = value.strip()
    parsed = urlsplit(reference)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("video reference must be a public HTTPS URL")
    return reference


def _validate_video_shape(*, num_frames: int, frame_rate: int) -> None:
    if num_frames != _AGNES_VIDEO_NUM_FRAMES:
        raise ValueError("Agnes Video V2.0 requires exactly 121 frames")
    if frame_rate != _AGNES_VIDEO_FRAME_RATE:
        raise ValueError("Agnes Video V2.0 requires exactly 24 fps")


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _image_result_url(data: dict[str, Any]) -> str | None:
    items = data.get("data")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None
    value = items[0].get("url")
    return str(value) if isinstance(value, str) and value else None


def _video_result_url(data: dict[str, Any]) -> str | None:
    """Migration parser until an account-verified China response fixture is frozen."""
    candidates: list[object] = [data.get("url"), data.get("video_url")]
    for key in ("data", "output", "metadata"):
        nested = data.get(key)
        if isinstance(nested, dict):
            candidates.extend((nested.get("url"), nested.get("video_url")))
        elif key == "output":
            candidates.append(nested)
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _video_submission_diagnostics(
    *,
    host: str,
    started: float,
    phase: Literal[
        "not_sent", "connection_failed", "outcome_unknown", "response_received", "accepted"
    ],
    key: str,
    wire: dict[str, Any],
    response: httpx.Response | None = None,
    network_error: str | None = None,
) -> Any:
    from app.providers.runtime import SubmissionDiagnostics

    # Only opaque diagnostic IDs may leave this boundary; the contract also
    # validates their shape when old stored diagnostics are read. Drop known
    # request values even when they happen to look like a valid opaque ID.
    def contains_private_value(value: str) -> bool:
        sensitive = [key]

        def collect(item: Any) -> None:
            if isinstance(item, str):
                sensitive.append(item)
            elif isinstance(item, list):
                for child in item:
                    collect(child)
            elif isinstance(item, dict):
                for child in item.values():
                    collect(child)

        collect({
            name: value for name, value in wire.items()
            if name not in {"model", "mode", "seconds", "size", "aspect_ratio", "n"}
        })
        return any(secret and secret in value for secret in sensitive)

    def header(name: str, limit: int) -> str | None:
        value = response.headers.get(name) if response is not None else None
        if (
            not isinstance(value, str)
            or not value
            or len(value) > limit
            or contains_private_value(value)
        ):
            return None
        return value

    response_type: Literal["json", "html", "text", "empty", "other"] | None = None
    if response is not None:
        content_type = response.headers.get("content-type", "").lower()
        response_type = (
            "empty"
            if not response.content
            else "json"
            if "json" in content_type
            else "html"
            if "html" in content_type
            else "text"
            if content_type.startswith("text/")
            else "other"
        )
    response_error_code: str | None = None
    response_error_message: str | None = None
    if response is not None:
        payload = _json_object(response)
        raw_code = payload.get("code")
        if isinstance(raw_code, str) and not contains_private_value(raw_code):
            response_error_code = raw_code[:64]
        raw_message = payload.get("message")
        if not isinstance(raw_message, str) and isinstance(payload.get("error"), dict):
            raw_message = payload["error"].get("message")
        if isinstance(raw_message, str) and not contains_private_value(raw_message):
            response_error_message = raw_message[:200]
    origin = urlsplit(host)
    hostname = origin.hostname or "invalid-host"
    authority = f"[{hostname}]" if ":" in hostname else hostname
    if origin.port is not None:
        authority += f":{origin.port}"
    return SubmissionDiagnostics(
        phase=phase,
        endpoint=f"{origin.scheme}://{authority}{AGNES_VIDEO_CREATE_PATH}",
        duration_ms=round((time.perf_counter() - started) * 1000, 3),
        http_status=response.status_code if response is not None else None,
        response_request_id=header("x-request-id", 200)
        or header("request-id", 200)
        or header("x-correlation-id", 200),
        edge_request_id=header("cf-ray", 200),
        response_server=header("server", 100),
        response_type=response_type,
        response_error_code=response_error_code,
        response_error_message=response_error_message,
        network_error=network_error,
    )


# ---------------------------------------------------------------------------
# Low-level transport and wire-body builders (single source of truth).
# The Compiler/Runtime use
# these, so there is exactly one wire contract and one HTTP send path.
# ---------------------------------------------------------------------------


async def _post_json(
    host: str,
    path: str,
    *,
    headers: dict[str, str],
    body: dict[str, object],
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.Response:
    async with provider_http_client(timeout=timeout, transport=transport) as client:
        return await client.post(f"{host}{path}", headers=headers, json=body)


async def _get_json(
    host: str,
    path: str,
    *,
    headers: dict[str, str],
    params: dict[str, str] | None,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.Response:
    async with provider_http_client(timeout=timeout, transport=transport) as client:
        return await client.get(f"{host}{path}", headers=headers, params=params)


def _build_image_body(
    model: str,
    *,
    prompt: str,
    size: str,
    ratio: str | None = None,
    canonical_image_bytes: bytes | None = None,
    canonical_image_mime: str = "image/png",
) -> tuple[dict[str, object], str, list[str]]:
    """Construct the Image 2.x request body and derive operation + fingerprints."""
    prompt_value = _require_prompt(prompt)
    size_value = size.strip()
    if not size_value:
        raise ValueError("size must be non-empty")
    extra_body: dict[str, object] = {"response_format": "url"}
    reference_fingerprints: list[str] = []
    if canonical_image_bytes is not None:
        data_uri, fingerprint = _reference_data_uri(
            data=canonical_image_bytes,
            mime_type=canonical_image_mime,
        )
        extra_body["image"] = [data_uri]
        reference_fingerprints.append(fingerprint)
    body: dict[str, object] = {
        "model": model,
        "prompt": prompt_value,
        "size": size_value,
        "extra_body": extra_body,
    }
    if ratio is not None:
        body["ratio"] = ratio
    operation = "image.i2i" if reference_fingerprints else "image.t2i"
    return body, operation, reference_fingerprints


def _build_video_body(
    model: str,
    *,
    prompt: str,
    image_url: str | None = None,
    image_bytes: bytes | None = None,
    image_mime: str = "image/png",
    num_frames: int = 121,
    frame_rate: int = 24,
    keyframe_urls: list[str] | None = None,
) -> tuple[dict[str, object], str, list[str], str]:
    """Construct the Video V2.0 request body and derive operation/transport."""
    prompt_value = _require_prompt(prompt)
    _validate_video_shape(num_frames=num_frames, frame_rate=frame_rate)
    if keyframe_urls is not None:
        raise ValueError("Agnes Video V2.0 product contract only supports first-frame I2V")
    if image_bytes is not None and image_url:
        raise ValueError("image_bytes cannot be combined with image_url/keyframe_urls")
    body: dict[str, object] = {
        "model": model,
        "prompt": prompt_value,
        "num_frames": num_frames,
        "frame_rate": frame_rate,
        "height": 1280,
        "width": 720,
    }
    operation = "video.i2v"
    reference_transport = "short_lived_https"
    references: list[str]
    if image_url is not None:
        references = [_require_https_reference(image_url)]
        body["image"] = references[0]
    elif image_bytes is not None:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        body["image"] = encoded
        references = [encoded]
        reference_transport = "base64_raw"
    else:
        raise ValueError("video I2V requires one first-frame reference")
    return body, operation, references, reference_transport


def _request_fingerprint(body: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# Stage B2: unified Compiler + Runtime (single wire owner).
# Compilers validate against the catalog manifest and reuse the same body
# builders owned by each Compiler; the Runtime sends CompiledRequest.wire_request
# verbatim through the low-level transport.
# ---------------------------------------------------------------------------


def _compiled_summary(
    *,
    operation: str,
    invoke_model_value: str,
    reference_artifact_ids: list[str],
    reference_fingerprints: list[str],
    schema_version: str,
) -> dict[str, object]:
    return {
        "operation": operation,
        "model": invoke_model_value,
        "reference_artifact_ids": reference_artifact_ids,
        "reference_fingerprints": reference_fingerprints,
        "request_schema_version": schema_version,
    }


class AgnesImageCompiler:
    """Validates an image intent against the catalog manifest and compiles the
    wire request with the protocol-owned body builder."""

    workbench_option_fields = frozenset({"size", "aspect_ratio"})

    reference_transport = "bytes"

    def reference_transport_for(self, model: Any) -> str:
        """Contract revisions accept URLs or embedded data URIs; deliver bytes.

        The Worker's stored-bytes delivery compiles to the data-URI branch
        (verified end-to-end), while public-URL callers use the URL branch.
        """

        return "bytes"

    def validate(self, intent: Any, model: Any) -> None:
        op = model.operations.get("image.generate")
        if op is None:
            raise ValueError("model does not support image.generate")
        if op.input_contracts:
            return
        constraints = op.output_constraints
        if (
            constraints.get("size") != _AGNES_IMAGE_SIZE
            or constraints.get("aspect_ratio") != _AGNES_IMAGE_RATIO
            or constraints.get("width") != _AGNES_IMAGE_WIDTH
            or constraints.get("height") != _AGNES_IMAGE_HEIGHT
        ):
            raise ValueError(
                "Agnes Image 2.1 Flash manifest is outside the verified product subset"
            )
        capabilities = set(op.capabilities)
        required = "image.t2i"
        if intent.single_reference_id() is not None:
            required = "image.i2i"
        if required not in capabilities:
            raise ValueError(f"model does not support {required}")
        if intent.single_reference_id() is not None:
            constraint = op.reference_constraints.get("reference_image")
            if constraint is None or constraint.max < 1:
                raise ValueError("model does not accept a reference_image")
        if intent.seed is not None:
            raise ValueError("Agnes image catalog revision cannot express seed")
        manifest_size = op.output_constraints.get("size")
        manifest_ratio = op.output_constraints.get("aspect_ratio")
        if (
            isinstance(manifest_size, str)
            and intent.size is not None
            and intent.size != manifest_size
        ):
            raise ValueError(
                f"image size {intent.size} does not match frozen manifest size {manifest_size}"
            )
        if (
            isinstance(manifest_ratio, str)
            and intent.aspect_ratio is not None
            and intent.aspect_ratio != manifest_ratio
        ):
            raise ValueError(
                f"image aspect ratio {intent.aspect_ratio} does not match frozen "
                f"manifest ratio {manifest_ratio}"
            )

    async def compile(
        self,
        intent: Any,
        model: Any,
        references: list[Any],
        *,
        invoke_model_value: str,
        policy: Any | None = None,
    ) -> Any:
        self.validate(intent, model)
        if model.operations["image.generate"].input_contracts:
            return self._compile_contract(
                intent,
                model,
                references,
                invoke_model_value=invoke_model_value,
                policy=policy,
            )
        image_references = [ref for ref in references if ref.role == "reference_image"]
        if len(image_references) > 1:
            raise ValueError(
                "UNSUPPORTED_BY_LEGACY_BRIDGE: image compiler accepts at most one reference_image"
            )
        ref_image = image_references[0] if image_references else None
        expected_reference_id = intent.single_reference_id()
        if expected_reference_id is None and ref_image is not None:
            raise ValueError("image compiler received an unexpected reference_image")
        if expected_reference_id is not None:
            if ref_image is None:
                raise ValueError("image intent reference_image was not resolved")
            if ref_image.artifact_id != expected_reference_id:
                raise ValueError("resolved reference_image does not match the image intent")
            if (
                intent.reference_fingerprint is not None
                and ref_image.fingerprint != intent.reference_fingerprint
            ):
                raise ValueError("resolved reference_image fingerprint does not match the intent")
            if intent.reference_mime is not None and ref_image.mime_type != intent.reference_mime:
                raise ValueError("resolved reference_image MIME does not match the intent")
        operation_manifest = model.operations["image.generate"]
        manifest_size = operation_manifest.output_constraints.get("size")
        manifest_ratio = operation_manifest.output_constraints.get("aspect_ratio")
        size = intent.size or (
            manifest_size if isinstance(manifest_size, str) else _AGNES_IMAGE_SIZE
        )
        ratio = intent.aspect_ratio or (manifest_ratio if isinstance(manifest_ratio, str) else None)
        body, operation, fingerprints = _build_image_body(
            invoke_model_value,
            prompt=intent.prompt,
            size=size,
            ratio=ratio,
            canonical_image_bytes=ref_image.content_bytes if ref_image is not None else None,
            canonical_image_mime=ref_image.mime_type if ref_image is not None else "image/png",
        )
        from app.providers.runtime import CompiledImageRequest

        artifact_ids = [str(ref_image.artifact_id)] if ref_image is not None else []
        fps = [ref_image.fingerprint] if ref_image is not None and ref_image.fingerprint else []
        summary = _compiled_summary(
            operation=operation,
            invoke_model_value=invoke_model_value,
            reference_artifact_ids=artifact_ids,
            reference_fingerprints=fps,
            schema_version=model.manifest_version,
        )
        summary.update({"size": size, "aspect_ratio": ratio})
        # Publish the effective-options envelope alongside the transformation list.
        # The provider adapter bridge adapter's fail-closed compiler-evidence check
        # (``adapters_v2._compiler_translation_evidence``) requires that
        # ``effective_common_options`` and ``translation_transformations`` appear
        # together; publishing only the latter made the canonical-generation
        # bridge reject the compile with "compiler translation evidence is
        # incomplete".  ``aspect_ratio``/``size`` are bounded audit strings.
        summary["effective_common_options"] = {
            "aspect_ratio": ratio if isinstance(ratio, str) else "9:16",
            "size": size,
        }
        summary["translation_transformations"] = (
            [
                {
                    "field": "size",
                    "from_value": None,
                    "to_value": size,
                    "reason": "frozen_manifest_native_size_tier",
                }
            ]
            if intent.size is None
            else []
        )
        return CompiledImageRequest(
            provider_type="agnes",
            protocol_profile=AGNES_CN_PROFILE,
            model_id=invoke_model_value,
            operation="image.generate",
            wire_request=cast(dict[str, JsonValue], body),
            request_schema_version=model.manifest_version,
            safe_request_summary=cast(dict[str, JsonValue], summary),
            reference_artifact_ids=[ref_image.artifact_id] if ref_image is not None else [],
            reference_fingerprints=fps,
        )

    def _compile_contract(
        self,
        intent: Any,
        model: Any,
        references: list[Any],
        *,
        invoke_model_value: str,
        policy: Any | None,
    ) -> Any:
        from app.providers.capability_resolver import CapabilityResolver, ReferenceMetadata
        from app.providers.runtime import CompiledImageRequest

        if policy is None:
            raise ValueError("Agnes image input contracts require an explicit product policy")
        selected_ids = intent.selected_reference_ids()
        if [ref.artifact_id for ref in references] != selected_ids or any(
            ref.role != "reference_image" for ref in references
        ):
            raise ValueError("resolved Agnes image references do not match creative intent")
        if len(references) == 1:
            single = references[0]
            if (
                intent.reference_fingerprint is not None
                and single.fingerprint != intent.reference_fingerprint
            ):
                raise ValueError("Agnes image fingerprint does not match creative intent")
            if intent.reference_mime is not None and single.mime_type != intent.reference_mime:
                raise ValueError("Agnes image MIME does not match creative intent")
        metadata = [
            ReferenceMetadata(
                artifact_id=ref.artifact_id,
                mime_type=ref.mime_type,
                byte_size=ref.byte_size,
                width=ref.width,
                height=ref.height,
            )
            for ref in references
        ]
        plan = CapabilityResolver().resolve(
            manifest=model,
            intent=intent,
            reference_metadata=metadata,
            policy=policy,
        )
        size = plan.effective_options.get("size")
        ratio = plan.effective_options.get("aspect_ratio")
        response_format = plan.effective_options.get("response_format")
        if not isinstance(size, str) or not isinstance(ratio, str):
            raise ValueError("Agnes image size and ratio must be declared by the manifest")
        if response_format != "url":
            raise ValueError("Agnes image product requires URL response format")
        image_values: list[str] = []
        fingerprints: list[str] = []
        for ref in references:
            if ref.content_url is not None:
                image_values.append(_require_https_reference(ref.content_url))
            elif ref.content_bytes is not None:
                data_uri, fingerprint = _reference_data_uri(
                    data=ref.content_bytes,
                    mime_type=ref.mime_type,
                )
                # Content-hash equality with the resolved fingerprint is
                # already enforced by the Worker before bytes reach any
                # compiler (storage SHA-256 verification). Re-checking it
                # here would couple the compiler to placeholder bytes used
                # by the read-only preview, whose digest can never match the
                # frozen media hash. The slot identity below always uses the
                # resolved reference fingerprint, never the byte digest.
                image_values.append(data_uri)
                if ref.fingerprint is None:
                    fingerprints.append(fingerprint)
            else:
                raise ValueError("Agnes image reference has no bytes or URL")
            if ref.fingerprint is not None:
                fingerprints.append(ref.fingerprint)
        body: dict[str, object] = {
            "model": invoke_model_value,
            "prompt": _require_prompt(intent.prompt),
            "size": size,
            "ratio": ratio,
            "extra_body": {"response_format": response_format},
        }
        if image_values:
            cast(dict[str, object], body["extra_body"])["image"] = image_values
        summary = _compiled_summary(
            operation="image.i2i" if image_values else "image.t2i",
            invoke_model_value=invoke_model_value,
            reference_artifact_ids=[str(ref.artifact_id) for ref in references],
            reference_fingerprints=fingerprints,
            schema_version=model.manifest_version,
        )
        summary["matched_contract"] = plan.matched_contract
        summary["effective_common_options"] = {"size": size, "aspect_ratio": ratio}
        summary["translation_transformations"] = []
        return CompiledImageRequest(
            provider_type="agnes",
            protocol_profile=AGNES_CN_PROFILE,
            model_id=invoke_model_value,
            operation="image.generate",
            wire_request=cast(dict[str, JsonValue], body),
            request_schema_version=model.manifest_version,
            safe_request_summary=cast(dict[str, JsonValue], summary),
            reference_artifact_ids=[ref.artifact_id for ref in references],
            reference_fingerprints=fingerprints,
        )


class AgnesVideoCompiler:
    """Validates a video intent against the catalog manifest and compiles the
    wire request (first-frame I2V) with the protocol-owned body builder."""

    workbench_option_fields = frozenset({"duration_seconds", "resolution", "aspect_ratio"})
    workbench_fixed_duration_seconds = _AGNES_VIDEO_DURATION_SECONDS

    reference_transport = "bytes"

    def reference_transport_for(self, model: Any) -> str:
        """Contract revisions take public HTTPS URLs; legacy takes raw bytes."""

        operation = model.operations.get("video.generate")
        if operation is not None and operation.input_contracts:
            return "public_url"
        return "bytes"

    def validate(self, intent: Any, model: Any) -> None:
        op = model.operations.get("video.generate")
        if op is None:
            raise ValueError("model does not support video.generate")
        if op.input_contracts:
            return
        constraints = op.output_constraints
        if (
            constraints.get("aspect_ratio") != "9:16"
            or constraints.get("num_frames") != {"allowed": [_AGNES_VIDEO_NUM_FRAMES]}
            or constraints.get("frame_rate") != {"allowed": [_AGNES_VIDEO_FRAME_RATE]}
            or constraints.get("height") != 1280
            or constraints.get("width") != 720
        ):
            raise ValueError("Agnes Video V2.0 manifest is outside the verified product subset")
        capabilities = set(op.capabilities)
        if not ("video.i2v" in capabilities or "video.i2v.first_frame" in capabilities):
            raise ValueError("model does not support video.i2v")
        first_refs = [ref for ref in intent.references if ref.role == "first_frame"]
        if not first_refs:
            raise ValueError("video.generate requires a first_frame reference")
        constraint = op.reference_constraints.get("first_frame")
        if constraint is None or constraint.max < 1:
            raise ValueError("model does not accept a first_frame reference")
        if len(first_refs) > constraint.max:
            raise ValueError("too many first_frame references")
        if len(first_refs) != 1:
            raise ValueError("Agnes Video V2.0 requires exactly one first_frame reference")
        output = intent.output
        if output.aspect_ratio not in {None, "9:16"}:
            raise ValueError("Agnes Video V2.0 catalog revision only supports 9:16")
        if output.resolution is not None or output.seed is not None:
            raise ValueError("Agnes Video V2.0 cannot express resolution or seed")
        if output.generate_audio not in {None, False}:
            raise ValueError("Agnes Video V2.0 compiler cannot request native audio")
        if output.duration_seconds not in {None, _AGNES_VIDEO_DURATION_SECONDS}:
            raise ValueError("Agnes Video V2.0 requires a 5 second product intent")

    async def compile(
        self,
        intent: Any,
        model: Any,
        references: list[Any],
        *,
        invoke_model_value: str,
        policy: Any | None = None,
    ) -> Any:
        self.validate(intent, model)
        if model.operations["video.generate"].input_contracts:
            return self._compile_contract(
                intent,
                model,
                references,
                invoke_model_value=invoke_model_value,
                policy=policy,
            )
        intent_first = next(ref for ref in intent.references if ref.role == "first_frame")
        resolved_first = [ref for ref in references if ref.role == "first_frame"]
        if len(resolved_first) != 1:
            raise ValueError("video intent first_frame was not resolved exactly once")
        first = resolved_first[0]
        if first.artifact_id != intent_first.artifact_id:
            raise ValueError("resolved first_frame does not match the video intent")
        duration_seconds = _AGNES_VIDEO_DURATION_SECONDS
        num_frames = _AGNES_VIDEO_NUM_FRAMES
        if first.content_bytes is not None:
            body, operation, _refs, _transport = _build_video_body(
                invoke_model_value,
                prompt=intent.prompt,
                image_bytes=first.content_bytes,
                image_mime=first.mime_type,
                num_frames=num_frames,
                frame_rate=_AGNES_VIDEO_FRAME_RATE,
            )
        elif first.content_url is not None:
            body, operation, _refs, _transport = _build_video_body(
                invoke_model_value,
                prompt=intent.prompt,
                image_url=first.content_url,
                num_frames=num_frames,
                frame_rate=_AGNES_VIDEO_FRAME_RATE,
            )
        else:
            raise ValueError("video first_frame reference has no bytes or URL")
        from app.providers.runtime import CompiledVideoRequest

        fps = [first.fingerprint] if first.fingerprint else []
        summary = _compiled_summary(
            operation=operation,
            invoke_model_value=invoke_model_value,
            reference_artifact_ids=[str(first.artifact_id)],
            reference_fingerprints=fps,
            schema_version=model.manifest_version,
        )
        summary.update(
            {
                "aspect_ratio": "9:16",
                "duration_seconds": duration_seconds,
                "num_frames": num_frames,
                "frame_rate": _AGNES_VIDEO_FRAME_RATE,
                "native_audio": False,
            }
        )
        return CompiledVideoRequest(
            provider_type="agnes",
            protocol_profile=AGNES_CN_PROFILE,
            model_id=invoke_model_value,
            operation="video.generate",
            wire_request=cast(dict[str, JsonValue], body),
            request_schema_version=model.manifest_version,
            safe_request_summary=cast(dict[str, JsonValue], summary),
            reference_artifact_ids=[first.artifact_id],
            reference_fingerprints=fps,
        )

    def _compile_contract(
        self,
        intent: Any,
        model: Any,
        references: list[Any],
        *,
        invoke_model_value: str,
        policy: Any | None,
    ) -> Any:
        from app.providers.capability_resolver import CapabilityResolver, ReferenceMetadata
        from app.providers.reference_roles import canonical_reference_role
        from app.providers.runtime import CompiledVideoRequest

        if policy is None:
            raise ValueError("Agnes video input contracts require an explicit product policy")
        selected = [
            (item.artifact_id, canonical_reference_role(str(item.role)))
            for item in intent.references
        ]
        delivered = [
            (item.artifact_id, canonical_reference_role(str(item.role))) for item in references
        ]
        if selected != delivered:
            raise ValueError("resolved Agnes video references do not match creative intent")
        metadata = [
            ReferenceMetadata(
                artifact_id=item.artifact_id,
                mime_type=item.mime_type,
                byte_size=item.byte_size,
                duration_seconds=item.duration_seconds,
                width=item.width,
                height=item.height,
            )
            for item in references
        ]
        plan = CapabilityResolver().resolve(
            manifest=model,
            intent=intent,
            reference_metadata=metadata,
            policy=policy,
        )
        roles = {role for _, role in delivered}
        frame_roles = {"first_frame", "last_frame"}
        reference_roles = {"reference_image", "reference_video", "reference_audio"}
        if roles & frame_roles and roles & reference_roles:
            raise ValueError("Agnes frame and multimodal references are mutually exclusive")
        mode = "keyframe" if roles & frame_roles else "reference" if roles else "text"
        options = plan.effective_options
        if set(options) - {"duration_seconds", "resolution", "aspect_ratio"}:
            raise ValueError("Agnes video manifest declares an unsupported wire option")
        duration = options.get("duration_seconds")
        resolution = options.get("resolution")
        ratio = options.get("aspect_ratio")
        if (
            not isinstance(duration, int)
            or not isinstance(resolution, str)
            or not isinstance(ratio, str)
        ):
            raise ValueError("Agnes video requires duration, resolution, and aspect ratio")
        body: dict[str, object] = {
            "model": invoke_model_value,
            "prompt": _require_prompt(intent.prompt),
            "mode": mode,
            "seconds": str(duration),
            "size": resolution,
            "aspect_ratio": ratio,
            "n": 1,
        }
        images: list[str] = []
        audios: list[str] = []
        videos: list[dict[str, str]] = []
        for item, (_, role) in zip(references, delivered, strict=True):
            if item.content_url is None:
                raise ValueError(f"Agnes {role} requires a public HTTPS URL")
            url = _require_https_reference(item.content_url)
            if role in frame_roles:
                body[role] = url
            elif role == "reference_image":
                images.append(url)
            elif role == "reference_audio":
                audios.append(url)
            elif role == "reference_video":
                videos.append({"url": url})
            else:
                raise ValueError(f"Agnes cannot compile reference role: {role}")
        if images:
            body["images"] = images
        if audios:
            body["audios"] = audios
        if videos:
            body["videos"] = videos
        fingerprints = [item.fingerprint for item in references if item.fingerprint]
        summary = _compiled_summary(
            operation="video.generate",
            invoke_model_value=invoke_model_value,
            reference_artifact_ids=[str(item.artifact_id) for item in references],
            reference_fingerprints=fingerprints,
            schema_version=model.manifest_version,
        )
        summary["matched_contract"] = plan.matched_contract
        summary["effective_common_options"] = options
        summary["translation_transformations"] = []
        return CompiledVideoRequest(
            provider_type="agnes",
            protocol_profile=AGNES_CN_PROFILE,
            model_id=invoke_model_value,
            operation="video.generate",
            wire_request=cast(dict[str, JsonValue], body),
            request_schema_version=model.manifest_version,
            safe_request_summary=cast(dict[str, JsonValue], summary),
            reference_artifact_ids=[item.artifact_id for item in references],
            reference_fingerprints=fingerprints,
        )


class AgnesRuntime:
    """Unified runtime. ``submit_*`` sends the compiled wire request verbatim;
    polling uses the sanitized resume token's query kind."""

    provider = "agnes"
    protocol_profile = AGNES_CN_PROFILE

    _VIDEO_REQUEST_TIMEOUT_S = 120.0

    def __init__(
        self,
        *,
        connection: Any | None = None,
        settings: Settings | None = None,
        host: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._transport = transport or guarded_provider_transport(settings=self._settings)
        self._host = normalize_agnes_host(host or self._settings.agnes_base_url)
        self._key = self._settings.agnes_api_key.strip()
        self._enabled = self._settings.agnes_enabled
        self._image_request_timeout_s = self._settings.agnes_image_request_timeout_seconds
        self._submission_limit = self._settings.agnes_max_concurrent_submissions

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
        }

    def _configured(self) -> bool:
        return bool(self._key and self._enabled)

    async def submit_image(self, request: Any) -> Any:
        from app.providers.runtime import (
            SubmissionResult,
            validate_compiled_submission,
        )

        validate_compiled_submission(
            request,
            provider_type=self.provider,
            protocol_profile=self.protocol_profile,
            operation="image.generate",
        )
        if not self._configured():
            raise RuntimeError("Agnes China connection is not configured")
        try:
            async with submission_gate("agnes", self._host, self._submission_limit):
                response = await _post_json(
                    self._host,
                    AGNES_IMAGE_PATH,
                    headers=self._headers(),
                    body=request.wire_request,
                    timeout=self._image_request_timeout_s,
                    transport=self._transport,
                )
        except httpx.TransportError as exc:
            return SubmissionResult(
                status="unknown_submission",
                error_code="PROVIDER_SUBMISSION_UNKNOWN",
                error=type(exc).__name__,
                request_fingerprint=_request_fingerprint(request.wire_request),
                request_summary=request.safe_request_summary,
            )
        data = _json_object(response)
        image_url = _image_result_url(data)
        if response.status_code >= 400 or not image_url:
            return SubmissionResult(
                status="failed",
                error_code=(
                    _error_code(response.status_code)
                    if response.status_code >= 400
                    else "PROVIDER_RESPONSE_INVALID"
                ),
                error=f"Agnes image request failed ({response.status_code})",
                retry_after_seconds=_retry_after_seconds(response),
                http_status=response.status_code,
                request_fingerprint=_request_fingerprint(request.wire_request),
                request_summary=request.safe_request_summary,
            )
        return SubmissionResult(
            status="succeeded",
            artifact_uri=image_url,
            request_fingerprint=_request_fingerprint(request.wire_request),
            request_summary=request.safe_request_summary,
        )

    async def submit_video(self, request: Any) -> Any:
        from app.providers.runtime import (
            ProviderResumeToken,
            SubmissionResult,
            validate_compiled_submission,
        )

        validate_compiled_submission(
            request,
            provider_type=self.provider,
            protocol_profile=self.protocol_profile,
            operation="video.generate",
        )
        started = time.perf_counter()
        if not self._configured():
            return SubmissionResult(
                status="failed",
                error_code="PROVIDER_NOT_CONFIGURED",
                error="Agnes connection is not configured; no HTTP request sent",
                submission_diagnostics=_video_submission_diagnostics(
                    host=self._host,
                    started=started,
                    phase="not_sent",
                    key=self._key,
                    wire=request.wire_request,
                ),
            )
        try:
            async with submission_gate("agnes", self._host, self._submission_limit):
                response = await _post_json(
                    self._host,
                    AGNES_VIDEO_CREATE_PATH,
                    headers=self._headers(),
                    body=request.wire_request,
                    timeout=self._VIDEO_REQUEST_TIMEOUT_S,
                    transport=self._transport,
                )
        except httpx.TransportError as exc:
            connection_failed = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
            return SubmissionResult(
                status="failed" if connection_failed else "unknown_submission",
                error_code="PROVIDER_CONNECTION_FAILED"
                if connection_failed
                else "PROVIDER_SUBMISSION_UNKNOWN",
                error=type(exc).__name__,
                request_fingerprint=_request_fingerprint(request.wire_request),
                request_summary=request.safe_request_summary,
                submission_diagnostics=_video_submission_diagnostics(
                    host=self._host,
                    started=started,
                    phase="connection_failed" if connection_failed else "outcome_unknown",
                    key=self._key,
                    wire=request.wire_request,
                    network_error=type(exc).__name__,
                ),
            )
        data = _json_object(response)
        video_id = data.get("video_id")
        task_id = data.get("task_id")
        video_id_value = str(video_id) if video_id is not None and str(video_id) else None
        task_id_value = str(task_id) if task_id is not None and str(task_id) else None
        # A task returned alongside 429 must be resumed, never created again.
        if video_id_value is None and task_id_value is None:
            diagnostics = _video_submission_diagnostics(
                host=self._host,
                started=started,
                phase="response_received",
                key=self._key,
                wire=request.wire_request,
                response=response,
            )
            # Agnes refuses with HTTP 503 code=video_queue_full before creating
            # a task. That is a retryable refusal, not a terminal create failure:
            # the caller requeues the same run after retry_after_seconds.
            queue_full = response.status_code == 503 and data.get("code") == "video_queue_full"
            return SubmissionResult(
                status="failed",
                error_code=(
                    "PROVIDER_RATE_LIMITED"
                    if queue_full
                    else _error_code(response.status_code)
                    if response.status_code >= 400
                    else "PROVIDER_RESPONSE_INVALID"
                ),
                error=f"Agnes video HTTP {response.status_code}; no task ID",
                retry_after_seconds=(
                    _AGNES_VIDEO_QUEUE_RETRY_SECONDS
                    if queue_full
                    else _retry_after_seconds(response)
                ),
                http_status=response.status_code,
                request_fingerprint=_request_fingerprint(request.wire_request),
                request_summary=request.safe_request_summary,
                submission_diagnostics=diagnostics,
            )
        remote_id = video_id_value or task_id_value
        assert remote_id is not None
        remote_secondary_id = task_id_value if video_id_value else None
        query_kind: str = "video_id" if video_id_value else "task_id"
        token = ProviderResumeToken(
            provider_type="agnes",
            protocol_profile=AGNES_CN_PROFILE,
            remote_task_id=remote_id,
            remote_secondary_id=remote_secondary_id,
            query_kind=query_kind,
            opaque_state={"model_name": request.model_id} if "mode" in request.wire_request else {},
        )
        return SubmissionResult(
            remote_task_id=remote_id,
            remote_secondary_id=remote_secondary_id,
            query_kind=query_kind,
            http_status=response.status_code,
            status=(
                "submitted"
                if str(data.get("status")).lower() in {"failed", "error", "cancelled", "canceled"}
                else str(data.get("status") or "queued")
            ),
            request_fingerprint=_request_fingerprint(request.wire_request),
            request_summary=request.safe_request_summary,
            resume_token=token,
            submission_diagnostics=_video_submission_diagnostics(
                host=self._host,
                started=started,
                phase="accepted",
                key=self._key,
                wire=request.wire_request,
                response=response,
            ),
        )

    async def poll_video(self, resume: Any) -> Any:
        from app.providers.runtime import PollResult

        if not self._configured():
            raise RuntimeError("Agnes China connection is not configured")
        query_kind = resume.query_kind
        if query_kind not in {"video_id", "task_id"}:
            raise ValueError("video poll query kind is required")
        if query_kind == "video_id":
            path = AGNES_VIDEO_BY_ID_PATH
            params = {"video_id": resume.remote_task_id}
            # 2.5 keyframe/reference tasks require the submitted model name.
            # Old tokens retain their exact historical query; never infer it
            # from a current default or reinterpret an existing remote task.
            model_name = resume.opaque_state.get("model_name")
            if model_name is not None:
                if not isinstance(model_name, str) or not model_name.strip():
                    raise ValueError("Agnes resume model name is invalid")
                params["model_name"] = model_name
        else:
            path = f"{AGNES_VIDEO_CREATE_PATH}/{resume.remote_task_id}"
            params = None
        try:
            response = await _get_json(
                self._host,
                path,
                headers=self._headers(),
                params=params,
                timeout=20.0,
                transport=self._transport,
            )
        except httpx.TransportError:
            return PollResult(
                status="running",
                error_code="PROVIDER_POLL_TRANSIENT",
            )
        data = _json_object(response)
        if response.status_code >= 400:
            if response.status_code == 429 or response.status_code >= 500:
                return PollResult(
                    status="running",
                    http_status=response.status_code,
                    error_code=(
                        "PROVIDER_RATE_LIMITED"
                        if response.status_code == 429
                        else "PROVIDER_POLL_TRANSIENT"
                    ),
                    retry_after_seconds=_retry_after_seconds(response),
                )
            return PollResult(
                status="failed",
                http_status=response.status_code,
                error_code=_error_code(response.status_code),
            )
        raw_status = str(data.get("status") or "unknown").lower()
        if raw_status in {"succeeded", "completed", "success", "done"}:
            status = "succeeded"
        elif raw_status in {"failed", "error", "cancelled"}:
            status = "failed" if raw_status != "cancelled" else "cancelled"
        elif raw_status in {"queued", "pending"}:
            status = "queued"
        else:
            status = "running"
        uri = _video_result_url(data)
        progress_value = data.get("progress", 0)
        try:
            progress = float(progress_value or 0)
        except (TypeError, ValueError):
            progress = 0.0
        if progress > 1:
            progress /= 100.0
        result = PollResult(status=status, progress=progress, artifact_uri=uri)
        if status == "failed":
            result = result.model_copy(update={"error_code": "PROVIDER_TASK_FAILED"})
        return result

    async def cancel_video(self, resume: Any) -> Any:
        from app.providers.runtime import CancelResult

        # No cancellation endpoint is implemented for this protocol. The
        # caller must keep observing the original task, including late output.
        return CancelResult(status="unsupported")

    async def fetch_cost(self, resume: Any) -> Any:
        from app.providers.runtime import CostResult

        return CostResult(
            amount=None,
            currency="USD",
            units=1.0,
            cost_status="not_reported",
        )


def _agnes_runtime_factory(
    *,
    connection: Any | None = None,
    settings: Settings | None = None,
    host: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AgnesRuntime:
    return AgnesRuntime(
        connection=connection,
        settings=settings,
        host=host,
        transport=transport,
    )


def _agnes_compiler_factory() -> tuple[AgnesImageCompiler, AgnesVideoCompiler]:
    return AgnesImageCompiler(), AgnesVideoCompiler()
