"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";

export const APPEARANCE_STORAGE_KEY = "aidocs:appearance:v1";

export type ThemeColorScheme = "dark" | "light";
export type AppearanceMode = "dark" | "light" | "system";
export type FontSansId = "golos" | "manrope" | "ibm-plex" | "system";
export type FontDisplayId = "exo2" | "geologica" | "ibm-plex" | "match-sans";
export type FontMonoId = "jetbrains" | "system-mono";
export type RadiusPresetId = "sharp" | "default" | "soft";

export interface ThemeDefinition {
  id: string;
  name: string;
  description?: string;
  colorScheme: ThemeColorScheme;
  shellBg: string;
  canvasBg: string;
  surfaceBg: string;
  accent: string;
  isCustom?: boolean;
}

export interface AppearanceSettings {
  mode: AppearanceMode;
  activeThemeId: string;
  preferredDarkThemeId: string;
  preferredLightThemeId: string;
  customThemes: ThemeDefinition[];
  fontSans: FontSansId;
  fontDisplay: FontDisplayId;
  fontMono: FontMonoId;
  uiScale: number;
  radiusPreset: RadiusPresetId;
}

export const BUILTIN_THEMES: ReadonlyArray<ThemeDefinition> = [
  {
    id: "obsidian",
    name: "Obsidian Cockpit",
    description: "Глубокий инженерный тёмно-синий (по умолчанию)",
    colorScheme: "dark",
    shellBg: "#0b1120",
    canvasBg: "#0f172a",
    surfaceBg: "#1e293b",
    accent: "#38bdf8",
  },
  {
    id: "carbon-oled",
    name: "Carbon OLED",
    description: "Чистый угольно-чёрный в стиле Linear",
    colorScheme: "dark",
    shellBg: "#06070a",
    canvasBg: "#0b0d12",
    surfaceBg: "#151821",
    accent: "#60a5fa",
  },
  {
    id: "nord",
    name: "Nord Frost",
    description: "Спокойная скандинавская палитра для долгих смен",
    colorScheme: "dark",
    shellBg: "#242933",
    canvasBg: "#2e3440",
    surfaceBg: "#3b4252",
    accent: "#88c0d0",
  },
  {
    id: "catppuccin-mocha",
    name: "Catppuccin Mocha",
    description: "Мягкий пастельный тёмный графит",
    colorScheme: "dark",
    shellBg: "#11111b",
    canvasBg: "#1e1e2e",
    surfaceBg: "#313244",
    accent: "#89b4fa",
  },
  {
    id: "tokyo-night",
    name: "Tokyo Night",
    description: "Глубокий индиго IDE-классики",
    colorScheme: "dark",
    shellBg: "#16161e",
    canvasBg: "#1a1b26",
    surfaceBg: "#24283b",
    accent: "#7aa2f7",
  },
  {
    id: "gruvbox-dark",
    name: "Gruvbox Industrial",
    description: "Тёплый промышленный антрацит и янтарь",
    colorScheme: "dark",
    shellBg: "#1d2021",
    canvasBg: "#282828",
    surfaceBg: "#3c3836",
    accent: "#f59e0b",
  },
  {
    id: "daylight",
    name: "Daylight Clean",
    description: "Чистая белая тема с высокой читаемостью",
    colorScheme: "light",
    shellBg: "#eef2f6",
    canvasBg: "#f8fafc",
    surfaceBg: "#ffffff",
    accent: "#0284c7",
  },
  {
    id: "paper-warm",
    name: "Тёплый лист (ГОСТ)",
    description: "Мягкая чертёжная бумага без бликов",
    colorScheme: "light",
    shellBg: "#e8e2d5",
    canvasBg: "#f5f2ea",
    surfaceBg: "#fffdf8",
    accent: "#0369a1",
  },
  {
    id: "catppuccin-latte",
    name: "Catppuccin Latte",
    description: "Мягкий дневной студийный контраст",
    colorScheme: "light",
    shellBg: "#e6e9ef",
    canvasBg: "#eff1f5",
    surfaceBg: "#ffffff",
    accent: "#1e66f5",
  },
  {
    id: "shopfloor-contrast",
    name: "Контрастный цех",
    description: "Максимальная чёткость для яркого освещения",
    colorScheme: "light",
    shellBg: "#dde4ee",
    canvasBg: "#ffffff",
    surfaceBg: "#f4f7fb",
    accent: "#0369a1",
  },
];

