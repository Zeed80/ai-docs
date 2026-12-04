import Link from "next/link";

export default function NotFound() {
  return (
    <div className="flex min-h-[60vh] items-center justify-center p-4">
      <div className="w-full max-w-md rounded-xl border border-slate-700 bg-slate-800 p-6 text-center shadow-lg">
        <p className="text-sm font-mono text-slate-400">404</p>
        <h1 className="mt-1 text-lg font-semibold text-slate-100">
          Страница не найдена
        </h1>
        <p className="mt-2 text-sm text-slate-300">
          Запрошенный раздел не существует или был перемещён.
        </p>
        <div className="mt-5">
          <Link
            href="/"
            className="inline-block rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-500 transition-colors"
          >
            Вернуться на главную
          </Link>
        </div>
      </div>
    </div>
  );
}
