import { getApiBaseUrl } from "@/lib/api-base";

const DEFAULT_LIST_KEYS = [
  "items",
  "orders",
  "projects",
  "materials",
  "data",
  "results",
  "entries",
  "rows",
  "setup",
] as const;

/**
 * Normalize an API list response into a typed array.
 * Handles bare arrays and common envelope objects without throwing on error shapes.
 */
export function unwrapList<T>(
  raw: unknown,
  candidateKeys: readonly string[] = DEFAULT_LIST_KEYS,
): T[] {
  if (Array.isArray(raw)) {
    return raw as T[];
  }
  if (raw && typeof raw === "object") {
    const obj = raw as Record<string, unknown>;
    for (const key of candidateKeys) {
      const value = obj[key];
      if (Array.isArray(value)) {
        return value as T[];
      }
    }
  }
  return [];
}

/**
 * Merge a plain object response over a fallback object, ignoring arrays and primitives.
 */
export function unwrapObject<T extends Record<string, unknown>>(
  raw: unknown,
  fallback: T,
): T {
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    return { ...fallback, ...(raw as Record<string, unknown>) } as T;
  }
  return fallback;
}

function extractErrorMessage(body: unknown, status: number): string {
  if (body && typeof body === "object") {
    const record = body as Record<string, unknown>;
    for (const field of ["detail", "message", "error"]) {
      const val = record[field];
      if (typeof val === "string" && val.trim()) {
        return val;
      }
    }
  }
  return `HTTP ${status}`;
}

/**
 * Fetch JSON from the backend API, throwing a descriptive Error on non-2xx responses.
 */
export async function fetchApiJson<T>(
  path: string,
  init?: RequestInit,
): Promise<T> {
  const url = /^https?:\/\//.test(path)
    ? path
    : `${getApiBaseUrl()}${path.startsWith("/") ? path : `/${path}`}`;
  const res = await fetch(url, {
    ...init,
    credentials: init?.credentials ?? "include",
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const text = await res.text();
      if (text.trim()) {
        try {
          const body = JSON.parse(text) as unknown;
          detail = extractErrorMessage(body, res.status);
        } catch {
          detail = `HTTP ${res.status}: ${text.trim()}`;
        }
      }
    } catch {
      detail = `HTTP ${res.status}`;
    }
    throw new Error(detail);
  }
  if (res.status === 204) {
    return undefined as T;
  }
  return (await res.json()) as T;
}