export const FONT_SANS_OPTIONS: ReadonlyArray<{
  id: FontSansId;
  label: string;
  hint: string;
  stack: string;
}> = [
  {
    id: "golos",
    label: "Golos Text",
    hint: "Чёткая кириллица (по умолчанию)",
    stack:
      '"Golos Text", system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
  },
  {
    id: "manrope",
    label: "Manrope",
    hint: "Современный геометрический",
    stack:
      '"Manrope", "Golos Text", system-ui, -apple-system, sans-serif',
  },
  {
    id: "ibm-plex",
    label: "IBM Plex Sans",
    hint: "Технический инженерный",
    stack:
      '"IBM Plex Sans", "Golos Text", system-ui, -apple-system, sans-serif',
  },
  {
    id: "system",
    label: "Системный UI",
    hint: "Нативный шрифт ОС",
    stack:
      'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
  },
];

export const FONT_DISPLAY_OPTIONS: ReadonlyArray<{
  id: FontDisplayId;
  label: string;
  hint: string;
  stack: string | null;
}> = [
  {
    id: "exo2",
    label: "Exo 2",
    hint: "Техно-кокпит (по умолчанию)",
    stack: '"Exo 2", "Golos Text", system-ui, sans-serif',
  },
  {
    id: "geologica",
    label: "Geologica",
    hint: "Архитектурный строгий",
    stack: '"Geologica", "Golos Text", system-ui, sans-serif',
  },
  {
    id: "ibm-plex",
    label: "IBM Plex Sans",
    hint: "Инженерная классика",
    stack: '"IBM Plex Sans", "Golos Text", system-ui, sans-serif',
  },
  {
    id: "match-sans",
    label: "Единый",
    hint: "Как основной шрифт",
    stack: null,
  },
];

export const FONT_MONO_OPTIONS: ReadonlyArray<{
  id: FontMonoId;
  label: string;
  stack: string;
}> = [
  {
    id: "jetbrains",
    label: "JetBrains Mono",
    stack:
      '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
  },
  {
    id: "system-mono",
    label: "Системный моно",
    stack:
      'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace',
  },
];

export const UI_SCALE_PRESETS = [0.9, 0.95, 1, 1.05, 1.1, 1.15] as const;
export const UI_SCALE_MIN = 0.85;
export const UI_SCALE_MAX = 1.25;

export const RADIUS_PRESETS: ReadonlyArray<{
  id: RadiusPresetId;
  label: string;
  vars: Record<string, string>;
}> = [
  {
    id: "sharp",
    label: "Строгое",
    vars: {
      "--radius-sm": "0.125rem",
      "--radius-md": "0.25rem",
      "--radius-lg": "0.3125rem",
      "--radius-xl": "0.4375rem",
      "--radius-2xl": "0.625rem",
    },
  },
  {
    id: "default",
    label: "Стандарт",
    vars: {
      "--radius-sm": "0.25rem",
      "--radius-md": "0.375rem",
      "--radius-lg": "0.5rem",
      "--radius-xl": "0.75rem",
      "--radius-2xl": "1rem",
    },
  },
  {
    id: "soft",
    label: "Мягкое",
    vars: {
      "--radius-sm": "0.375rem",
      "--radius-md": "0.625rem",
      "--radius-lg": "0.75rem",
      "--radius-xl": "1rem",
      "--radius-2xl": "1.375rem",
    },
  },
];

export const ACCENT_SWATCHES = [
  { label: "Небесный", hex: "#0284c7" },
  { label: "Голубой", hex: "#38bdf8" },
  { label: "Кобальт", hex: "#2563eb" },
  { label: "Индиго", hex: "#6366f1" },
  { label: "Изумруд", hex: "#10b981" },
  { label: "Янтарь", hex: "#d97706" },
  { label: "Фиолетовый", hex: "#8b5cf6" },
  { label: "Кармин", hex: "#e11d48" },
] as const;

export const DEFAULT_APPEARANCE: AppearanceSettings = {
  mode: "dark",
  activeThemeId: "obsidian",
  preferredDarkThemeId: "obsidian",
  preferredLightThemeId: "daylight",
  customThemes: [],
  fontSans: "golos",
  fontDisplay: "exo2",
  fontMono: "jetbrains",
  uiScale: 1,
  radiusPreset: "default",
};

// ── Color helpers ─────────────────────────────────────────────────────────────

