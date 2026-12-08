"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import clsx from "clsx";
import {
  Check,
  Copy,
  Download,
  Minus,
  Monitor,
  Moon,
  Palette,
  Plus,
  RotateCcw,
  Sun,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import {
  ACCENT_SWATCHES,
  BUILTIN_THEMES,
  FONT_DISPLAY_OPTIONS,
  FONT_MONO_OPTIONS,
  FONT_SANS_OPTIONS,
  RADIUS_PRESETS,
  UI_SCALE_MAX,
  UI_SCALE_MIN,
  UI_SCALE_PRESETS,
  type ThemeColorScheme,
  type ThemeDefinition,
  useAppearance,
} from "@/lib/appearance";

interface DraftCustomTheme {
  id?: string;
  name: string;
  colorScheme: ThemeColorScheme;
  shellBg: string;
  canvasBg: string;
  surfaceBg: string;
  accent: string;
}

function defaultDraftFromTheme(base: ThemeDefinition): DraftCustomTheme {
  return {
    name: base.isCustom ? base.name : `${base.name} (своя)`,
    id: base.isCustom ? base.id : undefined,
    colorScheme: base.colorScheme,
    shellBg: base.shellBg,
    canvasBg: base.canvasBg,
    surfaceBg: base.surfaceBg,
    accent: base.accent,
  };
}

function ThemeSwatchCard({
  theme,
  active,
  onSelect,
  onDelete,
  onDuplicate,
  compact = false,
}: {
  theme: ThemeDefinition;
  active: boolean;
  onSelect: () => void;
  onDelete?: () => void;
  onDuplicate?: () => void;
  compact?: boolean;
}) {
  return (
    <div
      className={clsx(
        "group relative flex items-center gap-2 rounded-lg border transition-all",
        compact ? "p-1.5" : "p-2.5",
        active
          ? "border-sky-400/70 bg-sky-500/12 ring-1 ring-inset ring-sky-400/35"
          : "border-slate-700/80 bg-slate-900/70 hover:border-slate-600 hover:bg-slate-800/80",
      )}
    >
      <button
        type="button"
        onClick={onSelect}
        aria-pressed={active}
        className="flex min-w-0 flex-1 items-center gap-2 text-left"
      >
        <span
          aria-hidden="true"
          className="relative flex h-7 w-7 shrink-0 overflow-hidden rounded-md border border-slate-600/70 shadow-sm"
          style={{ backgroundColor: theme.canvasBg }}
        >
          <span
            className="h-full w-2.5"
            style={{ backgroundColor: theme.shellBg }}
          />
          <span
            className="absolute bottom-1 right-1 h-2.5 w-2.5 rounded-full ring-1 ring-black/20"
            style={{ backgroundColor: theme.accent }}
          />
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-xs font-medium text-slate-100 leading-tight">
            {theme.name}
          </span>
          {!compact && theme.description && (
            <span className="mt-0.5 block truncate text-[11px] text-slate-400 leading-tight">
              {theme.description}
            </span>
          )}
          {compact && (
            <span className="mt-0.5 block text-[10px] text-slate-400 leading-tight">
              {theme.colorScheme === "light" ? "Светлая" : "Тёмная"}
            </span>
          )}
        </span>
        {active && (
          <Check
            className="h-3.5 w-3.5 shrink-0 text-sky-400"
            aria-hidden="true"
          />
        )}
      </button>
      {(onDuplicate || onDelete) && (
        <div className="flex shrink-0 items-center gap-0.5">
          {onDuplicate && (
            <button
              type="button"
              onClick={onDuplicate}
              aria-label={`Создать свою на основе «${theme.name}»`}
              title="Взять за основу"
              className="flex h-6 w-6 items-center justify-center rounded text-slate-400 hover:bg-slate-700 hover:text-slate-100"
            >
              <Copy className="h-3 w-3" aria-hidden="true" />
            </button>
          )}
          {onDelete && (
            <button
              type="button"
              onClick={onDelete}
              aria-label={`Удалить тему «${theme.name}»`}
              title="Удалить тему"
              className="flex h-6 w-6 items-center justify-center rounded text-slate-400 hover:bg-red-950/60 hover:text-red-300"
            >
              <Trash2 className="h-3 w-3" aria-hidden="true" />
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function CustomThemeEditor({
  initial,
  onSave,
  onCancel,
}: {
  initial: DraftCustomTheme;
  onSave: (draft: DraftCustomTheme) => void;
  onCancel: () => void;
}) {
  const [draft, setDraft] = useState<DraftCustomTheme>(initial);

  function switchScheme(next: ThemeColorScheme) {
    setDraft((prev) => {
      if (prev.colorScheme === next) return prev;
      return next === "light"
        ? {
            ...prev,
            colorScheme: "light",
            shellBg: "#eef2f6",
            canvasBg: "#f8fafc",
            surfaceBg: "#ffffff",
            accent: "#0284c7",
          }
        : {
            ...prev,
            colorScheme: "dark",
            shellBg: "#0b1120",
            canvasBg: "#0f172a",
            surfaceBg: "#1e293b",
            accent: "#38bdf8",
          };
    });
  }

  return (
    <div className="space-y-3 rounded-xl border border-slate-700/80 bg-slate-900/90 p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="font-display text-xs font-semibold text-slate-100">
          Конструктор своей темы
        </span>
        <button
          type="button"
          onClick={onCancel}
          aria-label="Закрыть конструктор темы"
          className="rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-slate-100"
        >
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>

      <div className="space-y-2">
        <input
          type="text"
          value={draft.name}
          onChange={(e) => setDraft({ ...draft, name: e.target.value })}
          placeholder="Название темы (например, ПТС Цех)"
          aria-label="Название кастомной темы"
          maxLength={40}
          className="w-full rounded-lg border border-slate-700 bg-slate-800 px-2.5 py-1.5 text-xs text-slate-100 placeholder-slate-400 outline-none focus:border-sky-500"
        />

        <div className="grid grid-cols-2 gap-1.5">
          {(["dark", "light"] as const).map((scheme) => (
            <button
              key={scheme}
              type="button"
              onClick={() => switchScheme(scheme)}
              className={clsx(
                "flex items-center justify-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors",
                draft.colorScheme === scheme
                  ? "border-sky-400/70 bg-sky-500/15 text-sky-200"
                  : "border-slate-700 bg-slate-800/70 text-slate-300 hover:bg-slate-800",
              )}
            >
              {scheme === "dark" ? (
                <Moon className="h-3.5 w-3.5" aria-hidden="true" />
              ) : (
                <Sun className="h-3.5 w-3.5" aria-hidden="true" />
              )}
              <span>{scheme === "dark" ? "Тёмная база" : "Светлая база"}</span>
            </button>
          ))}
        </div>

        <div className="grid grid-cols-2 gap-2">
          {(
            [
              ["shellBg", "Меню / панель"],
              ["canvasBg", "Рабочий фон"],
              ["surfaceBg", "Карточки"],
              ["accent", "Акцент"],
            ] as const
          ).map(([field, label]) => (
            <label
              key={field}
              className="flex items-center justify-between gap-2 rounded-lg border border-slate-700/80 bg-slate-800/70 px-2 py-1.5 text-[11px] text-slate-300"
            >
              <span className="truncate">{label}</span>
              <span className="flex items-center gap-1.5 shrink-0">
                <span className="font-mono text-[10px] text-slate-400">
                  {draft[field]}
                </span>
                <input
                  type="color"
                  value={draft[field]}
                  onChange={(e) =>
                    setDraft({ ...draft, [field]: e.target.value })
                  }
                  aria-label={`Цвет: ${label}`}
                  className="h-5 w-6 cursor-pointer rounded border-0 bg-transparent p-0"
                />
              </span>
            </label>
          ))}
        </div>

        <div className="flex items-center gap-1.5 pt-0.5">
          <span className="text-[11px] text-slate-400 shrink-0">Акценты:</span>
          <div className="flex flex-wrap items-center gap-1.5">
            {ACCENT_SWATCHES.map((sw) => (
              <button
                key={sw.hex}
                type="button"
                onClick={() => setDraft({ ...draft, accent: sw.hex })}
                aria-label={`Выбрать акцент ${sw.label}`}
                title={sw.label}
                className={clsx(
                  "h-5 w-5 rounded-full border transition-transform hover:scale-110",
                  draft.accent.toLowerCase() === sw.hex
                    ? "border-white ring-2 ring-sky-400"
                    : "border-slate-600",
                )}
                style={{ backgroundColor: sw.hex }}
              />
            ))}
          </div>
        </div>
      </div>

      <div className="flex items-center justify-end gap-2 pt-1">
        <button
          type="button"
          onClick={onCancel}
          className="rounded-lg border border-slate-700 px-2.5 py-1 text-xs text-slate-300 hover:bg-slate-800"
        >
          Отмена
        </button>
        <button
          type="button"
          onClick={() =>
            onSave({
              ...draft,
              name: draft.name.trim() || "Моя тема",
            })
          }
          className="rounded-lg bg-sky-600 px-3 py-1 text-xs font-medium text-white hover:bg-sky-500"
        >
          Сохранить и применить
        </button>
      </div>
    </div>
  );
}

// ── Top-bar Quick Switcher + Portal Appearance Popover ───────────────────────

export function AppearanceTopControls({
  collapsed = false,
  compact = false,
}: {
  collapsed?: boolean;
  compact?: boolean;
}) {
  const {
    settings,
    resolvedTheme,
    colorScheme,
    allThemes,
    toggleColorScheme,
    setMode,
    selectTheme,
    saveCustomTheme,
    deleteCustomTheme,
    updateTypography,
    resetAppearance,
  } = useAppearance();

  const [open, setOpen] = useState(false);
  const [creatingCustom, setCreatingCustom] = useState(false);
  const [coords, setCoords] = useState<{ top: number; left: number; width: number }>({
    top: 52,
    left: 12,
    width: 364,
  });
  const triggerRef = useRef<HTMLButtonElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;

    function recalc() {
      const btn = triggerRef.current;
      if (!btn) return;
      const rect = btn.getBoundingClientRect();
      const vw = window.innerWidth || 1280;
      const width = Math.min(368, vw - 16);
      const preferredLeft = rect.left + width <= vw - 8 ? rect.left : vw - width - 8;
      const left = Math.max(8, preferredLeft);
      const top = Math.min(rect.bottom + 8, Math.max(8, (window.innerHeight || 720) - 240));
      setCoords({ top, left, width });
    }

    recalc();
    function onPointerDown(e: MouseEvent) {
      const target = e.target as Node;
      if (
        popoverRef.current?.contains(target) ||
        triggerRef.current?.contains(target)
      ) {
        return;
      }
      setOpen(false);
      setCreatingCustom(false);
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setOpen(false);
        setCreatingCustom(false);
      }
    }
    window.addEventListener("resize", recalc);
    document.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("resize", recalc);
      document.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const btnSize = compact ? "h-8 w-8" : "h-7 w-7";
  const scalePct = Math.round(settings.uiScale * 100);

  return (
    <div
      className={clsx(
        "flex shrink-0 items-center",
        collapsed ? "flex-col gap-1.5" : "gap-1",
      )}
    >
      <button
        type="button"
        onClick={toggleColorScheme}
        aria-label={
          colorScheme === "dark"
            ? "Переключить на светлую тему"
            : "Переключить на тёмную тему"
        }
        title={
          colorScheme === "dark"
            ? "Включить светлую тему"
            : "Включить тёмную тему"
        }
        className={clsx(
          btnSize,
          "flex shrink-0 items-center justify-center rounded-lg border border-slate-800/90 bg-slate-900/80 text-slate-300 hover:border-slate-700 hover:bg-slate-800 hover:text-white transition-colors",
        )}
      >
        {colorScheme === "dark" ? (
          <Sun className="h-3.5 w-3.5 text-amber-400" aria-hidden="true" />
        ) : (
          <Moon className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
        )}
      </button>

      <button
        ref={triggerRef}
        type="button"
        onClick={() => {
          setOpen((v) => !v);
          setCreatingCustom(false);
        }}
        aria-label="Настройки темы, шрифта и масштаба"
        aria-haspopup="dialog"
        aria-expanded={open}
        title="Оформление: темы, шрифты, масштаб"
        className={clsx(
          btnSize,
          "flex shrink-0 items-center justify-center rounded-lg border transition-colors",
          open
            ? "border-sky-400/70 bg-sky-500/15 text-sky-300"
            : "border-slate-800/90 bg-slate-900/80 text-slate-300 hover:border-slate-700 hover:bg-slate-800 hover:text-white",
        )}
      >
        <Palette className="h-3.5 w-3.5" aria-hidden="true" />
      </button>

      {open &&
        typeof document !== "undefined" &&
        createPortal(
          <div
            ref={popoverRef}
            role="dialog"
            aria-label="Оформление интерфейса"
            style={{
              position: "fixed",
              top: coords.top,
              left: coords.left,
              width: coords.width,
              maxHeight: "min(640px, calc(100dvh - 24px))",
            }}
            className="z-50 flex flex-col overflow-hidden rounded-2xl border border-slate-700/90 bg-[var(--shell-popover)] shadow-2xl ring-1 ring-black/40"
          >
            {/* Header */}
            <div className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-800/90 px-3.5 py-2.5">
              <div className="min-w-0">
                <h2 className="font-display text-sm font-bold text-slate-100 leading-none">
                  Оформление и шрифты
                </h2>
                <p className="mt-1 truncate text-[11px] text-slate-400 leading-none">
                  {resolvedTheme.name} · {scalePct}%
                </p>
              </div>
              <div className="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  onClick={resetAppearance}
                  title="Сбросить настройки по умолчанию"
                  aria-label="Сбросить настройки оформления"
                  className="flex h-7 w-7 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
                >
                  <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setOpen(false);
                    setCreatingCustom(false);
                  }}
                  aria-label="Закрыть окно оформления"
                  className="flex h-7 w-7 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-800 hover:text-slate-100 transition-colors"
                >
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            </div>

            {/* Body */}
            <div className="shell-scroll flex-1 overflow-y-auto p-3.5 space-y-4">
              {/* Mode selector */}
              <div className="grid grid-cols-3 gap-1 rounded-xl border border-slate-800 bg-slate-900/90 p-1">
                {(
                  [
                    ["dark", "Тёмная", Moon],
                    ["light", "Светлая", Sun],
                    ["system", "Авто ОС", Monitor],
                  ] as const
                ).map(([modeId, label, IconComp]) => (
                  <button
                    key={modeId}
                    type="button"
                    onClick={() => setMode(modeId)}
                    aria-pressed={settings.mode === modeId}
                    className={clsx(
                      "flex items-center justify-center gap-1.5 rounded-lg py-1.5 text-xs font-medium transition-colors",
                      settings.mode === modeId
                        ? "bg-sky-500/20 text-sky-200 ring-1 ring-inset ring-sky-400/40"
                        : "text-slate-300 hover:bg-slate-800 hover:text-white",
                    )}
                  >
                    <IconComp className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{label}</span>
                  </button>
                ))}
              </div>

              {/* Theme presets + Custom themes */}
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-display text-[11px] font-semibold uppercase tracking-wider text-slate-300">
                    Цветовые темы
                  </span>
                  <button
                    type="button"
                    onClick={() => setCreatingCustom((v) => !v)}
                    className="inline-flex items-center gap-1 rounded-md border border-slate-700 bg-slate-900 px-2 py-0.5 text-[11px] font-medium text-sky-300 hover:border-sky-500/50 hover:bg-slate-800 transition-colors"
                  >
                    <Plus className="h-3 w-3" aria-hidden="true" />
                    <span>Своя тема</span>
                  </button>
                </div>

                {creatingCustom && (
                  <CustomThemeEditor
                    initial={defaultDraftFromTheme(resolvedTheme)}
                    onCancel={() => setCreatingCustom(false)}
                    onSave={(draft) => {
                      saveCustomTheme(draft);
                      setCreatingCustom(false);
                    }}
                  />
                )}

                <div className="grid grid-cols-2 gap-1.5">
                  {allThemes.map((theme) => (
                    <ThemeSwatchCard
                      key={theme.id}
                      theme={theme}
                      compact
                      active={resolvedTheme.id === theme.id}
                      onSelect={() => selectTheme(theme.id)}
                      onDelete={
                        theme.isCustom
                          ? () => deleteCustomTheme(theme.id)
                          : undefined
                      }
                    />
                  ))}
                </div>
              </div>

              {/* UI Scale */}
              <div className="space-y-2 border-t border-slate-800/80 pt-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-display text-[11px] font-semibold uppercase tracking-wider text-slate-300">
                    Масштаб интерфейса
                  </span>
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      onClick={() =>
                        updateTypography({
                          uiScale: Math.max(
                            UI_SCALE_MIN,
                            Math.round((settings.uiScale - 0.05) * 100) / 100,
                          ),
                        })
                      }
                      aria-label="Уменьшить масштаб"
                      className="flex h-6 w-6 items-center justify-center rounded border border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800"
                    >
                      <Minus className="h-3 w-3" aria-hidden="true" />
                    </button>
                    <span className="w-11 text-center font-mono text-xs font-semibold text-slate-100 tabular-nums">
                      {scalePct}%
                    </span>
                    <button
                      type="button"
                      onClick={() =>
                        updateTypography({
                          uiScale: Math.min(
                            UI_SCALE_MAX,
                            Math.round((settings.uiScale + 0.05) * 100) / 100,
                          ),
                        })
                      }
                      aria-label="Увеличить масштаб"
                      className="flex h-6 w-6 items-center justify-center rounded border border-slate-700 bg-slate-900 text-slate-200 hover:bg-slate-800"
                    >
                      <Plus className="h-3 w-3" aria-hidden="true" />
                    </button>
                  </div>
                </div>
                <div className="grid grid-cols-6 gap-1">
                  {UI_SCALE_PRESETS.map((sc) => {
                    const active = Math.abs(settings.uiScale - sc) < 0.005;
                    return (
                      <button
                        key={sc}
                        type="button"
                        onClick={() => updateTypography({ uiScale: sc })}
                        aria-pressed={active}
                        className={clsx(
                          "rounded-md border py-1 font-mono text-[10px] font-medium transition-colors tabular-nums",
                          active
                            ? "border-sky-400/70 bg-sky-500/20 text-sky-200"
                            : "border-slate-800 bg-slate-900/80 text-slate-300 hover:border-slate-700 hover:bg-slate-800",
                        )}
                      >
                        {Math.round(sc * 100)}%
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Typography */}
              <div className="space-y-2.5 border-t border-slate-800/80 pt-3">
                <span className="font-display block text-[11px] font-semibold uppercase tracking-wider text-slate-300">
                  Шрифты
                </span>

                <div className="space-y-1">
                  <span className="text-[11px] text-slate-400">Заголовки</span>
                  <div className="grid grid-cols-2 gap-1">
                    {FONT_DISPLAY_OPTIONS.map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        onClick={() =>
                          updateTypography({ fontDisplay: opt.id })
                        }
                        aria-pressed={settings.fontDisplay === opt.id}
                        className={clsx(
                          "rounded-lg border px-2 py-1.5 text-left text-xs font-medium transition-colors",
                          settings.fontDisplay === opt.id
                            ? "border-sky-400/70 bg-sky-500/20 text-sky-200"
                            : "border-slate-800 bg-slate-900/80 text-slate-300 hover:border-slate-700 hover:bg-slate-800",
                        )}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="space-y-1">
                  <span className="text-[11px] text-slate-400">
                    Основной текст
                  </span>
                  <div className="grid grid-cols-2 gap-1">
                    {FONT_SANS_OPTIONS.map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        onClick={() => updateTypography({ fontSans: opt.id })}
                        aria-pressed={settings.fontSans === opt.id}
                        className={clsx(
                          "rounded-lg border px-2 py-1.5 text-left text-xs font-medium transition-colors",
                          settings.fontSans === opt.id
                            ? "border-sky-400/70 bg-sky-500/20 text-sky-200"
                            : "border-slate-800 bg-slate-900/80 text-slate-300 hover:border-slate-700 hover:bg-slate-800",
                        )}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="space-y-1">
                  <span className="text-[11px] text-slate-400">
                    Скругление углов
                  </span>
                  <div className="grid grid-cols-3 gap-1">
                    {RADIUS_PRESETS.map((rp) => (
                      <button
                        key={rp.id}
                        type="button"
                        onClick={() =>
                          updateTypography({ radiusPreset: rp.id })
                        }
                        aria-pressed={settings.radiusPreset === rp.id}
                        className={clsx(
                          "rounded-lg border py-1.5 text-xs font-medium transition-colors",
                          settings.radiusPreset === rp.id
                            ? "border-sky-400/70 bg-sky-500/20 text-sky-200"
                            : "border-slate-800 bg-slate-900/80 text-slate-300 hover:border-slate-700 hover:bg-slate-800",
                        )}
                      >
                        {rp.label}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            </div>

            {/* Footer */}
            <div className="shrink-0 border-t border-slate-800/90 bg-slate-900/60 px-3.5 py-2">
              <Link
                href="/settings/interface"
                onClick={() => setOpen(false)}
                className="flex items-center justify-between text-xs font-medium text-sky-300 hover:text-sky-200"
              >
                <span>Все настройки, импорт и экспорт тем</span>
                <span aria-hidden="true">→</span>
              </Link>
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}

// ── Full Studio Card for /settings/interface ──────────────────────────────────

export function AppearanceStudioCard() {
  const {
    settings,
    resolvedTheme,
    allThemes,
    setMode,
    selectTheme,
    saveCustomTheme,
    deleteCustomTheme,
    importCustomThemeJson,
    exportThemeJson,
    updateTypography,
    resetAppearance,
  } = useAppearance();

  const [editorDraft, setEditorDraft] = useState<DraftCustomTheme | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [importText, setImportText] = useState("");
  const [statusMsg, setStatusMsg] = useState<string | null>(null);

  const darkThemes = allThemes.filter((t) => t.colorScheme === "dark");
  const lightThemes = allThemes.filter((t) => t.colorScheme === "light");
  const scalePct = Math.round(settings.uiScale * 100);

  async function handleExport() {
    const json = exportThemeJson(resolvedTheme.id);
    try {
      await navigator.clipboard.writeText(json);
      setStatusMsg(`JSON темы «${resolvedTheme.name}» скопирован в буфер обмена.`);
    } catch {
      setImportText(json);
      setImportOpen(true);
      setStatusMsg("Скопируйте JSON темы из поля ниже.");
    }
  }

  function handleImport() {
    const res = importCustomThemeJson(importText);
    if (res.ok) {
      setImportText("");
      setImportOpen(false);
      setStatusMsg(`Тема «${res.theme.name}» импортирована и активирована.`);
    } else {
      setStatusMsg(res.error);
    }
  }

  return (
    <section className="rounded-xl border border-slate-700/80 bg-slate-800/80 p-5 space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="font-display text-base font-bold text-slate-100">
            Темы, шрифты и масштаб интерфейса
          </h2>
          <p className="mt-1 text-xs text-slate-400">
            Настройте внешний вид под освещение, монитор и личные предпочтения.
            Изменения применяются мгновенно и сохраняются в браузере.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setEditorDraft(defaultDraftFromTheme(resolvedTheme))}
            className="inline-flex items-center gap-1.5 rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-sky-500 transition-colors"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Создать свою тему</span>
          </button>
          <button
            type="button"
            onClick={() => void handleExport()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-600 bg-slate-900/70 px-2.5 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 transition-colors"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Экспорт JSON</span>
          </button>
          <button
            type="button"
            onClick={() => setImportOpen((v) => !v)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-600 bg-slate-900/70 px-2.5 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 transition-colors"
          >
            <Upload className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Импорт JSON</span>
          </button>
          <button
            type="button"
            onClick={resetAppearance}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-600 bg-slate-900/70 px-2.5 py-1.5 text-xs font-medium text-slate-300 hover:bg-slate-700 transition-colors"
          >
            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Сбросить</span>
          </button>
        </div>
      </div>

      {statusMsg && (
        <div
          role="status"
          className="rounded-lg border border-sky-700/60 bg-sky-950/40 px-3 py-2 text-xs text-sky-200"
        >
          {statusMsg}
        </div>
      )}

      {editorDraft && (
        <CustomThemeEditor
          initial={editorDraft}
          onCancel={() => setEditorDraft(null)}
          onSave={(draft) => {
            const saved = saveCustomTheme(draft);
            setEditorDraft(null);
            setStatusMsg(`Тема «${saved.name}» сохранена и применена.`);
          }}
        />
      )}

      {importOpen && (
        <div className="space-y-2 rounded-xl border border-slate-700 bg-slate-900/80 p-3">
          <label className="block text-xs font-medium text-slate-200">
            Вставьте JSON темы (name, colorScheme, shellBg, canvasBg, surfaceBg, accent)
          </label>
          <textarea
            rows={5}
            value={importText}
            onChange={(e) => setImportText(e.target.value)}
            placeholder='{"name":"Корпоративная","colorScheme":"light","shellBg":"#eef2f6","canvasBg":"#f8fafc","surfaceBg":"#ffffff","accent":"#0284c7"}'
            className="w-full rounded-lg border border-slate-700 bg-slate-800 p-2 font-mono text-xs text-slate-100 outline-none focus:border-sky-500"
          />
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setImportOpen(false)}
              className="rounded-lg border border-slate-700 px-3 py-1 text-xs text-slate-300 hover:bg-slate-800"
            >
              Отмена
            </button>
            <button
              type="button"
              onClick={handleImport}
              className="rounded-lg bg-sky-600 px-3 py-1 text-xs font-medium text-white hover:bg-sky-500"
            >
              Импортировать
            </button>
          </div>
        </div>
      )}

      {/* Mode */}
      <div className="space-y-2">
        <div className="text-xs font-semibold uppercase tracking-wider text-slate-400">
          Режим темы
        </div>
        <div className="grid max-w-md grid-cols-3 gap-1.5 rounded-xl border border-slate-700/80 bg-slate-900/80 p-1">
          {(
            [
              ["dark", "Тёмная", Moon],
              ["light", "Светлая", Sun],
              ["system", "Как в системе", Monitor],
            ] as const
          ).map(([modeId, label, IconComp]) => (
            <button
              key={modeId}
              type="button"
              onClick={() => setMode(modeId)}
              aria-pressed={settings.mode === modeId}
              className={clsx(
                "flex items-center justify-center gap-1.5 rounded-lg px-2 py-2 text-xs font-medium transition-colors",
                settings.mode === modeId
                  ? "bg-sky-500/20 text-sky-200 ring-1 ring-inset ring-sky-400/40"
                  : "text-slate-300 hover:bg-slate-800 hover:text-white",
              )}
            >
              <IconComp className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{label}</span>
            </button>
          ))}
        </div>
      </div>

      {/* Built-in + Custom Theme Galleries */}
      <div className="grid gap-5 md:grid-cols-2">
        <div className="space-y-2">
          <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-slate-400">
            <Moon className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Тёмные темы ({darkThemes.length})</span>
          </div>
          <div className="space-y-1.5">
            {darkThemes.map((t) => (
              <ThemeSwatchCard
                key={t.id}
                theme={t}
                active={resolvedTheme.id === t.id}
                onSelect={() => selectTheme(t.id)}
                onDuplicate={() => setEditorDraft(defaultDraftFromTheme(t))}
                onDelete={
                  t.isCustom ? () => deleteCustomTheme(t.id) : undefined
                }
              />
            ))}
          </div>
        </div>

        <div className="space-y-2">
          <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-slate-400">
            <Sun className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Светлые темы ({lightThemes.length})</span>
          </div>
          <div className="space-y-1.5">
            {lightThemes.map((t) => (
              <ThemeSwatchCard
                key={t.id}
                theme={t}
                active={resolvedTheme.id === t.id}
                onSelect={() => selectTheme(t.id)}
                onDuplicate={() => setEditorDraft(defaultDraftFromTheme(t))}
                onDelete={
                  t.isCustom ? () => deleteCustomTheme(t.id) : undefined
                }
              />
            ))}
          </div>
        </div>
      </div>

      {/* Typography, Scale & Radius */}
      <div className="grid gap-5 border-t border-slate-700/80 pt-5 md:grid-cols-2">
        <div className="space-y-4">
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs">
              <span className="font-semibold uppercase tracking-wider text-slate-400">
                Масштаб интерфейса
              </span>
              <span className="font-mono font-semibold text-sky-300 tabular-nums">
                {scalePct}%
              </span>
            </div>
            <input
              type="range"
              min={UI_SCALE_MIN}
              max={UI_SCALE_MAX}
              step={0.05}
              value={settings.uiScale}
              onChange={(e) =>
                updateTypography({ uiScale: Number(e.target.value) })
              }
              aria-label="Ползунок масштаба интерфейса"
              className="w-full accent-sky-500"
            />
            <div className="flex flex-wrap gap-1.5">
              {UI_SCALE_PRESETS.map((sc) => (
                <button
                  key={sc}
                  type="button"
                  onClick={() => updateTypography({ uiScale: sc })}
                  className={clsx(
                    "rounded-md border px-2 py-1 font-mono text-[11px] tabular-nums transition-colors",
                    Math.abs(settings.uiScale - sc) < 0.005
                      ? "border-sky-400/70 bg-sky-500/20 text-sky-200"
                      : "border-slate-700 bg-slate-900/70 text-slate-300 hover:bg-slate-700",
                  )}
                >
                  {Math.round(sc * 100)}%
                </button>
              ))}
            </div>
          </div>

          <div className="space-y-2">
            <span className="block text-xs font-semibold uppercase tracking-wider text-slate-400">
              Скругление углов
            </span>
            <div className="grid grid-cols-3 gap-1.5">
              {RADIUS_PRESETS.map((rp) => (
                <button
                  key={rp.id}
                  type="button"
                  onClick={() => updateTypography({ radiusPreset: rp.id })}
                  className={clsx(
                    "rounded-lg border py-2 text-xs font-medium transition-colors",
                    settings.radiusPreset === rp.id
                      ? "border-sky-400/70 bg-sky-500/20 text-sky-200"
                      : "border-slate-700 bg-slate-900/70 text-slate-300 hover:bg-slate-700",
                  )}
                >
                  {rp.label}
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="space-y-3">
          <div className="space-y-1.5">
            <label
              htmlFor="appearance-font-display"
              className="block text-xs font-semibold uppercase tracking-wider text-slate-400"
            >
              Шрифт заголовков
            </label>
            <select
              id="appearance-font-display"
              value={settings.fontDisplay}
              onChange={(e) =>
                updateTypography({
                  fontDisplay: e.target.value as typeof settings.fontDisplay,
                })
              }
              className="w-full rounded-lg border border-slate-600 bg-slate-900 px-3 py-2 text-xs text-slate-100 outline-none focus:border-sky-500"
            >
              {FONT_DISPLAY_OPTIONS.map((opt) => (
                <option key={opt.id} value={opt.id}>
                  {opt.label} — {opt.hint}
                </option>
              ))}
            </select>
          </div>

          <div className="space-y-1.5">
            <label
              htmlFor="appearance-font-sans"
              className="block text-xs font-semibold uppercase tracking-wider text-slate-400"
            >
              Основной шрифт интерфейса
            </label>
            <select
              id="appearance-font-sans"
              value={settings.fontSans}
              onChange={(e) =>
                updateTypography({
                  fontSans: e.target.value as typeof settings.fontSans,
                })
              }
              className="w-full rounded-lg border border-slate-600 bg-slate-900 px-3 py-2 text-xs text-slate-100 outline-none focus:border-sky-500"
            >
              {FONT_SANS_OPTIONS.map((opt) => (
                <option key={opt.id} value={opt.id}>
                  {opt.label} — {opt.hint}
                </option>
              ))}
            </select>
          </div>

          <div className="space-y-1.5">
            <label
              htmlFor="appearance-font-mono"
              className="block text-xs font-semibold uppercase tracking-wider text-slate-400"
            >
              Моноширинный шрифт (ГОСТ, код, числа)
            </label>
            <select
              id="appearance-font-mono"
              value={settings.fontMono}
              onChange={(e) =>
                updateTypography({
                  fontMono: e.target.value as typeof settings.fontMono,
                })
              }
              className="w-full rounded-lg border border-slate-600 bg-slate-900 px-3 py-2 text-xs text-slate-100 outline-none focus:border-sky-500"
            >
              {FONT_MONO_OPTIONS.map((opt) => (
                <option key={opt.id} value={opt.id}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>
      </div>

      {/* Live Preview */}
      <div className="rounded-xl border border-slate-700/80 bg-slate-900/70 p-4 space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="font-display text-base font-bold text-slate-100">
            Образец: Техпроцесс ГОСТ 3.1118-82 · Корпус редуктора
          </h3>
          <span className="rounded-full bg-sky-500/15 px-2.5 py-0.5 font-mono text-[11px] font-medium text-sky-300">
            {BUILTIN_THEMES.length} встроенных + {settings.customThemes.length} своих тем
          </span>
        </div>
        <p className="text-sm text-slate-300 leading-relaxed">
          Счёт № СЧ-2026-0418 от ООО «Эвал-Сталь» проверен без расхождений.
          Допуск соосности Ø42H7 соблюдён на операции 015 Токарная с ЧПУ.
        </p>
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <code className="rounded border border-slate-700 bg-slate-800 px-2 py-0.5 text-xs text-slate-200">
            АБВГ.301411.004 · 125 400,00 ₽
          </code>
          <span className="rounded-md bg-sky-600 px-2.5 py-1 text-xs font-medium text-white">
            Утвердить
          </span>
        </div>
      </div>
    </section>
  );
}
