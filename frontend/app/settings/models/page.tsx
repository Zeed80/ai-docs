"use client";

/**
 * Раздел «Модели и провайдеры» — оболочка с вкладками.
 *
 * От исходных 3647 строк здесь осталась только навигация и общее состояние
 * локальных серверов: сами вкладки живут в components/models — назначения,
 * инфраструктура, каталог. Каждая отвечает на свой вопрос, и править одну
 * теперь можно, не открывая остальные.
 */

import { Suspense, useCallback, useState } from "react";
import dynamic from "next/dynamic";
import { useVisibleInterval } from "@/lib/use-visible-interval";
import { useRouter, useSearchParams } from "next/navigation";
import { AssignmentBoard } from "@/components/models/assignment/AssignmentBoard";
import { HelpTooltip } from "@/components/help/help-tooltip";
import { getApiBaseUrl } from "@/lib/api-base";
import { useCurrentUser } from "@/lib/auth-context";
import { hasRole } from "@/lib/rbac";
import {
  AdminOnlyNotice,
  useIsExplicitNonAdmin,
} from "@/components/settings/settings-ui";
import type { AllStatus, ModelsTab as Tab } from "@/lib/models/types";

const TabLoading = () => (
  <div className="py-8 text-sm text-slate-400">Загрузка вкладки…</div>
);

const LibraryPanel = dynamic(
  () =>
    import("@/components/models/catalog/LibraryPanel").then((m) => ({
      default: m.LibraryPanel,
    })),
  { loading: TabLoading },
);
const ParametersPanel = dynamic(
  () =>
    import("@/components/models/catalog/ParametersPanel").then((m) => ({
      default: m.ParametersPanel,
    })),
  { loading: TabLoading },
);
const GpuPanel = dynamic(
  () =>
    import("@/components/models/infra/GpuPanel").then((m) => ({
      default: m.GpuPanel,
    })),
  { loading: TabLoading },
);
const InfraPanel = dynamic(
  () =>
    import("@/components/models/infra/InfraPanel").then((m) => ({
      default: m.InfraPanel,
    })),
  { loading: TabLoading },
);

const API = getApiBaseUrl();

// Дефолтная вкладка — «Назначение»: это ежедневный сценарий, а экран
// открывался на «Провайдерах», куда заходят при первичной настройке.
const TABS: { id: Tab; label: string }[] = [
  { id: "assignment", label: "Назначение" },
  { id: "overview", label: "Провайдеры" },
  { id: "library", label: "Библиотека" },
  { id: "parameters", label: "Параметры" },
  { id: "gpu", label: "GPU Бюджет" },
];

const TAB_IDS = new Set(TABS.map((t) => t.id));

function ModelsPageInner() {
  const currentUser = useCurrentUser();
  const isNonAdmin = useIsExplicitNonAdmin();
  const router = useRouter();
  const params = useSearchParams();
  // Вкладка живёт в адресе: раньше на неё нельзя было дать ссылку, а «назад»
  // уводило со страницы вместо возврата к предыдущей вкладке.
  const raw = params.get("tab") ?? "";
  const tab: Tab = TAB_IDS.has(raw as Tab) ? (raw as Tab) : "assignment";
  const setTab = useCallback(
    (next: Tab) => {
      // replace, а не push: перебор вкладок не должен наполнять историю
      // десятком записей, через которые потом придётся продираться назад.
      // tab пишется всегда, включая «Назначение». Без него адрес вкладки по
      // умолчанию отличался от остальных, и ссылка на неё выглядела иначе,
      // чем ссылка на соседнюю — при том что это такая же вкладка.
      router.replace(`/settings/models?tab=${next}`, { scroll: false });
    },
    [router],
  );
  const [status, setStatus] = useState<AllStatus | null>(null);
  const [loading, setLoading] = useState(true);

  const loadStatus = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/local-models/status`, {
        credentials: "include",
      });
      if (r.ok) setStatus(await r.json());
    } catch {
      // Состояние серверов — вспомогательная строка вверху экрана; без неё
      // раздел работать не перестаёт, а вкладки грузят данные сами.
    }
    setLoading(false);
  }, []);

  useVisibleInterval(() => {
    void loadStatus();
  }, 30_000);

  if (isNonAdmin) {
    return (
      <AdminOnlyNotice
        title="Раздел доступен администраторам"
        description="Здесь настраиваются узлы провайдеров, ключи доступа и то, какая модель отвечает за какую задачу. Если настройка нужна — попросите администратора."
      />
    );
  }

  return (
    <div className="max-w-5xl space-y-6">
      <div>
        <div className="flex items-center gap-2">
          <h2 className="text-xl font-semibold text-foreground">
            Модели и провайдеры
          </h2>
          <HelpTooltip
            compact
            title="Модели ИИ, Strata 125B+ и Dual AI"
            description="Назначение локальных (Ollama, Strata/Maya/Seppia, vLLM, llama.cpp) и облачных моделей по задачам и контроль видеопамяти."
            bullets={[
              "Strata (125B+ MoE на GPU+ОЗУ) и GPU-Ollama делят видеокарту автоматически через GPU-lock.",
              "Конфиденциальные документы (OCR, счета, чертежи) локальны по умолчанию (Dual AI).",
            ]}
            articleId="models-strata-admin"
          />
        </div>
        <p className="text-sm text-muted-foreground mt-1">
          Ollama, llama.cpp, vLLM и облачные провайдеры · библиотека,
          маршрутизация задач, GPU-бюджет
        </p>
      </div>

      <div className="flex flex-wrap gap-1 border-b border-slate-700">
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => setTab(t.id)}
            aria-current={tab === t.id ? "page" : undefined}
            className={`px-4 py-2 text-sm font-medium transition-colors border-b-2 -mb-px ${
              tab === t.id
                ? "border-blue-500 text-blue-400"
                : "border-transparent text-slate-400 hover:text-slate-200"
            }`}
          >
            {t.label}
          </button>
        ))}
        <div className="flex-1" />
        <button
          type="button"
          onClick={loadStatus}
          className="px-3 py-2 text-xs text-slate-400 hover:text-slate-300 transition-colors"
          title="Обновить состояние серверов"
          aria-label="Обновить состояние серверов"
        >
          {loading ? "..." : "↺"}
        </button>
      </div>

      <div>
        {tab === "assignment" && <AssignmentBoard />}
        {tab === "overview" && (
          <InfraPanel status={status} onTabChange={setTab} />
        )}
        {tab === "library" && <LibraryPanel />}
        {tab === "parameters" && <ParametersPanel />}
        {tab === "gpu" && <GpuPanel status={status} />}
      </div>
    </div>
  );
}

/**
 * Обёртка ради Suspense: `useSearchParams` переводит страницу в клиентский
 * рендер, и без границы Next отказывается её пререндерить.
 */
export default function ModelsPage() {
  return (
    <Suspense
      fallback={
        <div className="min-h-screen bg-slate-950 px-4 py-8 text-sm text-slate-400">
          Загрузка раздела…
        </div>
      }
    >
      <ModelsPageInner />
    </Suspense>
  );
}