export function normalizeHex(raw: string, fallback: string): string {
  const cleaned = raw.trim().replace(/^#/, "");
  if (/^[0-9a-fA-F]{3}$/.test(cleaned)) {
    return `#${cleaned[0]}${cleaned[0]}${cleaned[1]}${cleaned[1]}${cleaned[2]}${cleaned[2]}`.toLowerCase();
  }
  if (/^[0-9a-fA-F]{6}$/.test(cleaned)) {
    return `#${cleaned}`.toLowerCase();
  }
  return fallback;
}

function hexToRgb(hex: string): [number, number, number] {
  const norm = normalizeHex(hex, "#0f172a").slice(1);
  return [
    parseInt(norm.slice(0, 2), 16),
    parseInt(norm.slice(2, 4), 16),
    parseInt(norm.slice(4, 6), 16),
  ];
}

function rgbToHex(r: number, g: number, b: number): string {
  const toByte = (v: number) =>
    Math.max(0, Math.min(255, Math.round(v)))
      .toString(16)
      .padStart(2, "0");
  return `#${toByte(r)}${toByte(g)}${toByte(b)}`;
}

export function mixHex(hexA: string, hexB: string, ratioB: number): string {
  const t = Math.max(0, Math.min(1, ratioB));
  const [r1, g1, b1] = hexToRgb(hexA);
  const [r2, g2, b2] = hexToRgb(hexB);
  return rgbToHex(r1 + (r2 - r1) * t, g1 + (g2 - g1) * t, b1 + (b2 - b1) * t);
}

function hexToRgba(hex: string, alpha: number): string {
  const [r, g, b] = hexToRgb(hex);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

export function clampUiScale(value: number): number {
  if (!Number.isFinite(value)) return 1;
  const clamped = Math.max(UI_SCALE_MIN, Math.min(UI_SCALE_MAX, value));
  return Math.round(clamped * 100) / 100;
}

// ── Managed CSS variable keys ─────────────────────────────────────────────────

const MANAGED_PALETTE_VARS = [
  "--color-slate-50",
  "--color-slate-100",
  "--color-slate-200",
  "--color-slate-300",
  "--color-slate-400",
  "--color-slate-500",
  "--color-slate-600",
  "--color-slate-700",
  "--color-slate-800",
  "--color-slate-900",
  "--color-slate-950",
  "--color-zinc-100",
  "--color-zinc-200",
  "--color-zinc-300",
  "--color-zinc-400",
  "--color-zinc-500",
  "--color-zinc-600",
  "--color-zinc-700",
  "--color-zinc-800",
  "--color-zinc-900",
  "--color-zinc-950",
  "--color-sky-50",
  "--color-sky-100",
  "--color-sky-200",
  "--color-sky-300",
  "--color-sky-400",
  "--color-sky-500",
  "--color-sky-600",
  "--color-sky-700",
  "--color-sky-800",
  "--color-sky-900",
  "--color-sky-950",
  "--color-blue-50",
  "--color-blue-100",
  "--color-blue-200",
  "--color-blue-300",
  "--color-blue-400",
  "--color-blue-500",
  "--color-blue-600",
  "--color-blue-700",
  "--color-blue-800",
  "--color-blue-900",
  "--color-blue-950",
] as const;

export function resolveActiveTheme(
  settings: AppearanceSettings,
  systemPrefersDark: boolean,
): ThemeDefinition {
  const all = [...BUILTIN_THEMES, ...settings.customThemes];
  const findById = (id: string) => all.find((t) => t.id === id);

  if (settings.mode === "system") {
    const targetId = systemPrefersDark
      ? settings.preferredDarkThemeId
      : settings.preferredLightThemeId;
    const found = findById(targetId);
    if (found) return found;
    return systemPrefersDark ? BUILTIN_THEMES[0]! : BUILTIN_THEMES[6]!;
  }

  const active = findById(settings.activeThemeId);
  if (active && active.colorScheme === settings.mode) return active;

  const preferred = findById(
    settings.mode === "dark"
      ? settings.preferredDarkThemeId
      : settings.preferredLightThemeId,
  );
  if (preferred) return preferred;
  return settings.mode === "dark" ? BUILTIN_THEMES[0]! : BUILTIN_THEMES[6]!;
}

export function computeAppearanceCssVars(
  settings: AppearanceSettings,
  systemPrefersDark = true,
): {
  resolvedTheme: ThemeDefinition;
  colorScheme: ThemeColorScheme;
  vars: Record<string, string>;
  clearPaletteOverrides: boolean;
} {
  const theme = resolveActiveTheme(settings, systemPrefersDark);
  const isLight = theme.colorScheme === "light";
  const shellBg = normalizeHex(theme.shellBg, isLight ? "#eef2f6" : "#0b1120");
  const canvasBg = normalizeHex(theme.canvasBg, isLight ? "#f8fafc" : "#0f172a");
  const surfaceBg = normalizeHex(theme.surfaceBg, isLight ? "#ffffff" : "#1e293b");
  const accent = normalizeHex(theme.accent, isLight ? "#0284c7" : "#38bdf8");

  const fontSansObj =
    FONT_SANS_OPTIONS.find((f) => f.id === settings.fontSans) ??
    FONT_SANS_OPTIONS[0]!;
  const fontDisplayObj =
    FONT_DISPLAY_OPTIONS.find((f) => f.id === settings.fontDisplay) ??
    FONT_DISPLAY_OPTIONS[0]!;
  const fontMonoObj =
    FONT_MONO_OPTIONS.find((f) => f.id === settings.fontMono) ??
    FONT_MONO_OPTIONS[0]!;
  const radiusObj =
    RADIUS_PRESETS.find((r) => r.id === settings.radiusPreset) ??
    RADIUS_PRESETS[1]!;

  const vars: Record<string, string> = {
    "--ui-scale": String(clampUiScale(settings.uiScale)),
    "--font-sans": fontSansObj.stack,
    "--default-font-family": fontSansObj.stack,
    "--font-display": fontDisplayObj.stack ?? fontSansObj.stack,
    "--font-mono": fontMonoObj.stack,
    "--default-mono-font-family": fontMonoObj.stack,
    "--shell-bg": shellBg,
    "--shell-elevated": surfaceBg,
    "--shell-popover": isLight ? surfaceBg : mixHex(shellBg, surfaceBg, 0.35),
    "--shell-border": isLight
      ? "rgba(15, 23, 42, 0.12)"
      : "rgba(148, 163, 184, 0.16)",
    "--shell-glow": `radial-gradient(120% 180px at 0% 0%, ${hexToRgba(accent, isLight ? 0.08 : 0.11)}, transparent)`,
    "--shell-glow-right": `radial-gradient(120% 180px at 100% 0%, ${hexToRgba(accent, isLight ? 0.06 : 0.09)}, transparent)`,
    "--shell-ink-strong": isLight ? "#0f172a" : "#ffffff",
    "--color-primary": accent,
    "--color-sidebar": shellBg,
    "--color-sidebar-hover": surfaceBg,
    ...radiusObj.vars,
  };

  if (theme.id === "obsidian") {
    return {
      resolvedTheme: theme,
      colorScheme: "dark",
      vars,
      clearPaletteOverrides: true,
    };
  }

  if (isLight) {
    const ink = "#0f172a";
    const slate950 = mixHex(shellBg, ink, 0.04);
    const slate900 = canvasBg;
    const slate800 = surfaceBg;
    const slate700 = mixHex(canvasBg, ink, 0.13);
    const slate600 = mixHex(canvasBg, ink, 0.24);
    const slate500 = mixHex(canvasBg, ink, 0.54);
    const slate400 = mixHex(canvasBg, ink, 0.70);
    const slate300 = mixHex(canvasBg, ink, 0.80);
    const slate200 = mixHex(canvasBg, ink, 0.89);
    const slate100 = mixHex(canvasBg, ink, 0.95);
    const slate50 = "#020617";

    // Saturated dark-enough accent shades for buttons with white text (>= 4.6:1 WCAG AA)
    // and readable text-sky-200 / text-sky-300 / text-sky-400 on tinted light pills.
    const accentDark = mixHex(accent, ink, 0.28);
    const accentDeep = mixHex(accent, ink, 0.48);
    const accentTint950 = mixHex(accent, "#ffffff", 0.88);
    const accentTint900 = mixHex(accent, "#ffffff", 0.78);

    Object.assign(vars, {
      "--color-slate-950": slate950,
      "--color-slate-900": slate900,
      "--color-slate-800": slate800,
      "--color-slate-700": slate700,
      "--color-slate-600": slate600,
      "--color-slate-500": slate500,
      "--color-slate-400": slate400,
      "--color-slate-300": slate300,
      "--color-slate-200": slate200,
      "--color-slate-100": slate100,
      "--color-slate-50": slate50,
      "--color-zinc-950": slate950,
      "--color-zinc-900": slate900,
      "--color-zinc-800": slate800,
      "--color-zinc-700": slate700,
      "--color-zinc-600": slate600,
      "--color-zinc-500": slate500,
      "--color-zinc-400": slate400,
      "--color-zinc-300": slate300,
      "--color-zinc-200": slate200,
      "--color-zinc-100": slate100,
      "--color-sky-50": "#f0f9ff",
      "--color-sky-100": "#e0f2fe",
      "--color-sky-200": accentDeep,
      "--color-sky-300": accentDeep,
      "--color-sky-400": accentDark,
      "--color-sky-500": accentDark,
      "--color-sky-600": accentDark,
      "--color-sky-700": accentDeep,
      "--color-sky-800": accentDeep,
      "--color-sky-900": accentTint900,
      "--color-sky-950": accentTint950,
      "--color-blue-50": "#eff6ff",
      "--color-blue-100": "#dbeafe",
      "--color-blue-200": accentDeep,
      "--color-blue-300": accentDeep,
      "--color-blue-400": accentDark,
      "--color-blue-500": accentDark,
      "--color-blue-600": accentDark,
      "--color-blue-700": accentDeep,
      "--color-blue-800": accentDeep,
      "--color-blue-900": accentTint900,
      "--color-blue-950": accentTint950,
    });
  } else {
    const slate950 = mixHex(shellBg, "#000000", 0.25);
    const slate900 = canvasBg;
    const slate800 = surfaceBg;
    const slate700 = mixHex(surfaceBg, "#ffffff", 0.11);
    const slate600 = mixHex(surfaceBg, "#ffffff", 0.22);
    const slate500 = mixHex(surfaceBg, "#ffffff", 0.42);
    const slate400 = mixHex(surfaceBg, "#ffffff", 0.64);
    const slate300 = mixHex(surfaceBg, "#ffffff", 0.80);
    const slate200 = mixHex(surfaceBg, "#ffffff", 0.90);
    const slate100 = mixHex(surfaceBg, "#ffffff", 0.96);

    Object.assign(vars, {
      "--color-slate-950": slate950,
      "--color-slate-900": slate900,
      "--color-slate-800": slate800,
      "--color-slate-700": slate700,
      "--color-slate-600": slate600,
      "--color-slate-500": slate500,
      "--color-slate-400": slate400,
      "--color-slate-300": slate300,
      "--color-slate-200": slate200,
      "--color-slate-100": slate100,
      "--color-slate-50": "#f8fafc",
      "--color-zinc-950": slate950,
      "--color-zinc-900": slate900,
      "--color-zinc-800": slate800,
      "--color-zinc-700": slate700,
      "--color-zinc-600": slate600,
      "--color-zinc-500": slate500,
      "--color-zinc-400": slate400,
      "--color-zinc-300": slate300,
      "--color-zinc-200": slate200,
      "--color-zinc-100": slate100,
      "--color-sky-200": mixHex(accent, "#ffffff", 0.55),
      "--color-sky-300": mixHex(accent, "#ffffff", 0.30),
      "--color-sky-400": accent,
      "--color-sky-500": accent,
      "--color-sky-600": mixHex(accent, "#000000", 0.16),
      "--color-sky-700": mixHex(accent, "#000000", 0.30),
      "--color-sky-900": mixHex(accent, "#000000", 0.65),
      "--color-sky-950": mixHex(accent, "#000000", 0.78),
      "--color-blue-200": mixHex(accent, "#ffffff", 0.55),
      "--color-blue-300": mixHex(accent, "#ffffff", 0.30),
      "--color-blue-400": accent,
      "--color-blue-500": accent,
      "--color-blue-600": mixHex(accent, "#000000", 0.18),
      "--color-blue-700": mixHex(accent, "#000000", 0.32),
      "--color-blue-900": mixHex(accent, "#000000", 0.65),
      "--color-blue-950": mixHex(accent, "#000000", 0.78),
    });
  }

  return {
    resolvedTheme: theme,
    colorScheme: theme.colorScheme,
    vars,
    clearPaletteOverrides: false,
  };
}

export function applyAppearanceToDocument(
  settings: AppearanceSettings,
  systemPrefersDark = true,
) {
  if (typeof document === "undefined") return;
  const { resolvedTheme, colorScheme, vars, clearPaletteOverrides } =
    computeAppearanceCssVars(settings, systemPrefersDark);
  const root = document.documentElement;
  root.setAttribute("data-theme", resolvedTheme.id);
  root.setAttribute("data-color-scheme", colorScheme);

  if (clearPaletteOverrides) {
    for (const key of MANAGED_PALETTE_VARS) {
      root.style.removeProperty(key);
    }
  }
  for (const [key, value] of Object.entries(vars)) {
    root.style.setProperty(key, value);
  }

  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) {
    meta.setAttribute("content", resolvedTheme.shellBg);
  }
}

function sanitizeCustomTheme(raw: unknown): ThemeDefinition | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const id = typeof obj.id === "string" && obj.id.trim() ? obj.id.trim() : null;
  const name =
    typeof obj.name === "string" && obj.name.trim()
      ? obj.name.trim().slice(0, 40)
      : null;
  const colorScheme: ThemeColorScheme =
    obj.colorScheme === "light" ? "light" : "dark";
  if (!id || !name) return null;
  const fallbackShell = colorScheme === "light" ? "#eef2f6" : "#0b1120";
  const fallbackCanvas = colorScheme === "light" ? "#f8fafc" : "#0f172a";
  const fallbackSurface = colorScheme === "light" ? "#ffffff" : "#1e293b";
  const fallbackAccent = colorScheme === "light" ? "#0284c7" : "#38bdf8";
  return {
    id,
    name,
    description:
      typeof obj.description === "string"
        ? obj.description.trim().slice(0, 80)
        : "Пользовательская тема",
    colorScheme,
    shellBg:
      typeof obj.shellBg === "string"
        ? normalizeHex(obj.shellBg, fallbackShell)
        : fallbackShell,
    canvasBg:
      typeof obj.canvasBg === "string"
        ? normalizeHex(obj.canvasBg, fallbackCanvas)
        : fallbackCanvas,
    surfaceBg:
      typeof obj.surfaceBg === "string"
        ? normalizeHex(obj.surfaceBg, fallbackSurface)
        : fallbackSurface,
    accent:
      typeof obj.accent === "string"
        ? normalizeHex(obj.accent, fallbackAccent)
        : fallbackAccent,
    isCustom: true,
  };
}

