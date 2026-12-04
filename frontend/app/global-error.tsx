"use client";

import Link from "next/link";

export default function GlobalError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  const safeMessage =
    error?.message?.trim() ||
    "Произошёл критический сбой интерфейса. Попробуйте обновить экран.";

  return (
    <html lang="ru">
      <body className="bg-slate-900 text-slate-100 antialiased min-h-screen flex items-center justify-center p-4">
        <div className="w-full max-w-md rounded-xl border border-slate-700 bg-slate-800 p-6 shadow-lg">
          <h1 className="text-lg font-semibold text-slate-100">
            Не удалось отобразить раздел
          </h1>
          <p className="mt-2 break-words text-sm text-slate-300">
            {safeMessage}
          </p>
          {error?.digest && (
            <p className="mt-2 text-xs font-mono text-slate-400">
              Код: {error.digest}
            </p>
          )}
          <div className="mt-5 flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => reset()}
              className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-500 transition-colors"
            >
              Попробовать снова
            </button>
            <Link
              href="/"
              className="rounded-lg border border-slate-600 bg-slate-700 px-4 py-2 text-sm font-medium text-slate-200 hover:bg-slate-600 transition-colors"
            >
              На главную
            </Link>
          </div>
        </div>
      </body>
    </html>
  );
}
