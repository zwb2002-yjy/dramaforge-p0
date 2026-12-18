"""Compose the existing creative compiler for project creation."""

from app.access.projects import InitialCreativeProfile
from app.director.creative_capabilities.creative_compiler import CreativeCapabilityCompiler
from app.director.creative_capabilities.freeze import serialize_compiled_creative_intent
from app.director.creative_capabilities.packs_library import GENRE_PROFILES, STYLE_PACKS
from app.shared.errors import ValidationAppError


def prepare_project_creative_profile(
    *, genre_key: str | None, style_key: str | None,
) -> InitialCreativeProfile | None:
    if genre_key is None and style_key is None:
        return None
    genre = next((item for item in GENRE_PROFILES if item.genre_key == genre_key), None)
    style = next((item for item in STYLE_PACKS if item.style_key == style_key), None)
    if genre_key is not None and genre is None:
        raise ValidationAppError("不支持的创作类型")
    if style_key is not None and style is None:
        raise ValidationAppError("不支持的画面风格")

    def freeze_strategy() -> dict[str, object]:
        return {
            "creative_capabilities": serialize_compiled_creative_intent(
                CreativeCapabilityCompiler().compile(genre=genre, style=style)
            ),
        }

    return InitialCreativeProfile(
        selected_genre=genre.genre_key if genre is not None else None,
        selected_style_ids=(style.style_key,) if style is not None else (),
        freeze_strategy=freeze_strategy,
    )
