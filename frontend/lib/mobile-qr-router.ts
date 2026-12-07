/**
 * Universal QR / barcode router for the mobile shell.
 *
 * Recognizes:
 * - QR-login redeem links (/auth/qr-redeem?t=...)
 * - Same-origin or relative AI-DOCS links (shop-floor batch sheets, documents,
 *   invoices, equipment, tooling, work orders, approvals, etc.)
 * - Bare shop-floor batch tokens (BATCH-... or shop-floor:<token>)
 * - Any other barcode / article / part number -> global search (/search?q=...)
 */

import { scanQr } from "@/lib/native-bridge";

export interface QrRouteTarget {
  path: string;
  fullReload?: boolean;
  label: string;
}

export function resolveQrTarget(
  raw: string,
  currentOrigin?: string,
): QrRouteTarget | null {
  const value = raw.trim();
  if (!value) return null;

  // 1. Direct relative path inside AI-DOCS
  if (value.startsWith("/")) {
    return {
      path: value,
      fullReload: value.startsWith("/auth/qr-redeem"),
      label: "Открытие ссылки…",
    };
  }

  // 2. Prefixed shop-floor token (e.g. shop-floor:<token>)
  if (/^shop-floor:/i.test(value)) {
    const token = value.slice("shop-floor:".length).trim();
    if (token) {
      return {
        path: `/technology/shop-floor/${encodeURIComponent(token)}`,
        label: "Открытие паспорта партии…",
      };
    }
  }

  // 3. Full URL
  try {
    const u = new URL(value);
    const origin =
      currentOrigin ??
      (typeof window !== "undefined" ? window.location.origin : "");
    const rel = `${u.pathname}${u.search}${u.hash}`;

    if (u.pathname.startsWith("/auth/qr-redeem") && u.searchParams.get("t")) {
      return { path: rel, fullReload: true, label: "Выполнение входа по QR…" };
    }
    if (u.pathname.startsWith("/technology/shop-floor/")) {
      return { path: rel, label: "Открытие маршрутного листа партии…" };
    }
    if (origin && u.origin === origin && rel && rel !== "/") {
      return { path: rel, label: "Переход по QR-коду…" };
    }
  } catch {
    // Not a URL — fall through to batch/barcode matching
  }

  // 4. Bare shop-floor batch token (e.g. BATCH-2026-... or SF-...)
  if (/^(BATCH|SF)-[A-Za-z0-9_-]{4,}$/i.test(value)) {
    return {
      path: `/technology/shop-floor/${encodeURIComponent(value)}`,
      label: "Открытие паспорта партии…",
    };
  }

  // 5. Fallback: barcode / part number / article search
  return {
    path: `/search?q=${encodeURIComponent(value)}`,
    label: `Поиск «${value.slice(0, 32)}»…`,
  };
}

export async function scanAndRouteQr(router: {
  push: (href: string) => void;
}): Promise<QrRouteTarget | null> {
  const raw = await scanQr();
  if (!raw) return null;
  const target = resolveQrTarget(raw);
  if (!target) return null;
  if (target.fullReload && typeof window !== "undefined") {
    window.location.href = target.path;
  } else {
    router.push(target.path);
  }
  return target;
}
