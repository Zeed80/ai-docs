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
    pin_first_overview: bool = False,
    aggressive: bool = False,
) -> list[ChatMessage]:
    """Return a compacted copy of ``messages`` keeping at most ``max_images`` images.

    Older ``ImagePart`` blocks are replaced with a short text placeholder while retaining
    the tool's textual summary. When ``pin_first_overview=True`` and ``max_images >= 2``,
    the first ``sheet.overview`` image (or earliest image) is pinned alongside the newest
    ``max_images - 1`` images so the agent never loses global sheet orientation.
    When ``aggressive=True`` (used near the 256K context boundary on long 150-200 step runs),
    also trims old assistant/tool messages and folds middle history blocks while preserving
    valid ``assistant(tool_calls) -> tool`` pairing.
    """
    keep_images = max(1, int(max_images))
    # Locate all (msg_index, part_index) image slots in chronological order
    image_slots: list[tuple[int, int]] = []
    overview_slot: tuple[int, int] | None = None
    for mi, msg in enumerate(messages):
        if isinstance(msg.content, list):
            for pi, part in enumerate(msg.content):
                if isinstance(part, ImagePart):
                    slot = (mi, pi)
                    image_slots.append(slot)
                    if overview_slot is None and (msg.name == "sheet.overview" or mi <= 3):
                        overview_slot = slot

    evict_slots: set[tuple[int, int]] = set()
    if len(image_slots) > keep_images:
        if pin_first_overview and keep_images >= 2 and overview_slot is not None:
            others = [s for s in image_slots if s != overview_slot]
            keep_set = {overview_slot, *others[-(keep_images - 1) :]}
            evict_slots = {s for s in image_slots if s not in keep_set}
        else:
            evict_slots = set(image_slots[:-keep_images])

    should_trim_text = aggressive or (
        step > 0 and compact_every > 0 and (step % compact_every == 0)
    )
    recent_cutoff = max(0, len(messages) - (10 if aggressive else 6))
    eff_tool_chars = min(max_old_tool_chars, 260) if aggressive else max_old_tool_chars
    eff_assistant_chars = 300 if aggressive else 900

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
                    and msg.role in ("tool", "assistant")
                    and isinstance(part, TextPart)
                ):
                    lim = eff_tool_chars if msg.role == "tool" else eff_assistant_chars
                    if len(part.text) > lim:
                        new_parts.append(TextPart(text=part.text[:lim].rstrip() + "\n... [сжато]"))
                    else:
                        new_parts.append(part)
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
            and msg.role in ("tool", "assistant")
            and isinstance(msg.content, str)
        ):
            lim = eff_tool_chars if msg.role == "tool" else eff_assistant_chars
            if len(msg.content) > lim:
                out.append(
                    msg.model_copy(update={"content": msg.content[:lim].rstrip() + "\n... [сжато]"})
                )
            else:
                out.append(msg)
        else:
            out.append(msg)

    # D-R4b: When aggressive compaction is active on very long runs, fold middle turns
    # between the pinned head (system + turn-0 start packet/overview) and the recent tail
    # while never leaving an orphaned ``role=="tool"`` message at the tail boundary.
    if aggressive and len(out) > 32:
        head_end = min(4, len(out))
        while head_end < len(out) and out[head_end].role == "tool":
            head_end += 1
        tail_start = max(head_end, len(out) - 24)
        while tail_start < len(out) and out[tail_start].role == "tool":
            tail_start += 1
        if tail_start > head_end + 2:
            dropped = tail_start - head_end
            digest = ChatMessage(
                role="user",
                content=(
                    f"[История {dropped} промежуточных сообщений сжата для удержания окна "
                    "контекста; актуальное состояние — в реестрах workspace и последних шагах.]"
                ),
            )
            out = [*out[:head_end], digest, *out[tail_start:]]
    return out