function parseStoredAppearance(raw: string | null): AppearanceSettings {
  if (!raw) return DEFAULT_APPEARANCE;
  try {
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    if (!parsed || typeof parsed !== "object") return DEFAULT_APPEARANCE;
    const mode: AppearanceMode =
      parsed.mode === "light" || parsed.mode === "system" || parsed.mode === "dark"
        ? parsed.mode
        : "dark";
    const customThemes = Array.isArray(parsed.customThemes)
      ? parsed.customThemes
          .map(sanitizeCustomTheme)
          .filter((x): x is ThemeDefinition => x !== null)
      : [];
    const fontSans: FontSansId = FONT_SANS_OPTIONS.some(
      (f) => f.id === parsed.fontSans,
    )
      ? (parsed.fontSans as FontSansId)
      : "golos";
    const fontDisplay: FontDisplayId = FONT_DISPLAY_OPTIONS.some(
      (f) => f.id === parsed.fontDisplay,
    )
      ? (parsed.fontDisplay as FontDisplayId)
      : "exo2";
    const fontMono: FontMonoId = FONT_MONO_OPTIONS.some(
      (f) => f.id === parsed.fontMono,
    )
      ? (parsed.fontMono as FontMonoId)
      : "jetbrains";
    const radiusPreset: RadiusPresetId = RADIUS_PRESETS.some(
      (r) => r.id === parsed.radiusPreset,
    )
      ? (parsed.radiusPreset as RadiusPresetId)
      : "default";

    return {
      mode,
      activeThemeId:
        typeof parsed.activeThemeId === "string"
          ? parsed.activeThemeId
          : DEFAULT_APPEARANCE.activeThemeId,
      preferredDarkThemeId:
        typeof parsed.preferredDarkThemeId === "string"
          ? parsed.preferredDarkThemeId
          : DEFAULT_APPEARANCE.preferredDarkThemeId,
      preferredLightThemeId:
        typeof parsed.preferredLightThemeId === "string"
          ? parsed.preferredLightThemeId
          : DEFAULT_APPEARANCE.preferredLightThemeId,
      customThemes,
      fontSans,
      fontDisplay,
      fontMono,
      uiScale:
        typeof parsed.uiScale === "number"
          ? clampUiScale(parsed.uiScale)
          : DEFAULT_APPEARANCE.uiScale,
      radiusPreset,
    };
  } catch {
    return DEFAULT_APPEARANCE;
  }
}

