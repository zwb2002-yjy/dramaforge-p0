"""Session-free implementation of the existing Director text capability port."""

from app.providers.capabilities import Capability
from app.providers.contracts.common import ExecutionContext, ProviderCreateResult
from app.providers.contracts.text import TextGenerateRequest
from app.providers.registry import ModelRegistry
from app.providers.router import CapabilityRouter
from app.shared.errors import ValidationAppError
from app.shared.text_binding import TextContextBudgetReceipt


class CapabilityTextModel:
    """Dispatch exactly the caller's resolved model; own no business transaction.

    The invocation service owns stable identity, persistence and retry decisions.
    Existing adapters retain protocol normalization, usage and error handling.
    """

    def __init__(self, registry: ModelRegistry, *, model_id: str) -> None:
        self._registry = registry
        self._model_id = model_id
        self._router = CapabilityRouter(registry=registry)

    def _require_bound_model(self, model_id: str) -> None:
        if model_id != self._model_id:
            raise ValidationAppError(
                "Selected text binding changed",
                details={"code": "DIRECTOR_AGENT_MODEL_STALE", "generation_submitted": False},
            )

    async def preflight_context(
        self, *, request: TextGenerateRequest, model_id: str,
    ) -> TextContextBudgetReceipt:
        self._require_bound_model(model_id)
        adapter = self._registry.get(self._model_id).adapter
        check = getattr(adapter, "preflight_context", None)
        if not callable(check):
            raise ValidationAppError("模型未提供可核验的窗口预检", details={
                "code": "DIRECTOR_TOKEN_COUNTER_UNVERIFIED", "generation_submitted": False,
            })
        return TextContextBudgetReceipt.model_validate(await check(request))

    async def generate(
        self, *, request: TextGenerateRequest, model_id: str, context: ExecutionContext,
    ) -> ProviderCreateResult:
        self._require_bound_model(model_id)
        return await self._router.create(
            capability=Capability.TEXT_GENERATE, request=request,
            model_id=self._model_id, context=context,
        )
