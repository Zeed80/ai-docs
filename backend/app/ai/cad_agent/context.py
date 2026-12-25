"""Context window compaction and bounded image retention for CAD agent loop."""

from __future__ import annotations

from app.ai.schemas import ChatMessage, ImagePart, TextPart

_EVICTED_IMAGE_NOTE = (
    "[Изображение предыдущего шага скрыто из окна контекста; текстовая сводка сохранена]"
)


def count_images_in_messages(messages: list[ChatMessage]) -> int:
    return sum(len(msg.image_parts()) for msg in messages)


def compact_context(
    messages: list[ChatMessage],
    *,
    max_images: int = 3,
    compact_every: int = 15,
    step: int = 0,
    max_old_tool_chars: int = 600,
) -> list[ChatMessage]:
    """Return a compacted copy of ``messages`` keeping at most ``max_images`` newest images.

    Older ``ImagePart`` blocks are replaced with a short text placeholder while retaining
    the tool's textual summary. Every ``compact_every`` steps, verbose older tool payloads
    are truncated to keep context tokens bounded on long runs.
    """
    keep_images = max(1, int(max_images))
    # Locate all (msg_index, part_index) image slots in chronological order
    image_slots: list[tuple[int, int]] = []
    for mi, msg in enumerate(messages):
        if isinstance(msg.content, list):
            for pi, part in enumerate(msg.content):
                if isinstance(part, ImagePart):
                    image_slots.append((mi, pi))

    evict_slots: set[tuple[int, int]] = set()
    if len(image_slots) > keep_images:
        evict_slots = set(image_slots[:-keep_images])

    should_trim_text = step > 0 and compact_every > 0 and (step % compact_every == 0)
    recent_cutoff = max(0, len(messages) - 6)

    out: list[ChatMessage] = []
    for mi, msg in enumerate(messages):
        if isinstance(msg.content, list):
            new_parts: list[TextPart | ImagePart] = []
            replaced_any = False
            for pi, part in enumerate(msg.content):
                if (mi, pi) in evict_slots:
                    replaced_any = True
                    continue
                if (
                    should_trim_text
                    and mi < recent_cutoff
                    and msg.role == "tool"
                    and isinstance(part, TextPart)
                    and len(part.text) > max_old_tool_chars
                ):
                    new_parts.append(
                        TextPart(text=part.text[:max_old_tool_chars].rstrip() + "\n... [сжато]")
                    )
                else:
                    new_parts.append(part)
            if replaced_any:
                new_parts.append(TextPart(text=_EVICTED_IMAGE_NOTE))
            if not new_parts:
                new_parts = [TextPart(text="")]
            out.append(msg.model_copy(update={"content": new_parts}))
        elif (
            should_trim_text
            and mi < recent_cutoff
            and msg.role == "tool"
            and isinstance(msg.content, str)
            and len(msg.content) > max_old_tool_chars
        ):
            out.append(
                msg.model_copy(
                    update={"content": msg.content[:max_old_tool_chars].rstrip() + "\n... [сжато]"}
                )
            )
        else:
            out.append(msg)
    return out