// ── Context & Provider ────────────────────────────────────────────────────────

export interface AppearanceContextValue {
  settings: AppearanceSettings;
  resolvedTheme: ThemeDefinition;
  colorScheme: ThemeColorScheme;
  allThemes: ThemeDefinition[];
  toggleColorScheme: () => void;
  setMode: (mode: AppearanceMode) => void;
  selectTheme: (themeId: string) => void;
  saveCustomTheme: (
    input: Omit<ThemeDefinition, "id" | "isCustom"> & { id?: string },
  ) => ThemeDefinition;
  deleteCustomTheme: (id: string) => void;
  importCustomThemeJson: (rawJson: string) => { ok: true; theme: ThemeDefinition } | { ok: false; error: string };
  exportThemeJson: (themeId: string) => string;
  updateTypography: (
    patch: Partial<
      Pick<
        AppearanceSettings,
        "fontSans" | "fontDisplay" | "fontMono" | "uiScale" | "radiusPreset"
      >
    >,
  ) => void;
  resetAppearance: () => void;
}

const FALLBACK_CONTEXT: AppearanceContextValue = {
  settings: DEFAULT_APPEARANCE,
  resolvedTheme: BUILTIN_THEMES[0]!,
  colorScheme: "dark",
  allThemes: [...BUILTIN_THEMES],
  toggleColorScheme: () => {},
  setMode: () => {},
  selectTheme: () => {},
  saveCustomTheme: (input) => ({
    ...input,
    id: input.id ?? "custom-fallback",
    isCustom: true,
  }),
  deleteCustomTheme: () => {},
  importCustomThemeJson: () => ({ ok: false, error: "Provider not mounted" }),
  exportThemeJson: () => "{}",
  updateTypography: () => {},
  resetAppearance: () => {},
};

const AppearanceContext = createContext<AppearanceContextValue>(FALLBACK_CONTEXT);

export function useAppearance(): AppearanceContextValue {
  return useContext(AppearanceContext);
}

export function AppearanceProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [settings, setSettings] = useState<AppearanceSettings>(DEFAULT_APPEARANCE);
  const [systemPrefersDark, setSystemPrefersDark] = useState(true);
  const [hydrated, setHydrated] = useState(false);

  useEffect(() => {
    try {
      const stored = localStorage.getItem(APPEARANCE_STORAGE_KEY);
      if (stored) {
        setSettings(parseStoredAppearance(stored));
      }
    } catch {
      // Storage unavailable — keep defaults.
    }
    if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      setSystemPrefersDark(mq.matches);
      const onChange = (e: MediaQueryListEvent) => setSystemPrefersDark(e.matches);
      mq.addEventListener("change", onChange);
      setHydrated(true);
      return () => mq.removeEventListener("change", onChange);
    }
    setHydrated(true);
  }, []);

  useEffect(() => {
    applyAppearanceToDocument(settings, systemPrefersDark);
    if (!hydrated) return;
    try {
      localStorage.setItem(APPEARANCE_STORAGE_KEY, JSON.stringify(settings));
    } catch {
      // Ignore storage write errors in restricted browsing modes.
    }
  }, [settings, systemPrefersDark, hydrated]);

  const allThemes = useMemo(
    () => [...BUILTIN_THEMES, ...settings.customThemes],
    [settings.customThemes],
  );

  const resolvedTheme = useMemo(
    () => resolveActiveTheme(settings, systemPrefersDark),
    [settings, systemPrefersDark],
  );

  const colorScheme = resolvedTheme.colorScheme;

  const toggleColorScheme = useCallback(() => {
    setSettings((prev) => {
      const current = resolveActiveTheme(prev, systemPrefersDark);
      const nextScheme: ThemeColorScheme =
        current.colorScheme === "dark" ? "light" : "dark";
      const nextThemeId =
        nextScheme === "dark"
          ? prev.preferredDarkThemeId
          : prev.preferredLightThemeId;
      return {
        ...prev,
        mode: nextScheme,
        activeThemeId: nextThemeId,
      };
    });
  }, [systemPrefersDark]);

  const setMode = useCallback((mode: AppearanceMode) => {
    setSettings((prev) => {
      if (mode === "system") {
        return { ...prev, mode: "system" };
      }
      const nextThemeId =
        mode === "dark" ? prev.preferredDarkThemeId : prev.preferredLightThemeId;
      return {
        ...prev,
        mode,
        activeThemeId: nextThemeId,
      };
    });
  }, []);

  const selectTheme = useCallback((themeId: string) => {
    setSettings((prev) => {
      const all = [...BUILTIN_THEMES, ...prev.customThemes];
      const found = all.find((t) => t.id === themeId);
      if (!found) return prev;
      return {
        ...prev,
        mode: found.colorScheme,
        activeThemeId: found.id,
        preferredDarkThemeId:
          found.colorScheme === "dark" ? found.id : prev.preferredDarkThemeId,
        preferredLightThemeId:
          found.colorScheme === "light" ? found.id : prev.preferredLightThemeId,
      };
    });
  }, []);

  const saveCustomTheme = useCallback(
    (input: Omit<ThemeDefinition, "id" | "isCustom"> & { id?: string }) => {
      const id =
        input.id && input.id.startsWith("custom-")
          ? input.id
          : `custom-${Date.now().toString(36)}`;
      const normalized = sanitizeCustomTheme({ ...input, id }) ?? {
        id,
        name: input.name.trim() || "Моя тема",
        description: input.description ?? "Пользовательская тема",
        colorScheme: input.colorScheme,
        shellBg: normalizeHex(input.shellBg, "#0b1120"),
        canvasBg: normalizeHex(input.canvasBg, "#0f172a"),
        surfaceBg: normalizeHex(input.surfaceBg, "#1e293b"),
        accent: normalizeHex(input.accent, "#38bdf8"),
        isCustom: true,
      };

      setSettings((prev) => {
        const rest = prev.customThemes.filter((t) => t.id !== normalized.id);
        return {
          ...prev,
          mode: normalized.colorScheme,
          activeThemeId: normalized.id,
          preferredDarkThemeId:
            normalized.colorScheme === "dark"
              ? normalized.id
              : prev.preferredDarkThemeId,
          preferredLightThemeId:
            normalized.colorScheme === "light"
              ? normalized.id
              : prev.preferredLightThemeId,
          customThemes: [...rest, normalized],
        };
      });
      return normalized;
    },
    [],
  );

  const deleteCustomTheme = useCallback((id: string) => {
    setSettings((prev) => {
      const nextCustom = prev.customThemes.filter((t) => t.id !== id);
      const nextDark =
        prev.preferredDarkThemeId === id ? "obsidian" : prev.preferredDarkThemeId;
      const nextLight =
        prev.preferredLightThemeId === id ? "daylight" : prev.preferredLightThemeId;
      const nextActive =
        prev.activeThemeId === id
          ? prev.mode === "light"
            ? nextLight
            : nextDark
          : prev.activeThemeId;
      return {
        ...prev,
        customThemes: nextCustom,
        preferredDarkThemeId: nextDark,
        preferredLightThemeId: nextLight,
        activeThemeId: nextActive,
      };
    });
  }, []);

  const importCustomThemeJson = useCallback(
    (
      rawJson: string,
    ): { ok: true; theme: ThemeDefinition } | { ok: false; error: string } => {
      try {
        const parsed = JSON.parse(rawJson) as Record<string, unknown>;
        const candidate = sanitizeCustomTheme({
          ...parsed,
          id: `custom-${Date.now().toString(36)}`,
        });
        if (!candidate) {
          return {
            ok: false,
            error: "Нужен JSON с полями name, colorScheme, shellBg, canvasBg, surfaceBg, accent.",
          };
        }
        const saved = saveCustomTheme(candidate);
        return { ok: true, theme: saved };
      } catch {
        return { ok: false, error: "Некорректный JSON-формат темы." };
      }
    },
    [saveCustomTheme],
  );

  const exportThemeJson = useCallback(
    (themeId: string): string => {
      const theme = allThemes.find((t) => t.id === themeId) ?? resolvedTheme;
      return JSON.stringify(
        {
          name: theme.name,
          description: theme.description ?? "",
          colorScheme: theme.colorScheme,
          shellBg: theme.shellBg,
          canvasBg: theme.canvasBg,
          surfaceBg: theme.surfaceBg,
          accent: theme.accent,
        },
        null,
        2,
      );
    },
    [allThemes, resolvedTheme],
  );

  const updateTypography = useCallback(
    (
      patch: Partial<
        Pick<
          AppearanceSettings,
          "fontSans" | "fontDisplay" | "fontMono" | "uiScale" | "radiusPreset"
        >
      >,
    ) => {
      setSettings((prev) => ({
        ...prev,
        ...patch,
        uiScale:
          patch.uiScale !== undefined
            ? clampUiScale(patch.uiScale)
            : prev.uiScale,
      }));
    },
    [],
  );

  const resetAppearance = useCallback(() => {
    setSettings((prev) => ({
      ...DEFAULT_APPEARANCE,
      customThemes: prev.customThemes,
    }));
  }, []);

  const value = useMemo<AppearanceContextValue>(
    () => ({
      settings,
      resolvedTheme,
      colorScheme,
      allThemes,
      toggleColorScheme,
      setMode,
      selectTheme,
      saveCustomTheme,
      deleteCustomTheme,
      importCustomThemeJson,
      exportThemeJson,
      updateTypography,
      resetAppearance,
    }),
    [
      settings,
      resolvedTheme,
      colorScheme,
      allThemes,
      toggleColorScheme,
      setMode,
      selectTheme,
      saveCustomTheme,
      deleteCustomTheme,
      importCustomThemeJson,
      exportThemeJson,
      updateTypography,
      resetAppearance,
    ],
  );

  return (
    <AppearanceContext.Provider value={value}>
      {children}
    </AppearanceContext.Provider>
  );
}
